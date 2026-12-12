"""integrations/watch.py: what a lease learns from first-party JSON, on plain values."""

from argus.core.enums import SignalKind
from argus.integrations.watch import Watch, records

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
    got = dict(records({"data": {"adminAlertRules": RULES, "viewer": {"id": 7, "tags": ["a"], "name": None}}}))
    assert got["r1"] == {"name": "High drift", "threshold": 5, "enabled": True}
    assert got["7"] == {"name": None} and "data" not in got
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
