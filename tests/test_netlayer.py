"""The network layer (spec section 8.4): the pure rules first, then the same rules in a real browser against
the twin: deny-list aborts that name their rule, staging-only writes, sign-in only while signing in, traceparent
added when missing and never replaced, fault injection on first-party API origins, and a flight recorder that
keeps no credential."""

import asyncio
import contextlib
import json
import re
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import msgspec
import pytest
from playwright.async_api import APIResponse, BrowserContext, Page, Request, Route, StorageState
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as FetchTimeout

from argus.core.config import AppConfig, DenyPolicy, GuardPolicy, HttpDeny, parse_config
from argus.core.enums import RunMode, SignalKind
from argus.core.models import ApiCall, encode_json
from argus.core.sanitize import MASK
from argus.engine import summary
from argus.integrations import netlayer
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.monitors import Monitor, attach
from argus.integrations.netlayer import (
    Block,
    Blocked,
    Net,
    NetConfig,
    StoreSink,
    check,
    classify,
    graphql_ops,
    install,
    is_auth_call,
    is_noise,
    origin_of,
)
from argus.integrations.recorder import Recorder
from argus.store import db, events, runs
from argus.store.cas import CAS
from argus.store.pages import ensure_page, page_for_path
from argus.views import run as view
from redirect_server import Server, serving
from synthetic_twin.app.server import LIVE_UNIT, PASSWORDS, Twin
from twin_browser import (
    BROWSER,
    DENY_HTTP,
    DENY_OPERATION,
    DENY_ROUTE,
    TwinStore,
    app_url,
    click_sign_in,
    config_tool_frame,
    main_frame,
)

POLICY = GuardPolicy(
    version=1,
    staging_hosts=("app.staging.example.com", "api.staging.example.com:8443"),
    auth_hosts=("login.example.com",),
    deny=DenyPolicy(
        routes=("/settings/danger/*",),
        graphql_operations=("PurgeAllRecords",),
        http=(HttpDeny(method="POST", path="/api/commands/*"), HttpDeny(method="*", path="/admin/wipe")),
    ),
)
APP = "https://app.staging.example.com"
API = "https://api.staging.example.com:8443"
CFG = NetConfig(policy=POLICY, api_origins=frozenset({origin_of(APP), origin_of(API)}), mutations=frozenset({"Save"}))


def _gql(op: str | None, query: str = "") -> bytes:
    return encode_json({"operationName": op, "query": query, "variables": {}})


# ---------------------------------------------------------------- check(): the deny list


def test_a_denied_route_is_blocked_and_named() -> None:
    block = check(POLICY, "GET", f"{APP}/settings/danger/reset?x=1", None, signing_in=False)
    assert block is not None and (block.rule, block.entry) == ("deny.routes", "/settings/danger/*")
    assert "deny.routes" in str(block) and "/settings/danger/*" in str(block)
    assert check(POLICY, "GET", f"{APP}/settings/general", None, signing_in=False) is None


def test_a_denied_graphql_operation_is_blocked_by_name_or_by_query_text() -> None:
    by_name = check(POLICY, "POST", f"{APP}/graphql", _gql("PurgeAllRecords"), signing_in=False)
    assert by_name is not None and (by_name.rule, by_name.entry) == ("deny.graphql_operations", "PurgeAllRecords")
    by_text = check(
        POLICY, "POST", f"{APP}/graphql", _gql(None, "mutation PurgeAllRecords { purge }"), signing_in=False
    )
    assert by_text is not None and by_text.rule == "deny.graphql_operations"
    in_url = check(POLICY, "GET", f"{APP}/graphql?query=query+PurgeAllRecords+%7B+x+%7D", None, signing_in=False)
    assert in_url is not None and in_url.rule == "deny.graphql_operations"
    batched = encode_json(
        [{"operationName": "Fine", "query": "query Fine { a }"}, {"operationName": "PurgeAllRecords"}]
    )
    assert check(POLICY, "POST", f"{APP}/graphql", batched, signing_in=False) is not None
    assert check(POLICY, "POST", f"{APP}/graphql", _gql("Fine", "query Fine { a }"), signing_in=False) is None


def test_a_denied_http_method_and_path_glob_is_blocked() -> None:
    block = check(POLICY, "POST", f"{API}/api/commands/run-now", b"{}", signing_in=False)
    assert block is not None and (block.rule, block.entry) == ("deny.http", "POST /api/commands/*")
    assert check(POLICY, "GET", f"{API}/api/commands/list", None, signing_in=False) is None  # method must match
    any_method = check(POLICY, "GET", f"{APP}/admin/wipe", None, signing_in=False)
    assert any_method is not None and any_method.entry == "* /admin/wipe"


@pytest.mark.parametrize(
    "path",
    ["/API/Commands/run", "/api/%63ommands/run", "/api/commands%2Frun", "//api/commands/run", "/api//commands/run"],
)
def test_a_deny_glob_holds_against_case_and_percent_encoding(path: str) -> None:
    block = check(POLICY, "POST", f"{API}{path}", b"{}", signing_in=False)
    assert block is not None and block.rule == "deny.http"
    assert check(POLICY, "GET", f"{APP}//settings/danger/reset", None, signing_in=False) is not None


def test_the_deny_list_applies_while_signing_in_too() -> None:
    assert check(POLICY, "POST", f"{APP}/graphql", _gql("PurgeAllRecords"), signing_in=True) is not None


# ---------------------------------------------------------------- check(): staging only, sign-in hosts


def test_writes_go_to_staging_hosts_only() -> None:
    block = check(POLICY, "POST", "https://elsewhere.example.org/collect", b"x", signing_in=False)
    assert block is not None and (block.rule, block.entry) == ("staging_hosts", "elsewhere.example.org")
    assert check(POLICY, "GET", "https://elsewhere.example.org/script.js", None, signing_in=False) is None
    assert check(POLICY, "DELETE", f"{API}/api/members/3", None, signing_in=False) is None
    wrong_port = check(POLICY, "PUT", "https://api.staging.example.com:9000/x", b"", signing_in=False)
    assert wrong_port is not None and wrong_port.rule == "staging_hosts"
    assert check(POLICY, "PATCH", "data:text/plain,x", None, signing_in=False) is not None


def test_sign_in_hosts_take_writes_only_while_signing_in() -> None:
    block = check(POLICY, "POST", "https://login.example.com/login", b"user=a", signing_in=False)
    assert block is not None and (block.rule, block.entry) == ("auth_hosts", "login.example.com")
    assert "signing in" in str(block)
    assert check(POLICY, "POST", "https://login.example.com/login", b"user=a", signing_in=True) is None
    assert check(POLICY, "GET", "https://login.example.com/authorize", None, signing_in=False) is None
    shared = GuardPolicy(version=1, staging_hosts=("app.staging.example.com",), auth_hosts=("app.staging.example.com",))
    assert check(shared, "POST", f"{APP}/api/items", b"{}", signing_in=False) is None


def test_a_blocked_url_is_masked() -> None:
    block = check(POLICY, "POST", "https://elsewhere.example.org/x?access_token=abcdef123456", b"", signing_in=False)
    assert block is not None and "abcdef123456" not in str(block)


# ---------------------------------------------------------------- classification


def test_graphql_ops() -> None:
    assert graphql_ops("/graphql", _gql("Save"), "") == [("Save", False)]
    assert graphql_ops("/graphql", _gql(None, "# note\n mutation Make { make }"), "") == [("Make", True)]
    assert graphql_ops("/graphql", _gql(None, "{ items }"), "") == [("", False)]
    assert graphql_ops("/api/search", encode_json({"query": "red hammer"}), "") == []  # not GraphQL
    assert graphql_ops("/graphql", b"not json", "") == []


def test_writes_and_sensitive_calls() -> None:
    save = classify(CFG, "POST", f"{APP}/graphql", _gql("Save"))  # a mutation by the code map's names
    assert (save.operation, save.is_write, save.sensitive, save.path_pattern) == ("Save", True, True, "/graphql")
    by_text = classify(CFG, "POST", f"{APP}/graphql", _gql("Make", "mutation Make { make }"))
    assert by_text.is_write and by_text.sensitive
    read = classify(CFG, "POST", f"{APP}/graphql", _gql("List", "query List { a }"))
    assert not read.is_write and not read.sensitive
    delete = classify(CFG, "DELETE", f"{API}/api/members/3", None)
    assert (delete.method, delete.path_pattern, delete.is_write, delete.sensitive) == (
        "DELETE",
        "/api/members/:id",
        True,
        True,
    )
    get = classify(CFG, "GET", f"{API}/api/members", None)
    assert not get.is_write and get.first_party


def test_auth_calls_and_third_parties_are_never_sensitive() -> None:
    token = classify(CFG, "POST", f"{API}/api/token", b"{}")
    assert token.auth and token.is_write and not token.sensitive
    login = classify(CFG, "POST", "https://login.example.com/session", b"")
    assert login.auth and not login.first_party and not login.sensitive
    sign_in_op = classify(CFG, "POST", f"{APP}/graphql", _gql("SignIn", "mutation SignIn { signIn }"))
    assert sign_in_op.auth and not sign_in_op.sensitive
    third = classify(CFG, "POST", "https://elsewhere.example.org/collect", b"")
    assert third.is_write and not third.first_party and not third.sensitive


def test_origins_are_normalized() -> None:
    assert origin_of("https://App.Staging.example.com/x") == "https://app.staging.example.com:443"
    assert origin_of("http://127.0.0.1:8080/a?b") == "http://127.0.0.1:8080"
    assert origin_of("data:text/plain,x") == ""


def test_policy_json_round_trip() -> None:
    assert json.loads(encode_json(POLICY))["deny"]["http"][0] == {"method": "POST", "path": "/api/commands/*"}


@pytest.mark.parametrize(
    "url",
    [
        "http://elsewhere.example.org:9\\@app.staging.example.com/x",  # WHATWG reads '\' as '/'
        f"{API}/a/../api/commands/run",
        f"{API}/a/%2e%2e/api/commands/run",
        f"{API}/a/%2E./api/commands/run",
        f"{API}/a/..%2fapi/commands/run",
        f"{API}/./api/commands/run",
        f"{API}/api/com\tmands/run",
        f"{API}/api/commands/run\x00",
    ],
)
def test_a_url_the_browser_would_read_differently_is_blocked(url: str) -> None:
    for method in ("GET", "POST"):
        block = check(POLICY, method, url, b"{}", signing_in=False)
        assert block is not None and block.rule == "url", (method, url)


def test_a_backslash_in_the_query_string_is_not_ambiguous() -> None:
    assert check(POLICY, "POST", f"{APP}/search?q=C:\\temp", b"{}", signing_in=False) is None


@pytest.mark.parametrize(
    ("body", "query"),
    [
        (encode_json({"query": "mutation,PurgeAllRecords{purge}"}), ""),  # commas are ignored tokens
        (b"mutation PurgeAllRecords { purge }", ""),  # application/graphql
        (
            b'--b\r\nContent-Disposition: form-data; name="operations"\r\n\r\n'
            b'{"query":"mutation PurgeAllRecords($f: Upload) { purge(file: $f) }"}\r\n--b--\r\n',
            "",
        ),  # a multipart upload
        (b'{"query":"mutation \\u0050urgeAllRecords { purge }"}', ""),  # a JSON escape
        (b"query=mutation+PurgeAllRecords+%7B+purge+%7D", ""),  # a form body
        (None, "query=mutation%2CPurgeAllRecords%7Bpurge%7D"),
        (None, "operationName=PurgeAllRecords"),
    ],
)
def test_a_denied_operation_name_anywhere_in_the_request_is_blocked(body: bytes | None, query: str) -> None:
    url = f"{APP}/graphql" + (f"?{query}" if query else "")
    block = check(POLICY, "POST" if body else "GET", url, body, signing_in=False)
    assert block is not None and (block.rule, block.entry) == ("deny.graphql_operations", "PurgeAllRecords")


def test_a_longer_name_holding_a_denied_one_is_not_blocked() -> None:
    for text in ("mutation PurgeAllRecordsPreview { a }", "mutation XPurgeAllRecords { a }"):
        assert check(POLICY, "POST", f"{APP}/graphql", _gql(None, text), signing_in=False) is None


def test_a_comma_between_keyword_and_name_still_names_the_operation() -> None:
    assert graphql_ops("/graphql", _gql(None, "mutation,Make{make}"), "") == [("Make", True)]


@pytest.mark.parametrize(
    "path",
    [
        "/api/authenticate",
        "/signin-oidc",
        "/signout-oidc",
        "/api/mfa/verify",
        "/api/otp",
        "/account/2fa",
        "/api/users/me/password",
        "/account/change-password",
        "/api/credentials",
    ],
)
def test_more_sign_in_paths_are_auth_calls(path: str) -> None:
    assert is_auth_call(POLICY, f"{API}{path}")
    shape = classify(CFG, "POST", f"{API}{path}", b'{"password": "x"}')
    assert shape.auth and not shape.sensitive  # so no request sample is kept and the auth matrix skips it


@pytest.mark.parametrize("path", ["/api/members", "/api/compass", "/api/authors", "/api/otp-free-items"])
def test_other_paths_are_not_auth_calls(path: str) -> None:
    assert not is_auth_call(POLICY, f"{API}{path}")


@pytest.mark.asyncio
async def test_sink_writes_never_wait_on_a_held_write_lock(tmp_path: Path) -> None:
    conn, other = db.connect(tmp_path / "argus.db"), db.connect(tmp_path / "argus.db")
    with db.write(conn):
        page_id = ensure_page(conn, "/catalog")
    sink = StoreSink(conn, run_id="run_x")
    other.execute("BEGIN IMMEDIATE")  # another process holds the write lock
    start = time.monotonic()
    sink.record_call(ApiCall(page_id=page_id, method="GET", path_pattern="/api/items", is_write=False), None)
    sink.record_block(Block(rule="staging_hosts", entry="x.example.org", method="POST", url="u"), page_id)
    assert time.monotonic() - start < 0.5
    await asyncio.sleep(0.3)
    count = "SELECT (SELECT count(*) FROM api_calls) + (SELECT count(*) FROM run_events WHERE run_id = 'run_x')"
    assert conn.execute(count).fetchone()[0] == 0
    other.execute("COMMIT")
    await sink.flush()
    assert conn.execute(count).fetchone()[0] == 2
    conn.close()
    other.close()


def test_sink_caches_only_successful_lookups(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = db.connect(tmp_path / "argus.db")
    with db.write(conn):
        ensure_page(conn, "/items/:itemId")
    lookups: list[str] = []

    def counted(c: sqlite3.Connection, path: str) -> int | None:
        lookups.append(path)
        return page_for_path(c, path)

    monkeypatch.setattr(netlayer, "page_for_path", counted)
    sink = StoreSink(conn)
    ids = [sink.page_id(f"{APP}{p}") for p in ("/items/1", "/items/2?x=1", "/nowhere/1", "/nowhere/2", "/items/3")]
    assert ids[0] is not None and ids == [ids[0], ids[0], None, None, ids[0]]
    assert lookups == ["/items/1", "/nowhere/1", "/nowhere/2"]
    conn.close()


@pytest.mark.parametrize("method", ["post", "Post"])
def test_check_is_case_insensitive_on_method(method: str) -> None:
    block = check(POLICY, method, f"{API}/api/commands/x", None, signing_in=False)
    assert block is not None and block.method == "POST"


# ---------------------------------------------------------------- noise


NOISY = msgspec.structs.replace(CFG, ignore_noise=("GET /api/health", "/collect/*", "* /poll/*"))


@pytest.mark.parametrize(
    ("method", "url", "noise"),
    [
        ("HEAD", f"{APP}/api/items", True),  # a connectivity poll
        ("POST", f"{API}/v1/traces", True),  # an OpenTelemetry export
        ("POST", f"{API}/otel/v1/traces/", True),
        ("get", f"{APP}/api/health", True),
        ("POST", f"{APP}/api/health", False),  # the entry names GET only
        ("PUT", f"{APP}/collect/a/b?x=1", True),
        ("DELETE", f"{APP}/poll/x", True),
        ("GET", f"{APP}/api/items", False),
        ("POST", f"{APP}/v1/traces-of-loans", False),
    ],
)
def test_noise_is_a_head_a_trace_export_or_a_configured_call(method: str, url: str, noise: bool) -> None:
    assert is_noise(NOISY, method, url) is noise
    assert is_noise(CFG, method, url) is (noise and (method == "HEAD" or "/v1/traces" in url))


@pytest.mark.parametrize("entry", ["", "api/health", "GET api/health", "GET /a\n"])
def test_ignore_noise_entries_are_paths(entry: str) -> None:
    with pytest.raises(ValueError, match="ignore_noise"):
        AppConfig(staging_hosts=("app.staging.example.com",), ignore_noise=(entry.replace("\\n", "\n"),))
    assert AppConfig(staging_hosts=("a.example.com",), ignore_noise=("GET /x/*", "/y")).ignore_noise == (
        "GET /x/*",
        "/y",
    )


class _Req:
    def __init__(self, method: str, url: str) -> None:
        self.method, self.url, self.post_data_buffer, self.failure = method, url, None, None
        self.frame = SimpleNamespace(page=SimpleNamespace(is_closed=lambda: False))


@pytest.mark.asyncio
async def test_noise_and_blocked_requests_never_hold_up_idle() -> None:
    net = Net(cast(BrowserContext, None), NOISY, None)
    for req in (_Req("HEAD", f"{APP}/ping"), _Req("POST", f"{API}/v1/traces"), _Req("POST", f"{APP}/admin/wipe")):
        net._on_request(cast(Request, req))
    assert not net._inflight and await net.idle(quiet_ms=10, timeout_ms=1_000)
    real = _Req("GET", f"{APP}/api/items")
    net._on_request(cast(Request, real))
    assert not await net.idle(quiet_ms=10, timeout_ms=100), "a real call in flight holds idle() up"
    net._on_done(cast(Request, real))
    assert await net.idle(quiet_ms=10, timeout_ms=1_000)


# ---------------------------------------------------------------- in the browser, against the twin

UNITS, TRANSFERS = "/devices/units", "/config-tool/transfer"
TRANSFERS_API = "/api/config-transfers"


async def _settle(net: Net) -> None:
    assert await net.idle(quiet_ms=300, timeout_ms=10_000), "the page never went quiet"


async def _units_listed(page: Page) -> None:
    """The units grid shows its rows (the main module's `Units` GraphQL call answered)."""
    await main_frame(page).get_by_test_id("UnitsGrid-container").get_by_text("Test Bench AHU").first.wait_for()


async def _transfers_listed(page: Page) -> None:
    """The config-tool lists its transfers (its bearer REST call `GET /api/config-transfers` answered)."""
    await config_tool_frame(page).locator("[data-testid=ConfigTransfer-row][data-itemid=ct-01]").wait_for()


@BROWSER
async def test_each_deny_kind_aborts_in_the_browser_and_names_its_rule(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, UNITS))
    await _settle(admin.network)
    admin.network.drain_blocks()
    count = "SELECT count(*) FROM run_events WHERE event_type = 'net.blocked'"
    before = twin_store.conn.execute(count).fetchone()[0]
    attempts = [
        ["GET", app_url(twin, "/settings/danger/reset"), None],
        ["POST", app_url(twin, "/graphql"), json.dumps({"operationName": DENY_OPERATION, "variables": {}})],
        ["POST", app_url(twin, "/api/commands/run"), "{}"],
        ["POST", "http://unlisted.example.com/collect", "x"],  # a simple request: no preflight
        ["GET", app_url(twin, "/version"), None],  # allowed
    ]
    outcomes = await page.evaluate(
        """async (attempts) => Promise.all(attempts.map(([method, url, body]) =>
             fetch(url, {method, body, headers: {'content-type': 'text/plain'}}).then(() => 'ok', () => 'failed')))""",
        attempts,
    )
    assert outcomes == ["failed", "failed", "failed", "failed", "ok"]
    blocks = admin.network.drain_blocks()
    assert sorted((b.rule, b.entry) for b in blocks) == [
        ("deny.graphql_operations", DENY_OPERATION),
        ("deny.http", f"{DENY_HTTP.method} {DENY_HTTP.path}"),
        ("deny.routes", DENY_ROUTE),
        ("staging_hosts", "unlisted.example.com"),
    ]
    rows = twin_store.conn.execute(
        "SELECT r.payload, p.route_pattern FROM run_events r JOIN pages p USING (page_id)"
        " WHERE r.event_type = 'net.blocked' AND r.run_id = ? ORDER BY seq",
        (twin_store.run_id,),
    ).fetchall()
    assert twin_store.conn.execute(count).fetchone()[0] - before == 4
    assert {r[1] for r in rows[-4:]} == {UNITS}
    assert {json.loads(r[0])["rule"] for r in rows[-4:]} == {b.rule for b in blocks}


@BROWSER
async def test_a_login_post_goes_out_only_while_signing_in(pool: Pool, twin: Twin) -> None:
    for signing_in in (False, True):
        ctx, net = await pool.context(signing_in=signing_in)
        try:
            page = await ctx.new_page()
            await page.goto(app_url(twin, UNITS))  # not signed in: sent to the sign-in page
            sessions = len(twin.idp_sessions)
            with contextlib.suppress(PlaywrightError):  # the blocked form post fails the navigation
                await page.get_by_test_id("LoginForm-username-input").fill("readonly")
                await page.get_by_test_id("LoginForm-password-input").fill(PASSWORDS["readonly"])
                await page.get_by_test_id("LoginForm-submit-button").click()
                await page.wait_for_url(re.compile(r"/devices/units$"), timeout=5_000)
            await _settle(net)
            blocks = net.drain_blocks()
            if signing_in:
                assert not blocks and len(twin.idp_sessions) == sessions + 1
            else:
                assert [b.rule for b in blocks] == ["auth_hosts"] and len(twin.idp_sessions) == sessions
                assert blocks[0].method == "POST" and blocks[0].url.endswith("/login")
        finally:
            await ctx.close()


@BROWSER
async def test_traceparent_is_added_on_rest_and_never_replaced_on_graphql(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, TRANSFERS))
    await _transfers_listed(page)
    await _settle(admin.network)
    rest = [c for c in admin.network.calls if c.method == "GET" and c.url.endswith(TRANSFERS_API)]
    assert rest and rest[-1].injected and rest[-1].trace_id and rest[-1].status == 200
    lines = [str(r["line"]) for r in twin.logs]
    assert f"INFO rest GET {TRANSFERS_API} trace_id={rest[-1].trace_id}" in lines  # the twin saw argus's header

    await page.goto(app_url(twin, UNITS))
    await _units_listed(page)
    await _settle(admin.network)
    gql = [c for c in admin.network.calls if c.operation == "Units"]
    assert gql and not gql[-1].injected and gql[-1].trace_id
    lines = [str(r["line"]) for r in twin.logs]
    assert f"INFO graphql Units persona=admin trace_id={gql[-1].trace_id}" in lines  # the page's own id


@BROWSER
async def test_every_fetched_response_is_disposed(admin: Lease, twin: Twin, monkeypatch: pytest.MonkeyPatch) -> None:
    fetched, disposed = list[str](), list[str]()
    real_fetch, real_dispose = Route.fetch, APIResponse.dispose

    async def fetch(self: Route, **kw: object) -> APIResponse:
        fetched.append(self.request.url)
        return await real_fetch(self, **kw)  # type: ignore[arg-type]

    async def dispose(self: APIResponse) -> None:
        disposed.append(self.url)
        await real_dispose(self)

    monkeypatch.setattr(Route, "fetch", fetch)
    monkeypatch.setattr(APIResponse, "dispose", dispose)
    page = await admin.page()
    await page.goto(app_url(twin, TRANSFERS))
    await _transfers_listed(page)
    await _settle(admin.network)
    assert fetched and sorted(disposed) == sorted(fetched), "a fulfilled response is disposed too"


@BROWSER
async def test_direct_requests_reuse_the_bearer_and_capture_correlation_headers(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, TRANSFERS))
    await _transfers_listed(page)
    await _settle(admin.network)
    api = twin.origin("config_tool") + TRANSFERS_API
    page_calls = [c for c in admin.network.calls if c.url == api]
    assert page_calls and page_calls[-1].status == 200  # the page sent its bearer header
    resp = await admin.network.request("GET", api, headers={"X-Request-Id": "argus-check-1"})
    assert resp.status == 200  # the page's bearer token, kept in memory, was sent
    call = admin.network.calls[-1]
    assert call.correlation.get("x-request-id") == "argus-check-1" and call.injected
    assert f"INFO rest GET {TRANSFERS_API} trace_id={call.trace_id}" in [str(r["line"]) for r in twin.logs]
    with pytest.raises(Blocked, match=r"deny\.http"):
        await admin.network.request("POST", app_url(twin, "/api/commands/x"), body=b"{}")


@BROWSER
async def test_calls_are_classified_into_api_calls(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, f"/devices/units/{LIVE_UNIT}/settings"))
    frame = main_frame(page)
    await frame.get_by_test_id("UnitSettings-edit-button").click()
    await frame.get_by_test_id("UnitSettings-save-button").click()  # unchanged: the values it already has
    await frame.get_by_test_id("Toast-message-display").filter(has_text="Settings saved").wait_for()
    await page.goto(app_url(twin, TRANSFERS))
    await _transfers_listed(page)
    await _settle(admin.network)
    rows = {
        (r["route_pattern"], r["method"], r["path_pattern"], r["operation"]): r
        for r in twin_store.conn.execute("SELECT p.route_pattern, a.* FROM api_calls a JOIN pages p USING (page_id)")
    }
    save = rows[("/devices/units/:unitId/:tabId", "POST", "/graphql", "UpdateUnitSettings")]
    assert (save["is_write"], save["sensitive"], save["last_status"]) == (1, 1, 200)
    sample = json.loads(twin_store.cas.get(save["request_cas"]))
    assert sample["method"] == "POST" and "UpdateUnitSettings" in sample["body"]
    listing = rows[(TRANSFERS, "GET", TRANSFERS_API, "")]
    assert (listing["is_write"], listing["sensitive"], listing["request_cas"]) == (0, 0, None)
    assert rows[(TRANSFERS, "GET", "/api/token", "")]["sensitive"] == 0


@BROWSER
async def test_faults_hit_first_party_api_calls_only(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    fault = admin.network.arm_fault("Units", 500)
    await page.goto(app_url(twin, UNITS))
    await _settle(admin.network)
    assert fault.hits == 1
    assert 500 in [c.status for c in admin.network.calls if c.operation == "Units"]

    timeout = admin.network.arm_fault(f"GET {TRANSFERS_API}", "timeout")
    await page.goto(app_url(twin, TRANSFERS))
    await _settle(admin.network)
    failed = [c for c in admin.network.calls if c.url.endswith(TRANSFERS_API)][-1]
    assert timeout.hits == 1 and failed.status is None and failed.error

    everything = admin.network.arm_fault("* /*", 429, times=100)
    resp = await page.goto(app_url(twin, "/zone-reports"))
    await _settle(admin.network)
    assert resp is not None and resp.status == 200  # documents are never faulted
    me = twin.origin("app") + "/me"  # the shell's first API call: with it refused, no module asks further
    assert [c.status for c in admin.network.calls if c.url == me][-1] == 429
    assert everything.hits >= 1
    admin.network.disarm()
    with pytest.raises(ValueError):
        admin.network.arm_fault("Units", 503)  # type: ignore[arg-type]


@BROWSER
async def test_the_recorder_keeps_no_credential(pool: Pool, twin: Twin, twin_store: TwinStore) -> None:
    ctx, net = await pool.context(signing_in=True)
    try:
        rec = Recorder(net).attach()
        page = await ctx.new_page()
        await page.goto(app_url(twin, TRANSFERS))
        await click_sign_in("admin")(page)
        await _transfers_listed(page)
        await _settle(net)
        await page.evaluate("console.log('Authorization: Bearer abcdefghijklmnop')")
        hashes = await rec.flush(twin_store.cas, page, "test flush")
    finally:
        await ctx.close()
    assert len(hashes) == 2 and twin_store.cas.get(hashes[1]).startswith(b"\x89PNG")
    blob = twin_store.cas.get(hashes[0]).decode()
    secrets = [*twin.tokens, *twin.sessions, *twin.idp_sessions]
    assert secrets and not [s for s in secrets if s in blob], "a token or session id reached the recorder"
    assert "abcdefghijklmnop" not in blob and PASSWORDS["admin"] not in blob  # the sign-in form body
    assert not re.search(r"code=[0-9a-f]{16}", blob)
    entries = json.loads(blob)["entries"]
    for marker in ("/login", "/api/token"):
        hits = [e for e in entries if marker in e["url"]]
        assert hits and all("body" not in e and "headers" not in e for e in hits), marker
    listing = [e for e in entries if e["kind"] == "response" and e["url"].endswith(TRANSFERS_API)]
    assert listing and "Copy office comfort to tower floors" in listing[-1]["body"]  # first-party JSON is kept
    requests = [e for e in entries if e["kind"] == "request" and e["url"].endswith(TRANSFERS_API)]
    assert requests and requests[-1]["headers"]["authorization"] == MASK


@BROWSER
async def test_credential_fields_are_masked_in_the_request_sample_and_the_recorder(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    secrets = {"currentPassword": "cur-pw-1", "newPassword": "new-pw-2", "clientSecret": "cs-3"}
    secrets |= {"sessionToken": "st-4", "otp": "otp-sentinel-123456", "pin": "pin-sentinel-9876"}
    page = await admin.page()
    await page.goto(app_url(twin, UNITS))
    await _settle(admin.network)
    await page.evaluate(
        """vars => fetch('/graphql', {method: 'POST', headers: {'content-type': 'application/json'},
             body: JSON.stringify({operationName: 'UpdateUnitSettings', variables: vars})}).then(r => r.text())""",
        {**secrets, "unitId": LIVE_UNIT},
    )  # the body is read: a fetch whose body is never read does not finish, so the page would not go quiet
    await _settle(admin.network)
    await admin.network.flush()
    (cas_hash,) = twin_store.conn.execute(
        "SELECT a.request_cas FROM api_calls a JOIN pages p USING (page_id)"
        f" WHERE p.route_pattern = '{UNITS}' AND a.operation = 'UpdateUnitSettings'"
    ).fetchone()
    sample = twin_store.cas.get(cas_hash).decode()
    entries = admin.recorder.entries()
    recorded = json.dumps({"ts_ms": 1700000098760, "entries": entries})
    bodies = [json.loads(sample)["body"]]
    bodies += [e["body"] for e in entries if e["kind"] == "request" and "UpdateUnitSettings" in str(e.get("body"))]
    assert len(bodies) >= 2
    for body in bodies:
        fields = json.loads(body)["variables"]
        assert fields["unitId"] == LIVE_UNIT
        assert {key: fields[key] for key in secrets} == dict.fromkeys(secrets, MASK)
    for value in secrets.values():
        assert value not in sample and value not in recorded, value


class _Response:
    def __init__(self, body: bytes, length: int) -> None:
        self.status, self.reads, self._body = 200, 0, body
        self.headers = {"content-type": "application/json", "content-length": str(length)}

    async def body(self) -> bytes:
        self.reads += 1
        return self._body


class _Request:
    method, resource_type, post_data_buffer = "GET", "fetch", None
    headers: dict[str, str] = {}  # noqa: RUF012 (read only)

    def __init__(self, url: str, response: _Response) -> None:
        self.url, self._response = url, response

    async def response(self) -> _Response:
        return self._response


@pytest.mark.asyncio
async def test_the_recorder_does_not_read_a_body_its_length_says_is_too_big() -> None:
    rec = Recorder(Net(cast(BrowserContext, None), CFG))
    big, small = _Response(b"[" + b"1," * 2000 + b"1]", 4003), _Response(b'{"a": 1}', 8)
    for resp in (big, small):
        await rec._on_finished(cast(Request, _Request(f"{API}/api/members", resp)))
    assert (big.reads, small.reads) == (0, 1)
    assert [e.get("body") for e in rec.entries()] == [None, '{"a": 1}']


@BROWSER
async def test_a_failing_store_does_not_stall_the_page(
    pool: Pool, personas: dict[str, StorageState], twin: Twin, tmp_path: Path
) -> None:
    broken = db.connect(tmp_path / "gone.db")
    broken.close()
    ctx, net = await pool.context(personas["admin"], sink=StoreSink(broken, run_id="run_x"))
    try:
        page = await ctx.new_page()
        await page.goto(app_url(twin, UNITS))
        await _units_listed(page)
        await _settle(net)
        assert "ProgrammingError" in net.sink_error
        assert [c.status for c in net.calls if c.operation == "Units"][-1] == 200
    finally:
        await ctx.close()


@BROWSER
async def test_a_direct_write_never_follows_a_redirect(anon: Lease, twin: Twin) -> None:
    resp = await anon.network.request("POST", app_url(twin, UNITS), body=b"{}")  # signed out: sent to sign in
    assert resp.status == 302 and "/authorize" in resp.headers["location"]


# ---------------------------------------------------------------- redirects, against two local origins


@pytest.fixture(scope="module")
def origins() -> Iterator[tuple[Server, Server]]:
    """A staging origin on 127.0.0.1 and one that is not staging on 127.0.0.2 (Linux answers all of 127/8)."""
    with serving("127.0.0.1") as staging, serving("127.0.0.2") as other:
        yield staging, other


@contextlib.asynccontextmanager
async def _guarded(
    pool: Pool, staging: Server, deny: DenyPolicy | None = None, *, api: bool = True
) -> AsyncIterator[tuple[Page, Net]]:
    """A page on the staging origin, in a context guarded with that origin as the only staging host and API origin
    (no API origin when `api` is False, so no call gets a traceparent) and `deny` (DENY_HTTP) as the deny list."""
    host = staging.origin.removeprefix("http://")
    policy = GuardPolicy(version=1, staging_hosts=(host,), deny=deny or DenyPolicy(http=(DENY_HTTP,)))
    ctx = await pool.browser.new_context(service_workers="block")
    try:
        api_origins = frozenset({origin_of(staging.origin)} if api else ())
        net = await install(ctx, NetConfig(policy=policy, api_origins=api_origins))
        page = await ctx.new_page()
        await page.goto(staging.url("/"))
        yield page, net
    finally:
        await ctx.close()


@BROWSER
async def test_an_added_traceparent_and_the_bearer_do_not_follow_a_cross_origin_redirect(
    pool: Pool, origins: tuple[Server, Server]
) -> None:
    staging, other = origins
    async with _guarded(pool, staging) as (page, net):
        status = await page.evaluate(
            "u => fetch(u, {headers: {authorization: 'Bearer page-secret-123456'}}).then(r => r.status)",
            staging.url(f"/r302?to={other.url('/landing-1')}"),
        )
        await _settle(net)
    sent = [h for h in staging.hits if h.path.startswith("/r302?to=") and h.path.endswith("/landing-1")]
    assert status == 200 and sent and sent[-1].headers["authorization"] == "Bearer page-secret-123456"
    assert sent[-1].headers.get("traceparent")  # argus added one on the way out
    (landed,) = [h for h in other.hits if h.path == "/landing-1"]
    assert "authorization" not in landed.headers and "traceparent" not in landed.headers


@BROWSER
async def test_a_page_write_redirected_off_staging_or_onto_the_deny_list_is_aborted(
    pool: Pool, origins: tuple[Server, Server]
) -> None:
    staging, other = origins
    attempts = [
        staging.url(f"/r307?to={other.url('/collect-2')}"),  # the POST would be repeated off staging
        staging.url(f"/r308?to={staging.url('/api/commands/run')}"),  # onto the deny list
        staging.url(f"/r303?to={other.url('/thanks-2')}"),  # becomes a GET, and a read may go anywhere
        staging.url(f"/r307?to={staging.url('/saved-2')}"),  # stays on staging
    ]
    async with _guarded(pool, staging) as (page, net):
        outcomes = await page.evaluate(
            """us => Promise.all(us.map(u =>
                 fetch(u, {method: 'POST', body: 'x'}).then(r => r.status, () => 'failed')))""",
            attempts,
        )
        await _settle(net)
        blocks = net.drain_blocks()
    assert outcomes == ["failed", "failed", 200, 200]
    assert not [h for h in other.hits if h.path == "/collect-2"]
    assert not [h for h in staging.hits if h.path == "/api/commands/run"]
    assert [h.method for h in other.hits if h.path == "/thanks-2"] == ["GET"]
    assert [(h.method, h.body) for h in staging.hits if h.path == "/saved-2"] == [("POST", b"x")]
    assert sorted((b.rule, b.method) for b in blocks) == [("deny.http", "POST"), ("staging_hosts", "POST")]


@BROWSER
async def test_a_direct_request_the_browser_would_send_elsewhere_is_refused(
    pool: Pool, origins: tuple[Server, Server]
) -> None:
    staging, other = origins
    async with _guarded(pool, staging) as (_, net):
        sneaky = (
            f"{other.origin}\\@{staging.origin.removeprefix('http://')}/x-3"  # WHATWG: the host is the other origin
        )
        with pytest.raises(Blocked, match="blocked by url"):
            await net.request("POST", sneaky, body=b"{}")
        with pytest.raises(Blocked, match="blocked by url"):
            await net.request("POST", staging.url("/a/../api/commands/run-3"), body=b"{}")
    assert not [h for h in other.hits if h.path.endswith("/x-3")]
    assert not [h for h in staging.hits if h.path.endswith("run-3")]


@BROWSER
async def test_a_page_a_write_returned_may_still_call_a_loopback_origin(
    pool: Pool, origins: tuple[Server, Server]
) -> None:
    """A write is answered with route.fulfill. Chrome's Local Network Access check would take a page answered that
    way for a public one and refuse its calls to loopback or private addresses; the pool turns that check off."""
    staging, other = origins
    async with _guarded(pool, staging) as (page, net):
        await page.evaluate(
            """u => { const f = document.createElement('form'); f.method = 'POST'; f.action = u;
                      document.body.append(f); f.submit(); }""",
            staging.url(f"/html?fetch={other.url('/after-4')}"),
        )
        await page.wait_for_url(re.compile(r"/html\?fetch="))
        await _settle(net)
    assert [h.method for h in staging.hits if h.path.startswith("/html?fetch=") and "after-4" in h.path] == ["POST"]
    assert [h.method for h in other.hits if h.path == "/after-4"] == ["GET"]


@BROWSER
async def test_a_get_redirect_onto_a_denied_route_is_aborted(pool: Pool, origins: tuple[Server, Server]) -> None:
    staging, _ = origins
    policy = GuardPolicy(
        version=1,
        staging_hosts=(staging.origin.removeprefix("http://"),),
        deny=DenyPolicy(routes=("/settings/danger/*",)),
    )
    ctx = await pool.browser.new_context(service_workers="block")
    try:
        net = await install(ctx, NetConfig(policy=policy))
        page = await ctx.new_page()
        with pytest.raises(PlaywrightError):
            await page.goto(staging.url(f"/r302?to={staging.url('/settings/danger/wipe')}"))
        assert not [h for h in staging.hits if h.path == "/settings/danger/wipe"]
        assert [(b.rule, b.method) for b in net.drain_blocks()] == [("deny.routes", "GET")]
        url = staging.url("/r302?to=/settings/danger/wipe")
        stream = await ctx.new_page()
        await stream.evaluate(f"fetch({url!r}, {{headers: {{accept: 'text/event-stream'}}}}).catch(() => 0)")
        assert not [h for h in staging.hits if h.path == "/settings/danger/wipe"], "a stream is no way past the fence"
        assert [b.rule for b in net.drain_blocks()] == ["deny.routes"]
    finally:
        await ctx.close()


@BROWSER
async def test_a_stream_is_passed_on_never_fetched_whole(
    pool: Pool, origins: tuple[Server, Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, _ = origins
    host = staging.origin.removeprefix("http://")
    cfg = NetConfig(policy=GuardPolicy(version=1, staging_hosts=(host,)), api_origins=frozenset({staging.origin}))
    fetched, real_fetch = list[str](), Route.fetch

    async def fetch(self: Route, **kw: object) -> APIResponse:
        fetched.append(self.request.url)
        return await real_fetch(self, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(Route, "fetch", fetch)
    ctx = await pool.browser.new_context(service_workers="block")
    try:
        await install(ctx, cfg)
        page = await ctx.new_page()
        for path, accept in (("/plain", "text/plain"), ("/events", "text/event-stream")):
            await page.evaluate(f"fetch({staging.url(path)!r}, {{headers: {{accept: {accept!r}}}}}).catch(() => 0)")
        assert fetched == [staging.url("/plain")], "traceparent goes on by fetch(); a stream by continue_()"
        assert [h.path for h in staging.hits][-2:] == ["/plain", "/events"]
    finally:
        await ctx.close()


@BROWSER
async def test_idle_waits_its_quiet_time_even_when_the_page_was_already_quiet(admin: Lease, twin: Twin) -> None:
    """An action's request may not have reached the route yet when idle is called; idle must not return at once."""
    page = await admin.page()
    await page.goto(app_url(twin, "/"))
    await _settle(admin.network)
    await asyncio.sleep(0.3)
    started = time.monotonic()
    assert await admin.network.idle(quiet_ms=200, timeout_ms=5_000)
    assert time.monotonic() - started >= 0.2


@pytest.mark.parametrize(
    "op",
    ["RefreshTokenMutation", "login", "Sign-Out", "authenticateUser", "ResetPassword", "RevokeToken", "Login"],
)
def test_auth_operation_names(op: str) -> None:
    assert is_auth_call(POLICY, f"{API}/graphql", op)


@pytest.mark.parametrize("op", ["GetSESSION", "GetUserSessions", "ListSessions", "UpdateKeyMetadata", "TokenizeText"])
def test_domain_operations_that_only_sound_like_sign_in_are_not_auth_calls(op: str) -> None:
    assert not is_auth_call(POLICY, f"{API}/graphql", op)
    shape = classify(CFG, "POST", f"{API}/graphql", _gql(op, f"mutation {op} {{ x }}"))
    assert not shape.auth  # so the monitors watch it and the call log keeps it


@pytest.mark.parametrize("path", ["/api/sessions", "/api/session/42", "/api/training-sessions"])
def test_a_session_path_is_a_domain_path(path: str) -> None:
    assert not is_auth_call(POLICY, f"{API}{path}")
    assert is_auth_call(POLICY, "https://login.example.com/session")  # a sign-in host still is, whatever the path
    assert is_auth_call(POLICY, f"{API}/oauth/token")


@pytest.mark.parametrize(
    "op", ["GetItems", "token-refresh", "Session.Get", "a" * 20_000 + "!", "log-" + "a" * 20_000 + "-"]
)
def test_other_operation_names_and_adversarial_ones(op: str) -> None:
    start = time.perf_counter()
    assert not is_auth_call(POLICY, f"{API}/graphql", op)
    assert time.perf_counter() - start < 1


# ---------------------------------------------------------------- redirects every resource and direct call follows


@BROWSER
async def test_a_read_redirect_onto_a_denied_operation_is_aborted(pool: Pool, origins: tuple[Server, Server]) -> None:
    """With only deny.graphql_operations set. The target is in hex: the operation's name anywhere in the first URL
    would block that URL itself."""
    staging, _ = origins
    target = "hex:" + staging.url(f"/graphql?operationName={DENY_OPERATION}").encode().hex()
    async with _guarded(pool, staging, DenyPolicy(graphql_operations=(DENY_OPERATION,)), api=False) as (page, net):
        outcome = await page.evaluate(
            "u => fetch(u).then(r => r.status, () => 'failed')", staging.url(f"/r302?to={target}")
        )
        await _settle(net)
        blocks = net.drain_blocks()
    assert outcome == "failed" and not [h for h in staging.hits if DENY_OPERATION in h.path]
    assert [(b.rule, b.method) for b in blocks] == [("deny.graphql_operations", "GET")]


@BROWSER
async def test_an_event_source_redirect_onto_a_denied_route_is_aborted(
    pool: Pool, origins: tuple[Server, Server]
) -> None:
    staging, _ = origins
    async with _guarded(pool, staging, DenyPolicy(routes=(DENY_ROUTE,)), api=False) as (page, net):
        await page.evaluate(
            "u => new Promise(done => { const s = new EventSource(u); s.onerror = () => { s.close(); done(0); }; })",
            staging.url("/r302?to=/settings/danger/events-5"),
        )
        await _settle(net)
        blocks = net.drain_blocks()
    assert not [h for h in staging.hits if h.path == "/settings/danger/events-5"]
    assert [(b.rule, b.resource) for b in blocks] == [("deny.routes", "eventsource")]


@BROWSER
async def test_a_direct_read_checks_every_redirect_and_drops_credentials_off_origin(
    pool: Pool, origins: tuple[Server, Server]
) -> None:
    staging, other = origins
    async with _guarded(pool, staging, DenyPolicy(routes=(DENY_ROUTE,))) as (_, net):
        with pytest.raises(Blocked, match=r"deny\.routes"):
            await net.request("GET", staging.url("/r302?to=/r301?to=/settings/danger/direct-6"))
        kept = await net.request("GET", staging.url("/r302?to=/settings/danger/direct-6"), max_redirects=0)
        resp = await net.request(
            "GET", staging.url(f"/r302?to={other.url('/landing-6')}"), headers={"authorization": "Bearer direct-6"}
        )
    assert kept.status == 302 and resp.status == 200
    assert not [h for h in staging.hits if h.path == "/settings/danger/direct-6"]
    (sent,) = [h for h in staging.hits if h.path.endswith("/landing-6")]
    assert sent.headers["authorization"] == "Bearer direct-6" and sent.headers.get("traceparent")
    (landed,) = [h for h in other.hits if h.path == "/landing-6"]
    assert "authorization" not in landed.headers and "traceparent" not in landed.headers


@BROWSER
async def test_every_hop_of_a_page_write_redirect_is_checked(pool: Pool, origins: tuple[Server, Server]) -> None:
    staging, other = origins
    attempts = [
        staging.url(f"/r307?to={staging.url('/r307?to=' + other.url('/delete-7'))}"),  # hop 2 leaves staging
        staging.url(f"/r307?to={staging.url('/r308?to=/saved-7')}"),  # every hop on staging
        staging.url(f"/r307?to={staging.url('/r303?to=' + other.url('/thanks-7'))}"),  # then a read, anywhere
    ]
    async with _guarded(pool, staging) as (page, net):
        outcomes = await page.evaluate(
            """us => Promise.all(us.map(u =>
                 fetch(u, {method: 'POST', body: 'x'}).then(r => r.status, () => 'failed')))""",
            attempts,
        )
        await _settle(net)
        blocks = net.drain_blocks()
    assert outcomes == ["failed", 200, 200]
    assert not [h for h in other.hits if h.path == "/delete-7"]
    assert [(h.method, h.body) for h in staging.hits if h.path == "/saved-7"] == [("POST", b"x")]
    assert [h.method for h in other.hits if h.path == "/thanks-7"] == ["GET"]
    assert [(b.rule, b.method) for b in blocks] == [("staging_hosts", "POST")]


@BROWSER
@pytest.mark.parametrize("deny", [DenyPolicy(), DenyPolicy(routes=("/private",))])
async def test_an_event_stream_flows(pool: Pool, origins: tuple[Server, Server], deny: DenyPolicy) -> None:
    """A redirect check waits for the whole response; a stream's never ends."""
    staging, _ = origins
    async with _guarded(pool, staging, deny) as (page, _):
        read = """async u => { const r = await fetch(u, {headers: {accept: 'text/event-stream'}});
                     const reader = r.body.getReader(); const {value} = await reader.read(); reader.cancel();
                     return new TextDecoder().decode(value); }"""
        assert "data: hello" in await asyncio.wait_for(page.evaluate(read, staging.url("/sse")), 15)
        listen = """u => new Promise(done => { const s = new EventSource(u);
                       s.onmessage = e => { s.close(); done(e.data); }; })"""
        assert await asyncio.wait_for(page.evaluate(listen, staging.url("/sse")), 15) == "hello"


@BROWSER
async def test_idle_waits_for_ordinary_bodies_but_not_open_event_streams(
    pool: Pool, origins: tuple[Server, Server]
) -> None:
    staging, _ = origins
    async with _guarded(pool, staging, DenyPolicy(), api=False) as (page, net):
        await page.evaluate("""() => new Promise(done => {
            window.events = new EventSource('/sse'); events.onmessage = () => done(true);
        })""")
        assert await net.idle(quiet_ms=10, timeout_ms=500)
        await page.evaluate("async () => { window.pending = await fetch('/unfinished'); }")
        assert not await net.idle(quiet_ms=10, timeout_ms=150)
        await page.evaluate("pending.body.cancel()")
        assert await net.idle(quiet_ms=10, timeout_ms=1000)


@pytest.mark.asyncio
async def test_stream_redirect_guard_is_scoped_to_a_live_session() -> None:
    ctx = Mock(spec=BrowserContext)
    session = ctx.new_cdp_session.return_value
    session.on = Mock()
    page = Mock(spec=Page)
    net = Net(ctx, CFG)
    req = Mock(spec=Request, url=APP, method="GET", resource_type="document", headers={}, post_data_buffer=None)
    req.frame = page.main_frame
    req.frame.page = page
    route = Mock(spec=Route)
    route.fetch.return_value.headers = {}
    route.fetch.return_value.status = 200
    await net._route(route, req)
    await net._route(route, req)
    ctx.new_cdp_session.assert_awaited_once_with(page)
    listeners = dict(c.args for c in session.on.call_args_list)
    headers = {"Accept": "text/event-stream"}
    request = {"url": APP, "method": "GET", "headers": headers}
    event = {"requestId": "1", "request": request, "resourceType": "XHR"}
    paused = listeners["Fetch.requestPaused"]
    await paused(event)
    session.send.assert_awaited_with("Fetch.continueRequest", {"requestId": "1"})
    event["redirectedRequestId"] = "0"
    await paused(event)
    assert not net.blocks
    request["url"] = APP + "/admin/wipe"
    await paused(event)
    session.send.assert_awaited_with("Fetch.failRequest", {"requestId": "1", "errorReason": "BlockedByClient"})
    assert net.drain_blocks()[0].resource == "eventsource"
    event["resourceType"] = "Fetch"
    await paused(event)
    assert net.drain_blocks()[0].resource == "fetch"

    req.resource_type, req.headers = "eventsource", {"accept": "text/event-stream"}
    await net._route(route, req)
    route.continue_.assert_awaited_once()
    net._on_request(req)
    net._on_response(Mock(request=req, status=200, headers={"content-type": "text/event-stream; charset=UTF-8"}))
    assert req not in net._inflight
    listeners["close"](session)
    ctx.new_cdp_session.side_effect = PlaywrightError("detached")
    await net._protect_streams(page)
    route.fetch.return_value.status = 302
    route.fetch.return_value.headers = {"location": "https://other.example.com/events"}
    await net._route(route, req)
    route.abort.assert_awaited_once_with("blockedbyclient")
    assert net.drain_blocks()[0].rule == "redirect.unverified"


def test_net_caches_request_shape_tracks_exact_blocks_and_counts_allowed_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Req:
        method, resource_type = "POST", "fetch"

        def __init__(self, url: str, body: bytes | None = b"{}") -> None:
            self.url, self.post_data_buffer = url, body

        def is_navigation_request(self) -> bool:
            return False

    calls = 0
    real = netlayer.classify

    def counted(*a: object, **kw: object) -> netlayer.Shape:
        nonlocal calls
        calls += 1
        return real(*a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(netlayer, "classify", counted)
    net = Net(cast(BrowserContext, None), CFG)
    req_a = cast(Request, _Req(f"{API}/api/items"))
    req_b = cast(Request, _Req(f"{API}/api/items"))
    noise = cast(Request, _Req(f"{API}/v1/traces"))
    denied = cast(Request, _Req(f"{API}/api/commands/purge"))

    # shape() computes once per Request identity
    s1 = net.shape(req_a)
    assert net.shape(req_a) is s1 and calls == 1 and s1.staging and s1.call_key == "POST /api/items"
    assert net.is_staging(f"{API}/api/items") and not net.is_staging("https://other.example.com/x")

    # blocked() tracks exact Request identity and survives drain_blocks()
    net._record_block(Block(rule="deny.http", entry="POST /api/items", method="POST", url=f"{API}/api/items"), req_a)
    net.drain_blocks()
    assert net.blocked(req_a) and not net.blocked(req_b)

    # allowed_writes counts only allowed, non-noise writes
    net._on_request(noise)
    net._on_request(denied)
    assert net.allowed_writes == 0
    net._on_request(req_b)
    assert net.allowed_writes == 1


# ---------------------------------------------------------------- learning the sign-in hosts (app.auth_hosts unset)


class _Frame:
    def __init__(self, url: str) -> None:
        self.url, self.page = url, SimpleNamespace(main_frame=self)


def _request(url: str, page_url: str, *, navigation: bool) -> Request:
    return cast(Request, SimpleNamespace(url=url, frame=_Frame(page_url), is_navigation_request=lambda: navigation))


def _learning(learn: bool = True) -> Net:
    return Net(cast(BrowserContext, None), NetConfig(policy=POLICY, learn=learn))


def test_the_sign_in_window_lets_the_pages_own_form_reach_a_new_host_and_keeps_it() -> None:
    net, idp = _learning(), "https://sso.example.net/login"
    block = check(POLICY, "POST", idp, b"user=a", signing_in=True)
    assert block is not None and block.rule == "staging_hosts"
    assert net._excused(block, _request(idp, f"{APP}/", navigation=True))  # the form the human submits
    assert net.learned == {"sso.example.net"}


def test_the_sign_in_window_lets_a_page_write_to_the_host_it_is_on() -> None:
    net, idp = _learning(), "https://sso.example.net:8443/api/authenticate"
    block = check(POLICY, "POST", idp, b"{}", signing_in=True)
    assert block is not None and net._excused(block, _request(idp, "https://sso.example.net:8443/", navigation=False))
    assert net.learned == {"sso.example.net:8443"}


def test_a_background_write_to_another_host_stays_refused_while_signing_in() -> None:
    """Telemetry from the app or the identity provider's page: not the page's navigation, not its host."""
    net, beacon = _learning(), "https://collect.example.org/v1/events"
    block = check(POLICY, "POST", beacon, b"{}", signing_in=True)
    assert block is not None and not net._excused(block, _request(beacon, f"{APP}/", navigation=False))
    assert not net._excused(block, _request(beacon, "https://sso.example.net/", navigation=False))
    assert net.learned == set()


def test_a_deny_rule_still_blocks_in_the_sign_in_window() -> None:
    net, url = _learning(), "https://sso.example.net/admin/wipe"  # a denied path, on a host not yet learned
    block = check(POLICY, "POST", url, b"", signing_in=True)
    assert block is not None and block.rule == "deny.http"
    assert not net._excused(block, _request(url, f"{APP}/", navigation=True)) and net.learned == set()


def test_only_the_learning_window_learns_a_host() -> None:
    """A lease, a keep-alive or a sign-in with app.auth_hosts set never lets a write leave the staging hosts."""
    net, idp = _learning(learn=False), "https://sso.example.net/login"
    block = check(POLICY, "POST", idp, b"user=a", signing_in=True)
    assert block is not None and not net._excused(block, _request(idp, f"{APP}/", navigation=True))


def test_origins_on_staging_hosts_are_first_party_when_api_origins_is_unset() -> None:
    derived = NetConfig(policy=POLICY, api_origins=None)
    assert netlayer.first_party(derived, f"{APP}/graphql")
    assert not netlayer.first_party(derived, "https://collect.example.org/v1/events")  # never a site-wide guess
    assert not netlayer.first_party(NetConfig(policy=POLICY), f"{APP}/graphql")  # set, even empty: exactly those


def test_learned_sign_in_hosts_join_the_policy_only_when_auth_hosts_is_unset() -> None:
    ws = parse_config('[app]\nbase_url = "https://app.staging.example.com"\n')
    assert netlayer.net_config(ws, POLICY, learned=["sso.example.net"]).policy.auth_hosts[-1] == "sso.example.net"
    exact = parse_config('[app]\nbase_url = "https://app.staging.example.com"\nauth_hosts = []\n')
    assert "sso.example.net" not in netlayer.net_config(exact, POLICY, learned=["sso.example.net"]).policy.auth_hosts


@BROWSER
@pytest.mark.parametrize("protected", [True, False])
async def test_static_and_slow_stream_redirects(
    pool: Pool, origins: tuple[Server, Server], protected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging, _ = origins
    if not protected:
        monkeypatch.setattr(BrowserContext, "new_cdp_session", AsyncMock(side_effect=PlaywrightError("unavailable")))
    async with _guarded(pool, staging, DenyPolicy(routes=("/private",))) as (page, net):
        await page.evaluate(
            "u=>new Promise(done=>{const i=new Image();i.onerror=i.onload=()=>done(true);i.src=u})",
            staging.url("/r302?to=/private"),
        )
        await page.evaluate(
            "u=>fetch(u,{headers:{accept:'text/event-stream'}}).then(()=>1,()=>0)", staging.url("/r302slow?to=/private")
        )
        await page.evaluate(
            "u=>fetch(u,{headers:{accept:'text/event-stream'}}).then(()=>1,()=>0)",
            staging.url("/r302?to=/r301?to=/private"),
        )
        assert not any(h.path == "/private" for h in staging.hits)
        expected = "deny.routes" if protected else "redirect.timeout"
        assert [b.rule for b in net.drain_blocks()] == ["deny.routes", expected, "deny.routes"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "rule"), [(FetchTimeout("late"), "redirect.timeout"), (ValueError("bad"), "netlayer.error")]
)
async def test_handler_aborts_unverified_reads(error: Exception, rule: str) -> None:
    net = Net(cast(BrowserContext, None), CFG)
    request = Mock(
        method="GET",
        url=f"{APP}/updates",
        resource_type="eventsource",
        post_data_buffer=None,
        headers={"accept": "text/event-stream"},
    )
    route = AsyncMock()
    route.fetch.side_effect = error
    await net._route(route, request)
    route.fetch.assert_awaited_once()
    route.abort.assert_awaited_once()
    route.continue_.assert_not_awaited()
    assert [b.rule for b in net.drain_blocks()] == [rule]


@pytest.mark.asyncio
async def test_new_page_visible_to_network_and_monitor(conn: sqlite3.Connection, tmp_path: Path) -> None:
    sink = StoreSink(conn)
    net = Net(cast(BrowserContext, None), CFG, sink)
    mon = Monitor(conn, CAS(tmp_path / "cas"), sink=sink, is_staging=net.is_staging)
    url = f"{APP}/fresh/1"
    shape = classify(CFG, "GET", f"{API}/api/items", None)
    call = netlayer._Pending(0, shape, None, False, url, None)
    netlayer._record_call(sink, call, 200)
    assert sink.page_id(url) is None
    with db.write(conn):
        pid = ensure_page(conn, "/fresh/:id")
    netlayer._record_call(sink, call, 200)
    mon.observe_error(url, SignalKind.JS_ERROR, "new", "failed")
    assert len(await mon.collect()) == 1
    for table in ("api_calls", "signals"):
        assert conn.execute(f"SELECT page_id FROM {table}").fetchone()[0] == pid


@pytest.mark.asyncio
async def test_direct_reads_strip_private_headers_on_redirect_and_recheck_each_hop() -> None:
    ctx = Mock(spec=BrowserContext)
    net = Net(ctx, CFG)
    net.bearer[origin_of(APP)] = "example"
    redirect = Mock(spec=APIResponse, status=302, headers={"location": f"{API}/items"})
    denied = Mock(spec=APIResponse, status=302, headers={"location": "/admin/wipe"})
    ctx.request.fetch = AsyncMock(side_effect=[redirect, denied])
    with pytest.raises(Blocked):
        await net.request("GET", f"{APP}/items", headers={"Accept": "application/json"})
    first, second = ctx.request.fetch.await_args_list
    assert first.kwargs["headers"]["authorization"] == "example"
    assert "traceparent" in first.kwargs["headers"]
    assert second.kwargs["headers"] == {"accept": "application/json"}
    assert net.drain_blocks()[0].url == f"{API}/admin/wipe"
    redirect.dispose.assert_awaited_once()
    denied.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_write_returns_the_redirect_without_replaying_it() -> None:
    ctx = Mock(spec=BrowserContext)
    response = Mock(spec=APIResponse, status=307, headers={"location": "/other"})
    ctx.request.fetch = AsyncMock(return_value=response)
    net = Net(ctx, CFG)
    assert await net.request("POST", f"{APP}/items") is response
    ctx.request.fetch.assert_awaited_once()
    assert net.calls[-1].status == 307


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["/next", "/admin/wipe", "https://other.example.com/items"])
async def test_page_write_redirects_are_checked_before_replay(destination: str) -> None:
    net = Net(Mock(), CFG)
    req = Mock(spec=Request, method="POST", url=f"{APP}/items", post_data_buffer=b"{}", headers={})
    req.frame.page.url = APP
    route = Mock(spec=Route)
    redirect = Mock(spec=APIResponse, status=307, headers={"location": destination})
    success = Mock(spec=APIResponse, status=201, headers={})
    route.fetch.side_effect = [redirect, success]
    await net._route(route, req)
    redirect.dispose.assert_awaited_once()
    if destination == "/next":
        assert route.fetch.await_args.kwargs["url"] == f"{APP}/next"
        route.fulfill.assert_awaited_once_with(response=success)
        success.dispose.assert_awaited_once()
    else:
        route.fetch.assert_awaited_once()
        route.abort.assert_awaited_once_with("blockedbyclient")
        assert net.blocked(req)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, 429, "timeout"])
async def test_monitor_reports_real_failures_only(
    conn: sqlite3.Connection, tmp_path: Path, fault: netlayer.FaultKind | None
) -> None:
    ctx = Mock(spec=BrowserContext)
    net = await install(ctx, CFG, StoreSink(conn))
    recorder = Mock(spec=Recorder)
    recorder.flush.return_value = ()
    monitor = attach(Lease("test", ctx, net, recorder), conn, CAS(tmp_path / "cas"))
    listeners = dict(c.args for c in ctx.on.call_args_list)
    with db.write(conn):
        ensure_page(conn, "/items")
    req = Mock(
        spec=Request,
        method="GET",
        url=f"{API}/items",
        post_data_buffer=None,
        headers={},
        resource_type="fetch",
        failure="net::ERR_TIMED_OUT",
    )
    req.frame.page.url = f"{APP}/items"
    route = Mock(spec=Route)
    if fault:
        net.arm_fault("GET /items", fault)
    else:
        route.fetch.side_effect = PlaywrightError("connection lost")
    net._on_request(req)
    listeners["request"](req)
    await net._route(route, req)
    if fault == 429:
        assert route.fulfill.await_args.kwargs["status"] == 429
        net._on_response(Mock(request=req, url=req.url, status=429, headers={}))
        listeners["requestfinished"](req)
    else:
        route.abort.assert_awaited_once_with("timedout" if fault else "failed")
        listeners["requestfailed"](req)
    net._on_done(req)
    hits = await monitor.collect()
    assert [hit.kind for hit in hits] == ([] if fault else [SignalKind.HTTP_ERROR])
    assert net.calls[-1].faulted == bool(fault)
    assert conn.execute("SELECT count(*) FROM api_calls").fetchone()[0] == 1


@pytest.mark.parametrize(
    "host",
    [
        "",
        "beacon.example.com/collect",
        "*.example.com",
        "auth@beacon.example.com",
        "https://beacon.example.com",
        "app.example.com",
        "API.EXAMPLE.COM:8443",
        "signin.example.com",
        "bad host.example.com",
        "bad.example.com:70000",
        "-invalid.example.com",
    ],
)
def test_telemetry_requires_a_reviewed_external_host(host: str) -> None:
    with pytest.raises(ValueError, match="telemetry_hosts"):
        AppConfig(
            staging_hosts=("app.example.com",),
            api_origins=("https://api.example.com:8443",),
            auth_hosts=("signin.example.com",),
            telemetry_hosts=(host,),
        )


def test_telemetry_must_exclude_learned_and_policy_sign_in_hosts() -> None:
    with pytest.raises(ValueError, match="telemetry_hosts"):
        parse_config(
            '[app]\nstaging_hosts=["app.example.com"]\nbase_url="https://app.example.com"\n'
            'telemetry_hosts=["beacon.example.com"]\n[auth]\norigins=["https://beacon.example.com"]'
        )
    ws = parse_config('[app]\nbase_url="https://app.staging.example.com"\ntelemetry_hosts=["beacon.example.com"]')
    with pytest.raises(ValueError, match="telemetry_hosts"):
        netlayer.net_config(ws, POLICY, learned=["BEACON.example.com:443"])
    with pytest.raises(ValueError, match="telemetry_hosts"):
        netlayer.net_config(ws, msgspec.structs.replace(POLICY, auth_hosts=("beacon.example.com",)))


@pytest.mark.asyncio
async def test_information_is_counted_by_run_without_allowing_requests(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cas = CAS(tmp_path / "cas")
    ws = parse_config('[app]\nbase_url="https://app.staging.example.com"\ntelemetry_hosts=["beacon.example.com"]')
    cfg = netlayer.net_config(ws, POLICY)
    first, second = [runs.create(conn, mode=RunMode.EXPLORE).run_id for _ in range(2)]
    reviewed = "https://beacon.example.com"
    for rid in (first, second):
        sink = StoreSink(conn, run_id=rid if rid == first else None)
        net = Net(Mock(), cfg, sink)
        mon = attach(Mock(network=net, recorder=Mock(flush=AsyncMock(return_value=()))), conn, cas, run_id=rid)
        for url, nav, info in [
            (reviewed + "/collect", False, True),
            (reviewed + "/collect", False, True),
            (reviewed + "/collect", True, False),
            (reviewed + "/api/commands/admin", False, False),
            (reviewed + "/login", False, False),
            (reviewed + "/graphql", False, False),
            (reviewed + ".other.example.com/collect", False, False),
        ]:
            route = AsyncMock()
            req = Mock(method="POST", url=url, resource_type="fetch", post_data_buffer=b"{}")
            if url.endswith("/graphql"):
                req.post_data_buffer = b'{"operationName":"Login"}'
            req.is_navigation_request.return_value = nav
            req.frame.page.url = APP + "/items"
            await net._handle(route, req)
            route.abort.assert_awaited_once_with("blockedbyclient")
            route.continue_.assert_not_awaited()
            route.fetch.assert_not_awaited()
            (block,) = net.drain_blocks()
            assert block.telemetry is info
            if info:
                login = Net(Mock(), msgspec.structs.replace(cfg, learn=True))
                assert not login._excused(block, _request(url, APP, navigation=True))
                assert not login.learned
        warning = "Permissions policy violation: unload is not allowed in this document."
        mon.observe_console(APP + "/items", kind="warning", text=warning)
        if rid == first:
            mon.observe_console(APP + "/items", kind="error", text="[Violation] " + warning)
            mon.observe_console(APP + "/items", kind="error", text="[Report Only] " + warning)
            mon.observe_console(APP + "/items", kind="error", text=warning + " Save failed")
        hits = await mon.collect()
        assert [h.message for h in hits] == ([warning + " Save failed"] if rid == first else [])
        await mon.settle()
        assert len(events.of_type(conn, "net.blocked", run_id=rid)) == (7 if rid == first else 0)
    assert events.information(conn, first) == {"telemetry": 2, "unload": 3}
    assert events.information(conn, second) == {"telemetry": 2, "unload": 1}
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1
    for text in [view.status(summary.status(conn, first)), view.report_md(summary.report_data(conn, first))]:
        assert "2 blocked telemetry requests" in text and "3 unload policy warnings" in text
