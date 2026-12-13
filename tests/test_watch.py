"""integrations/watch.py: what a lease learns from first-party JSON, on plain values."""

import asyncio
import contextlib
import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from playwright.async_api import StorageState

from argus.core.enums import PrepassResult, SignalKind
from argus.core.models import EnvReport, PageOutcome, PageTask
from argus.integrations import monitors, runtime
from argus.integrations.auth import Auth
from argus.integrations.monitors import Monitor
from argus.integrations.netlayer import Shape
from argus.integrations.runtime import BrowserRuntime
from argus.integrations.watch import Watch, claims, paths, records, tenants, traits
from argus.store import db, route_values
from argus.store.pages import ensure_page

RULES = [
    {"id": "r1", "name": "High drift", "threshold": 5, "enabled": True, "notify": ["ops"]},
    {"id": "r2", "name": "Offline", "threshold": 30, "enabled": False, "notify": []},
]
READ = ("POST", "/graphql", "POST /graphql AdminAlertRules", False)
SAVE = ("POST", "/graphql", "POST /graphql SaveAdminAlertRules", True)


def _sent(threshold: int) -> dict[str, object]:
    rules = [dict(RULES[0], threshold=threshold), RULES[1]]
    return {"operationName": "SaveAdminAlertRules", "variables": {"organizationId": "o1", "rules": rules}}


def test_records_are_found_at_any_depth_with_their_flat_scalars() -> None:
    found = list(records({"data": {"adminAlertRules": RULES, "viewer": {"id": 7, "tags": ["a"], "name": None}}}))
    got = {rid: (fields, under) for rid, fields, under in found}
    assert got["r1"] == ({"name": "High drift", "threshold": 5, "enabled": True}, "adminAlertRules")
    assert got["7"] == ({"name": None}, "viewer") and "data" not in got
    assert list(records({"id": True, "x": [{"id": 1.5}]})) == []


def test_a_write_that_a_later_read_does_not_show_is_a_silent_write() -> None:
    w = Watch()
    assert w.saw(*READ, None, {"data": {"adminAlertRules": RULES}}) == []
    assert w.saw(*SAVE, _sent(9), {"data": {"saveAdminAlertRules": {"ok": True}}}) == []
    names = [{"id": r["id"], "name": r["name"]} for r in RULES]  # a list that does not show the saved field
    assert w.saw(*READ, None, {"data": {"adminAlertRules": names}}) == []  # tells nothing: the check still waits
    (hit,) = w.saw(*READ, None, {"data": {"adminAlertRules": RULES}})
    assert hit[0] is SignalKind.SILENT_WRITE and hit[1] == "POST /graphql SaveAdminAlertRules: threshold"
    assert w.saw(*READ, None, {"data": {"adminAlertRules": RULES}}) == []  # reported once


def test_a_save_that_changed_nothing_or_that_was_saved_raises_nothing() -> None:
    w = Watch()
    w.saw(*READ, None, {"data": {"adminAlertRules": RULES}})
    w.saw(*SAVE, _sent(5), {"data": {"saveAdminAlertRules": {"ok": True}}})  # the same values
    assert w.saw(*READ, None, {"data": {"adminAlertRules": RULES}}) == []
    w.saw(*SAVE, _sent(9), {})
    saved = [dict(RULES[0], threshold=9), RULES[1]]
    assert w.saw(*READ, None, {"data": {"adminAlertRules": saved}}) == []


def test_a_rest_body_without_an_id_is_the_record_its_url_ends_on_and_another_kind_is_not_it() -> None:
    w = Watch()
    w.saw("GET", "/api/units/:id", "GET /api/units/:id", False, None, {"id": "u1", "name": "A", "limit": 100})
    w.saw(
        "PUT", "/api/units/:id", "PUT /api/units/:id", True, {"limit": 120}, {"ok": True}, request_path="/api/units/u1"
    )
    w.saw("PUT", "/api/zones/u1", "PUT /api/zones/:id", True, {"name": "Z", "area": 3}, {})  # same id, another kind
    (hit,) = w.saw("GET", "/api/units/:id", "GET /api/units/:id", False, None, {"id": "u1", "name": "A", "limit": 100})
    assert hit[1] == "PUT /api/units/:id: limit"


def test_tenants_reads_objects_and_a_jwt_payload_and_never_a_list_or_an_opaque_token() -> None:
    me = {
        "user": {"organizationId": "north", "roles": ["admin", 3]},
        "organizations": [{"tenantId": "south"}],
        "tid": 7,
    }
    assert tenants(me) == {"north", "7"}
    assert tenants({"role": "viewer", "orgName": "x", "tenant": None}) == set()
    assert claims("Bearer e30.eyJ0aWQiOiAibm9ydGgifQ.sig") == {"tid": "north"}
    assert claims("Bearer opaque") == {} and claims("a.b.c") == {} and tenants([{"tid": "x"}]) == set()


def test_a_2xx_reply_without_a_required_field_is_schema_drift() -> None:
    w = Watch(lambda method, path, status: ["id", "name"] if (method, path) == ("GET", "/api/items/:id") else [])
    hits = w.saw("GET", "/api/items/:id", "GET /api/items/:id", False, None, {"id": 1, "name": None})
    assert hits == [
        (
            SignalKind.SCHEMA_DRIFT,
            "GET /api/items/:id: no name",
            "GET /api/items/:id answered 2xx without the required field name",
        )
    ]
    assert w.saw("GET", "/api/other", "GET /api/other", False, None, [1]) == []


def test_a_page_on_a_sign_in_screen_is_checked_once_more_only_after_a_refresh_that_worked() -> None:
    expired = PageOutcome(PrepassResult.ERROR, error="sign-in expired", auth_expired=True)
    task = PageTask(
        run_id="r1",
        page_id=1,
        route="/units",
        build="a",
    )

    def run(alive: bool, *outcomes: PageOutcome) -> tuple[PageOutcome, list[str], list[StorageState] | None]:
        rt, left, asked = object.__new__(BrowserRuntime), list(outcomes), list[str]()

        async def check(_task: PageTask) -> PageOutcome:
            return left.pop(0)

        async def refresh() -> bool:
            asked.append("admin")
            return alive

        rt._page_check = check  # type: ignore[method-assign, assignment]
        rt.auth = cast(Auth, SimpleNamespace(refresh=refresh))

        async def go() -> tuple[PageOutcome, list[StorageState] | None]:
            with rt.cached_states({"cookies": [], "origins": []}):
                return await rt.page_check(task), runtime._PREPASS_STATES.get()

        outcome, cached = asyncio.run(go())
        assert not left
        return outcome, asked, cached

    clean = PageOutcome(PrepassResult.CLEAN)
    assert run(True, clean)[:2] == (clean, [])  # a signed-in page asks for nothing
    outcome, asked, cached = run(True, expired, clean)
    assert outcome == clean and asked == ["admin"] and cached == []  # the stale state is read again
    assert run(True, expired, expired)[:2] == (expired, ["admin"])  # one refresh, one more check, never a loop
    assert run(False, expired)[:2] == (expired, ["admin"])  # the refresh failed: the engine holds


def test_paths_fill_a_single_name_route_from_a_named_field_or_the_records_of_the_segment_before_it() -> None:
    routes = ["/devices/units/:id", "/zones/:zoneId/edit", "/a/:x/b/:y", "/plain", "/alert-rules/:id", "/files/:id"]
    doc = {
        "data": {
            "units": [{"id": "u-7", "name": "A"}, {"id": "u-8"}],
            "zone_id": 12,
            "alertRules": {"id": "r1"},
            "files": 3,  # a count, not a record
            "id": "never-used",
        }
    }
    assert paths(routes, doc) == {
        "/devices/units/:id": "/devices/units/u-7",
        "/zones/:zoneId/edit": "/zones/12/edit",
        "/alert-rules/:id": "/alert-rules/r1",
    }
    assert paths(["/units/:id"], {"units": [{"id": "a/b"}]}) == {}  # not one plain segment
    assert paths(["/admin/users/:userId"], {"data": {"adminUsers": [{"id": "u1"}]}}) == {
        "/admin/users/:userId": "/admin/users/u1"
    }
    assert paths(["/people/:userId", "/:id"], {"user": {"id": "u2"}}) == {"/people/:userId": "/people/u2"}
    assert paths(["/units/:id"], {"units": []}) == {} and paths(["/units/:id"], [1]) == {}


def test_only_booleans_and_short_one_word_values_are_kept_of_a_record_and_never_a_name_or_a_secret() -> None:
    kept = traits({"name": "Ada", "userName": "ada", "enabled": False, "mode": "Manual", "note": "two words"})
    assert kept == {"enabled": False, "mode": "Manual"}
    assert traits({"count": 3, "apiToken": "abc", "status": "x" * 30}) == {}
    w = Watch()
    w.saw(*READ, None, {"data": {"adminAlertRules": RULES, "viewer": {"id": 7, "name": "Ada"}}})
    assert w.seen == {("adminAlertRules", "r1"): {"enabled": True}, ("adminAlertRules", "r2"): {"enabled": False}}


# ---------------------------------------------------------------- the Monitor's feed, on fakes (CI has no browser)


def _fake_monitor(conn: sqlite3.Connection, shape: Shape) -> tuple[Monitor, list[tuple[SignalKind, str]], list[Any]]:
    mon, hits, queued = object.__new__(Monitor), list[tuple[SignalKind, str]](), list[Any]()
    mon.watch, mon._unset, mon._tasks = Watch(), route_values.unset(conn), set()
    mon.writes = cast(Any, SimpleNamespace(put=queued.append))
    net = SimpleNamespace(faulted=lambda _r: False, shape=lambda _r: shape)
    mon.lease = cast(Any, SimpleNamespace(network=net))
    mon._hit = lambda _page, kind, key, _message, frame_url="": hits.append((kind, key))  # type: ignore[method-assign, assignment]
    return mon, hits, queued


def _response(body: bytes, sent: object = None, ctype: str = "application/json", status: int = 200) -> Any:
    async def read() -> bytes:
        return body

    request = SimpleNamespace(
        url="https://app.example.com/graphql",
        resource_type="fetch",
        post_data="x" if sent is not None else None,
        post_data_json=sent,
    )
    return SimpleNamespace(request=request, body=read, headers={"content-type": ctype}, status=status)


def _shape(operation: str, write: bool, path: str = "/graphql") -> Shape:
    return Shape(
        method="POST" if operation else "GET",
        path_pattern=path,
        operation=operation,
        is_write=write,
        auth=False,
        first_party=True,
        sensitive=write,
        staging=True,
    )


def test_the_monitor_feeds_each_json_reply_once_and_queues_what_it_learns(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "argus.db")
    with db.write(conn):
        ensure_page(conn, "/admin/alert-rules/:ruleId")
    read, save = _shape("AdminAlertRules", False), _shape("SaveAdminAlertRules", True)
    listed = json.dumps({"data": {"adminAlertRules": RULES}}).encode()

    async def go() -> tuple[list[tuple[SignalKind, str]], list[Any]]:
        mon, hits, queued = _fake_monitor(conn, read)
        await mon._learn_rest(_response(listed), read)
        await mon._learn_rest(_response(b'{"data": {"saveAdminAlertRules": {"ok": true}}}', _sent(9)), save)
        await mon._check_graphql(_response(listed), read, True)  # the GraphQL path hands its body on
        await mon._learn_rest(_response(b"x" * (monitors.JSON_CAP + 1)), read)  # over the cap: not parsed
        await mon._learn_rest(_response(b"<html>"), read)  # no JSON after all
        mon._on_response(_response(b"[]"))  # GraphQL: checked, then learned from
        mon.lease.network.shape = lambda _r: _shape("", False, "/api/units")  # type: ignore[method-assign, assignment]
        mon._on_response(_response(b'[{"id": "u1", "mode": "Auto"}]'))  # a plain REST reply
        await asyncio.gather(*mon._tasks)
        return hits, queued

    hits, queued = asyncio.run(go())
    assert hits == [(SignalKind.SILENT_WRITE, "POST /graphql SaveAdminAlertRules: threshold")]
    with db.write(conn):
        for write in queued:
            write(conn)
    assert route_values.learned(conn)["/admin/alert-rules/:ruleId"][:2] == ("/admin/alert-rules/r1", "api")
    kinds = [tuple(r) for r in conn.execute("SELECT kind, remote_id FROM observed_entities ORDER BY 1, 2")]
    assert kinds == [("adminAlertRules", "r1"), ("adminAlertRules", "r2"), ("units", "u1")]
    conn.close()


def test_an_env_check_sent_to_sign_in_is_asked_again_after_a_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    out = EnvReport(
        build=None, healthy=False, detail="https://app.staging.example.com/health: HTTP 302", signed_out=True
    )
    fine, reports, leased = EnvReport(build="b1", healthy=True), list[EnvReport](), list[str]()

    async def env_via(*_a: object) -> EnvReport:
        return reports.pop(0)

    @contextlib.asynccontextmanager
    async def fresh() -> AsyncIterator[None]:
        leased.append("admin")
        yield None

    async def refresh() -> bool:
        return True

    monkeypatch.setattr(runtime, "env_via", env_via)
    rt = object.__new__(BrowserRuntime)
    rt.fresh = fresh  # type: ignore[method-assign, assignment]
    rt.auth = cast(Auth, SimpleNamespace(refresh=refresh))
    rt._settings = cast(Any, SimpleNamespace(config=SimpleNamespace(env=None)))
    reports[:] = [out, fine]
    assert asyncio.run(rt.env_check("https://app.staging.example.com")) == fine and leased == ["admin", "admin"]
    reports[:] = [fine]
    assert asyncio.run(rt.env_check("https://app.staging.example.com")) == fine and leased[2:] == ["admin"]


def test_a_refresh_is_one_keep_alive_tick_and_says_whether_the_session_lives() -> None:
    auth, ticked = object.__new__(Auth), list[str]()

    async def tick() -> bool:
        ticked.append("tick")
        return len(ticked) == 1

    auth._refreshing, auth._keep_alive = asyncio.Lock(), tick  # type: ignore[method-assign]

    async def go() -> list[bool]:
        return [await auth.refresh(), await auth.refresh()]

    assert asyncio.run(go()) == [True, False] and ticked == ["tick", "tick"]


@pytest.mark.asyncio
async def test_response_work_is_bounded(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _shape("List", False)
    mon, _, _ = _fake_monitor(conn, shape)
    loads = json.loads
    calls = []

    def decode(body: bytes) -> Any:
        calls.append(body)
        return loads(body)

    monkeypatch.setattr(json, "loads", decode)
    body = b'{"data": {"items":[]}}'
    await mon._check_graphql(_response(body), shape, True)
    assert calls == [body]
    response = _response(body)
    response.headers["content-length"] = str(monitors.JSON_CAP + 1)
    read = response.body

    async def forbidden() -> bytes:
        raise AssertionError("oversized response read")

    response.body = forbidden
    await mon._learn_rest(response, shape)
    response.headers["content-encoding"] = "gzip"
    response.body = read
    await mon._learn_rest(response, shape)
    assert calls == [body, body]
