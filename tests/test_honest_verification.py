"""Honest verification without the twin or a browser (these run in CI): what `run status`, `run record-page` and the
REPORT say about UNVERIFIED obligations, criterion steps and a partial sweep; the record-page rules on criterion
data; its usage errors; and the browser runtime's `reached` and logged `eval` step, on a runtime given a session."""

import asyncio
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import msgspec
import pytest

import sweep_support as logs
from argus.core.enums import (
    BudgetMode,
    MacroOp,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PageReason,
    PrepassResult,
    QAStatus,
    ResolvedBy,
    RunMode,
    RunStatus,
    SignalKind,
)
from argus.core.models import JsonValue, MacroStep, MonitorHit, ReproPlan
from argus.engine import leases, summary, sweeps
from argus.engine.ports import BROWSER_EVIDENCE, BROWSER_STEP
from argus.integrations import page_check
from argus.integrations.macros import path_of
from argus.integrations.runtime import AuthPort, BrowserRuntime, RuntimeDriver
from argus.store import cas as cas_store
from argus.store import coverage, db, events, research, route_values, run_pages, runs
from argus.store.pages import ensure_page
from argus.surface import cmd_run
from argus.surface.context import Ctx, invoke
from argus.views import run as view

AC1, AC9 = f"AC-{1}", f"AC-{9}"
UNIT = "/units/:unitId"
FAULT = "a unit with status Fault shows a red chip"
CONFIG = '[app]\nstaging_hosts = ["127.0.0.1:8123"]\n'
K, OB, P = ObligationKind, ObligationStatus, PageQueueStatus


def _run(conn: sqlite3.Connection, *, ac_text: str = FAULT) -> tuple[str, int, int, int]:
    """A dispatched VERIFY Run on UNIT: (run, page id, the criterion's obligation, the page's obligation), with the
    criterion's own step queued first."""
    run = runs.create(conn, mode=RunMode.VERIFY, ticket_key="DEMO-7", budget=BudgetMode.STANDARD)
    conn.execute("UPDATE runs SET status = 'DISPATCHED' WHERE run_id = ?", (run.run_id,))
    page = ensure_page(conn, UNIT)
    run_pages.add(conn, run.run_id, page, PageReason.TICKET, 1.0)
    run_pages.set_prepass(conn, run.run_id, page, PrepassResult.ANOMALY)
    run_pages.add(conn, run.run_id, page, PageReason.TICKET, 1.0, step=AC1)
    ac = coverage.add(conn, run.run_id, K.ACCEPTANCE_CRITERION, AC1, ac_text, page_id=page)
    own = coverage.add(conn, run.run_id, K.IMPACTED_PAGE, UNIT, "works", page_id=page)
    return run.run_id, page, ac, own


def _step(
    conn: sqlite3.Connection, run_id: str, lease: str, page_id: int, op: str = "wait", **fields: JsonValue
) -> None:
    step: dict[str, JsonValue] = {
        "lease_id": lease,
        "op": op,
        "target": "Row",
        "value": "red",
        "frame": "/units/u-fault-7",
        "records": [research.scope("u-fault-7")],
        **fields,
    }
    with db.write(conn):
        events.append(conn, run_id, f"explorer:{lease}", BROWSER_STEP, step, page_id=page_id)


def _claim(conn: sqlite3.Connection, run_id: str) -> str:
    claim = leases.claim(conn, run_id)
    assert claim is not None
    return claim.lease_id


def _last_try(conn: sqlite3.Connection, run_id: str) -> str:
    """Use the first attempt to report missing evidence."""
    leases.record_page(conn, _claim(conn, run_id), outcome="done", resolutions={}, gap="not observed")
    return _claim(conn, run_id)


# ---------------------------------------------------------------- record_page: criterion data


def test_a_no_match_for_a_criterion_the_step_does_not_owe_is_refused(conn: sqlite3.Connection) -> None:
    run_id, _, _, _ = _run(conn)
    lease = _claim(conn, run_id)
    with pytest.raises(ValueError, match=f"{AC9} is not a criterion of this step; it owes {AC1}"):
        leases.record_page(conn, lease, outcome="done", resolutions={}, no_match=[AC9])
    assert {p.step: p.status for p in run_pages.for_run(conn, run_id)}[AC1] is P.CLAIMED  # nothing was written


def test_a_criterion_with_preconditions_is_not_verified_without_its_data(conn: sqlite3.Connection) -> None:
    run_id, page, ac, _ = _run(conn)
    lease = _claim(conn, run_id)
    _step(conn, run_id, lease, page, "select", value="Fault", frame="/units")
    _step(conn, run_id, lease, page, value="Fault", frame="/units")
    _step(conn, run_id, lease, page)
    verified = {ac: (OB.VERIFIED, None, None)}
    with pytest.raises(ValueError, match=rf"{AC1} has preconditions \(a unit with status Fault\): give --data"):
        leases.record_page(conn, lease, outcome="done", resolutions=verified, checked="the chip is red")
    data = {AC1: ("u-fault-7", "/units | Fault")}
    rec = leases.record_page(
        conn, lease, outcome="done", resolutions=verified, checked="the chip is red", data=data, assertions={AC1: "red"}
    )
    assert rec.downgraded == {} and coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)[0].status is OB.VERIFIED
    assert route_values.learned(conn)[UNIT] == ("/units/u-fault-7", "discovered", f"{AC1}: /units | Fault")


def test_one_match_cannot_establish_two_prerequisites(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn, ac_text="Given an active account, " + FAULT)
    lid = _claim(conn, rid)
    _step(conn, rid, lid, pid, "select", value="Fault", frame="/units")
    _step(conn, rid, lid, pid, value="Fault", frame="/units")
    _step(conn, rid, lid, pid)
    with pytest.raises(ValueError, match="filter"):
        leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="the chip is red",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )


def test_a_missed_precondition_cannot_be_waived_by_the_explorer(
    conn: sqlite3.Connection,
) -> None:
    """The regex misses a phrasing: the explorer verified with whatever item was in view."""
    run_id, page, ac, _ = _run(conn, ac_text="faulted units show a red chip")
    lease = _claim(conn, run_id)
    _step(conn, run_id, lease, page)
    verified = {ac: (OB.VERIFIED, None, None)}
    with pytest.raises(ValueError, match=rf"give --data {AC1}=.* or --no-preconditions {AC1} when it needs no"):
        leases.record_page(conn, lease, outcome="done", resolutions=verified, checked="the chip is red")
    with pytest.raises(ValueError, match=r"source|ticket"):
        leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions=verified,
            checked="the chip is red",
            no_preconditions=[AC1],
            assertions={AC1: "red"},
        )
    assert coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)[0].status is OB.OPEN
    assert not events.of_type(conn, leases.RECORDED, run_id=run_id)


def test_no_preconditions_is_refused_for_a_criterion_whose_text_states_some(conn: sqlite3.Connection) -> None:
    run_id, page, ac, _ = _run(conn)
    lease = _claim(conn, run_id)
    _step(conn, run_id, lease, page)
    verified = {ac: (OB.VERIFIED, None, None)}
    with pytest.raises(ValueError, match=rf"{AC1} has preconditions \(a unit with status Fault\): not --no-precond"):
        leases.record_page(conn, lease, outcome="done", resolutions=verified, checked="red", no_preconditions=[AC1])
    with pytest.raises(ValueError, match=f"{AC9} is not a criterion of this step"):
        leases.record_page(conn, lease, outcome="done", resolutions={}, no_preconditions=[AC9])
    assert {p.step: p.status for p in run_pages.for_run(conn, run_id)}[AC1] is P.CLAIMED  # nothing was written


# ---------------------------------------------------------------- views


def test_status_lists_criterion_steps_and_why_an_obligation_is_unverified(conn: sqlite3.Connection) -> None:
    run_id, _, ac, _ = _run(conn, ac_text="the chip is red")
    why = f"reached no page, leased {UNIT}"
    for tries in (1, 2):
        lease = _claim(conn, run_id)  # the criterion's step: first on a tie
        rec = leases.record_page(conn, lease, outcome="done", resolutions={}, gap=why)
        head = view.recorded(lease, rec.page, None, None, rec.downgraded, rec.retried)
        if tries == 1:  # a try left: the step goes back to the queue, its criterion OPEN
            assert (rec.downgraded, rec.retried) == ({}, {ac: why})
            assert head == f"lease {lease}: page {UNIT} QUEUED\n#{ac} not VERIFIED yet, another try is queued: {why}"
            assert coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)[0].status is OB.OPEN
    assert (rec.downgraded, rec.retried) == ({ac: why}, {})
    assert head == f"lease {lease}: page {UNIT} DONE\n#{ac} recorded UNVERIFIED, not VERIFIED: {why}"
    lines = view.status(summary.status(conn, run_id)).splitlines()
    assert "pages (1, and 1 criterion steps [AC id]):" in lines
    assert f"- {UNIT} [{AC1}] DONE prepass - tries 2" in lines
    assert f"- #{ac} UNVERIFIED acceptance_criterion {AC1}: reached no page, leased {UNIT}" in lines


@pytest.mark.parametrize("asserted,live", [(False, True), (True, False)])
def test_page_requires_success_in_the_current_browser(conn: sqlite3.Connection, asserted: bool, live: bool) -> None:
    rid, pid, _, oid = _run(conn)
    _claim(conn, rid)
    lease = _claim(conn, rid)
    _step(conn, rid, lease, pid, session="session1", asserted=asserted)
    with pytest.raises(ValueError, match="session"):
        leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions={oid: (OB.VERIFIED, None, None)},
            checked="chip",
            expected="red",
            reached=(pid, UNIT) if live else None,
        )


def test_the_report_says_what_each_verified_obligation_checked_and_the_data_it_used(conn: sqlite3.Connection) -> None:
    """Show the check and item, preserve older reports and leave open rows free of evidence."""
    run_id, page, ac, own = _run(conn)
    other = coverage.add(conn, run_id, K.ACCEPTANCE_CRITERION, AC9, "the list shows a count", page_id=page)
    conn.execute("UPDATE coverage_obligations SET page_id = NULL WHERE obligation_id = ?", (other,))
    lease = _claim(conn, run_id)
    _step(conn, run_id, lease, page, "select", value="Fault", frame="/units")
    _step(conn, run_id, lease, page, value="Fault", frame="/units")
    _step(conn, run_id, lease, page)
    data = {AC1: ("u-fault-7", "/units | Fault")}
    verified = {ac: (OB.VERIFIED, None, None)}
    leases.record_page(
        conn, lease, outcome="done", resolutions=verified, checked="the chip is red", data=data, assertions={AC1: "red"}
    )
    run = runs.get(conn, run_id)
    assert run is not None
    report = view.report_md(summary.report_data(conn, run.run_id))
    assert (
        f"- #{ac} VERIFIED acceptance_criterion {AC1}: {FAULT}"
        " (checked: the chip is red; data: u-fault-7, found by /units | Fault; assertions: red; filters: Fault;"
        " expected: red; observed: red; browser step:" in report
    )
    assert f"- #{own} OPEN impacted_page {UNIT}: works\n" in report  # nothing verified: no evidence
    with db.write(conn):  # the explorer's word that a criterion needs no particular data
        events.append(
            conn,
            run_id,
            "explorer:x",
            leases.RECORDED,
            {"checked": {str(other): "the count reads 16"}, "no_preconditions": [AC9]},
        )
        coverage.resolve(conn, other, OB.VERIFIED, ResolvedBy.EXPLORER)
    report = view.report_md(summary.report_data(conn, run.run_id))
    said = "(checked: the count reads 16; no record requested)"
    assert f"{AC9}: the list shows a count {said}" in report


def test_a_partial_sweep_and_an_unverified_criterion_say_why_in_status_and_report(conn: sqlite3.Connection) -> None:
    run_id, page, ac, own = _run(conn, ac_text="the chip is red")
    sweep = coverage.add(conn, run_id, K.BACKEND_SWEEP, "backend", "No backend errors")
    criterion, page_step = _last_try(conn, run_id), _claim(conn, run_id)
    for lease in (criterion, page_step):
        _step(conn, run_id, lease, page)
    verified = {ac: (OB.VERIFIED, None, None)}
    with pytest.raises(ValueError, match="no check recorded"):
        leases.record_page(conn, criterion, outcome="done", resolutions=verified, no_preconditions=[AC1])
    leases.record_page(conn, criterion, outcome="done", resolutions={}, gap="no check recorded (--checked)")
    leases.record_page(
        conn, page_step, outcome="done", resolutions={own: (OB.VERIFIED, None, None)}, checked="chip", expected="red"
    )
    with db.write(conn):
        for i in range(485):
            events.append(conn, run_id, "prepass", "net.trace", {}, trace_id=f"{i:032x}")
    assert logs.submit(conn, run_id, [[], [], [], []]) is OB.UNVERIFIED
    partial = "backend sweep PARTIAL: 200 of 485 ids swept, 285 left out past the 4-call cap"
    assert sweeps.outcome_note(conn, run_id)[0] == partial
    assert summary.status(conn, run_id).verdict.doubts == {ac: "no check recorded (--checked)", sweep: partial}
    run = runs.get(conn, run_id)
    assert run is not None and (run.status, run.qa_status) == (RunStatus.CLOSED, QAStatus.BLOCKED)
    text = view.report_md(summary.report_data(conn, run.run_id))
    assert (
        f"- {partial}" in text
        and f"UNVERIFIED backend_sweep backend: No backend errors (unverified: {partial})" in text
    )
    assert "### VERIFIED" in text and "### UNVERIFIED" in text
    assert f"UNVERIFIED acceptance_criterion {AC1}: the chip is red (unverified: no check recorded (--checked))" in text
    assert (
        f"- #{sweep} UNVERIFIED backend_sweep backend: {partial}"
        in view.status(summary.status(conn, run_id)).splitlines()
    )


def test_a_partial_line_needs_an_unverified_sweep(conn: sqlite3.Connection) -> None:
    run_id, _, _, _ = _run(conn)
    assert sweeps.outcome_note(conn, run_id)[0] == ""
    coverage.add(conn, run_id, K.BACKEND_SWEEP, "backend", "No backend errors")
    conn.execute("UPDATE runs SET status='EXPLORING', review=1 WHERE run_id=?", (run_id,))
    conn.execute("UPDATE run_pages SET status='DONE' WHERE run_id=?", (run_id,))
    logs.trace(conn, run_id)
    logs.submit(conn, run_id, [[]])
    assert sweeps.outcome_note(conn, run_id)[0] == "" and summary.status(conn, run_id).verdict.doubts == {}


# ---------------------------------------------------------------- the CLI, on a workspace with no twin


@pytest.fixture
def ctx(tmp_path: Path) -> Ctx:
    (tmp_path / ".argus").mkdir()
    (tmp_path / ".argus" / "config.toml").write_text(CONFIG, encoding="utf-8")
    return Ctx(tmp_path, data_dir=tmp_path / "data")


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (
            ["--no-match", AC1, "--checked", "searched"],
            f"argus run record-page --lease lease_x --done --no-match {AC1}",
        ),
        (["--verified", "1"], "--verified needs --checked"),
        (["--checked", "red"], "--verified needs --checked"),
        (["--data", f"{AC1}=u7"], 'each --data <AC>=<item id or path> needs its --found-by <AC>="'),
        (["--found-by", f"{AC1}=filter"], "each --data"),
        (["--data", f"{AC1}=", "--found-by", f"{AC1}=filter"], "each --data"),
        (["--no-preconditions", AC1, "--no-match", AC1], "give each criterion one of --data"),
        (["--no-preconditions", AC1, "--data", f"{AC1}=u7", "--found-by", f"{AC1}=f"], "one of --data, --no-precond"),
    ],
)
def test_record_page_usage_errors(ctx: Ctx, argv: list[str], said: str) -> None:
    r = invoke(cmd_run.run_record_page, ctx, ["lease_x", "--done", *argv])
    assert r.exit == 2 and said in r.err, r.err


def test_record_page_through_the_cli_says_which_ids_were_recorded_unverified(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, _, ac, _ = _run(conn, ac_text="the chip is red")
    why = f"reached no page, leased {UNIT}"
    for head, said in (
        ("QUEUED", "not VERIFIED yet, another try is queued"),
        ("DONE", "recorded UNVERIFIED, not VERIFIED"),
    ):
        lease = _claim(conn, run_id)
        argv = [lease, "--done", "--verified", str(ac), "--checked", "the chip is red"]
        r = invoke(cmd_run.run_record_page, ctx, argv)
        assert r.exit == 1 and f"or --no-preconditions {AC1}" in r.err, r.err
        r = invoke(cmd_run.run_record_page, ctx, [*argv, "--no-preconditions", AC1])
        assert r.exit == 1 and why in r.err
        r = invoke(cmd_run.run_record_page, ctx, [lease, "--done", "--missing", why])
        assert r.exit == 0, r.err
        assert r.out.splitlines()[:2] == [f"lease {lease}: page {UNIT} {head}", f"#{ac} {said}: {why}"]
        assert r.meta["ac_macros"] == {}


def test_close_sweep_through_the_cli_says_partial_or_the_outcome(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, _, _, _ = _run(conn)
    coverage.add(conn, run_id, K.BACKEND_SWEEP, "backend", "No backend errors")
    assert invoke(cmd_run.run_close, ctx, [run_id, "--sweep"]).exit != 0
    conn.execute("UPDATE run_pages SET status='DONE'")
    conn.execute("UPDATE runs SET status='EXPLORING'")
    printed = invoke(
        cmd_run.run_close, ctx, [run_id, "--sweep", "--grafana", "-"], stdin=b'[{"uid":"test","type":"loki"}]'
    )
    pid = printed.out.split("--plan-id ")[1].split()[0]
    r = invoke(cmd_run.run_close, ctx, [run_id, "--sweep", "--plan-id", pid, "--results", "-"], stdin=b"[]")
    assert r.exit == 0 and r.out.splitlines()[0] == "sweep UNVERIFIED", r.out + r.err  # nothing to query: no log read


# ---------------------------------------------------------------- the runtime, given a session


class _Session(SimpleNamespace):
    async def eval(self, expression: str, scope: str | None) -> str:
        return "true"

    async def screenshot(self, scope: str | None) -> str:
        self.evidence.append("ab" * 32)  # the runtime takes it from here, not from the text
        return "evidence (named elsewhere)\npage /units/u-7"


def test_the_runtime_says_where_a_lease_is_and_logs_an_eval_as_a_check(conn: sqlite3.Connection) -> None:
    run_id, page, _, _ = _run(conn)
    lease = _claim(conn, run_id)
    driver = Mock(spec=RuntimeDriver)
    said = _Session(page_id=None, path="", last_steps=[], evidence=[], run_id=run_id, actor=f"explorer:{lease}")
    driver.open_session.return_value = said, AsyncMock()
    rt = BrowserRuntime(Mock(), Mock(spec=AuthPort), conn, Mock(), Mock(), driver=driver)
    assert rt.reached(lease) is None
    asyncio.run(rt.session(lease))
    assert rt.reached(lease) == (None, "")
    said.path = "/units/u-7/odd"
    assert rt.reached(lease) == (None, said.path)
    said.page_id, said.path = page, "/units/u-7"
    assert rt.reached(lease) == (page, "/units/u-7")
    assert asyncio.run(rt.command(lease, "eval", "document.title.length > 0")) == "true"
    (step,) = events.of_type(conn, BROWSER_STEP, run_id=run_id)
    assert (step.page_id, step.payload) == (page, {"lease_id": lease, "op": "eval", "target": "", "value": ""})
    asyncio.run(rt.command(lease, "screenshot"))  # its blob is the Run's from now on: gc keeps it while the Run is
    assert "ab" * 32 in cas_store.referenced(conn, cutoff_ms=0) and said.evidence == []
    said.evidence = ["cd" * 32, "cd" * 32]  # a Monitor hit's flush, seen twice
    assert asyncio.run(rt.command(lease, "eval", "1")) == "true"
    logged = [e.payload["cas"] for e in events.of_type(conn, BROWSER_EVIDENCE, run_id=run_id)]
    assert logged == [["ab" * 32], ["cd" * 32]]


def _hit(sig_key: str, *cas: str) -> MonitorHit:
    return MonitorHit(kind=SignalKind.HTTP_ERROR, sig_key=sig_key, message="", url="", ts_ms=1, evidence_cas=cas)


def test_a_replay_says_its_verdict_why_and_the_matching_hits_evidence() -> None:
    """bug reverify's replay, with the browser faked: no steps, nothing to look for, a step that fails, a matching
    Monitor hit (its Evidence, not an earlier hit's, goes to strike 2), and an expected text that shows."""
    hits: list[MonitorHit] = []
    shown: list[bool] = []
    failing: list[bool] = []

    class MemoryRepro:
        async def run_step(self, step: MacroStep) -> None:
            if failing:
                raise page_check.ReproStepError("no answer")

        async def wait_texts(self, texts: Sequence[str]) -> bool:
            return bool(shown)

        async def hits(self) -> list[MonitorHit]:
            return hits

    browser = MemoryRepro()
    step = (MacroStep(op=MacroOp.GOTO, target="/a"),)
    plan = ReproPlan(run_id="r", bug_id="b", build=None, page_id=1, skip_reason="a log line")
    assert asyncio.run(page_check.reproduce(browser, plan)) == (None, "a log line", None)
    plan = msgspec.structs.replace(plan, steps=step, skip_reason="")
    assert asyncio.run(page_check.reproduce(browser, plan))[1].startswith("nothing was recorded to look for")
    plan = msgspec.structs.replace(plan, match_keys=("500", "/orders"))
    failing.append(True)
    assert asyncio.run(page_check.reproduce(browser, plan)) == (None, "the step `goto /a` failed: no answer", None)
    failing.clear()
    hits[:] = [_hit("404 /orders", "e1"), _hit("500 /orders", "e2", "e3")]
    assert asyncio.run(page_check.reproduce(browser, plan)) == (True, "", "e2")
    hits[:] = []
    assert asyncio.run(page_check.reproduce(browser, plan)) == (False, "", None)
    assert asyncio.run(
        page_check.reproduce(browser, msgspec.structs.replace(plan, match_keys=(), expect_texts=("NaN",)))
    ) == (False, "", None)
    shown.append(True)
    assert asyncio.run(page_check.reproduce(browser, msgspec.structs.replace(plan, expect_texts=("NaN",)))) == (
        False,
        "",
        None,
    )
    assert asyncio.run(
        page_check.reproduce(browser, msgspec.structs.replace(plan, match_keys=(), expect_texts=("NaN",)))
    ) == (
        True,
        "",
        None,
    )


@pytest.mark.parametrize(
    ("url", "path"),
    [
        ("http://127.0.0.1:8123/units/u-7?tab=log#top", "/units/u-7"),
        ("https://example.test/", "/"),
        ("about:blank", "about:blank"),
        ("data:text/html," + "x" * 300, "data:text/html," + "x" * 185),
    ],
)
def test_a_pages_path_is_its_url_path_or_the_whole_url_off_the_app(url: str, path: str) -> None:
    assert path_of(cast(Any, SimpleNamespace(url=url))) == path


def test_an_engine_set_unverified_shows_its_reason_and_only_a_waiver_reads_waived(conn: sqlite3.Connection) -> None:
    run_id, _page, ac, page_ob = _run(conn)
    with db.write(conn):
        coverage.resolve(
            conn, ac, ObligationStatus.UNVERIFIED, ResolvedBy.COORDINATOR, waiver_reason="not settled in the ticket"
        )
        coverage.resolve(conn, page_ob, ObligationStatus.WAIVED, ResolvedBy.HUMAN, waiver_reason="out of scope")
    assert summary.status(conn, run_id).verdict.doubts[ac] == "not settled in the ticket"
    run = runs.get(conn, run_id)
    assert run is not None
    text = view.report_md(summary.report_data(conn, run.run_id))
    assert "(unverified: not settled in the ticket)" in text and "(waived: not settled" not in text
    assert "(waived: out of scope)" in text
    assert "### SKIPPED" in text and "### UNVERIFIED" in text


@pytest.mark.parametrize("value", ["Fault", "Other"])
def test_an_invented_filter_does_not_qualify_a_record(conn: sqlite3.Connection, value: str) -> None:
    rid, pid, ac, _ = _run(conn)
    lease = _last_try(conn, rid)
    _step(conn, rid, lease, pid, "select", frame="/units", value=value)
    _step(conn, rid, lease, pid)
    with pytest.raises(ValueError, match="filter"):
        leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="chip",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )
