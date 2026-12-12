"""The synthetic twin (Atlas Ops): its served app and its source repos must describe the same app (the pin), sign-in
must work across its origins, every planted defect must be reachable (over HTTP, or in a browser where the page
itself is the defect), and the Jira and Grafana stand-ins must behave as argus will expect them to."""

import asyncio
import html
import http.cookiejar
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Route

from argus.codemap import sync
from argus.core import observability, traceparent
from argus.core.config import parse_config
from argus.integrations.browser_pool import Lease
from argus.store import db
from conftest import ROOT
from synthetic_twin.app.server import (
    GRAPHQL_OPERATIONS,
    LIVE_UNIT,
    PASSWORDS,
    REST_ENDPOINTS,
    ROUTES,
    SERVICES,
    Twin,
    route_of,
    running,
)
from synthetic_twin.grafana_stub import query_loki
from twin_browser import _DOCUMENTS, BROWSER, app_url, build_twin_ws, main_frame

TWIN = ROOT / "tests" / "synthetic_twin"
CONFIG = parse_config((TWIN / "config.toml").read_text())


# ---------------------------------------------------------------- the pin


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> sqlite3.Connection:
    conn = db.connect(tmp_path_factory.mktemp("pin") / "argus.db")
    sync.sync(conn, CONFIG.source_repos, TWIN, CONFIG.codemap.names)
    return conn


def test_served_routes_match_the_source(source: sqlite3.Connection) -> None:
    assert {r[0] for r in source.execute("SELECT route_pattern FROM pages")} == set(ROUTES)


def test_served_operations_match_the_source(source: sqlite3.Connection) -> None:
    ops = {r[0] for r in source.execute("SELECT name FROM code_nodes WHERE kind = 'operation' AND repo_id = 'web'")}
    assert ops == set(GRAPHQL_OPERATIONS)
    rest = {r[0] for r in source.execute("SELECT name FROM code_nodes WHERE kind = 'api_client' AND repo_id = 'web'")}
    assert rest == set(REST_ENDPOINTS)


def test_route_of() -> None:
    assert route_of(f"/devices/units/{LIVE_UNIT}/settings") == "/devices/units/:unitId/:tabId"
    assert route_of("/admin/users/usr-03/") == "/admin/users/:userId"
    assert route_of("/nope") is None


# ---------------------------------------------------------------- the served app over HTTP


class Browser:
    """A cookie-keeping HTTP client: enough to sign in and call the APIs the way the pages do."""

    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def get(self, url: str, **headers: str) -> tuple[int, str]:
        return self._send(urllib.request.Request(url, headers=headers))

    def send(self, url: str, method: str, body: object = None, **headers: str) -> tuple[int, str]:
        data = json.dumps(body).encode() if body is not None else None
        hdrs = {"content-type": "application/json", **headers}
        return self._send(urllib.request.Request(url, data=data, method=method, headers=hdrs))

    def _send(self, req: urllib.request.Request) -> tuple[int, str]:
        try:
            with self.opener.open(req, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def sign_in(self, twin: Twin, persona: str) -> None:
        """Through the sign-in form, as a person would: the shell sends the browser to the login origin."""
        status, page = self.get(f"{twin.origin('app')}/devices/units")
        assert status == 200 and 'data-testid="LoginForm-username-input"' in page
        ret = html.unescape(page.split('name="return" value="')[1].split('"')[0])
        form = {"username": persona, "password": PASSWORDS[persona], "return": ret}
        req = urllib.request.Request(f"{twin.origin('login')}/login", data=urllib.parse.urlencode(form).encode())
        with self.opener.open(req, timeout=5) as r:  # back on the shell, signed in
            assert r.status == 200 and r.url == f"{twin.origin('app')}/devices/units"
            assert "<title>Atlas Ops</title>" in r.read().decode()

    def gql(
        self, twin: Twin, op: str, variables: dict[str, object], trace: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        headers = {"traceparent": trace} if trace else {}
        body = {"operationName": op, "query": _DOCUMENTS[op], "variables": variables}
        status, text = self.send(f"{twin.origin('app')}/graphql", "POST", body, **headers)
        return status, json.loads(text)

    def rest(self, twin: Twin, method: str, path: str) -> int:
        self.get(f"{twin.origin('config_tool')}/config-tool/transfer")  # opens a session on that origin via SSO
        _, token = self.get(f"{twin.origin('config_tool')}/api/token")
        status, _ = self.send(
            f"{twin.origin('config_tool')}{path}", method, Authorization=f"Bearer {json.loads(token)['token']}"
        )
        return status


@pytest.fixture(scope="module")
def served() -> Iterator[Twin]:
    """A twin of this module's own: the tests below change its data."""
    with running("a") as t:
        yield t


@pytest.fixture(scope="module")
def admin_http(served: Twin) -> Browser:
    b = Browser()
    b.sign_in(served, "admin")
    return b


@pytest.fixture(scope="module")
def readonly_http(served: Twin) -> Browser:
    b = Browser()
    b.sign_in(served, "readonly")
    return b


def test_each_origin_keeps_its_own_session(served: Twin, admin_http: Browser) -> None:
    status, page = admin_http.get(f"{served.origin('config_tool')}/config-tool/transfer")
    assert status == 200 and "<title>Atlas Ops Config Tool</title>" in page  # single sign-on: no second login
    names = {c.name for c in admin_http.jar}
    assert {"idp_sid", "app_sid", "config_tool_sid"} <= names


def test_anonymous_calls_are_refused(served: Twin) -> None:
    anon = Browser()
    assert anon.gql(served, "Units", {"organizationId": "org-central"})[0] == 401
    assert anon.send(f"{served.origin('config_tool')}/api/config-transfers", "GET")[0] == 401


def test_tenants_have_their_own_data(served: Twin, admin_http: Browser) -> None:
    central = admin_http.gql(served, "Units", {"organizationId": "org-central"})[1]["data"]["units"]
    utc = admin_http.gql(served, "Units", {"organizationId": "org-utc"})[1]["data"]["units"]
    assert (len(central), len(utc)) == (16, 12)
    assert {u["organizationId"] for u in central} == {"org-central"} and {u["organizationId"] for u in utc} == {
        "org-utc"
    }
    assert LIVE_UNIT in {u["id"] for u in central} and LIVE_UNIT not in {u["id"] for u in utc}


def test_defect_nan_badge_data(served: Twin, admin_http: Browser) -> None:
    stats = admin_http.gql(served, "ZoneReportStats", {"organizationId": "org-central"})[1]["data"]["zoneReportStats"]
    assert stats["faultSensorCount"] is None and "calibratedCount" not in stats  # the page computes NaN from these


def test_defect_double_submit_books_twice(served: Twin, admin_http: Browser) -> None:
    before = len(served.unit_checks)
    for _ in range(2):
        admin_http.gql(served, "CreateUnitCheck", {"input": {"unitId": LIVE_UNIT, "note": "twice"}})
    assert len(served.unit_checks) == before + 2


def test_defect_boundary_value_accepted(served: Twin, admin_http: Browser, readonly_http: Browser) -> None:
    ok = admin_http.gql(served, "UpdateUnitSettings", {"input": {"unitId": LIVE_UNIT, "airflowLimit": 250}})[1]
    assert ok["data"]["updateUnitSettings"]["settings"]["airflowLimit"] == 250  # the validator allows at most 200
    bad = admin_http.gql(served, "UpdateUnitSettings", {"input": {"unitId": LIVE_UNIT, "airflowLimit": 300}})[1]
    assert bad["errors"][0]["extensions"]["code"] == "BAD_USER_INPUT"
    assert (
        readonly_http.gql(served, "UpdateUnitSettings", {"input": {"unitId": LIVE_UNIT, "airflowLimit": 50}})[0] == 403
    )


def test_only_admin_creates_and_deletes_units(served: Twin, admin_http: Browser, readonly_http: Browser) -> None:
    status, body = admin_http.gql(served, "CreateUnit", {"input": {"organizationId": "org-utc", "name": "Seeded coil"}})
    unit = body["data"]["createUnit"]
    assert status == 200 and unit["name"] == "Seeded coil" and unit["organizationId"] == "org-utc"
    detail = admin_http.gql(served, "UnitDetail", {"id": unit["id"]})[1]["data"]["unit"]
    assert {k: detail[k] for k in unit} == unit and detail["settings"]["airflowLimit"] > 0  # the org's settings
    assert readonly_http.gql(served, "CreateUnit", {"input": {"organizationId": "org-utc", "name": "x"}})[0] == 403
    assert readonly_http.gql(served, "DeleteUnit", {"id": unit["id"]})[0] == 403
    assert admin_http.gql(served, "DeleteUnit", {"id": unit["id"]})[1]["data"]["deleteUnit"] is True
    assert admin_http.gql(served, "DeleteUnit", {"id": unit["id"]})[1]["data"]["deleteUnit"] is False


def test_defect_readonly_can_delete_a_config_transfer(served: Twin, readonly_http: Browser) -> None:
    assert readonly_http.rest(served, "POST", "/api/config-transfers") == 403  # creating is guarded...
    assert readonly_http.rest(served, "DELETE", "/api/config-transfers/ct-03") == 204  # ...deleting is not
    assert "ct-03" not in served.config_transfers


def test_defect_async_failure_reaches_the_logs_with_the_trace_id(served: Twin, admin_http: Browser) -> None:
    tp = traceparent.new()
    t0 = time.time_ns() // 1_000_000
    variables: dict[str, object] = {"input": {"unitId": "unit-02", "depth": 1}}
    status, body = admin_http.gql(served, "RunUnitDiagnostics", variables, tp.header())
    assert status == 200 and body["data"]["runUnitDiagnostics"]["accepted"] is True
    plan = observability.logs_for_trace("service_name", "atlas-device-service", tp.trace_id, at_ms=t0)
    deadline = time.monotonic() + 3
    while not (lines := query_loki(served.logs, plan.logql, plan.start_ms, plan.end_ms, plan.limit)):
        assert time.monotonic() < deadline, "the background failure was never logged"
        time.sleep(0.05)
    assert "ERROR diagnostic job failed for unit unit-02: SensorBusTimeoutException" in lines[0]
    sweep, _ = observability.sweep("service_name", list(SERVICES), [(tp.trace_id, t0, t0)], t0 + 60_000)
    assert any(query_loki(served.logs, q.logql, q.start_ms, q.end_ms, q.limit) for q in sweep)


def test_build_b_is_served_on_request() -> None:
    with running("b") as twin_b:
        b = Browser()
        b.sign_in(twin_b, "admin")
        assert json.loads(b.get(f"{twin_b.origin('app')}/version")[1]) == {"build": "b"}
        _, config = b.get(f"{twin_b.origin('main')}/runtime-config.js")
        assert '"build":"b"' in config  # what the pages read their build from


# ---------------------------------------------------------------- the served app in a browser (the session twin)


def _module(path: str) -> str:
    """The module iframe the shell shows a path in (web/libs/module-manager: moduleForPath)."""
    for module in ("config-tool", "analytics"):
        if path == f"/{module}" or path.startswith(f"/{module}/"):
            return module
    return "main"


@BROWSER
async def test_every_route_is_served_through_its_module(twin: Twin, admin: Lease) -> None:
    params = build_twin_ws(twin).app.route_params
    page = await admin.page()
    for route in ROUTES:
        path = re.sub(r":(\w+)", lambda m: str(params[m.group(1)]), route)
        await page.goto(app_url(twin, path))
        if route == "/logout":  # the shell's own page: it asks first
            await page.get_by_test_id("LogoutConfirmPage-confirm-button").wait_for()
            continue
        module = _module(path)
        frame = page.frame_locator(f"#module-{module}")
        await frame.get_by_test_id("PageTitle-title-display").first.wait_for()
        src = await page.locator(f"#module-{module}").get_attribute("src")
        role = module.replace("-", "_")
        assert src == twin.origin(role) + ("/devices/units" if route == "/" else path), route


@BROWSER
async def test_defects_on_the_zone_reports_page(twin: Twin, admin: Lease) -> None:
    page = await admin.page()
    console: list[str] = []
    errors: list[str] = []
    page.on("console", lambda m: console.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"{e.name}: {e.message}"))
    await page.set_viewport_size({"width": 390, "height": 844})
    try:
        await page.goto(app_url(twin, "/zone-reports"))
        frame = main_frame(page)
        badge = frame.get_by_test_id("ZoneReports-drift-badge")
        await badge.wait_for()
        assert await badge.inner_text() == "NaN"
        table = await frame.locator("table.wide-report").bounding_box()
        assert table is not None and table["width"] > 390  # wider than the phone it is shown on
        assert any("hydration mismatch" in c for c in console)
        assert not errors  # the stats call succeeded: no TypeError (that one needs it to fail, below)
    finally:
        await page.set_viewport_size({"width": 1280, "height": 720})


@BROWSER
async def test_defect_a_failed_stats_call_throws_an_uncaught_type_error(twin: Twin, admin: Lease) -> None:
    page = await admin.page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(f"{e.name}: {e.message}"))

    async def fail_stats(route: Route) -> None:
        if (route.request.post_data_json or {}).get("operationName") == "ZoneReportStats":
            await route.fulfill(status=500, json={"errors": [{"message": "stats are down"}]})
        else:
            await route.fallback()

    await page.route("**/graphql", fail_stats)
    try:
        await page.goto(app_url(twin, "/zone-reports"))  # the page crashes: no title to wait for
        async with asyncio.timeout(15):
            while not any(e.startswith("TypeError") for e in errors):
                await asyncio.sleep(0.05)
    finally:
        await page.unroute("**/graphql", fail_stats)


@BROWSER
async def test_build_b_renames_a_test_id(twin: Twin, admin: Lease) -> None:
    page = await admin.page()
    overview = app_url(twin, f"/devices/units/{LIVE_UNIT}/overview")
    await page.goto(overview)
    await main_frame(page).get_by_test_id("UnitOverview-scheduleCheck-button").wait_for()
    twin.build = "b"
    try:
        await page.goto(overview)
        await main_frame(page).get_by_test_id("UnitOverview-scheduleCheckAction-button").wait_for()
        assert await main_frame(page).get_by_test_id("UnitOverview-scheduleCheck-button").count() == 0
    finally:
        twin.build = "a"


# ---------------------------------------------------------------- stand-ins


def test_loki_stand_in_rejects_unsupported_queries() -> None:
    with pytest.raises(ValueError):
        query_loki([], 'sum(rate({a="b"}[1m]))', 0, 1, 1)


def test_fake_acli(tmp_path: Path) -> None:
    (tmp_path / "issues").mkdir()
    (tmp_path / "issues" / "DEMO-7.json").write_text(json.dumps({"key": "DEMO-7", "summary": "Reserve twice"}))
    payload = tmp_path / "bug.json"
    payload.write_text(json.dumps({"summary": "Double booking"}))
    env = {**os.environ, "ACLI_FAKE_DIR": str(tmp_path), "PATH": f"{TWIN / 'bin'}:{os.environ['PATH']}"}

    def acli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["acli", *args], env=env, capture_output=True, text=True, check=False)

    assert json.loads(acli("jira", "workitem", "view", "DEMO-7", "--json").stdout)["key"] == "DEMO-7"
    missing = acli("jira", "workitem", "view", "DEMO-9")
    assert missing.returncode == 1 and "Issue does not exist" in missing.stderr
    found = acli("jira", "workitem", "search", "--jql", "key in (DEMO-7, DEMO-9)")
    assert found.returncode == 0 and [i["key"] for i in json.loads(found.stdout)] == ["DEMO-7"]  # DEMO-9 dropped
    alone = acli("jira", "workitem", "search", "--jql", "key in (DEMO-9)")
    assert (alone.returncode, alone.stdout) == (1, "")
    assert alone.stderr.strip() == (
        "✗ Error: failed to parse JQL query: issue does not exist or you do not have permission to see it"
    )
    assert "DEMO-100 created" in acli("jira", "workitem", "create", "--from-json", str(payload)).stdout
    body = tmp_path / "body.txt"
    body.write_text("Verified")
    assert acli("jira", "workitem", "comment", "create", "--key", "DEMO-7", "--body-file", str(body)).returncode == 0
    old = acli("jira", "workitem", "comment", "--key", "DEMO-7", "--from-json", str(payload))
    assert old.returncode == 1 and "unknown flag: --key" in old.stderr  # `comment` is a group
    assert "--body-file" in acli("jira", "workitem", "comment", "create", "--help").stdout  # the fixture
    writes = [json.loads(line) for line in (tmp_path / "writes.jsonl").read_text().splitlines()]
    assert [(w["payload"], w["body"]) for w in writes] == [({"summary": "Double booking"}, None), (None, "Verified")]
    assert writes[1]["argv"][:4] == ["jira", "workitem", "comment", "create"]
