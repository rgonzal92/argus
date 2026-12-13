"""store/observed.py: records and roles argus saw, kept for later Runs."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from argus.store import db, observed


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "argus.db")
    yield c
    c.close()


def test_a_record_is_kept_once_with_its_newest_traits_and_dropped_when_long_unseen(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        observed.record(conn, [("units", "u1", '{"mode": "Auto"}'), ("units", "u2", "{}")])
        conn.execute("UPDATE observed_entities SET seen_ms = 1 WHERE remote_id = 'u2'")
        observed.record(conn, [("units", "u1", '{"mode": "Manual"}')])
    rows = conn.execute("SELECT kind, remote_id, fields FROM observed_entities").fetchall()
    assert [tuple(r) for r in rows] == [("units", "u1", '{"mode": "Manual"}')]


def test_candidates_are_the_seen_records_a_preconditions_words_point_at(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        observed.record(conn, [("units", "u1", '{"mode":"Auto"}'), ("units", "u2", '{"mode":"Manual"}')])
        observed.record(conn, [("adminAlertRules", "r1", '{"enabled":true}')])
    assert observed.candidates(conn, "a unit in Manual mode exists") == [
        'units u2 {"mode":"Manual"}',  # unit, manual, mode
        'units u1 {"mode":"Auto"}',  # unit, mode
    ]
    assert observed.candidates(conn, "two alert rules") == ['adminAlertRules r1 {"enabled":true}']
    assert observed.candidates(conn, "the page loads fast") == [] and observed.candidates(conn, "a b c") == []


def test_candidate_limit_keeps_newest_then_id_order(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        observed.record(conn, [("units", rid, "{}") for rid in ("c", "b", "a", "d")])
        conn.execute("UPDATE observed_entities SET seen_ms=seen_ms+1 WHERE remote_id='c'")
    assert observed.candidates(conn, "units", 2) == ["units c {}", "units a {}"]
