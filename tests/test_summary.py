"""Run projections read once and remain usable after the store is gone."""

import sqlite3

import pytest

import test_prepass as pre
import test_triage as bugs
from argus.core.enums import PrepassResult, RunStatus
from argus.core.models import PageOutcome
from argus.engine import decisions, summary
from argus.views import run as view


@pytest.mark.parametrize("status", [RunStatus.AWAITING_CLOSE_DECISION, RunStatus.AWAITING_PLAN_APPROVAL])
def test_status_reads_obligations_once(conn: sqlite3.Connection, status: RunStatus) -> None:
    rid, _ = pre._run(conn, {"/a": 1.0}, review=True, status=status)
    run = pre._get(conn, rid)
    decisions.ask_ticket(conn, run.ticket_key, "why?")
    reads = []
    conn.set_trace_callback(lambda sql: reads.append(sql) if "coverage_obligations" in sql else None)
    try:
        data = summary.status(conn, rid, with_events=True)
        assert data.gate_waits and "the Gate waits on" in view.status(data)
        assert len(reads) == 1
    finally:
        conn.set_trace_callback(None)


def test_status_keeps_prepass_errors(conn: sqlite3.Connection) -> None:
    rid, pages = pre._run(conn, {"/a": 1.0})
    pre._record(conn, rid, pages["/a"], PageOutcome(result=PrepassResult.ERROR, error="offline"))
    data = summary.status(conn, rid)
    assert data.prepass_errors[pages["/a"]] == "offline"
    assert "/a: offline" in view.status(data)


def test_comment_and_report_share_bug_facts(conn: sqlite3.Connection) -> None:
    run = bugs._run(conn, review=True)
    key = bugs._observe(conn, run.run_id, facts=bugs.Facts())
    bugs._reverify(conn, run.run_id, key, True)
    data = summary.report_data(conn, run.run_id)
    comment = summary.comment(conn, run)
    assert len(data.verdict.bugs) == 1
    for text in (view.report_md(data), comment):
        assert key in text and "CONFIRMED" in text and "could not place it" in text
