"""Browser commands against real Run state with in-memory browser responses."""

import asyncio
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import msgspec
import pytest
from playwright.async_api import BrowserContext, Error, Page, Request

import test_cmd_run as cli
import test_env_seed as seeds
import test_leases as queue
import test_prepass as pre
from argus.codemap.impact import Constraint
from argus.core.auth import CHECK_FAILED, SIGNED_IN
from argus.core.config import AuthConfig, GuardPolicy
from argus.core.enums import MacroOp, RunMode
from argus.core.models import EnvReport, Locator, MacroStep, NavMacro
from argus.engine import leases
from argus.integrations import auth, browser_pool, env_seed, macros, probes, runtime
from argus.integrations.auth import Auth, AuthInProgress, AuthRefused, NotSignedIn
from argus.integrations.browser_pool import ChannelUnavailable, Pool
from argus.integrations.netlayer import NetConfig
from argus.integrations.recorder import Recorder
from argus.integrations.session import Session, SessionError
from argus.store import events, runs
from argus.store.cas import CAS
from argus.store.navigation import save_locator, save_macro
from argus.store.pages import ensure_page
from argus.surface import browser
from argus.surface.context import Args, Ctx, Failure, Refused, Unavailable, Usage

offline, vault_seed, acli = cli.offline, cli.vault_seed, cli.acli
pytestmark = pytest.mark.asyncio


async def test_commands_extend_a_live_lease_and_keep_evidence(offline: Ctx) -> None:
    conn = offline.db()
    rid, ids = queue._run(conn, {"/items": 1.0})
    claim = leases.claim(conn, rid)
    assert claim
    lid = claim.lease_id
    pool, auth = Mock(spec=Pool), Mock(spec=Auth)
    rt = runtime.BrowserRuntime(pool, auth, conn, offline.cas, offline, breaker=1)
    offline.browser = rt
    session = Mock(
        spec=Session,
        last_steps=[],
        evidence=["blob", "blob"],
        run_id=rid,
        page_id=ids["/items"],
        actor="explorer:" + lid,
        monitor=None,
    )
    rt.sessions[lid] = session
    for op, argv in {
        "goto": ["/items"],
        "click": ["button"],
        "press": ["Enter"],
        "fill": ["item", "2"],
        "select": ["item", "3"],
        "eval": ["1"],
        "snapshot": ["scope"],
        "screenshot": [],
        "wait": ["idle"],
    }.items():
        method = getattr(session, op)
        method.return_value = op
        assert await getattr(browser, "browser_" + op)(offline, Args([lid, *argv])) == op
    session.snapshot.assert_awaited_once_with("scope", None)
    assert events.of_type(conn, "browser.evidence", run_id=rid)[0].payload["cas"] == ["blob"]
    session.batch.return_value = "done"
    assert (
        await browser.browser_batch(offline, Args(["-", "--lease", lid], stdin=b'[{"op":"click","target":"a"}]'))
        == "done"
    )
    for value in ("bad", "-"):
        with pytest.raises(Usage):
            await browser.browser_batch(offline, Args([lid, value], stdin=b"bad"))
    session.probe.return_value = "probed"
    assert await browser.probe(offline, Args([lid, "boundary", "settings"])) == "probed"
    with pytest.raises(runtime.LeaseRefused, match="unknown"):
        await rt.command(lid, "bad")
    session.click.side_effect = SessionError("gone")
    with pytest.raises(Refused, match="gone"):
        await browser.browser_click(offline, Args([lid, "item"]))
    with pytest.raises(Refused, match="in a row"):
        await browser.browser_click(offline, Args([lid, "item"]))
    await rt.finish(lid, {"saved": None}, source_run=rid)
    session.harvest.assert_awaited_once()
    assert lid not in rt.sessions
    await rt.close()
    pool.stop.assert_awaited_once()


async def test_prepass_and_teardown_commands(offline: Ctx) -> None:
    rt = MagicMock(spec=runtime.BrowserRuntime)
    offline.browser = rt
    rt.env_check.return_value = EnvReport(build="a", healthy=True)
    rt.page_check.return_value = pre.CLEAN
    rid, _ = pre._run(offline.db(), {"/items": 1.0})
    assert (await browser.env_check(offline, Args([]))).exit == 0
    assert rid in await browser.run_prepass(offline, Args([rid]))
    rt.page_check.assert_awaited_once()
    rt.teardown.return_value = []
    rt.seed.return_value = Mock(remote_id="42")
    assert "42" in await browser.seed_setup(offline, Args([rid, "item"]))
    assert "verified" in await browser.seed_verify_restore(offline, Args([rid, "1"]))
    with pytest.raises(Usage):
        await browser.seed_verify_restore(offline, Args([rid, "x"]))
    assert "no live" in await browser.seed_teardown(offline, Args([rid]))
    assert "ABORTED" in await browser.run_abort(offline, Args([rid, "stop"]))
    with pytest.raises(Refused):
        await browser.run_abort(offline, Args([rid, "stop"]))
    with pytest.raises(Refused):
        await browser.run_prepass(offline, Args(["missing"]))
    for error, expected in [
        (NotSignedIn("missing"), Unavailable),
        (ChannelUnavailable("missing"), Unavailable),
        (AuthInProgress("busy"), Failure),
        (AuthRefused("bad"), Refused),
    ]:
        rt.env_check.side_effect = error
        with pytest.raises(expected):
            await browser.env_check(offline, Args([]))


async def test_session_backed_environment_checks(offline: Ctx) -> None:
    pool, auth = Mock(spec=Pool), Mock(spec=Auth)
    rt = runtime.BrowserRuntime(pool, auth, offline.db(), offline.cas, offline)
    lease = pool.lease.return_value
    response = Mock(status=200, headers={}, body=AsyncMock(return_value=b'{"build":"a"}'), dispose=AsyncMock())
    lease.network.request = AsyncMock(return_value=response)
    with rt.cached_states():
        assert (await rt.env_check(offline.config.app.base_url)).healthy
        lease.network.request.side_effect = Error("offline")
        assert not (await rt.env_check(offline.config.app.base_url)).healthy
    auth.state.assert_called_once()
    assert pool.release.await_count == 2 and response.dispose.await_count == 2
    with pytest.raises(runtime.LeaseRefused, match="recipe"):
        await rt.seed("missing", "unknown")
    assert await rt.teardown("missing") == []
    assert rt.warm()
    await rt.keep_warm()
    with pytest.raises(runtime.LeaseRefused):
        await rt.command("gone", "snapshot")


async def test_replay_books_real_steps_and_rejects_writes(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/items")
    rid = runs.create(conn, mode=RunMode.EXPLORE).run_id
    lease = Mock(page=AsyncMock())
    lease.network.idle = AsyncMock()
    page = lease.page.return_value
    frame = Mock()
    frame.get_by_text.return_value.filter.return_value.count = AsyncMock(side_effect=[0, 1])
    page.frames = [frame]
    macro = NavMacro(
        name="open",
        target_page_id=pid,
        steps=(
            MacroStep(op=MacroOp.GOTO, target="/items"),
            MacroStep(op=MacroOp.PRESS, value="Enter"),
            MacroStep(op=MacroOp.WAIT, value="idle"),
            MacroStep(op=MacroOp.WAIT, value="ready"),
        ),
    )
    save_macro(conn, macro)
    base = "https://example.test"
    assert (await macros.replay(conn, lease, macro, base_url=base, run_id=rid)).ok
    page.goto.side_effect = Error("offline")
    assert not (await macros.replay(conn, lease, macro, base_url=base)).ok
    page.frames = []
    with pytest.raises(TimeoutError):
        await macros.wait_for_text(page, "missing", 0)
    target = AsyncMock()
    for op in (MacroOp.CLICK, MacroOp.FILL, MacroOp.SELECT):
        await macros.act(target, op, "x")
    target.select_option.assert_awaited_once()
    with pytest.raises(ValueError):
        await macros.act(target, MacroOp.GOTO, "")


@pytest.fixture
def cfg() -> NetConfig:
    return NetConfig(policy=GuardPolicy(version=1, staging_hosts=("example.test",)))


def context() -> Mock:
    ctx = Mock(spec=BrowserContext, pages=[])
    page = Mock(spec=Page, url="https://example.test/home", context=ctx, frames=[])
    page.is_closed.return_value = False
    ctx.new_page.return_value = page
    ctx.cookies.return_value = []
    ctx.storage_state.return_value = {"cookies": [], "origins": []}
    return ctx


@pytest.fixture
def chromium(monkeypatch: pytest.MonkeyPatch) -> Mock:
    launch = Mock(start=AsyncMock())
    pw = launch.start.return_value
    pw.chromium.launch.return_value.new_context.return_value = context()
    pw.chromium.launch_persistent_context.return_value = context()
    monkeypatch.setattr(browser_pool, "async_playwright", lambda: launch)
    monkeypatch.setattr(browser_pool, "find_channel", lambda ch: ch)
    for var in ("PLAYWRIGHT_BROWSERS_PATH", "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"):
        monkeypatch.setenv(var, "")
    return launch


async def test_profile_shares_route_by_page_and_close_independently(
    tmp_path: Path, cfg: NetConfig, chromium: Mock
) -> None:
    profile = tmp_path / "profiles" / "default"
    profile.mkdir(mode=0o700, parents=True)
    profile.parent.chmod(0o700)
    pool = Pool(lambda: cfg, profiles=profile, browsers_dir=tmp_path / "browsers", channel=lambda: "chrome")
    with pytest.raises(RuntimeError):
        await pool.launch_profile()
    async with pool.sign_in_context(learn=True) as (_, net):
        assert net.cfg.signing_in and net.cfg.learn
        with pytest.raises(browser_pool.ProfileError):
            await pool.keep_alive([])
    await pool.ensure_started()
    with pytest.raises(RuntimeError):
        await pool.start("chrome", tmp_path)
    ctx = chromium.start.return_value.chromium.launch_persistent_context.return_value
    state: Any = {
        "cookies": [{"name": "theme", "domain": "example.test", "path": "/", "value": "dark"}],
        "sessionStorage": {"https://example.test": {"tab": "2"}},
    }
    first = await pool.lease("one", state)
    second = await pool.lease("two", state, signing_in=True)
    assert pool.get("one") is first and pool.leases() == ["one", "two"]
    ctx.add_cookies.assert_awaited_once()
    ctx.add_init_script.assert_awaited_once()
    with pytest.raises(ValueError):
        await pool.lease("one")
    page = await first.page()
    assert await first.page() is page and not second.context.pages
    heard = Mock()
    first.context.on("page", heard)
    listener = ctx.on.call_args.args[1]
    listener(page)
    listener(Mock(spec=Page))
    heard.assert_called_once_with(page)
    await pool.keep_alive([])
    cfg = msgspec.structs.replace(cfg, ignore_noise=("noise",))
    pool.refresh_net_cfg()
    assert first.network.cfg == cfg and second.network.cfg.signing_in
    await pool.release("one")
    ctx.new_page.return_value.close.assert_awaited_once()
    with pytest.raises(KeyError):
        pool.get("one")
    assert pool.warm()
    await pool.stop()
    assert not pool.warm() and not pool.started
    chromium.start.return_value.stop.assert_awaited_once()


async def test_routing_stays_closed_until_the_owner_is_ready() -> None:
    warm = browser_pool.Warm(context())
    share = browser_pool.Share(warm)
    warm.shares.append(share)
    request = Mock(spec=Request)
    request.frame.page = await share.new_page()
    route = AsyncMock()
    await warm.route(route, request)
    route.abort.assert_awaited_once()
    handler = AsyncMock()
    with pytest.raises(ValueError):
        await share.route("partial", handler)
    await share.route("**/*", handler)
    await warm.route(route, request)
    handler.assert_awaited_once_with(route, request)
    assert not warm.rest.owns(request.frame.page) and warm.rest.owns(None)


async def test_launch_and_context_errors_clean_up(tmp_path: Path, cfg: NetConfig, chromium: Mock) -> None:
    pool = Pool(cfg)
    with pytest.raises(RuntimeError):
        await pool.ensure_started()
    with pytest.raises(RuntimeError):
        await pool.context()
    pw = chromium.start.return_value
    launch = pw.chromium.launch
    launch.side_effect = Error("unavailable")
    with pytest.raises(Error):
        await pool.start("chrome", tmp_path)
    pw.stop.assert_awaited_once()
    launch.side_effect = None
    await pool.start("chrome", tmp_path)
    ctx = launch.return_value.new_context.return_value
    ctx.route.side_effect = Error("gone")
    with pytest.raises(Error):
        await pool.lease("one")
    ctx.close.assert_awaited_once()
    assert not pool.leases()
    await pool.stop()


async def test_sign_in_observes_get_requests_and_exports_only_readable_frames(
    tmp_path: Path, cfg: NetConfig, chromium: Mock
) -> None:
    pool = Pool(cfg)
    await pool.start("chrome", tmp_path)
    ctx = chromium.start.return_value.chromium.launch.return_value.new_context.return_value
    page = ctx.new_page.return_value
    ctx.pages = [page]
    origin = "https://example.test"
    page.frames = [
        Mock(evaluate=AsyncMock(side_effect=Error("gone"))),
        Mock(evaluate=AsyncMock(return_value=("null", {"x": "y"}))),
        Mock(evaluate=AsyncMock(return_value=(origin, {"tab": "2"}))),
    ]

    async def wait(_: Page) -> None:
        await asyncio.sleep(0)
        listener = ctx.on.call_args.args[1]
        for method in ("POST", "GET"):
            listener(Mock(request=Mock(method=method, resource_type="fetch"), url=origin + "/me?x=y", status=200))

    seen: list[str] = []
    save = Mock()
    with pytest.raises(ValueError):
        await auth.sign_in(pool, [], wait)
    state = await auth.sign_in(pool, [origin], wait, save, seen=seen, blocked=[], learned=[])
    assert seen == [origin + "/me"] and state.get("sessionStorage") == {origin: {"tab": "2"}}
    save.assert_called_once_with(state)
    assert not pool.leases()
    await pool.stop()


async def test_sign_in_window_requires_a_completed_navigation(cfg: NetConfig) -> None:
    page = context().new_page.return_value
    waiter = auth.WindowSignIn(timeout_s=0)
    assert not waiter.headless
    with pytest.raises(AuthRefused, match="within"):
        await waiter.wait(page, cfg.policy)
    page.is_closed.return_value = True
    await waiter.wait(page, cfg.policy)
    page.url = "about:blank"
    with pytest.raises(AuthRefused, match="before"):
        await waiter.wait(page, cfg.policy)


async def test_suggests_only_a_check_that_requires_a_session(cfg: NetConfig) -> None:
    signed, bare = Mock(), Mock()
    signed.network.cfg = cfg

    def reply(status: int) -> Mock:
        return Mock(status=status, headers={}, dispose=AsyncMock())

    signed.network.request = AsyncMock(side_effect=[Error("gone"), reply(200), reply(200), reply(200)])
    bare.network.request = AsyncMock(side_effect=[reply(403), reply(200), reply(302), reply(401)])
    assert await auth.suggest_check(signed, bare, ["/a", "/b", "/c", "/d"]) == "/d"
    assert await auth.suggest_check(signed, bare, []) is None


async def test_recorder_omits_sensitive_and_oversized_bodies(tmp_path: Path) -> None:
    cas = CAS(tmp_path)
    net = Mock()
    rec = Recorder(net).attach()
    handlers = {call.args[0]: call.args[1] for call in net.ctx.on.call_args_list}
    headers = {"content-type": "application/json", "authorization": "private"}
    response = Mock(status=200, headers=headers, body=AsyncMock(return_value=b'{"ok":true}'))
    request = Mock(
        url="https://example.test/me",
        resource_type="fetch",
        headers=headers,
        post_data_buffer=b"{}",
        response=AsyncMock(return_value=response),
        failure="timeout",
    )
    for local, login in [(True, False), (False, False), (True, True)]:
        net.shape.return_value = Mock(method="GET", first_party=local, auth=login)
        handlers["request"](request)
        await handlers["requestfinished"](request)
    assert ["body" in e for e in rec.entries()] == [True, True, False, False, False, False]
    net.shape.return_value.auth = False
    headers["content-length"] = "9000"
    await handlers["requestfinished"](request)
    request.response.side_effect = [None, Error("closed")]
    for _ in range(2):
        await handlers["requestfinished"](request)
    response.body.assert_awaited_once()
    handlers["requestfailed"](request)
    handlers["console"](Mock(location={}, type="error", text="offline"))
    page = context().new_page.return_value
    page.screenshot.return_value = b"png"
    doc, png = await rec.flush(cas, page, "failure")
    assert b"private" not in cas.get(doc) and cas.get(png) == b"png"
    page.is_closed.return_value = True
    assert len(await rec.flush(cas, page, "closed")) == 1


async def test_create_watch_filters_and_books_each_id_once(conn: sqlite3.Connection) -> None:
    lease = Mock()
    rid = runs.create(conn, mode=RunMode.EXPLORE).run_id
    recipe = msgspec.structs.replace(seeds._create_recipe(), created_by=("CreateItem",))
    lease.network.faulted.return_value = False
    lease.network.shape.return_value = Mock(method="POST", operation="CreateItem")
    url = "https://example.test/graphql"
    async with env_seed.watch_creates(conn, lease, [recipe], base_url=url, run_id=rid) as watch:
        emit = lease.context.on.call_args.args[1]
        for status, body in [
            (400, b"{}"),
            (200, b"{}"),
            (200, b'{"data":{"createItem":{"id":"7"}}}'),
            (200, b'{"data":{"createItem":{"id":"7"}}}'),
        ]:
            emit(Mock(request=Mock(method="POST", url=url), url=url, status=status, body=AsyncMock(return_value=body)))
        lease.network.shape.return_value.operation = "Read"
        emit(Mock(status=200))
    assert [fx.remote_id for fx in watch.created] == ["7"]
    assert len(watch.missed) == 1 and events.of_type(conn, "fixture.orphaned", run_id=rid)
    lease.context.remove_listener.assert_called_once()


@pytest.mark.parametrize("blocked,settled", [(True, True), (False, True), (False, False)])
async def test_double_submit_checks_the_first_click_and_waits_for_both(
    conn: sqlite3.Connection, blocked: bool, settled: bool
) -> None:
    pid = ensure_page(conn, "/items")
    save_locator(conn, Locator(page_id=pid, intent="submit", test_id="ok"), None)
    page = Mock(url="https://example.test/items", goto=AsyncMock())
    target = page.get_by_test_id.return_value
    target.count = AsyncMock(return_value=1)
    lease = Mock(page=AsyncMock(return_value=page))
    lease.network.calls = []
    lease.network.idle = AsyncMock(return_value=settled)
    watch = Mock(created=[], missed=[], run_id=None, settle=AsyncMock())

    async def click(**kwargs: object) -> None:
        if kwargs.get("timeout") == probes.DOUBLE_CLICK_MS and blocked:
            raise Error("disabled")
        watch.created.append(Mock(kind="item", remote_id=str(len(watch.created))))

    target.click = AsyncMock(side_effect=click)
    writes = MagicMock(conn=conn, base_url="https://example.test")
    writes.watch_creates.return_value.__aenter__.return_value = watch
    macro = NavMacro(
        name="save",
        target_page_id=pid,
        steps=(MacroStep(op=MacroOp.GOTO, target="/items"), MacroStep(op=MacroOp.CLICK, target="submit")),
        writes=True,
    )
    assert not (await macros.replay(conn, lease, macro, base_url=writes.base_url)).ok
    result = await probes.double_submit(writes, lease, macro)
    assert result.ran is settled and bool(result.findings) == (settled and not blocked)
    assert len(result.created_ids) == (2 if blocked else 3)
    for bad in (msgspec.structs.replace(macro, writes=False), msgspec.structs.replace(macro, steps=macro.steps[:1])):
        assert not (await probes.double_submit(writes, lease, bad)).ran
    writes.watch_creates.side_effect = env_seed.WriteRefused("denied")
    assert "denied" in (await probes.double_submit(writes, lease, macro)).reason


async def test_boundary_probe_reports_only_accepted_bad_values() -> None:
    writes, lease = MagicMock(), Mock()
    aimed = Mock(mutable_fields={"amount"}, warnings=[], created_ids=(), key="Update", url="https://example.test/items")
    aimed.call.path_pattern = "/items"
    aimed.with_field.return_value = {}
    writes.provision.return_value.__aenter__.return_value = aimed
    constraints = [Constraint(node="Item", field="amount", rule="max", value="20")]
    for status in (200, 400, None):
        lease.network.request = AsyncMock(
            return_value=Mock(status=status, body=AsyncMock(return_value=b"{}"), dispose=AsyncMock())
        )
        if status is None:
            lease.network.request.side_effect = Error("offline")
        result = await probes.boundary_inputs(writes, lease, target="Update", constraints=constraints)
        assert result.ran and bool(result.findings) == (status == 200)
    writes.provision.side_effect = env_seed.WriteRefused("denied")
    assert not (await probes.boundary_inputs(writes, lease, target="Update", constraints=constraints)).ran


async def test_sign_in_checks_dispose_even_a_failed_reply(cfg: NetConfig) -> None:
    lease = Mock()
    lease.network.cfg = cfg
    origins = ("https://example.test",)
    response = Mock(status=200, headers={}, body=AsyncMock(return_value=b'{"user":true}'), dispose=AsyncMock())
    lease.network.request = AsyncMock(return_value=response)
    for expected in ("user", ""):
        checks = await auth.check_sign_in(lease, AuthConfig(origins=origins, check_path="/me", check_expect=expected))
        assert checks[0].verdict == SIGNED_IN
    assert response.dispose.await_count == 2
    response.body.assert_awaited_once()
    page = context().new_page.return_value
    lease.context.new_page = AsyncMock(return_value=page)
    page.goto.side_effect = Error("unavailable")
    assert (await auth.check_sign_in(lease, AuthConfig(origins=origins)))[0].verdict == CHECK_FAILED
    page.close.assert_awaited_once()


async def test_probe_runner_refuses_missing_targets_and_reports_navigation_errors() -> None:
    s = Mock(page_id=None, base_url="https://example.test")
    page = context().new_page.return_value
    page.goto.side_effect = Error("unavailable")
    s.lease.page = AsyncMock(return_value=page)
    writes = MagicMock()
    writes.provision.side_effect = env_seed.WriteRefused("denied")
    run = probes.dispatcher(probes.ProbeEnv(writes=lambda _: writes))
    for name in ("network_fault", "boundary_inputs", "double_submit"):
        assert name in await run(s, name, None)
    assert "navigation failed" in await run(s, "nav_resilience", None)
    s.page_id = 1
    assert "denied" in await run(s, "boundary_inputs", "Update")
    with pytest.raises(SessionError):
        await run(s, "unknown", None)


async def test_refresh_config_on_an_isolated_lease(tmp_path: Path, cfg: NetConfig, chromium: Mock) -> None:
    pool = Pool(cfg)
    await pool.start("chrome", tmp_path)
    state: Any = {"sessionStorage": {"https://example.test": {"tab": "a"}}}
    ctx = chromium.start.return_value.chromium.launch.return_value.new_context.return_value
    lease = await pool.lease("one", state)
    ctx.add_init_script.assert_awaited_once()
    pool.update_net_cfg(msgspec.structs.replace(cfg, learn=True))
    assert lease.network.cfg.learn
    await pool.release("one")
    await pool.release("one")
    await pool.stop()
    await pool.stop()
    ctx.close.assert_awaited_once()
