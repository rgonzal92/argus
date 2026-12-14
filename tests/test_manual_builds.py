"""A Workspace configuration can change while a Run is working, paused, or waiting for its last result."""

import sqlite3
from unittest.mock import MagicMock

import pytest

import test_cmd_run as cli
import test_fsm as machine
import test_prepass as pre
from argus.core.enums import ObligationKind, ObligationStatus, PageQueueStatus, QAStatus, RunStatus
from argus.core.models import EnvReport, PageOutcome, PageTask
from argus.engine import build_change, fsm, leases, prepass, triage
from argus.integrations.runtime import BrowserRuntime
from argus.store import coverage, db, decisions, drafts, events, research, run_pages, runs
from argus.surface import browser, cmd_run
from argus.surface.context import Args, Ctx, ainvoke

offline, vault_seed, acli = cli.offline, cli.vault_seed, cli.acli
VERSIONS = 'web = "1.4.2"\napi = "2.1.0"'
BUILD = "manual: api=2.1.0, web=1.4.2"
NEW = "manual: api=2.1.1, web=1.4.2"


def configure(ctx: Ctx, versions: str = VERSIONS) -> None:
    assert not ctx.db().in_transaction
    text = cli._config("http://127.0.0.1:1", version_path="", health_path="")
    if versions:
        text += "\n[env.manual_builds]\n" + versions
    (ctx.argus_dir / "config.toml").write_text(text)


def test_both_modes_save_the_build_and_resuming_keeps_it(offline: Ctx) -> None:
    configure(offline)
    assert BUILD in cli.ok(offline, cmd_run.env_check)
    start = cli.ok(offline, cmd_run.run_start, cli.KEY)
    assert BUILD in start
    assert BUILD in cli.ok(offline, cmd_run.run_start, "--explore", "--target", "/devices/units")
    configure(offline, 'web = ""')
    resumed = cli.ok(offline, cmd_run.run_start, cli.KEY)
    assert "resumed" in resumed and cli._run_id(start) in resumed and BUILD in resumed
    assert "web" in cli.ok(offline, cmd_run.env_check)
    assert cli.ok(offline, cmd_run.inbox)


@pytest.mark.asyncio
async def test_a_changed_file_before_dispatch_restarts_then_waits_for_review(offline: Ctx) -> None:
    configure(offline)
    rid, conn = cli.planned(offline), offline.db()
    rt = MagicMock(spec=BrowserRuntime)
    offline.browser = rt
    rt.env_check.side_effect = lambda base: offline.manual_build()

    async def check(task: PageTask) -> PageOutcome:
        configure(offline, change)
        return pre.CLEAN

    rt.page_check.side_effect = check
    change = VERSIONS.replace("2.1.0", "2.1.1")
    assert NEW in await browser.run_prepass(offline, Args([rid]))
    assert all(p.prepass is None for p in run_pages.for_run(conn, rid))
    assert fsm.require(conn, rid).status is RunStatus.PREPASS_RUNNING
    change = 'web = "2"'
    await browser.run_prepass(offline, Args([rid]))
    assert fsm.require(conn, rid).status is RunStatus.AWAITING_PLAN_APPROVAL
    (asked,) = decisions.open_blocking(conn, None, rid)
    assert NEW in asked.question and "manual: web=2" in asked.question
    cli.ok(offline, cmd_run.run_plan, rid, "--answer", str(asked.decision_id), "yes")
    assert "DISPATCHED" in await browser.run_prepass(offline, Args([rid]))
    assert fsm.require(conn, rid).build == "manual: web=2"


@pytest.mark.parametrize("versions", ["", 'api = "  "\nweb = "1"'])
@pytest.mark.asyncio
async def test_missing_build_at_finish_stops_verify_until_fixed(offline: Ctx, versions: str) -> None:
    configure(offline)
    rid, conn = cli.planned(offline), offline.db()
    rt = MagicMock(spec=BrowserRuntime)
    offline.browser = rt
    rt.env_check.return_value = offline.manual_build()

    async def check(task: PageTask) -> PageOutcome:
        configure(offline, versions)
        return pre.CLEAN

    rt.page_check.side_effect = check
    failure = await ainvoke(browser.run_prepass, offline, [rid])
    assert failure.exit == 1 and "VERIFY stopped" in failure.err and "manual_builds" in failure.err
    assert ("api" if versions else "missing") in research.blocks(conn, rid)[0]
    assert fsm.require(conn, rid).status is RunStatus.PREPASS_RUNNING
    configure(offline)
    assert "DISPATCHED" in await browser.run_prepass(offline, Args([rid]))
    assert not research.issue(conn, rid)


def test_interrupted_prepass_with_review_keeps_old_results_until_approved(conn: sqlite3.Connection) -> None:
    rid, ids = pre._run(conn, {"/a": 2.0, "/b": 1.0}, build=BUILD, review=True)
    pre._record(conn, rid, ids["/a"])
    env = EnvReport(NEW, True)
    assert not prepass.apply_env(conn, rid, env)
    assert [t.route for t in prepass.pending(conn, rid)] == ["/b"]
    (asked,) = decisions.open_blocking(conn, None, rid)
    fsm.answer(conn, rid, asked.decision_id, "yes", manual=env)
    fsm.approve(conn, rid, "human")
    assert prepass.apply_env(conn, rid, env)
    assert [t.route for t in prepass.pending(conn, rid)] == ["/a", "/b"]


@pytest.mark.parametrize(
    "versions",
    [
        VERSIONS.replace("1.4.2", "1.4.3"),
        VERSIONS.replace("2.1.0", "2.1.1"),
        VERSIONS + '\nworker = "3.0"',
        'web = "1.4.2"',
        'api = ""\nweb = "1.4.2"',
        "",
    ],
)
def test_human_close_cannot_pass_a_changed_or_missing_build(
    offline: Ctx, versions: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = offline.db()
    rid = machine._run_at(conn, RunStatus.AWAITING_CLOSE_DECISION, review=True)
    runs.set_fields(conn, rid, {"build": BUILD})
    machine._ob(conn, rid, status=ObligationStatus.VERIFIED)
    configure(offline, versions)
    monkeypatch.setattr(cmd_run, "env_report", lambda *_: pytest.fail("unexpected network check"))
    assert "QA Status: BLOCKED" in cli.ok(offline, cmd_run.run_close, rid)
    (drift,) = coverage.for_run(conn, rid, kind=ObligationKind.DRIFT)
    assert drift.status is ObligationStatus.UNVERIFIED and drift.waiver_reason
    assert fsm.require(conn, rid).build == BUILD


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.asyncio
async def test_sweep_and_report_keep_the_stored_build(offline: Ctx, changed: bool) -> None:
    configure(offline)
    rid, conn = cli.planned(offline), offline.db()
    rt = MagicMock(spec=BrowserRuntime)
    offline.browser = rt
    rt.env_check.return_value = offline.manual_build()
    rt.page_check.return_value = PageOutcome(pre.CLEAN.result, trace_ids=("a" * 32,))
    assert BUILD in await browser.run_prepass(offline, Args([rid]))
    offline.browser = None
    configure(offline, 'api = "2.1.0"\nweb = "1.4.2"')
    while run_pages.for_run(conn, rid, status=PageQueueStatus.QUEUED):
        lease, page = cli.claim(offline, rid)
        assert BUILD in cli.ok(offline, cmd_run.run_brief, lease)
        cli.verify(offline, rid, lease, page)
    pid = cli.printed_id(offline, rid)
    assert not events.of_type(conn, build_change.CHANGED, run_id=rid)
    if changed:
        configure(offline, VERSIONS.replace("2.1.0", "2.1.1"))
    cli.ok(offline, cmd_run.run_close, rid, "--sweep", "--plan-id", pid, "--results", "-", stdin=b"[[]]")
    run = fsm.require(conn, rid)
    assert run.status is RunStatus.CLOSED and run.qa_status == (QAStatus.BLOCKED if changed else QAStatus.PASSED)
    configure(offline, 'api = "later"')
    assert BUILD in cli.ok(offline, cmd_run.run_status, rid)
    cli.ok(offline, cmd_run.run_report, rid)
    (draft,) = drafts.staged(conn)
    assert draft.published_ms is None
    for text in ((offline.views_dir / f"REPORT-{rid}.md").read_text(), str(draft.payload["body"])):
        assert BUILD in text and "api=later" not in text
        assert (NEW in text) == changed


@pytest.mark.parametrize("action", ["answer", "reverify", "record", "release", "expire", "waive"])
@pytest.mark.asyncio
async def test_last_action_checks_the_build_inside_the_write(offline: Ctx, action: str) -> None:
    configure(offline)
    conn = offline.db()
    rid = machine._run_at(conn, RunStatus.EXPLORING)
    runs.set_fields(conn, rid, {"build": BUILD})
    machine._ob(conn, rid, status=ObligationStatus.VERIFIED)
    changed = VERSIONS.replace("2.1.0", "2.1.1")
    if action == "answer":
        ask = decisions.ask(conn, "Check this?", run_id=rid, gate="close", blocking=True)
        configure(offline, changed)
        cli.ok(offline, cmd_run.run_plan, rid, "--answer", str(ask), "yes")
    elif action == "reverify":
        page = machine._page(conn, rid, "/dashboard", PageQueueStatus.DONE)
        with db.write(conn):
            bug = triage.observe(conn, rid, pre.OBS, own_change=False, page_id=page, actor="prepass")
        rt = MagicMock(spec=BrowserRuntime)
        offline.browser = rt

        async def reproduce(plan: object) -> tuple[bool, str, None]:
            configure(offline, changed)
            return False, "", None

        rt.reproduce.side_effect = reproduce
        await browser.bug_reverify(offline, Args([bug]))
    elif action == "waive":
        oid = machine._ob(conn, rid, ref=pre.AC2)
        configure(offline, changed)
        cli.ok(offline, cmd_run.run_close, rid, "--waive", str(oid), "reviewed")
    else:
        machine._page(conn, rid, "/dashboard")
        if action != "record":
            first = leases.claim(conn, rid, manual=offline.manual_build())
            assert first
            leases.release(conn, first.lease_id, reason="retry", manual=offline.manual_build())
        lease = leases.claim(conn, rid, now=1 if action == "expire" else None, manual=offline.manual_build())
        assert lease
        configure(offline, changed)
        if action == "expire":
            other = machine._run_at(conn, RunStatus.DISPATCHED)
            cli.ok(offline, cmd_run.run_claim_page, other)
        else:
            cli.ok(offline, cmd_run.run_record_page, lease.lease_id, "--release" if action == "release" else "--done")
    run = fsm.require(conn, rid)
    assert run.status is RunStatus.CLOSED and run.qa_status is QAStatus.BLOCKED
    (change,) = events.of_type(conn, build_change.CHANGED, run_id=rid)
    assert change.payload["to"] == NEW
    assert change.seq < events.of_type(conn, fsm.TRANSITION_EVENT, run_id=rid)[-1].seq


@pytest.mark.parametrize("versions", ["", 'web = "  "', 'web = "other"'])
def test_restoring_versions_after_claim_does_not_erase_drift(offline: Ctx, versions: str) -> None:
    conn = offline.db()
    rid = machine._run_at(conn, RunStatus.DISPATCHED)
    runs.set_fields(conn, rid, {"build": BUILD})
    machine._page(conn, rid, "/dashboard")
    configure(offline, versions)
    lease, _ = cli.claim(offline, rid)
    configure(offline)
    cli.ok(offline, cmd_run.run_record_page, lease, "--done")
    run = fsm.require(conn, rid)
    assert run.status is RunStatus.CLOSED and run.qa_status is QAStatus.BLOCKED
    (drift,) = coverage.for_run(conn, rid, kind=ObligationKind.DRIFT)
    assert drift.status is ObligationStatus.UNVERIFIED
    before, after = events.of_type(conn, build_change.CHANGED, run_id=rid)
    assert before.payload["to"] != BUILD and after.payload["to"] == BUILD


@pytest.mark.asyncio
async def test_explore_can_check_pages_with_blank_placeholders(offline: Ctx) -> None:
    configure(offline, 'web = ""')
    rid = cli._run_id(cli.ok(offline, cmd_run.run_start, "--explore", "--target", "/devices/units"))
    cli.ok(offline, cmd_run.plan_hydrate, rid)
    cli.ok(offline, cmd_run.run_plan, rid)
    rt = MagicMock(spec=BrowserRuntime)
    offline.browser = rt
    rt.env_check.return_value = offline.manual_build()
    rt.page_check.return_value = pre.CLEAN
    status = await browser.run_prepass(offline, Args([rid]))
    assert "web" in status and "VERIFY stopped" not in status
    rt.page_check.assert_awaited()


def test_refused_close_rolls_back_the_build_comparison(conn: sqlite3.Connection) -> None:
    rid = machine._run_at(conn, RunStatus.AWAITING_CLOSE_DECISION)
    runs.set_fields(conn, rid, {"build": BUILD})
    machine._ob(conn, rid)
    with pytest.raises(fsm.GuardRefused):
        fsm.close(conn, rid, "human", manual=EnvReport(NEW, True))
    assert not events.of_type(conn, build_change.CHANGED, run_id=rid)
    assert not coverage.for_run(conn, rid, kind=ObligationKind.DRIFT)
    assert not conn.in_transaction
