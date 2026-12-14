"""The append-only run_events ledger and the token_ledger. Callers append inside their own write()."""

import sqlite3

from argus.core.enums import TokenKind
from argus.core.models import Event, JsonValue, TokenTotals, decode_json_object, encode_json
from argus.store.db import now_ms


def append(
    conn: sqlite3.Connection,
    run_id: str,
    actor: str,
    event_type: str,
    payload: dict[str, JsonValue] | None = None,
    *,
    page_id: int | None = None,
    trace_id: str | None = None,
    ts_ms: int | None = None,
) -> int:
    """Returns the new event's seq. Must run inside a write transaction."""
    if not conn.in_transaction:
        raise RuntimeError("run_events rows are appended inside the transaction that changes state")
    cur = conn.execute(
        "INSERT INTO run_events(run_id, page_id, actor, event_type, payload, trace_id, ts_ms) VALUES (?,?,?,?,?,?,?)",
        (run_id, page_id, actor, event_type, encode_json(payload or {}).decode(), trace_id, ts_ms or now_ms()),
    )
    return int(cur.lastrowid or 0)


_EVENT_COLS = "seq, run_id, page_id, actor, event_type, payload, trace_id, ts_ms"


def _event(r: sqlite3.Row) -> Event:
    seq, run_id, page_id, actor, event_type, payload, trace_id, ts_ms = r  # _EVENT_COLS order
    return Event(
        seq=seq,
        run_id=run_id,
        page_id=page_id,
        actor=actor,
        event_type=event_type,
        payload=decode_json_object(payload),
        trace_id=trace_id,
        ts_ms=ts_ms,
    )


def for_run(conn: sqlite3.Connection, run_id: str, after_seq: int = 0) -> list[Event]:
    rows = conn.execute(
        f"SELECT {_EVENT_COLS} FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq", (run_id, after_seq)
    )
    return [_event(r) for r in rows]


def recent(conn: sqlite3.Connection, run_id: str, limit: int) -> list[Event]:
    rows = conn.execute(
        f"SELECT {_EVENT_COLS} FROM run_events WHERE run_id=? ORDER BY seq DESC LIMIT ?", (run_id, limit)
    )
    return [_event(row) for row in reversed(rows.fetchall())]


def of_type(
    conn: sqlite3.Connection,
    event_type: str,
    *,
    run_id: str | None = None,
    page_id: int | None = None,
    since_ms: int = 0,
    after_seq: int = 0,
) -> list[Event]:
    """Events of one type in ledger order, in one Run or all, optionally on one page, from `since_ms` on."""
    one_run = " AND run_id = :run" if run_id is not None else ""  # a plain = lets SQLite use run_events_run
    rows = conn.execute(
        f"SELECT {_EVENT_COLS} FROM run_events WHERE event_type = :type AND seq > :after AND ts_ms >= :since"
        f"{one_run} AND (:page IS NULL OR page_id = :page) ORDER BY seq",
        {"type": event_type, "after": after_seq, "since": since_ms, "run": run_id, "page": page_id},
    )
    return [_event(r) for r in rows]


def backend(conn: sqlite3.Connection, run_id: str, reason: str) -> None:
    """Retain the first relevant observation even after a page or a browser lease is released."""
    if conn.execute(
        """SELECT 1 FROM coverage_obligations
        WHERE run_id=? AND kind='backend_sweep'
        AND (status='N/A' OR (status='OPEN' AND obligation_id IN (SELECT obligation_id FROM verification_basis)))
        AND sweep_reason IS NULL AND NOT EXISTS
        (SELECT 1 FROM run_events WHERE run_id=? AND event_type='backend.observed')""",
        (run_id, run_id),
    ).fetchone():
        append(conn, run_id, "monitor", "backend.observed", {"reason": reason})


def record_info(conn: sqlite3.Connection, run_id: str, kind: str, count: int = 1) -> None:
    """Count repeated notices separately from findings and distinct Run counts."""
    conn.execute(
        "INSERT INTO run_information VALUES(?,?,?) ON CONFLICT(run_id,kind) "
        "DO UPDATE SET occurrences=occurrences+excluded.occurrences",
        (run_id, kind, count),
    )


def information(conn: sqlite3.Connection, run_id: str) -> dict[str, int]:
    return dict(conn.execute("SELECT kind,occurrences FROM run_information WHERE run_id=? ORDER BY kind", (run_id,)))


def trace_spans(conn: sqlite3.Connection, run_id: str) -> list[tuple[str, int, int]]:
    """(trace id, first ms, last ms) for each trace id the Run's events carry, in the order first seen."""
    rows = conn.execute(
        "SELECT trace_id, min(ts_ms), max(ts_ms) FROM run_events WHERE run_id = ? AND trace_id IS NOT NULL"
        " GROUP BY trace_id ORDER BY min(seq)",
        (run_id,),
    )
    return [(r[0], r[1], r[2]) for r in rows]


def explorer_page_costs(conn: sqlite3.Connection, *, last_runs: int = 20) -> list[int]:
    """Estimated tokens spent on each explored page (claimed at least once) of the last `last_runs` Runs: the
    brief, browser and CLI output rows of that page. The median values a page the pre-pass cleared (6.3)."""
    rows = conn.execute(
        "SELECT sum(t.est_tokens) FROM token_ledger t WHERE EXISTS (SELECT 1 FROM run_pages rp"
        " WHERE rp.run_id=t.run_id AND rp.page_id=t.page_id AND (rp.attempts>0 OR rp.abandonments>0))"
        " AND t.kind IN ('brief','browser_output','cli_output')"
        " AND t.run_id IN (SELECT run_id FROM runs ORDER BY created_ms DESC, id DESC LIMIT ?)"
        " GROUP BY t.run_id, t.page_id",
        (last_runs,),
    )
    return [int(r[0]) for r in rows]


def record_tokens(
    conn: sqlite3.Connection,
    kind: TokenKind,
    est_tokens: int,
    *,
    run_id: str | None = None,
    page_id: int | None = None,
    ts_ms: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO token_ledger(run_id, page_id, kind, est_tokens, ts_ms) VALUES (?,?,?,?,?)",
        (run_id, page_id, kind.value, est_tokens, ts_ms or now_ms()),
    )


def token_totals(conn: sqlite3.Connection, since_ms: int = 0, run_id: str | None = None) -> list[TokenTotals]:
    rows = conn.execute(
        "SELECT kind, count(*) AS n, sum(est_tokens) AS t FROM token_ledger "
        "WHERE ts_ms >= ? AND (? IS NULL OR run_id = ?) GROUP BY kind ORDER BY kind",
        (since_ms, run_id, run_id),
    )
    return [TokenTotals(kind=TokenKind(r["kind"]), entries=r["n"], est_tokens=r["t"]) for r in rows]
