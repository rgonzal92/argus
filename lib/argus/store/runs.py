"""Runs. The status only moves through set_status, which the engine's FSM calls inside the write that also
appends the run.transition event; this module appends no events."""

import sqlite3
from collections.abc import Mapping

import msgspec

from argus.core.enums import BudgetMode, RunMode, RunStatus
from argus.core.ids import new_id
from argus.core.models import RunRecord
from argus.store.db import now_ms
from argus.store.pages import finish_risk

_COLS = (
    "run_id, mode, status, budget, review, ticket_key, ticket_hash, historical, tenant, build, qa_status, dossier_cas,"
    " abort_reason, created_ms, updated_ms, prepass_started_ms, closed_ms"
)
# What set_fields may change. status goes through set_status; the rest is fixed at create.
FIELDS = frozenset({"ticket_hash", "build", "qa_status", "dossier_cas", "abort_reason", "prepass_started_ms"})


def _record(row: sqlite3.Row) -> RunRecord:
    return msgspec.convert(dict(row), RunRecord, strict=False)


def create(
    conn: sqlite3.Connection,
    *,
    mode: RunMode,
    ticket_key: str | None = None,
    tenant: str | None = None,
    budget: BudgetMode = BudgetMode.STANDARD,
    review: bool = False,
    build: str | None = None,
    ts_ms: int | None = None,
) -> RunRecord:
    """A new CREATED Run. A VERIFY Run has a ticket key; an EXPLORE Run has none."""
    if (mode is RunMode.VERIFY) != (ticket_key is not None):
        raise ValueError("a VERIFY run needs a ticket key and an EXPLORE run takes none")
    ts = ts_ms or now_ms()
    row = conn.execute(
        "INSERT INTO runs(run_id, mode, budget, review, ticket_key, tenant, build, created_ms, updated_ms)"
        f" VALUES (?,?,?,?,?,?,?,?,?) RETURNING {_COLS}",
        (new_id("run", ts), mode.value, budget.value, int(review), ticket_key, tenant, build, ts, ts),
    ).fetchone()
    return _record(row)


def get(conn: sqlite3.Connection, run_id: str) -> RunRecord | None:
    row = conn.execute(f"SELECT {_COLS} FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return _record(row) if row else None


def set_status(
    conn: sqlite3.Connection, run_id: str, frm: RunStatus, to: RunStatus, *, ts_ms: int | None = None
) -> bool:
    """Move the Run from `frm` to `to`; False when its status is no longer `frm`. Reaching CLOSED or ABORTED
    stamps closed_ms once. No transition check: that is the FSM's job."""
    cur = conn.execute(
        "UPDATE runs SET status = :to, updated_ms = :ts,"
        " closed_ms = CASE WHEN :to IN ('CLOSED', 'ABORTED') THEN coalesce(closed_ms, :ts) ELSE closed_ms END"
        " WHERE run_id = :run AND status = :frm",
        {"to": to.value, "frm": frm.value, "run": run_id, "ts": ts_ms or now_ms()},
    )
    if cur.rowcount and to is RunStatus.CLOSED:
        finish_risk(conn, run_id)
    return cur.rowcount == 1


def set_fields(
    conn: sqlite3.Connection, run_id: str, fields: Mapping[str, str | int | None], *, ts_ms: int | None = None
) -> bool:
    """Set columns named in FIELDS (anything else is a ValueError); False when there is no such Run."""
    bad = set(fields) - FIELDS
    if bad or not fields:
        raise ValueError(f"set_fields takes some of {sorted(FIELDS)}; got {sorted(fields)}")
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    cur = conn.execute(
        f"UPDATE runs SET {sets}, updated_ms = :_ts WHERE run_id = :_run",
        {**fields, "_ts": ts_ms or now_ms(), "_run": run_id},
    )
    return cur.rowcount == 1


def open_runs(conn: sqlite3.Connection) -> list[RunRecord]:
    """Runs not yet REPORTED or ABORTED, oldest first."""
    rows = conn.execute(f"SELECT {_COLS} FROM runs WHERE status NOT IN ('REPORTED', 'ABORTED') ORDER BY created_ms, id")
    return [_record(r) for r in rows]
