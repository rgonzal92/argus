"""The append-only run_events ledger and the token_ledger. Callers append inside their own write()."""

import sqlite3

import msgspec

from argus.core.enums import TokenKind
from argus.core.models import Event, JsonValue, TokenTotals
from argus.store.db import now_ms

_encode = msgspec.json.Encoder().encode
_decode_payload = msgspec.json.Decoder(dict[str, JsonValue]).decode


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
        (run_id, page_id, actor, event_type, _encode(payload or {}).decode(), trace_id, ts_ms or now_ms()),
    )
    return int(cur.lastrowid or 0)


def for_run(conn: sqlite3.Connection, run_id: str, after_seq: int = 0) -> list[Event]:
    rows = conn.execute(
        "SELECT seq, run_id, page_id, actor, event_type, payload, trace_id, ts_ms FROM run_events "
        "WHERE run_id = ? AND seq > ? ORDER BY seq",
        (run_id, after_seq),
    )
    return [
        Event(
            seq=r["seq"],
            run_id=r["run_id"],
            page_id=r["page_id"],
            actor=r["actor"],
            event_type=r["event_type"],
            payload=_decode_payload(r["payload"]),
            trace_id=r["trace_id"],
            ts_ms=r["ts_ms"],
        )
        for r in rows
    ]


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
