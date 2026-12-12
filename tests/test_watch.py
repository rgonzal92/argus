"""integrations/watch.py: what a lease learns from first-party JSON, on plain values."""

import asyncio
from types import SimpleNamespace
from typing import cast

from playwright.async_api import StorageState

from argus.core.enums import PrepassResult, SignalKind
from argus.core.models import PageOutcome, PageTask
from argus.integrations import runtime
from argus.integrations.auth import Auth
from argus.integrations.runtime import BrowserRuntime
from argus.integrations.watch import Watch, claims, identity, paths, records, traits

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
    w.saw("PUT", "/api/units/u1", "PUT /api/units/:id", True, {"limit": 120}, {"ok": True})
    w.saw("PUT", "/api/zones/u1", "PUT /api/zones/:id", True, {"name": "Z", "area": 3}, {})  # same id, another kind
    (hit,) = w.saw("GET", "/api/units/:id", "GET /api/units/:id", False, None, {"id": "u1", "name": "A", "limit": 100})
    assert hit[1] == "PUT /api/units/:id: limit"


def test_identity_reads_objects_and_a_jwt_payload_and_never_a_list_or_an_opaque_token() -> None:
    me = {
        "user": {"organizationId": "north", "roles": ["admin", 3]},
        "organizations": [{"tenantId": "south"}],
        "tid": 7,
    }
    assert identity(me) == ({"north", "7"}, {"admin"})
    assert identity({"role": "viewer", "orgName": "x", "tenant": None}) == (set(), {"viewer"})
    assert claims("Bearer e30.eyJ0aWQiOiAibm9ydGgifQ.sig") == {"tid": "north"}
    assert claims("Bearer opaque") == {} and claims("a.b.c") == {} and identity([{"tid": "x"}]) == (set(), set())


def test_a_2xx_reply_without_a_required_field_is_schema_drift() -> None:
    w = Watch(lambda method, path: ["id", "name"] if (method, path) == ("GET", "/api/items/:id") else [])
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
    task = PageTask(run_id="r1", page_id=1, route="/units", build="a", persona="admin")

    def run(alive: bool, *outcomes: PageOutcome) -> tuple[PageOutcome, list[str], dict[str, StorageState | None]]:
        rt, left, asked = object.__new__(BrowserRuntime), list(outcomes), list[str]()

        async def check(_task: PageTask) -> PageOutcome:
            return left.pop(0)

        async def refresh(persona: str) -> bool:
            asked.append(persona)
            return alive

        rt._page_check = check  # type: ignore[method-assign, assignment]
        rt.auth = cast(Auth, SimpleNamespace(refresh=refresh, signed_personas=lambda: ["admin"]))

        async def go() -> tuple[PageOutcome, dict[str, StorageState | None]]:
            with rt.cached_states({"admin": None}):
                return await rt.page_check(task), runtime._PREPASS_STATES.get()[1]  # type: ignore[index]

        outcome, cached = asyncio.run(go())
        assert not left
        return outcome, asked, cached

    clean = PageOutcome(PrepassResult.CLEAN)
    assert run(True, clean)[:2] == (clean, [])  # a signed-in page asks for nothing
    outcome, asked, cached = run(True, expired, clean)
    assert outcome == clean and asked == ["admin"] and "admin" not in cached  # the stale state is read again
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
