"""The fixtures ledger: every record argus creates in the app, so it can be removed again, newest first."""

import sqlite3

import msgspec

from argus.core.enums import FixtureStatus
from argus.core.models import Fixture, JsonValue
from argus.store.db import now_ms

_encode = msgspec.json.Encoder().encode
_decode_args = msgspec.json.Decoder(dict[str, JsonValue]).decode


def register(conn: sqlite3.Connection, fx: Fixture) -> int:
    cur = conn.execute(
        "INSERT INTO fixtures_ledger(run_id, kind, remote_id, tenant, teardown_op, teardown_args, created_ms)"
        " VALUES (?,?,?,?,?,?,?)",
        (fx.run_id, fx.kind, fx.remote_id, fx.tenant, fx.teardown_op, _encode(fx.teardown_args).decode(), now_ms()),
    )
    return int(cur.lastrowid or 0)


def live(conn: sqlite3.Connection, run_id: str) -> list[Fixture]:
    """LIVE fixtures of a Run in teardown order: last created, first removed."""
    rows = conn.execute(
        "SELECT fixture_id, run_id, kind, remote_id, tenant, teardown_op, teardown_args FROM fixtures_ledger"
        " WHERE run_id = ? AND status = 'LIVE' ORDER BY fixture_id DESC",
        (run_id,),
    )
    return [
        Fixture(
            fixture_id=r[0],
            run_id=r[1],
            kind=r[2],
            remote_id=r[3],
            tenant=r[4],
            teardown_op=r[5],
            teardown_args=_decode_args(r[6]),
        )
        for r in rows
    ]


def mark(conn: sqlite3.Connection, fixture_id: int, status: FixtureStatus) -> None:
    if status is FixtureStatus.LIVE:
        raise ValueError("a fixture never returns to LIVE")
    conn.execute(
        "UPDATE fixtures_ledger SET status = ?, torn_down_ms = ? WHERE fixture_id = ? AND status = 'LIVE'",
        (status.value, now_ms() if status is FixtureStatus.TORN_DOWN else None, fixture_id),
    )
