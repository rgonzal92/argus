"""The synthetic twin: its served app and its parse-only source must describe the same app (the pin),
sign-in must work across its three origins, every planted defect must be reachable over HTTP, and the
Jira and Grafana stand-ins must behave as argus will expect them to."""

import http.cookiejar
import json
import os
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from argus.codemap import sync
from argus.core import observability, traceparent
from argus.core.config import parse_config
from argus.store import db
from conftest import ROOT
from synthetic_twin.app.server import GRAPHQL_OPERATIONS, REST_ENDPOINTS, ROUTES, Twin, route_of, running
from synthetic_twin.grafana_stub import query_loki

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
    assert route_of("/catalog/items/7/settings") == "/catalog/items/:itemId/settings"
    assert route_of("/members/3/") == "/members/:memberId"
    assert route_of("/nope") is None


# ---------------------------------------------------------------- the served app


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
        status, page = self.get(f"{twin.origin('app')}/catalog")
        assert status == 200 and "Sign in as" in page
        ret = page.split('name="return" value="')[1].split('"')[0].replace("&amp;", "&")
        form = urllib.parse.urlencode({"persona": persona, "return": ret}).encode()
        with self.opener.open(urllib.request.Request(f"{twin.origin('login')}/login", data=form), timeout=5) as r:
            assert r.status == 200 and "Toolshed" in r.read().decode()

    def gql(
        self, twin: Twin, op: str, variables: dict[str, object], trace: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        headers = {"traceparent": trace} if trace else {}
        status, text = self.send(
            f"{twin.origin('app')}/graphql", "POST", {"operationName": op, "variables": variables}, **headers
        )
        return status, json.loads(text)

    def rest(self, twin: Twin, method: str, path: str) -> int:
        self.get(f"{twin.origin('members')}/modules/members/members")  # opens a session on that origin via SSO
        _, token = self.get(f"{twin.origin('members')}/api/token")
        status, _ = self.send(
            f"{twin.origin('members')}{path}", method, Authorization=f"Bearer {json.loads(token)['token']}"
        )
        return status


@pytest.fixture(scope="module")
def twin() -> Iterator[Twin]:
    with running("a") as t:
        yield t


@pytest.fixture(scope="module")
def admin(twin: Twin) -> Browser:
    b = Browser()
    b.sign_in(twin, "admin")
    return b


@pytest.fixture(scope="module")
def readonly(twin: Twin) -> Browser:
    b = Browser()
    b.sign_in(twin, "readonly")
    return b


def test_every_route_is_served(twin: Twin, admin: Browser) -> None:
    for route in ROUTES:
        path = route.replace(":itemId", "1").replace(":memberId", "1")
        status, page = admin.get(f"{twin.origin('app')}{path}")
        assert status == 200, route
        if route != "/":
            module = "members" if path.startswith("/members") else "catalog"
            origin = twin.origin("members") if module == "members" else ""
            assert f'src="{origin}/modules/{module}{path}"' in page


def test_each_origin_keeps_its_own_session(twin: Twin, admin: Browser) -> None:
    status, _ = admin.get(f"{twin.origin('members')}/modules/members/members")
    assert status == 200  # signed in to the second origin through single sign-on, no second login
    names = {c.name for c in admin.jar}
    assert {"idp_sid", "app_sid", "members_sid"} <= names


def test_anonymous_calls_are_refused(twin: Twin) -> None:
    anon = Browser()
    assert anon.gql(twin, "CatalogItems", {})[0] == 401
    assert anon.send(f"{twin.origin('members')}/api/members", "GET")[0] == 401


def test_tenants_have_their_own_data(twin: Twin, admin: Browser) -> None:
    north = admin.gql(twin, "CatalogItems", {"branch": "north"})[1]["data"]["items"]
    south = admin.gql(twin, "CatalogItems", {"branch": "south"})[1]["data"]["items"]
    assert north[0]["name"].startswith("North") and south[0]["name"].startswith("South")


def test_defect_nan_badge(twin: Twin, admin: Browser) -> None:
    stats = admin.gql(twin, "DashboardStats", {})[1]["data"]["stats"]
    assert stats["overdue"] is None and "returned" not in stats  # the page computes NaN from these
    _, page = admin.get(f"{twin.origin('app')}/modules/catalog/dashboard")
    assert "hydration mismatch" in page and "wide-report" in page


def test_defect_double_submit_books_twice(twin: Twin, admin: Browser) -> None:
    before = len(twin.reservations)
    for _ in range(2):
        admin.gql(twin, "ReserveItem", {"input": {"itemId": "1", "days": 7}})
    assert len(twin.reservations) == before + 2


def test_defect_boundary_value_accepted(twin: Twin, admin: Browser, readonly: Browser) -> None:
    ok = admin.gql(twin, "UpdateLoanLimits", {"input": {"itemId": "1", "maxLoans": 11, "loanDays": 14}})[1]
    assert ok["data"]["updateLoanLimits"]["maxLoans"] == 11  # the source validator allows at most 10
    bad = admin.gql(twin, "UpdateLoanLimits", {"input": {"itemId": "1", "maxLoans": 100, "loanDays": 14}})[1]
    assert bad["errors"][0]["extensions"]["code"] == "BAD_USER_INPUT"
    assert readonly.gql(twin, "UpdateLoanLimits", {"input": {"itemId": "1", "maxLoans": 3}})[0] == 403


def test_only_admin_creates_and_deletes_items(twin: Twin, admin: Browser, readonly: Browser) -> None:
    status, body = admin.gql(twin, "CreateItem", {"branch": "south", "input": {"name": "Seeded drill"}})
    item = body["data"]["createItem"]
    assert status == 200 and item["name"] == "Seeded drill" and item["maxLoans"] == 5
    assert admin.gql(twin, "CatalogItem", {"branch": "south", "id": item["id"]})[1]["data"]["item"] == item
    assert readonly.gql(twin, "CreateItem", {"input": {"name": "x"}})[0] == 403
    assert readonly.gql(twin, "DeleteItem", {"branch": "south", "id": item["id"]})[0] == 403
    assert admin.gql(twin, "DeleteItem", {"branch": "south", "id": item["id"]})[1]["data"]["deleteItem"] is True
    assert admin.gql(twin, "DeleteItem", {"branch": "south", "id": item["id"]})[1]["data"]["deleteItem"] is False


def test_defect_readonly_can_delete_a_member(twin: Twin, readonly: Browser) -> None:
    assert readonly.rest(twin, "POST", "/api/members") == 403  # creating is guarded...
    assert readonly.rest(twin, "DELETE", "/api/members/3") == 204  # ...deleting is not


def test_defect_async_failure_reaches_the_logs_with_the_trace_id(twin: Twin, admin: Browser) -> None:
    tp = traceparent.new()
    t0 = time.time_ns() // 1_000_000
    status, body = admin.gql(twin, "RequestRepair", {"input": {"itemId": "2", "note": "x"}}, tp.header())
    assert status == 200 and body["data"]["requestRepair"]["accepted"] is True
    plan = observability.logs_for_trace("service_name", "toolshed-lending", tp.trace_id, at_ms=t0)
    deadline = time.monotonic() + 3
    while not (lines := query_loki(twin.logs, plan.logql, plan.start_ms, plan.end_ms, plan.limit)):
        assert time.monotonic() < deadline, "the background failure was never logged"
        time.sleep(0.05)
    assert "ERROR repair job failed" in lines[0]
    sweep, _ = observability.sweep(
        "service_name", ["toolshed-gateway", "toolshed-lending"], [(tp.trace_id, t0, t0)], t0 + 60_000
    )
    assert any(query_loki(twin.logs, q.logql, q.start_ms, q.end_ms, q.limit) for q in sweep)


def test_build_b_renames_a_test_id(twin: Twin, admin: Browser) -> None:
    _, page_a = admin.get(f"{twin.origin('app')}/modules/catalog/catalog/items/1")
    with running("b") as twin_b:
        b = Browser()
        b.sign_in(twin_b, "admin")
        _, page_b = b.get(f"{twin_b.origin('app')}/modules/catalog/catalog/items/1")
        assert json.loads(b.get(f"{twin_b.origin('app')}/version")[1]) == {"build": "b"}
    assert 'data-testid="reserve-btn"' in page_a and 'data-testid="reserve-button"' in page_b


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
