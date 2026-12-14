"""The pre-pass page check's decision (integrations/page_check.check), driven by an in-memory Browser: how a page is
reached, when it is not found, when the sign-in expired, and what the result, findings and evidence are."""

import asyncio
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import msgspec
import pytest

from argus.core.enums import MacroOp, PrepassResult, Severity, SignalKind
from argus.core.models import BugObservation, MacroStep, MonitorHit, NavMacro, PageOutcome, PageTask, ReproPlan
from argus.integrations import audits, macros, monitors, probes, reach, runtime
from argus.integrations.locators import LocatorMiss
from argus.integrations.netlayer import CallRecord
from argus.integrations.page_check import LeaseRepro, check
from argus.integrations.session import LeaseBrowser, SessionError
from argus.store import db, navigation, research, route_values
from argus.store.cas import CAS
from argus.store.pages import ensure_page

BASE = "https://app.staging.example.com"
SHOT = b"\x89PNG one page"
BUG = BugObservation(
    route_pattern="/orders", title="Back loses the filter", symptom="empty list", severity=Severity.LOW
)


class Memory:
    """A Browser with no browser: each URL's 'not found' reason and links, as a test sets them."""

    def __init__(self, conn: sqlite3.Connection, **kw: object) -> None:
        self.redirected = False
        self.conn, self.at = conn, ""
        self.gone: dict[str, str] = {}
        self.links: dict[str, list[str]] = {}
        self.replays: dict[str, bool] = {}
        self.sign_in, self.drift = False, False
        self.seen: list[MonitorHit] = []
        self.made: list[CallRecord] = []
        self.opened: list[str] = []
        self.probed: list[str | None] = []
        self.__dict__.update(kw)

    async def open(self, url: str) -> str:
        self.at = url
        self.opened.append(url)
        return self.gone.get(url, "")

    async def learn(self) -> list[str]:
        hrefs = self.links.get(self.at, [])
        with db.write(self.conn):
            route_values.learn(self.conn, hrefs, "link")
        return hrefs

    async def replay(self, macro: NavMacro, *, settle: bool) -> tuple[bool, str]:
        ok = self.replays[macro.name]
        return ok, "" if ok else "no locator for intent"

    async def screenshot(self) -> bytes:
        return SHOT

    def on_target(self) -> bool:
        return not self.redirected

    def at_sign_in(self) -> bool:
        return self.sign_in

    async def audit(self, shot: bytes) -> audits.DiffResult:
        return audits.DiffResult(ratio=0.2, drifted=self.drift, baseline_created=False, image_cas="i" * 64)

    async def findings(self, path: str | None) -> list[BugObservation]:
        self.probed.append(path)
        return [BUG]

    async def hits(self) -> Sequence[MonitorHit]:
        return self.seen

    def calls(self) -> Sequence[CallRecord]:
        return self.made


@pytest.fixture
def cas(tmp_path: Path) -> CAS:
    return CAS(tmp_path / "cas")


def _task(conn: sqlite3.Connection, route: str, *, macro: str | None = None, ac: tuple[str, ...] = ()) -> PageTask:
    with db.write(conn):
        page_id = ensure_page(conn, route)
    return PageTask("run_1", page_id, route, "b1", macro=macro, ac_macros=ac)


def _check(conn: sqlite3.Connection, cas: CAS, browser: Memory, task: PageTask, **params: str) -> PageOutcome:
    return asyncio.run(check(conn, cas, browser, task, base_url=BASE, route_params=params))


def _pages(conn: sqlite3.Connection, *routes: str) -> None:
    with db.write(conn):
        for r in routes:
            ensure_page(conn, r)


def _macro(conn: sqlite3.Connection, name: str, page_id: int) -> None:
    with db.write(conn):
        navigation.save_macro(conn, NavMacro(name, page_id, (MacroStep(op=MacroOp.GOTO, target="/orders"),)))


def _hit(*cas: str) -> MonitorHit:
    return MonitorHit(kind=SignalKind.HTTP_ERROR, sig_key="500", message="", url="", ts_ms=1, evidence_cas=cas)


def _call(trace: str | None, status: int | None, *, faulted: bool = False) -> CallRecord:
    return CallRecord(
        ts_ms=1,
        method="GET",
        url="/api/orders",
        status=status,
        duration_ms=5,
        trace_id=trace,
        injected=False,
        correlation={},
        faulted=faulted,
        call_key="GET /api/orders",
    )


def test_a_page_that_loads_with_no_hit_is_clean(conn: sqlite3.Connection, cas: CAS) -> None:
    browser = Memory(conn)
    out = _check(conn, cas, browser, _task(conn, "/orders"))
    assert (out.result, out.findings, out.evidence_cas, out.error) == (PrepassResult.CLEAN, (BUG,), (), "")
    assert browser.opened == [f"{BASE}/orders"] and browser.probed == ["/orders"]


def test_hits_make_an_anomaly_with_their_evidence_the_drift_image_and_the_failed_calls(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    calls = [_call("t1", 200), _call("t2", 500), _call("t2", 502), _call("t3", None), _call("t4", 500, faulted=True)]
    browser = Memory(conn, seen=[_hit("a" * 64), _hit("a" * 64, "b" * 64)], drift=True, made=calls)
    out = _check(conn, cas, browser, _task(conn, "/orders"))
    assert out.result is PrepassResult.ANOMALY and out.hits == tuple(browser.seen)
    assert out.evidence_cas == ("a" * 64, "b" * 64, "i" * 64)
    assert out.trace_ids == ("t1", "t2", "t3", "t4")
    assert out.failed_calls == (  # a fault argus made on purpose is no finding of the page's
        ("t2", "GET /api/orders -> 500"),
        ("t2", "GET /api/orders -> 502"),
        ("t3", "GET /api/orders -> failed"),
    )


def test_a_sign_in_screen_ends_the_check_as_expired(conn: sqlite3.Connection, cas: CAS) -> None:
    browser = Memory(conn, sign_in=True, seen=[_hit("a" * 64)])
    out = _check(conn, cas, browser, _task(conn, "/orders"))
    assert out.auth_expired and out.result is PrepassResult.ERROR and "sign-in expired" in out.error
    assert out.evidence_cas == (cas.put(SHOT),) and browser.probed == []  # nothing else ran on a sign-in screen


@pytest.mark.parametrize("mode", ["popup", "frame", "overlay"])
def test_indirect_navigation_needs_an_entry_not_a_parameter(conn: sqlite3.Connection, cas: CAS, mode: str) -> None:
    task = _task(conn, "/orders/:id")
    _pages(conn, "/orders")
    detail = msgspec.json.encode({"mode": mode, "entry": "Details"}).decode()
    conn.execute(
        "INSERT INTO research VALUES(?,'serving',?,'[]','{}')", (research.scope("route:" + task.route), detail)
    )
    browser = Memory(conn)
    out = _check(conn, cas, browser, task, id="42")
    assert out.result is PrepassResult.ERROR and browser.opened == []
    assert f"Open the {mode} through Details" in out.error and "route_params" not in out.error
    assert not route_values.direct(conn, "/orders/42")
    assert route_values.entry_instruction(conn, "/orders/42") == out.error


@pytest.mark.asyncio
async def test_live_and_replayed_goto_explain_the_entry(conn: sqlite3.Connection) -> None:
    task = _task(conn, "/orders/:id")
    conn.execute(
        "INSERT INTO research VALUES(?,'serving',?,'[]','{}')",
        (research.scope("route:" + task.route), '{"mode":"popup","entry":"Details"}'),
    )
    page = Mock(goto=AsyncMock())
    lease = Mock(page=AsyncMock(return_value=page))
    live = LeaseBrowser(lease, conn, BASE, None, None, "tester", None)
    with pytest.raises(SessionError, match="popup through Details"):
        await live.open(BASE + "/orders/42")
    with pytest.raises(LocatorMiss, match="popup through Details"):
        await macros.run_step(
            conn, lease, MacroStep(op=MacroOp.GOTO, target="/orders/42"), base_url=BASE, fallback_page_id=task.page_id
        )
    page.goto.assert_not_awaited()


def test_a_route_part_with_no_value_is_learned_from_the_page_above_or_is_an_error(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    task, alone = _task(conn, "/units/:unitId"), Memory(conn)
    out = _check(conn, cas, alone, task)
    assert alone.opened == []  # no page above to look on, and never a made-up id
    assert out.result is PrepassResult.ERROR and out.error == (
        "no value for :unitId: no URL visited, no page above and no URL in the ticket names one;"
        " set it under [app.route_params]"
    )
    _pages(conn, "/units")
    lost = Memory(conn)
    assert "no link on /units" in _check(conn, cas, lost, task).error and lost.opened == [f"{BASE}/units"]
    found = Memory(conn, links={f"{BASE}/units": [f"{BASE}/units/u-7"]})
    out = _check(conn, cas, found, task)
    assert out.result is PrepassResult.CLEAN and found.opened == [f"{BASE}/units", f"{BASE}/units/u-7"]
    assert found.probed == ["/units/u-7"]


def test_a_page_not_found_forgets_its_values_and_is_reached_through_a_link_when_one_leads_there(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    task, gone = _task(conn, "/units/:unitId"), {f"{BASE}/units/u-9": "HTTP 404"}
    with db.write(conn):
        route_values.learn(conn, [f"{BASE}/units/u-9"], "visited")
    out = _check(conn, cas, Memory(conn, gone=gone), task)
    assert out.error == "/units/u-9 was not found (HTTP 404); no page above to reach it from"
    assert out.evidence_cas == (cas.put(SHOT),) and "/units/:unitId" not in route_values.learned(conn)
    _pages(conn, "/units")
    links = {f"{BASE}/units": [f"{BASE}/units/u-7"]}
    for more, said in (
        ({}, "reached through a link on /units: /units/u-7"),
        ({f"{BASE}/units/u-7": "HTTP 410"}, "its link on /units too (HTTP 410)"),
        ({f"{BASE}/units/u-7": "the title says Not found"}, "its link on /units too (the title says Not found)"),
    ):
        out = _check(conn, cas, Memory(conn, gone=gone | more, links=links), task, unitId="u-9")
        assert out.result is PrepassResult.ERROR and out.error == f"/units/u-9 was not found (HTTP 404); {said}"
    out = _check(conn, cas, Memory(conn, gone=gone), task, unitId="u-9")
    assert out.error == "/units/u-9 was not found (HTTP 404); no link to it on /units"


def test_a_section_is_reached_by_its_macro_only_and_skips_nav_resilience(conn: sqlite3.Connection, cas: CAS) -> None:
    task = _task(conn, "/orders#filters", macro="to-filters")
    assert _check(conn, cas, Memory(conn), task).result is PrepassResult.ERROR
    _macro(conn, "to-filters", task.page_id)
    assert _check(conn, cas, Memory(conn), task).result is PrepassResult.ERROR
    navigation.save_macro(
        conn,
        NavMacro(
            "to-filters",
            task.page_id,
            (
                MacroStep(op=MacroOp.GOTO, target="/orders"),
                MacroStep(op=MacroOp.CLICK, target="show filters"),
                MacroStep(op=MacroOp.WAIT, value="Filters"),
            ),
            assert_text="Filters",
        ),
    )
    out = _check(conn, cas, Memory(conn, replays={"to-filters": False}), task)
    assert out.result is PrepassResult.ERROR and out.error == "macro to-filters failed: no locator for intent"
    browser = Memory(conn, replays={"to-filters": True})
    assert _check(conn, cas, browser, task).result is PrepassResult.CLEAN
    assert browser.opened == [] and browser.probed == [None]


def test_a_page_whose_macro_fails_is_opened_by_its_url(conn: sqlite3.Connection, cas: CAS) -> None:
    task = _task(conn, "/orders", macro="to-orders")
    _macro(conn, "to-orders", task.page_id)
    browser = Memory(conn, replays={"to-orders": False})
    assert _check(conn, cas, browser, task).result is PrepassResult.CLEAN and browser.opened == [f"{BASE}/orders"]


def test_only_the_criteria_whose_macros_replay_pass(conn: sqlite3.Connection, cas: CAS) -> None:
    names = tuple(f"ac:t:AC-{n}:h" for n in (1, 2, 3))
    task = _task(conn, "/orders", ac=names)
    for name in names[:2]:  # the third has no macro stored
        _macro(conn, name, task.page_id)
    # Memory refuses unexpected replays.
    assert not _check(conn, cas, Memory(conn), task).ac_passed
    browser = Memory(conn, replays={names[0]: True, names[1]: False})
    for name in names[:2]:
        navigation.save_macro(
            conn, NavMacro(name, task.page_id, (MacroStep(op=MacroOp.WAIT, value="Saved"),), assert_text="Saved")
        )
    assert _check(conn, cas, browser, task).ac_passed == {f"AC-{1}": "Saved"}


def test_the_runtime_checks_a_page_through_the_playwright_adapter(
    conn: sqlite3.Connection, cas: CAS, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each Browser step reaches its Playwright helper on the fresh lease, and the Monitor settles after."""
    did: list[str] = []
    task = _task(conn, "/orders", macro="to-orders")
    _macro(conn, "to-orders", task.page_id)

    async def step(name: str, value: object = None) -> object:
        did.append(name)
        return value

    page = SimpleNamespace(
        url=f"{BASE}/orders",
        goto=lambda url: step(f"goto {url}"),
        set_viewport_size=lambda size: step(f"viewport {size['width']}x{size['height']}"),
    )
    network = SimpleNamespace(
        idle=lambda **kw: step(f"idle {kw['quiet_ms']}"),
        cfg=SimpleNamespace(policy=None, redirects=()),
        calls=[_call("t1", 500)],
    )
    lease = SimpleNamespace(network=network, tenant_matches=None, page=lambda: step("page", page))
    found = SimpleNamespace(findings=(BUG,))
    look = audits.DiffResult(ratio=0.0, drifted=False, baseline_created=False, image_cas="i" * 64)
    mon = SimpleNamespace(
        audit_page=lambda *a, tenant: step(f"audit {tenant}", look),
        collect=lambda: step("collect", [_hit("a" * 64)]),
        settle=lambda: step("settle"),
    )
    monkeypatch.setattr(macros, "replay", lambda *a, **kw: step("replay", macros.Replay(False, 0, "x")))
    monkeypatch.setattr(reach, "not_found", lambda page, response: step("not_found", ""))
    monkeypatch.setattr(reach, "learn", lambda *a: step("learn", []))
    monkeypatch.setattr(audits, "screenshot", lambda page: step("screenshot", SHOT))

    def at_sign_in(policy: object, url: str) -> bool:
        did.append(f"sign-in? {url}")
        return False

    monkeypatch.setattr("argus.integrations.page_check.is_auth_call", at_sign_in)
    monkeypatch.setattr(probes, "nav_resilience", lambda *a, route, **kw: step(f"nav {route}", found))
    monkeypatch.setattr(monitors, "attach", lambda *a, **kw: mon)

    pool = Mock(ensure_started=AsyncMock(), release=AsyncMock(), lease=lambda *a, **kw: step("lease", lease))
    lease.lease_id = "prepass"
    settings = Mock()
    settings.config.app.qa_tenant_id = None
    settings.config.app.base_url = BASE
    settings.config.app.route_params = {}
    rt = runtime.BrowserRuntime(pool, Mock(), conn, cas, settings)
    out = asyncio.run(rt.page_check(task))
    assert (out.result, out.findings, out.failed_calls) == (
        PrepassResult.ANOMALY,
        (BUG,),
        (("t1", "GET /api/orders -> 500"),),
    )
    assert did == [
        "lease",
        "page",
        "viewport 1440x900",
        "replay",  # the macro did not get through: the page is opened by its URL
        f"goto {BASE}/orders",
        "idle 300",
        "not_found",
        "learn",
        "screenshot",
        f"sign-in? {BASE}/orders",
        "audit |v3",
        "nav /orders",
        "collect",
        "settle",
    ]


@pytest.mark.asyncio
async def test_failed_replay_does_not_restart_page_deadline(
    conn: sqlite3.Connection, cas: CAS, monkeypatch: pytest.MonkeyPatch
) -> None:
    import test_prepass as pre
    from argus.engine import prepass
    from argus.engine.ports import EnvReport
    from argus.store import events

    assert prepass.PAGE_CHECK_S == 60
    monkeypatch.setattr(prepass, "PAGE_CHECK_S", 0.2)
    run_id, ids = pre._run(conn, {"/orders": 1.0}, build="a")
    navigation.save_macro(
        conn, NavMacro("to-orders", ids["/orders"], (MacroStep(op=MacroOp.GOTO, target="/orders"),)), source_run=run_id
    )

    class Late(Memory):
        async def replay(self, macro: NavMacro, *, settle: bool) -> tuple[bool, str]:
            await asyncio.sleep(0.13)
            return False, "late"

        async def open(self, url: str) -> str:
            self.opened.append(url)
            await asyncio.sleep(0.12)
            return ""

    browser = Late(conn)

    async def visit(task: PageTask) -> PageOutcome:
        return await check(conn, cas, browser, task, base_url=BASE, route_params={})

    await prepass.run(conn, run_id, EnvReport(build="a", healthy=True), visit, facts=pre.FACTS)
    assert browser.opened == [f"{BASE}/orders"]
    (record,) = events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id)
    assert record.payload["error"] == "the page check took longer than 0.2 s"


def test_redirect_skips_audit(conn: sqlite3.Connection, cas: CAS) -> None:
    browser = Memory(conn, redirected=True)
    result = _check(conn, cas, browser, _task(conn, "/orders"))
    assert result.result is PrepassResult.ERROR and result.evidence_cas == (cas.put(SHOT),)
    assert not browser.probed


@pytest.mark.asyncio
async def test_lease_repro_runs_and_collects_then_releases(conn: sqlite3.Connection, cas: CAS) -> None:
    pool, auth, settings = Mock(), Mock(), Mock()
    settings.config.app.base_url = BASE
    settings.config.app.qa_tenant_id = None
    page = Mock(goto=AsyncMock(), frames=[], url=BASE)
    lease = Mock(page=AsyncMock(return_value=page), lease_id="one")
    lease.network.sink = None
    lease.network.idle = AsyncMock()
    pool.ensure_started = AsyncMock()
    pool.lease = AsyncMock(return_value=lease)
    pool.release = AsyncMock()
    rt = runtime.BrowserRuntime(pool, auth, conn, cas, settings)
    plan = ReproPlan(run_id="r", bug_id="b", page_id=1, build=None, skip_reason="no steps")
    assert await rt.reproduce(plan) == (None, "no steps", None)
    pool.lease.assert_not_called()
    plan = msgspec.structs.replace(plan, steps=(MacroStep(op=MacroOp.GOTO, target="/items"),), match_keys=("oops",))
    page.goto.side_effect = TimeoutError("offline")
    assert "offline" in (await rt.reproduce(plan))[1]
    pool.release.assert_awaited_once()
    page.goto.side_effect = None
    page.url = BASE + "/items"
    assert ensure_page(conn, "/items") == plan.page_id
    lease.network.cfg.redirects = ()
    lease.network.cfg.api_origins = None
    lease.network.cfg.policy.staging_hosts = ("app.staging.example.com",)
    lease.network.incomplete = False
    lease.network.cfg.policy.auth_hosts = ()
    frame = Mock(url=page.url)
    page.frames = [frame]
    frame.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=1)
    frame.get_by_text.return_value.filter.return_value.first.evaluate = AsyncMock(return_value=True)
    frame.get_by_text.return_value.filter.return_value.first.inner_text = AsyncMock(return_value="ready")
    adapter = LeaseRepro(conn, lease, Mock(collect=AsyncMock(return_value=[_hit("proof")])), BASE, plan)
    await adapter.run_step(plan.steps[0])
    assert await adapter.wait_texts(["ready"])
    assert await adapter.hits()
