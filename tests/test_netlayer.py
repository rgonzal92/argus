"""The network layer (spec section 8.4): the pure rules first, then the same rules in a real browser against
the twin: deny-list aborts that name their rule, staging-only writes, sign-in only while signing in, traceparent
added when missing and never replaced, fault injection on first-party API origins, and a flight recorder that
keeps no credential."""

import contextlib
import json
import re
from pathlib import Path

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import StorageState

from argus.core.config import DenyPolicy, GuardPolicy, HttpDeny
from argus.core.models import encode_json
from argus.core.sanitize import MASK
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.netlayer import Blocked, Net, NetConfig, StoreSink, check, classify, graphql_ops, origin_of
from argus.integrations.recorder import Recorder
from argus.store import db
from synthetic_twin.app.server import Twin
from twin_browser import *  # noqa: F403
from twin_browser import BROWSER, DENY_HTTP, DENY_OPERATION, DENY_ROUTE, TwinStore, app_url, members_frame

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


@pytest.mark.parametrize("method", ["post", "Post"])
def test_check_is_case_insensitive_on_method(method: str) -> None:
    block = check(POLICY, method, f"{API}/api/commands/x", None, signing_in=False)
    assert block is not None and block.method == "POST"


# ---------------------------------------------------------------- in the browser, against the twin


async def _settle(net: Net) -> None:
    assert await net.idle(quiet_ms=300, timeout_ms=10_000), "the page never went quiet"


@BROWSER
async def test_each_deny_kind_aborts_in_the_browser_and_names_its_rule(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog"))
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
    assert {r[1] for r in rows[-4:]} == {"/catalog"}
    assert {json.loads(r[0])["rule"] for r in rows[-4:]} == {b.rule for b in blocks}


@BROWSER
async def test_a_login_post_goes_out_only_while_signing_in(pool: Pool, twin: Twin) -> None:
    for signing_in in (False, True):
        ctx, net = await pool.context(signing_in=signing_in)
        try:
            page = await ctx.new_page()
            await page.goto(app_url(twin, "/catalog"))  # not signed in: sent to the sign-in page
            sessions = len(twin.idp_sessions)
            with contextlib.suppress(PlaywrightError):  # the blocked form post fails the navigation
                await page.get_by_test_id("login-readonly").click()
                await page.wait_for_url(re.compile(r"/catalog$"), timeout=5_000)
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
    await page.goto(app_url(twin, "/members"))
    await members_frame(page).get_by_role("link", name="Member 1").wait_for()
    await _settle(admin.network)
    rest = [c for c in admin.network.calls if c.method == "GET" and c.url.endswith("/api/members")]
    assert rest and rest[-1].injected and rest[-1].trace_id and rest[-1].status == 200
    lines = [str(r["line"]) for r in twin.logs]
    assert f"INFO rest GET /api/members trace_id={rest[-1].trace_id}" in lines  # the twin saw argus's header

    await page.goto(app_url(twin, "/catalog"))
    await members_frame(page).get_by_test_id("catalog-list").get_by_role("listitem").first.wait_for()
    await _settle(admin.network)
    gql = [c for c in admin.network.calls if c.operation == "CatalogItems"]
    assert gql and not gql[-1].injected and gql[-1].trace_id
    lines = [str(r["line"]) for r in twin.logs]
    assert f"INFO graphql CatalogItems persona=admin trace_id={gql[-1].trace_id}" in lines  # the page's own id
    assert gql[-1].trace_id in admin.network.trace_ids()


@BROWSER
async def test_direct_requests_reuse_the_bearer_and_capture_correlation_headers(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, "/members"))
    await members_frame(page).get_by_role("link", name="Member 1").wait_for()
    await _settle(admin.network)
    assert admin.network.has_bearer(twin.origin("members"))
    resp = await admin.network.request(
        "GET", twin.origin("members") + "/api/members", headers={"X-Request-Id": "argus-check-1"}
    )
    assert resp.status == 200  # the page's bearer token, kept in memory, was sent
    call = admin.network.calls[-1]
    assert call.correlation.get("x-request-id") == "argus-check-1" and call.injected
    assert f"INFO rest GET /api/members trace_id={call.trace_id}" in [str(r["line"]) for r in twin.logs]
    with pytest.raises(Blocked, match=r"deny\.http"):
        await admin.network.request("POST", app_url(twin, "/api/commands/x"), body=b"{}")


@BROWSER
async def test_calls_are_classified_into_api_calls(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog/items/1/settings"))
    frame = members_frame(page)
    await frame.locator("#maxLoans").fill("5")  # the value it already has
    await frame.get_by_test_id("save-limits").click()
    await frame.get_by_role("status").filter(has_text="Saved").wait_for()
    await page.goto(app_url(twin, "/members"))
    await members_frame(page).get_by_role("link", name="Member 1").wait_for()
    await _settle(admin.network)
    rows = {
        (r["route_pattern"], r["method"], r["path_pattern"], r["operation"]): r
        for r in twin_store.conn.execute("SELECT p.route_pattern, a.* FROM api_calls a JOIN pages p USING (page_id)")
    }
    save = rows[("/catalog/items/:itemId/settings", "POST", "/graphql", "UpdateLoanLimits")]
    assert (save["is_write"], save["sensitive"], save["last_status"]) == (1, 1, 200)
    sample = json.loads(twin_store.cas.get(save["request_cas"]))
    assert sample["method"] == "POST" and "UpdateLoanLimits" in sample["body"]
    listing = rows[("/members", "GET", "/api/members", "")]
    assert (listing["is_write"], listing["sensitive"], listing["request_cas"]) == (0, 0, None)
    assert rows[("/members", "GET", "/api/token", "")]["sensitive"] == 0


@BROWSER
async def test_faults_hit_first_party_api_calls_only(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    fault = admin.network.arm_fault("CatalogItems", 500)
    await page.goto(app_url(twin, "/catalog"))
    await _settle(admin.network)
    assert fault.hits == 1  # the page asks twice (on load and on the shell's branch message); one fails
    assert 500 in [c.status for c in admin.network.calls if c.operation == "CatalogItems"]

    timeout = admin.network.arm_fault("GET /api/members", "timeout")
    await page.goto(app_url(twin, "/members"))
    await _settle(admin.network)
    failed = [c for c in admin.network.calls if c.url.endswith("/api/members")][-1]
    assert timeout.hits == 1 and failed.status is None and failed.error

    everything = admin.network.arm_fault("* /*", 429, times=100)
    resp = await page.goto(app_url(twin, "/dashboard"))
    await _settle(admin.network)
    assert resp is not None and resp.status == 200  # documents are never faulted
    assert [c.status for c in admin.network.calls if c.operation == "DashboardStats"][-1] == 429
    assert everything.hits >= 1
    admin.network.disarm()
    with pytest.raises(ValueError):
        admin.network.arm_fault("CatalogItems", 503)  # type: ignore[arg-type]


@BROWSER
async def test_the_recorder_keeps_no_credential(pool: Pool, twin: Twin, twin_store: TwinStore) -> None:
    ctx, net = await pool.context(signing_in=True)
    try:
        rec = Recorder(net.cfg).attach(ctx)
        page = await ctx.new_page()
        await page.goto(app_url(twin, "/members"))
        await page.get_by_test_id("login-admin").click()
        await members_frame(page).get_by_role("link", name="Member 1").wait_for()
        await _settle(net)
        await page.evaluate("console.log('Authorization: Bearer abcdefghijklmnop')")
        hashes = await rec.flush(twin_store.cas, page, "test flush")
    finally:
        await ctx.close()
    assert len(hashes) == 2 and twin_store.cas.get(hashes[1]).startswith(b"\x89PNG")
    blob = twin_store.cas.get(hashes[0]).decode()
    secrets = [*twin.tokens, *twin.sessions, *twin.idp_sessions]
    assert secrets and not [s for s in secrets if s in blob], "a token or session id reached the recorder"
    assert "abcdefghijklmnop" not in blob and "persona=admin" not in blob  # the sign-in form body
    assert not re.search(r"code=[0-9a-f]{16}", blob)
    entries = json.loads(blob)["entries"]
    for marker in ("/login", "/api/token"):
        hits = [e for e in entries if marker in e["url"]]
        assert hits and all("body" not in e and "headers" not in e for e in hits), marker
    listing = [e for e in entries if e["kind"] == "response" and e["url"].endswith("/api/members")]
    assert listing and "Member 1" in listing[-1]["body"]  # first-party JSON bodies are kept
    requests = [e for e in entries if e["kind"] == "request" and e["url"].endswith("/api/members")]
    assert requests and requests[-1]["headers"]["authorization"] == MASK


@BROWSER
async def test_a_failing_store_does_not_stall_the_page(
    pool: Pool, personas: dict[str, StorageState], twin: Twin, tmp_path: Path
) -> None:
    broken = db.connect(tmp_path / "gone.db")
    broken.close()
    ctx, net = await pool.context(personas["admin"], sink=StoreSink(broken, run_id="run_x"))
    try:
        page = await ctx.new_page()
        await page.goto(app_url(twin, "/catalog"))
        await members_frame(page).get_by_test_id("catalog-list").get_by_role("listitem").first.wait_for()
        await _settle(net)
        assert "ProgrammingError" in net.sink_error
        assert [c.status for c in net.calls if c.operation == "CatalogItems"][-1] == 200
    finally:
        await ctx.close()


@BROWSER
async def test_a_direct_write_never_follows_a_redirect(anon: Lease, twin: Twin) -> None:
    resp = await anon.network.request("POST", app_url(twin, "/catalog"), body=b"{}")  # signed out: sent to sign in
    assert resp.status == 302 and "/authorize" in resp.headers["location"]
