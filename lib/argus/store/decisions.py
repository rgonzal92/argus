"""Decisions: ambiguities and their answers, kept across Runs. One row per (page, question, tenant). A Run's
own blocking question (an env check failure, a Build change, a bug the code map cannot place) is scoped to
the Run by starting with '[<run_id>] '; see run_question."""

import re
import sqlite3
from collections.abc import Collection

import msgspec

from argus.core.models import Decision
from argus.store.db import now_ms

_RUN_SCOPED = re.compile(r"\[(run_[0-9a-z]+)\] ")
_COLS = "decision_id, page_id, ticket_key, tenant, question, assumption, answer, blocking, asked_ms, answered_ms"


def _decision(row: sqlite3.Row) -> Decision:
    return msgspec.convert(dict(row), Decision, strict=False)


def run_question(run_id: str, text: str) -> str:
    return f"[{run_id}] {text}"


def is_run_scoped(question: str) -> bool:
    """A Run's own question (run_question): no other Run recalls its answer."""
    return scoped_run(question) is not None


def scoped_run(question: str) -> str | None:
    """The id of the Run whose own question this is (run_question), else None."""
    m = _RUN_SCOPED.match(question)
    return m[1] if m else None


def ask(
    conn: sqlite3.Connection,
    question: str,
    *,
    page_id: int | None = None,
    ticket_key: str | None = None,
    tenant: str | None = None,
    assumption: str | None = None,
    blocking: bool = False,
    ts_ms: int | None = None,
) -> int:
    """Record an open question and return its id. Asking it again (same page, question and tenant) changes
    nothing, so an earlier answer stands."""
    conn.execute(
        "INSERT INTO decisions(page_id, ticket_key, tenant, question, assumption, blocking, asked_ms)"
        " VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        (page_id, ticket_key, tenant, question, assumption, int(blocking), ts_ms or now_ms()),
    )
    row = conn.execute(
        "SELECT decision_id FROM decisions WHERE coalesce(page_id, 0) = coalesce(?, 0) AND question = ?"
        " AND coalesce(tenant, '') = coalesce(?, '')",
        (page_id, question, tenant),
    ).fetchone()
    return int(row[0])


def get(conn: sqlite3.Connection, decision_id: int) -> Decision | None:
    row = conn.execute(f"SELECT {_COLS} FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone()
    return _decision(row) if row else None


def answer(conn: sqlite3.Connection, decision_id: int, text: str, *, ts_ms: int | None = None) -> bool:
    """Answer (or re-answer) a question. False when there is no such decision."""
    if not text.strip():
        raise ValueError("an answer needs text")
    cur = conn.execute(
        "UPDATE decisions SET answer = ?, answered_ms = ? WHERE decision_id = ?",
        (text, ts_ms or now_ms(), decision_id),
    )
    return cur.rowcount == 1


def open_blocking(conn: sqlite3.Connection, ticket_key: str | None, run_id: str) -> list[Decision]:
    """Unanswered blocking questions that hold the Run's plan Gate: the ticket's, and the Run's own."""
    prefix = run_question(run_id, "")
    rows = conn.execute(
        f"SELECT {_COLS} FROM decisions WHERE answer IS NULL AND blocking = 1"
        " AND (ticket_key = ? OR substr(question, 1, ?) = ?) ORDER BY decision_id",
        (ticket_key, len(prefix), prefix),
    )
    return [_decision(r) for r in rows]


def answered_for(
    conn: sqlite3.Connection,
    *,
    ticket_key: str | None = None,
    page_id: int | None = None,
    tenant: str | None = None,
) -> list[Decision]:
    """Answered decisions about the ticket or the page; with neither, every answered one. With a tenant, those
    for that tenant or for none. Never a Run's own (run_question): no other Run recalls its answer."""
    rows = conn.execute(
        f"SELECT {_COLS} FROM decisions WHERE answer IS NOT NULL"
        " AND ((:key IS NULL AND :page IS NULL) OR ticket_key = :key OR page_id = :page)"
        " AND (:tenant IS NULL OR tenant IS NULL OR tenant = :tenant) ORDER BY decision_id",
        {"key": ticket_key, "page": page_id, "tenant": tenant},
    )
    return [d for d in map(_decision, rows) if not is_run_scoped(d.question)]


def about(
    conn: sqlite3.Connection,
    *,
    page_ids: Collection[int] = (),
    ticket_key: str | None = None,
    tenant: str | None = None,
    limit: int = 50,
) -> list[Decision]:
    """Answered and open decisions about any of the pages or about the ticket, never a Run's own (run_question);
    with a tenant, those for that tenant or for none. Newest first."""
    rows = conn.execute(
        f"SELECT {_COLS} FROM decisions WHERE (page_id IN (SELECT value FROM json_each(:pages)) OR ticket_key = :key)"
        " AND (:tenant IS NULL OR tenant IS NULL OR tenant = :tenant) ORDER BY decision_id DESC",
        {"pages": msgspec.json.encode(list(page_ids)).decode(), "key": ticket_key, "tenant": tenant},
    )
    return [d for d in map(_decision, rows) if not is_run_scoped(d.question)][:limit]
