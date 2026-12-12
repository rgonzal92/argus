"""Persona browser profiles (spec section 8.1), in real headless Chrome on the synthetic twin: a sign-in into a
profile survives a fresh pool (a daemon restart), the session cookies a closing browser drops come back from the
saved state, two leases of one persona share its context but not their pages, events or calls, a keep-alive tick
reloads the origins and exports the state, and sign-in names the hosts it refused writes to. Also the POST check
against the twin's GraphQL endpoint (`[auth] check_method`). Skips without Chrome or Edge, like twin_browser."""

import json
import secrets
from asyncio import Event, create_task, gather, sleep
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import msgspec
import pytest
from playwright.async_api import BrowserContext, Page

from argus.core.auth import CHECK_FAILED, SIGNED_IN, SIGNED_OUT, session_text
from argus.core.config import AuthConfig, GuardPolicy, WorkspaceConfig
from argus.integrations.auth import check_sign_in, sign_in, summarize
from argus.integrations.browser_pool import Lease, Pool, ProfileError, profile_dir
from argus.integrations.netlayer import Block, NetConfig
from argus.integrations.vault import Vault
from synthetic_twin.app.server import PASSWORDS, Twin
from twin_browser import BROWSER, DENY_OPERATION, BorrowedPool, app_url, click_sign_in, require_channel

GQL = '{"operationName": "Organizations", "query": "query Organizations { organizations { id } }", "variables": {}}'
SESSION_COOKIES = {"idp_sid", "app_sid", "main_sid", "config_tool_sid", "analytics_sid"}
TOKEN_KEY = "configTool.token"  # the config-tool module's bearer token, in its sessionStorage


@pytest.fixture
def shared(pool: Pool) -> Pool:
    """The session's started pool, under a name that leaves `pool` free for each test's own."""
    return pool


@asynccontextmanager
async def started(shared: Pool, net_cfg: NetConfig, tmp_path: Path, profiles: Path) -> AsyncIterator[Pool]:
    """A pool with persona profiles under `profiles`, its own empty browser folder, stopped on the way out. It
    borrows the session's browser (BorrowedPool); its profiles launch and close for real."""
    pool = BorrowedPool(net_cfg, shared=shared, profiles=profiles)
    await pool.start(require_channel(), tmp_path / f"browsers-{secrets.token_hex(3)}")
    try:
        yield pool
    finally:
        await pool.stop()


async def verdicts(lease: Lease, auth: AuthConfig) -> list[str]:
    return [c.verdict for c in await check_sign_in(lease, auth)]


@BROWSER
async def test_a_sign_in_into_a_profile_survives_a_fresh_pool(
    shared: Pool,
    twin: Twin,
    twin_ws: WorkspaceConfig,
    net_cfg: NetConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(twin, "cookie_max_age", 3600)  # cookies a browser keeps on disk, as "stay signed in" sets
    profiles = tmp_path / "profiles"
    async with started(shared, net_cfg, tmp_path, profiles) as first:
        await sign_in(first, "admin", twin_ws.auth.origins, click_sign_in("admin"))
        assert first.warm() == ["admin"]  # reopened headless after the sign-in, and kept open
    assert (profiles / "admin" / "Default").is_dir() and (profiles / "admin").stat().st_mode & 0o777 == 0o700
    async with started(shared, net_cfg, tmp_path, profiles) as second:  # a restarted daemon opens it on first use
        assert second.warm() == []
        lease = await second.lease("after-restart", None, persona="admin")  # no saved state: the profile alone
        assert await verdicts(lease, twin_ws.auth) == [SIGNED_IN] * 4
        assert second.warm() == ["admin"]


@BROWSER
async def test_session_cookies_come_back_from_the_saved_state_when_the_profile_reopens(
    shared: Pool, twin_ws: WorkspaceConfig, net_cfg: NetConfig, tmp_path: Path
) -> None:
    profiles = tmp_path / "profiles"
    async with started(shared, net_cfg, tmp_path, profiles) as first:  # the twin's cookies are session cookies
        state = await sign_in(first, "admin", twin_ws.auth.origins, click_sign_in("admin"))
    async with started(shared, net_cfg, tmp_path, profiles) as second:
        bare = await second.lease("bare", None, persona="admin")
        assert await verdicts(bare, twin_ws.auth) == [SIGNED_OUT] * 4  # the closed browser dropped them
        await second.release("bare")
        await second.close_profile("admin")
        restored = await second.lease("restored", state, persona="admin")
        assert await verdicts(restored, twin_ws.auth) == [SIGNED_IN] * 4


@BROWSER
async def test_two_leases_of_one_persona_share_the_context_but_not_pages_events_or_calls(
    shared: Pool, twin: Twin, twin_ws: WorkspaceConfig, net_cfg: NetConfig, tmp_path: Path
) -> None:
    async with started(shared, net_cfg, tmp_path, tmp_path / "profiles") as pool:
        await sign_in(pool, "admin", twin_ws.auth.origins, click_sign_in("admin"))
        a, b = await pool.lease("a", None, persona="admin"), await pool.lease("b", None, persona="admin")
        pa, pb = await a.page(), await b.page()
        assert pa is not pb and pa.context is pb.context  # one browser context, a page each
        assert a.context.pages == [pa] and b.context.pages == [pb]
        heard: dict[str, list[str]] = {"a": [], "b": []}
        a.context.on("console", lambda m: heard["a"].append(m.text))
        b.context.on("console", lambda m: heard["b"].append(m.text))
        await pa.goto(app_url(twin, "/devices/units/TEST-UNIT-01/overview"))
        await pb.goto(app_url(twin, "/zone-reports"))
        await pa.evaluate("console.log('said in a')")
        await pb.evaluate("console.log('said in b')")
        await a.network.idle()
        await b.network.idle()
        assert "said in a" in heard["a"] and "said in a" not in heard["b"]
        assert "said in b" in heard["b"] and "said in b" not in heard["a"]
        ops_a, ops_b = {c.operation for c in a.network.calls}, {c.operation for c in b.network.calls}
        assert "UnitDetail" in ops_a and "ZoneReportStats" in ops_b
        assert "ZoneReportStats" not in ops_a and "UnitDetail" not in ops_b
        assert pb.url == app_url(twin, "/zone-reports")  # signed in through the shared cookies: no sign-in page
        await pool.release("a")
        assert pa.is_closed() and not pb.is_closed() and pool.warm() == ["admin"]


async def _token_in(page: Page) -> str | None:
    token: str | None = await page.evaluate(f"() => sessionStorage.getItem('{TOKEN_KEY}')")
    return token


@BROWSER
async def test_a_sign_in_keeps_the_apps_session_storage_and_bearer_and_new_tabs_get_them_back(
    shared: Pool, twin: Twin, twin_ws: WorkspaceConfig, net_cfg: NetConfig, tmp_path: Path
) -> None:
    """The config-tool keeps its bearer in sessionStorage. Inside the shell, every shell load fetches a new token and
    hands it to the module, which stores it over any other; so the new tabs open the module alone (no shell, no
    handover), where the token in sessionStorage is the only one the module uses."""
    config_tool = twin.origin("config_tool")
    alone = config_tool + "/config-tool/transfer"
    async with started(shared, net_cfg, tmp_path, tmp_path / "profiles") as pool:
        state = await sign_in(
            pool, "admin", [*twin_ws.auth.origins, app_url(twin, "/config-tool/transfer")], click_sign_in("admin")
        )
        saved = cast(dict[str, Any], state)
        token = saved["sessionStorage"][config_tool][TOKEN_KEY]
        assert twin.tokens[token]["persona"] == "admin" and saved["bearer"][config_tool] == f"Bearer {token}"
        shown = session_text(summarize(state), 0) + repr(summarize(state))
        assert token not in shown, "the session summary argusd logs names no token"
        ctx, _ = await pool.context(state)  # an isolated context: a storage state alone has no sessionStorage
        try:
            page = await ctx.new_page()
            minted = len(twin.tokens)
            await page.goto(alone)
            await page.get_by_test_id("ConfigTransfer-row").first.wait_for()
            assert await _token_in(page) == token and len(twin.tokens) == minted  # no new token asked for
            live = await page.evaluate("() => fetch('/api/token').then((r) => r.json()).then((j) => j.token)")
            await page.evaluate(f"t => sessionStorage.setItem('{TOKEN_KEY}', t)", live)  # a valid token of its own
            await page.reload()
            await page.get_by_test_id("ConfigTransfer-row").first.wait_for()
            assert live != token and await _token_in(page) == live, "a tab's own value is never overwritten"
        finally:
            await ctx.close()
        lease = await pool.lease("tab", state, persona="admin")  # a new tab of the profile
        page = await lease.page()
        await page.goto(alone)
        await page.get_by_test_id("ConfigTransfer-row").first.wait_for()
        assert await _token_in(page) == token
        fresh = await pool.lease("bare", state, persona="admin")  # no page has called the API yet
        resp = await fresh.network.request("GET", config_tool + "/api/config-transfers")
        assert resp.status == 200, "the saved bearer goes with a direct call"
        await resp.dispose()


@BROWSER
async def test_a_keep_alive_never_reopens_a_profile_a_sign_in_or_a_stop_is_closing(
    shared: Pool, twin_ws: WorkspaceConfig, net_cfg: NetConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with started(shared, net_cfg, tmp_path, tmp_path / "profiles") as pool:
        await sign_in(pool, "admin", twin_ws.auth.origins, click_sign_in("admin"))
        await pool.keep_alive("admin", twin_ws.auth.origins)
        real, seen = pool.close_profile, list[bool]()

        async def closing(persona: str) -> None:
            seen.append(pool._profiled(persona))  # what a keep-alive failing right now would see
            await real(persona)

        monkeypatch.setattr(pool, "close_profile", closing)
        async with pool.sign_in_context("admin"):
            with pytest.raises(ProfileError):
                await pool.keep_alive("admin", twin_ws.auth.origins)
        await pool.keep_alive("admin", twin_ws.auth.origins)  # the sign-in over, the profile opens again
    assert seen == [False, False], "closed by a sign-in, then by stop(): never one to reopen"


@BROWSER
async def test_a_keep_alive_reloads_the_origins_and_exports_the_state(
    shared: Pool, twin_ws: WorkspaceConfig, net_cfg: NetConfig, tmp_path: Path
) -> None:
    async with started(shared, net_cfg, tmp_path, tmp_path / "profiles") as pool:
        await sign_in(pool, "admin", twin_ws.auth.origins, click_sign_in("admin"))
        used = pool.used["admin"]
        state, _, urls = await pool.keep_alive("admin", twin_ws.auth.origins)
        assert [o for o, _ in urls] == list(twin_ws.auth.origins) and all(u.startswith(o) for o, u in urls)
        assert {c["name"] for c in state["cookies"]} >= SESSION_COOKIES
        again, _, _ = await pool.keep_alive("admin", twin_ws.auth.origins)  # the same pages, reloaded
        assert {c["name"] for c in again["cookies"]} == {c["name"] for c in state["cookies"]}
        assert pool.used["admin"] == used  # a keep-alive is not a use: the persona still cools down
        lease = await pool.lease("worker", None, persona="admin")
        assert lease.context.pages == []  # the keep-alive's pages are its own


@BROWSER
async def test_sign_in_names_the_hosts_it_refused_writes_to(
    shared: Pool, twin: Twin, twin_ws: WorkspaceConfig, twin_policy: GuardPolicy, net_cfg: NetConfig, tmp_path: Path
) -> None:
    """The sign-in host left out of auth_hosts: its form POST is refused, and sign-in says which host and method."""
    no_login = msgspec.structs.replace(net_cfg, policy=msgspec.structs.replace(twin_policy, auth_hosts=()))

    async def tries(page: Page) -> None:
        await page.evaluate("fetch('http://127.0.0.1:9/collect', {method: 'POST', mode: 'no-cors'}).catch(() => 0)")
        await page.get_by_test_id("LoginForm-username-input").fill("admin")
        await page.get_by_test_id("LoginForm-password-input").fill(PASSWORDS["admin"])
        await page.get_by_test_id("LoginForm-submit-button").click()
        await page.wait_for_timeout(300)

    blocked: list[Block] = []
    async with started(shared, no_login, tmp_path, tmp_path / "profiles") as pool:
        await sign_in(pool, "admin", twin_ws.auth.origins, tries, blocked=blocked)
    login = f"127.0.0.1:{twin.ports['login']}"
    found = {(b.rule, b.entry, b.method, b.resource) for b in blocked}
    assert ("staging_hosts", login, "POST", "document") in found  # the sign-in form: a navigation
    assert ("staging_hosts", "127.0.0.1:9", "POST", "fetch") in found  # a beacon: a background write


@BROWSER
async def test_a_learning_sign_in_lets_its_form_reach_the_new_host_and_records_it(
    shared: Pool, twin: Twin, twin_ws: WorkspaceConfig, twin_policy: GuardPolicy, net_cfg: NetConfig, tmp_path: Path
) -> None:
    """app.auth_hosts unset: the form the human submits reaches the sign-in host, which is learned; the page's
    beacon to another host stays refused."""
    no_login = msgspec.structs.replace(net_cfg, policy=msgspec.structs.replace(twin_policy, auth_hosts=()))

    async def tries(page: Page) -> None:
        await page.evaluate("fetch('http://127.0.0.1:9/collect', {method: 'POST', mode: 'no-cors'}).catch(() => 0)")
        await page.get_by_test_id("LoginForm-username-input").fill("admin")
        await page.get_by_test_id("LoginForm-password-input").fill(PASSWORDS["admin"])
        await page.get_by_test_id("LoginForm-submit-button").click()
        await page.wait_for_timeout(300)

    blocked: list[Block] = []
    learned: list[str] = []
    async with started(shared, no_login, tmp_path, tmp_path / "profiles") as pool:
        await sign_in(pool, "admin", twin_ws.auth.origins, tries, blocked=blocked, learned=learned)
    login = f"127.0.0.1:{twin.ports['login']}"
    assert learned == [login]
    found = {(b.rule, b.entry) for b in blocked}
    assert ("staging_hosts", "127.0.0.1:9") in found and ("staging_hosts", login) not in found


@BROWSER
async def test_sign_in_records_the_same_origin_gets_that_answered_2xx_path_only(
    shared: Pool, twin_ws: WorkspaceConfig, net_cfg: NetConfig, tmp_path: Path
) -> None:
    seen: list[str] = []
    async with started(shared, net_cfg, tmp_path, tmp_path / "profiles") as pool:
        await sign_in(pool, "admin", twin_ws.auth.origins[:1], click_sign_in("admin"), seen=seen)
    app = twin_ws.auth.origins[0]
    # the shell's own API call first (fetch and xhr come first: the better check), then the page the person landed on
    assert seen[:2] == [f"{app}/me", f"{app}/"], seen
    assert not [u for u in seen if "?" in u or "/auth/" in u or not u.startswith(app)]  # no query, no sign-in call


# ---------------------------------------------------------------- the POST check ([auth] check_method)


def _gql(twin: Twin, **kw: str) -> AuthConfig:
    fields = {"check_path": "/graphql", "check_method": "POST", "check_body": GQL, "check_expect": "data.organizations"}
    return AuthConfig(origins=(twin.origin("app"),), **(fields | kw))  # type: ignore[arg-type]


@BROWSER
async def test_a_post_check_reads_the_twins_graphql_reply(twin: Twin, admin: Lease, anon: Lease) -> None:
    (signed,) = await check_sign_in(admin, _gql(twin))
    assert (signed.verdict, signed.status) == (SIGNED_IN, 200)
    (out,) = await check_sign_in(anon, _gql(twin))
    assert (out.verdict, out.status, out.detail) == (CHECK_FAILED, 401, "401")  # not a redirect to sign-in
    (shape,) = await check_sign_in(admin, _gql(twin, check_expect="data.unit"))
    assert shape.verdict == CHECK_FAILED and "data.unit" in shape.detail


@BROWSER
async def test_a_post_check_stays_under_the_deny_list(twin: Twin, admin: Lease) -> None:
    body = GQL.replace("Organizations", DENY_OPERATION)
    (denied,) = await check_sign_in(admin, _gql(twin, check_body=body))
    assert (denied.verdict, denied.status) == (CHECK_FAILED, None) and "deny.graphql_operations" in denied.detail


@BROWSER
async def test_a_get_check_reads_a_redirect_to_the_sign_in_host_as_signed_out(
    twin_ws: WorkspaceConfig, admin: Lease, anon: Lease
) -> None:
    assert await verdicts(admin, twin_ws.auth) == [SIGNED_IN] * 4
    assert await verdicts(anon, twin_ws.auth) == [SIGNED_OUT] * 4


@BROWSER
async def test_with_no_check_path_a_page_load_is_the_check(twin_ws: WorkspaceConfig, admin: Lease, anon: Lease) -> None:
    """The app loads for a signed-in persona; without a session it lands on the sign-in host's page."""
    auth = msgspec.structs.replace(twin_ws.auth, check_path="")
    signed = await check_sign_in(admin, auth)
    assert [(c.verdict, c.detail) for c in signed] == [(SIGNED_IN, "the app loaded")] * 4
    out = await check_sign_in(anon, auth)
    assert [c.verdict for c in out] == [SIGNED_OUT] * 4 and "loaded a sign-in page" in out[0].detail
    assert len(admin.context.pages) <= 1  # the check's own page is closed


async def _pause_first_open(pool: Pool, monkeypatch: pytest.MonkeyPatch) -> tuple[Event, Event, list[object]]:
    """The pool's first profile launch waits, its Chrome up, until `go` is set; `live` lists the open profiles."""
    opened, go, real, live = Event(), Event(), pool.launch_profile, list[object]()

    async def launching(persona: str, *, headless: bool = True) -> BrowserContext:
        ctx = await real(persona, headless=headless)
        live.append(ctx)
        ctx.on("close", lambda _: live.remove(ctx))
        if not opened.is_set():
            opened.set()
            await go.wait()
        return ctx

    monkeypatch.setattr(pool, "launch_profile", launching)
    return opened, go, live


@BROWSER
async def test_a_sign_in_waits_for_a_profile_a_lease_is_opening(
    shared: Pool, net_cfg: NetConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with started(shared, net_cfg, tmp_path, tmp_path / "profiles") as pool:
        profile_dir(tmp_path / "profiles", "admin")
        opened, go, live = await _pause_first_open(pool, monkeypatch)
        leasing = create_task(pool.lease("a", None, persona="admin"))
        await opened.wait()
        during: list[int] = []

        async def signing() -> None:
            async with pool.sign_in_context("admin"):
                during.append(len(live))

        task = create_task(signing())
        await sleep(0)  # the sign-in reaches close_profile while the lease's Chrome is still opening
        go.set()
        await task
        await gather(leasing, return_exceptions=True)
    assert during == [1], "two browsers on one profile"


@BROWSER
async def test_stop_closes_a_profile_a_lease_is_opening(
    net_cfg: NetConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = Pool(net_cfg, profiles=tmp_path / "profiles")
    await pool.start(require_channel(), tmp_path / "browsers")
    profile_dir(tmp_path / "profiles", "admin")
    opened, go, live = await _pause_first_open(pool, monkeypatch)
    leasing = create_task(pool.lease("a", None, persona="admin"))
    await opened.wait()
    stopping = create_task(pool.stop())
    await sleep(0)
    go.set()
    await stopping
    await gather(leasing, return_exceptions=True)
    assert live == [] and pool.warm() == []


IDB_PUT = """() => new Promise((ok, no) => {
  const open = indexedDB.open('argus-probe', 1);
  open.onupgradeneeded = () => open.result.createObjectStore('kv');
  open.onerror = () => no(open.error);
  open.onsuccess = () => {
    const tx = open.result.transaction('kv', 'readwrite');
    tx.objectStore('kv').put('kept', 'k');
    tx.oncomplete = () => { open.result.close(); ok(true); };
    tx.onerror = () => no(tx.error);
  };
})"""
IDB_GET = """() => new Promise((ok) => {
  const open = indexedDB.open('argus-probe', 1);
  open.onupgradeneeded = () => open.result.createObjectStore('kv');
  open.onsuccess = () => {
    const get = open.result.transaction('kv').objectStore('kv').get('k');
    get.onsuccess = () => ok(get.result ?? null);
    get.onerror = () => ok(null);
  };
  open.onerror = () => ok(null);
})"""


@BROWSER
async def test_indexed_db_survives_the_vault_and_comes_back_in_a_new_context(
    shared: Pool, twin: Twin, net_cfg: NetConfig, tmp_path: Path
) -> None:
    """A persona with no profile keeps only what its saved state holds: IndexedDB rides in it (indexed_db=True, as
    auth and the pool save it), through the vault and split_state, into the next context."""
    where = app_url(twin, "/version")
    async with started(shared, net_cfg, tmp_path, tmp_path / "profiles") as pool:
        ctx, _ = await pool.context()
        try:
            page = await ctx.new_page()
            await page.goto(where)
            assert await page.evaluate(IDB_PUT) is True
            state = await ctx.storage_state(indexed_db=True)
        finally:
            await ctx.close()
        vault = Vault(tmp_path / "vault", tmp_path / "key")
        vault.put("admin", json.dumps(state).encode())
        back = json.loads(vault.get("admin"))
        assert any(o.get("indexedDB") for o in back["origins"]), "the saved state holds the database"
        ctx, _ = await pool.context(back)
        try:
            page = await ctx.new_page()
            await page.goto(where)
            assert await page.evaluate(IDB_GET) == "kept"
        finally:
            await ctx.close()
        bare, _ = await pool.context()  # and a context without the state has none: the check means something
        try:
            page = await bare.new_page()
            await page.goto(where)
            assert await page.evaluate(IDB_GET) is None
        finally:
            await bare.close()
