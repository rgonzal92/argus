"""Signals (deduplicated monitor and audit hits), the API call shapes the recorder saw, and visual baselines."""

import sqlite3
from collections.abc import Collection
from typing import Literal

import msgspec

from argus.core.enums import SignalKind
from argus.core.models import ApiCall, Viewport
from argus.core.sanitize import mask
from argus.store.db import now_ms

SAMPLE_CAP = 500  # characters of one sample hit kept on the signal
SignalStatus = Literal["ACTIVE", "IGNORED", "PROMOTED"]


def record_signal(
    conn: sqlite3.Connection,
    page_id: int,
    kind: SignalKind,
    sig_key: str,
    *,
    sample: str | None = None,
    build: str | None = None,
    run_id: str | None = None,
    ts_ms: int | None = None,
) -> int:
    """Insert a signal or refresh the one with this page, kind and key; returns its signal_id. The first sample
    is kept, masked and capped. seen_runs grows by one when the previous hit predates the start of `run_id`."""
    ts = ts_ms or now_ms()
    row = conn.execute(
        "INSERT INTO signals(page_id, kind, sig_key, sample, first_build, last_build, first_seen_ms, last_seen_ms)"
        " VALUES (:page, :kind, :key, :sample, :build, :build, :ts, :ts)"
        " ON CONFLICT(page_id, kind, sig_key) DO UPDATE SET"
        "  seen_runs = seen_runs + coalesce(last_seen_ms < (SELECT created_ms FROM runs WHERE run_id = :run), 0),"
        "  sample = coalesce(sample, excluded.sample),"
        "  last_build = coalesce(excluded.last_build, last_build),"
        "  last_seen_ms = max(last_seen_ms, excluded.last_seen_ms)"
        " RETURNING signal_id",
        {
            "page": page_id,
            "kind": kind.value,
            "key": sig_key,
            "sample": mask(sample)[:SAMPLE_CAP] if sample is not None else None,
            "build": build,
            "ts": ts,
            "run": run_id,
        },
    ).fetchone()
    return int(row[0])


class Signal(msgspec.Struct, frozen=True, kw_only=True):
    signal_id: int
    page_id: int
    route: str
    kind: SignalKind
    sig_key: str
    sample: str | None
    status: SignalStatus
    bug_id: str | None
    seen_runs: int
    first_build: str | None
    last_build: str | None
    first_seen_ms: int
    last_seen_ms: int


_SIGNAL_FROM = (
    "SELECT s.signal_id, s.page_id, p.route_pattern, s.kind, s.sig_key, s.sample, s.status, s.bug_id,"
    " s.seen_runs, s.first_build, s.last_build, s.first_seen_ms, s.last_seen_ms"
    " FROM signals s JOIN pages p USING (page_id)"
)


def _signals(rows: sqlite3.Cursor) -> list[Signal]:
    return [msgspec.convert(dict(zip(Signal.__struct_fields__, r, strict=True)), Signal) for r in rows]


def active(conn: sqlite3.Connection, page_id: int | None = None, *, limit: int = 50) -> list[Signal]:
    """ACTIVE signals, of one page or all: seen in the most Runs first, then the latest."""
    rows = conn.execute(
        f"{_SIGNAL_FROM} WHERE s.status = 'ACTIVE' AND (:page IS NULL OR s.page_id = :page)"
        " ORDER BY s.seen_runs DESC, s.last_seen_ms DESC, s.signal_id LIMIT :limit",
        {"page": page_id, "limit": limit},
    )
    return _signals(rows)


def for_pages(conn: sqlite3.Connection, page_ids: Collection[int], *, limit: int = 50) -> list[Signal]:
    """The pages' ACTIVE, then IGNORED signals (a PROMOTED one is a bug now), seen in the most Runs first."""
    rows = conn.execute(
        f"{_SIGNAL_FROM} WHERE s.status IN ('ACTIVE', 'IGNORED') AND s.page_id IN (SELECT value FROM json_each(?))"
        " ORDER BY s.status, s.seen_runs DESC, s.last_seen_ms DESC, s.signal_id LIMIT ?",
        (msgspec.json.encode(list(page_ids)).decode(), limit),
    )
    return _signals(rows)


def set_status(conn: sqlite3.Connection, signal_id: int, status: SignalStatus, *, bug_id: str | None = None) -> bool:
    """IGNORED hides a signal from `active` (a recurring hit stays ignored); PROMOTED links it to the bug it became
    and needs `bug_id`; ACTIVE restores it and drops the link. False when there is no such signal."""
    if status not in ("ACTIVE", "IGNORED", "PROMOTED") or (status == "PROMOTED") != (bug_id is not None):
        raise ValueError(f"signal status {status!r} with bug_id {bug_id!r}: only PROMOTED takes, and needs, a bug")
    cur = conn.execute("UPDATE signals SET status = ?, bug_id = ? WHERE signal_id = ?", (status, bug_id, signal_id))
    return cur.rowcount == 1


_CALL_COLS = (
    "page_id, method, path_pattern, operation, is_write, sensitive, request_cas, last_status, last_build, last_seen_ms"
)


def upsert_api_call(conn: sqlite3.Connection, call: ApiCall) -> int:
    """Insert or refresh a request shape; returns its call_id. Once marked sensitive it stays sensitive, and a
    missing request sample, status or build keeps the stored one."""
    row = conn.execute(
        f"INSERT INTO api_calls({_CALL_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(page_id, method, path_pattern, operation) DO UPDATE SET"
        "  is_write = excluded.is_write,"
        "  sensitive = max(sensitive, excluded.sensitive),"
        "  request_cas = coalesce(excluded.request_cas, request_cas),"
        "  last_status = coalesce(excluded.last_status, last_status),"
        "  last_build = coalesce(excluded.last_build, last_build),"
        "  last_seen_ms = max(last_seen_ms, excluded.last_seen_ms)"
        " RETURNING call_id",
        (
            call.page_id,
            call.method.upper(),
            call.path_pattern,
            call.operation,
            int(call.is_write),
            int(call.sensitive),
            call.request_cas,
            call.last_status,
            call.last_build,
            call.last_seen_ms or now_ms(),
        ),
    ).fetchone()
    return int(row[0])


def _call(r: sqlite3.Row) -> ApiCall:
    return ApiCall(
        call_id=r["call_id"],
        page_id=r["page_id"],
        method=r["method"],
        path_pattern=r["path_pattern"],
        operation=r["operation"],
        is_write=bool(r["is_write"]),
        sensitive=bool(r["sensitive"]),
        request_cas=r["request_cas"],
        last_status=r["last_status"],
        last_build=r["last_build"],
        last_seen_ms=r["last_seen_ms"],
    )


def sensitive_calls(conn: sqlite3.Connection, page_id: int | None = None) -> list[ApiCall]:
    """The calls probe_auth_matrix replays, for one page or all, oldest first."""
    rows = conn.execute(
        f"SELECT call_id, {_CALL_COLS} FROM api_calls WHERE sensitive = 1 AND (:page IS NULL OR page_id = :page)"
        " ORDER BY call_id",
        {"page": page_id},
    )
    return [_call(r) for r in rows]


def calls_for_page(conn: sqlite3.Connection, page_id: int) -> list[ApiCall]:
    """Every request shape seen on the page, oldest first."""
    rows = conn.execute(f"SELECT call_id, {_CALL_COLS} FROM api_calls WHERE page_id = ? ORDER BY call_id", (page_id,))
    return [_call(r) for r in rows]


def get_baseline(conn: sqlite3.Connection, page_id: int, viewport: Viewport, *, tenant: str = "") -> str | None:
    """The CAS hash of the page's baseline screenshot at this viewport, or None."""
    row = conn.execute(
        "SELECT image_cas FROM visual_baselines WHERE page_id = ? AND viewport = ? AND tenant = ?",
        (page_id, viewport, tenant),
    ).fetchone()
    return str(row[0]) if row else None


def add_baseline(
    conn: sqlite3.Connection,
    page_id: int,
    viewport: Viewport,
    image_cas: str,
    *,
    tenant: str = "",
    build: str | None = None,
    ts_ms: int | None = None,
) -> str | None:
    """Make the image the baseline unless there is one already: None when it became the baseline, else the existing
    baseline. The insert decides, so two first screenshots cannot both win; run it inside a write transaction."""
    cur = conn.execute(
        "INSERT INTO visual_baselines(page_id, viewport, tenant, image_cas, build, ts_ms) VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(page_id, viewport, tenant) DO NOTHING",
        (page_id, viewport, tenant, image_cas, build, ts_ms or now_ms()),
    )
    return None if cur.rowcount == 1 else get_baseline(conn, page_id, viewport, tenant=tenant)


def put_baseline(
    conn: sqlite3.Connection,
    page_id: int,
    viewport: Viewport,
    image_cas: str,
    *,
    tenant: str = "",
    build: str | None = None,
    ts_ms: int | None = None,
) -> None:
    """Set or replace the baseline. The CAS keeps any blob a baseline references (cas.referenced)."""
    conn.execute(
        "INSERT INTO visual_baselines(page_id, viewport, tenant, image_cas, build, ts_ms) VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(page_id, viewport, tenant) DO UPDATE SET"
        "  image_cas = excluded.image_cas, build = excluded.build, ts_ms = excluded.ts_ms",
        (page_id, viewport, tenant, image_cas, build, ts_ms or now_ms()),
    )
