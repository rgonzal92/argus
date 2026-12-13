"""The fixtures ledger: every record argus creates in the app, so it can be removed again, newest first."""

import sqlite3

from argus.core.enums import FixtureStatus
from argus.core.models import Fixture, decode_json_object, encode_json
from argus.store.db import now_ms


def interrupted(conn: sqlite3.Connection) -> list[str]:
    """Only the new daemon holding the exclusive workspace lock can recover unfinished creations."""
    return [row[0] for row in conn.execute("DELETE FROM pending_seeds RETURNING run_id")]


def pending(conn: sqlite3.Connection, run_id: str) -> bool:
    return conn.execute("SELECT 1 FROM pending_seeds WHERE run_id=?", (run_id,)).fetchone() is not None


def register(conn: sqlite3.Connection, fx: Fixture) -> int:
    cur = conn.execute(
        "INSERT INTO fixtures_ledger(run_id, kind, remote_id, tenant, teardown_op, teardown_args, created_ms)"
        " VALUES (?,?,?,?,?,?,?)",
        (fx.run_id, fx.kind, fx.remote_id, fx.tenant, fx.teardown_op, encode_json(fx.teardown_args).decode(), now_ms()),
    )
    return int(cur.lastrowid or 0)


def live(conn: sqlite3.Connection, run_id: str, *, status: FixtureStatus = FixtureStatus.LIVE) -> list[Fixture]:
    """Fixtures with the requested status for a Run in teardown order: last created, first removed."""
    rows = conn.execute(
        "SELECT fixture_id, run_id, kind, remote_id, tenant, teardown_op, teardown_args FROM fixtures_ledger"
        " WHERE run_id = ? AND status = ? ORDER BY fixture_id DESC",
        (run_id, status.value),
    )
    return [
        Fixture(
            fixture_id=r[0],
            status=status,
            run_id=r[1],
            kind=r[2],
            remote_id=r[3],
            tenant=r[4],
            teardown_op=r[5],
            teardown_args=decode_json_object(r[6]),
        )
        for r in rows
    ]


def remote_spans(conn: sqlite3.Connection, run_id: str) -> list[tuple[str, int, int]]:
    """Created records remain in scope until removed or until the query is printed."""
    now = now_ms()
    return [(rid, start, end if end is not None else now) for rid, start, end, _ in remote_records(conn, run_id)]


def remote_records(conn: sqlite3.Connection, run_id: str) -> list[tuple[str, int, int | None, str]]:
    """Raw lifetimes for plan identity. Designated restore targets were never created by this Run."""
    rows = conn.execute(
        "SELECT remote_id, created_ms, torn_down_ms,status FROM fixtures_ledger WHERE run_id = ?"
        " AND json_extract(teardown_args, '$.restore') IS NOT 1 ORDER BY fixture_id",
        (run_id,),
    )
    return [(str(r[0]), r[1], r[2], r[3]) for r in rows]


def live_target(conn: sqlite3.Connection, kind: str, remote_id: str) -> bool:
    """Does any Run hold a fixture of this kind and record LIVE, or ORPHANED (its undo failed, so the record may
    still hold a probe's value until a person restores it)?"""
    sql = "SELECT 1 FROM fixtures_ledger WHERE kind = ? AND remote_id = ? AND status IN ('LIVE', 'ORPHANED') LIMIT 1"
    return conn.execute(sql, (kind, remote_id)).fetchone() is not None


def confirm_restore(conn: sqlite3.Connection, run_id: str, fixture_id: int) -> bool:
    return (
        conn.execute(
            "UPDATE fixtures_ledger SET status='TORN_DOWN', torn_down_ms=? WHERE run_id=? AND fixture_id=?"
            " AND status='ORPHANED' AND json_extract(teardown_args,'$.restore')=1",
            (now_ms(), run_id, fixture_id),
        ).rowcount
        == 1
    )


def mark(conn: sqlite3.Connection, fixture_id: int, status: FixtureStatus) -> None:
    if status is FixtureStatus.LIVE:
        raise ValueError("a fixture never returns to LIVE")
    conn.execute(
        "UPDATE fixtures_ledger SET status = ?, torn_down_ms = ? WHERE fixture_id = ? AND status = 'LIVE'",
        (status.value, now_ms() if status is FixtureStatus.TORN_DOWN else None, fixture_id),
    )
