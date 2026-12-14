"""Monitor: what a lease learns from first-party JSON, on plain values."""

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error

import test_cmd_run as cli
import test_env_seed as seeds
import test_leases as queue
from argus.core.config import SeedConfig
from argus.core.enums import PrepassResult, SignalKind
from argus.core.models import EnvReport, PageOutcome, PageTask
from argus.engine import leases
from argus.integrations import monitors, runtime
from argus.integrations.auth import Auth
from argus.integrations.browser_pool import Pool
from argus.integrations.env_seed import claims, tenants
from argus.integrations.monitors import Monitor, Watch, attach, paths, records, traits
from argus.integrations.netlayer import Shape
from argus.integrations.runtime import BrowserRuntime
from argus.integrations.session import Session, SessionError
from argus.store import db, events, route_values, run_pages
from argus.store.cas import CAS
from argus.store.pages import ensure_page
from argus.surface import browser
from argus.surface.context import Args, Ctx, Refused, Usage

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

    clean = PageOutcome(PrepassResult.CLEAN)
    for alive, outcomes in [(True, [clean]), (True, [expired, clean]), (True, [expired, expired]), (False, [expired])]:
        driver = Mock(spec=runtime.RuntimeDriver)
        driver.page_check.side_effect = outcomes
        auth = Mock(spec=runtime.AuthPort)
        auth.refresh.return_value = alive
        rt = BrowserRuntime(Mock(), auth, Mock(), Mock(), Mock(), driver=driver)
        assert asyncio.run(rt.page_check(task)) == outcomes[-1]
        assert driver.page_check.await_count == len(outcomes)
        assert auth.refresh.await_count == driver.invalidate.call_count == int(outcomes[0].auth_expired)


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


def _response(body: bytes, sent: object = None, ctype: str = "application/json", status: int = 200) -> Any:
    async def read() -> bytes:
        return body

    request = SimpleNamespace(
        url="https://app.example.com/graphql",
        frame=Mock(page=Mock(url="https://app.example.com/")),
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

    async def go() -> None:
        mon = Monitor(conn, CAS(tmp_path / "cas"))

        def feed(shape: Shape, body: bytes, sent: Any = None) -> None:
            mon.observe_http(
                "https://app.example.com/",
                method=shape.method,
                status=200,
                resource_type="fetch",
                shape=shape,
                request_path=shape.path_pattern,
                content_type="application/json",
                response_body=body,
                request_body=sent,
            )

        feed(read, listed)
        feed(save, b'{"data":{"saveAdminAlertRules":{"ok":true}}}', _sent(9))
        feed(read, listed)
        rest = _shape("", False, "/api/units")
        feed(rest, b"x" * (monitors.JSON_CAP + 1))
        feed(rest, b"<html>")
        feed(read, b"[]")
        feed(rest, b'[{"id":"u1","mode":"Auto"}]')
        hits = await mon.collect()
        assert [(h.kind, h.sig_key) for h in hits] == [
            (SignalKind.SILENT_WRITE, "POST /graphql SaveAdminAlertRules: threshold")
        ]

    asyncio.run(go())
    assert route_values.learned(conn)["/admin/alert-rules/:ruleId"][:2] == ("/admin/alert-rules/r1", "api")
    kinds = [tuple(r) for r in conn.execute("SELECT kind, remote_id FROM observed_entities ORDER BY 1, 2")]
    assert kinds == [("adminAlertRules", "r1"), ("adminAlertRules", "r2"), ("units", "u1")]
    conn.close()


def test_an_env_check_sent_to_sign_in_is_asked_again_after_a_refresh() -> None:
    out = EnvReport(build=None, healthy=False, signed_out=True)
    fine = EnvReport(build="b1", healthy=True)
    driver = Mock(spec=runtime.RuntimeDriver)
    driver.env_check.side_effect = [out, fine, fine]
    auth = Mock(spec=runtime.AuthPort)
    auth.refresh.return_value = True
    rt = BrowserRuntime(Mock(), auth, Mock(), Mock(), Mock(), driver=driver)
    for _ in range(2):
        assert asyncio.run(rt.env_check("https://example.test")) == fine
    auth.refresh.assert_awaited_once()
    assert driver.env_check.await_count == 3


@pytest.mark.asyncio
async def test_response_work_is_bounded(
    tmp_path: Path, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    shape = _shape("List", False)
    lease = Mock()
    lease.network.shape.return_value = shape
    lease.network.faulted.return_value = False
    mon = attach(lease, conn, CAS(tmp_path / "cas"))
    emit = dict(c.args for c in lease.context.on.call_args_list)["response"]
    loads = json.loads
    calls = []

    def decode(body: bytes) -> Any:
        calls.append(body)
        return loads(body)

    monkeypatch.setattr(json, "loads", decode)
    body = b'{"data": {"items":[]}}'
    emit(_response(body))
    await mon.settle()
    lease.network.shape.return_value = _shape("", False, "/api/items")
    assert calls == [body]
    response = _response(body)
    response.headers["content-length"] = str(monitors.JSON_CAP + 1)
    read = response.body

    async def forbidden() -> bytes:
        raise AssertionError("oversized response read")

    response.body = forbidden
    emit(response)
    await mon.settle()
    response.headers["content-encoding"] = "gzip"
    response.body = read
    emit(response)
    await mon.settle()
    assert calls == [body, body]


offline, vault_seed, acli = cli.offline, cli.vault_seed, cli.acli


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_runtime_cache_is_per_driver_and_reloaded_after_refresh(offline: Ctx) -> None:
    pool, auth = Mock(spec=Pool), Mock(spec=runtime.AuthPort)
    first, other = [BrowserRuntime(pool, auth, offline.db(), offline.cas, offline) for _ in range(2)]
    auth.state.side_effect = [{"cookies": []}, {"origins": []}]
    with first.cached_states():
        with pytest.raises(runtime.LeaseRefused):
            await first.verify_restore("run", 1)
        with pytest.raises(runtime.LeaseRefused):
            await other.verify_restore("run", 1)
        auth.state.assert_called()
        assert auth.state.call_count == 2
        first.driver.invalidate()
        auth.state.side_effect = None
        with pytest.raises(runtime.LeaseRefused):
            await first.verify_restore("run", 1)
        assert auth.state.call_count == 3


@pytest.mark.asyncio
async def test_session_setup_failure_releases_lease_and_shutdown_drains(offline: Ctx) -> None:
    conn = offline.db()
    rid, _ = queue._run(conn, {"/items": 1.0})
    claim = leases.claim(conn, rid)
    assert claim
    lid = claim.lease_id
    pool, auth = Mock(spec=Pool), Mock(spec=Auth)
    rt = BrowserRuntime(pool, auth, conn, offline.cas, offline)
    lease = Mock(lease_id=lid)
    pool.lease.return_value = lease
    lease.network.sink = None
    lease.context.on.side_effect = RuntimeError("closed")
    with pytest.raises(RuntimeError, match="closed"):
        await rt.session(lid)
    pool.release.assert_awaited_once_with(lid)
    lease.context.on.side_effect = None
    session = await rt.session(lid)
    assert await rt.session(lid) is session
    await rt.stop_sessions()
    assert pool.release.await_count == 2
    with pytest.raises(runtime.LeaseRefused, match="stopping"):
        await rt.session(lid)


@pytest.mark.asyncio
async def test_seed_refusal_releases_the_lease(offline: Ctx) -> None:
    pool, settings = Mock(spec=Pool), Mock()
    settings.policy = seeds.UNREVIEWED
    settings.config.seed = SeedConfig(recipes=(seeds._create_recipe(),))
    rt = BrowserRuntime(pool, Mock(spec=runtime.AuthPort), offline.db(), offline.cas, settings)
    with pytest.raises(runtime.LeaseRefused, match="review"):
        await rt.seed("run", "item")
    pool.release.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_active_call_renews_while_waiting_and_leaves_time_for_a_correction(
    offline: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = offline.db()
    rid, _ = queue._run(conn, {"/a": 1.0})
    now = 1_000
    ttl = 90
    monkeypatch.setattr(runtime, "now_ms", lambda: now)
    monkeypatch.setattr(run_pages, "LEASE_TTL_MS", ttl)
    lid = queue._claim(conn, rid, now).lease_id
    rt = BrowserRuntime(Mock(spec=Pool), Mock(spec=Auth), conn, offline.cas, offline)

    async def slow(*_args: object) -> str:
        nonlocal now
        for _ in range(3):
            now += 60
            async with asyncio.timeout(2):
                while not run_pages.live_lease(conn, lid, now + ttl - 1):
                    await asyncio.sleep(0.005)
        now += 40
        raise SessionError("wrong scope")

    rt.sessions[lid] = Mock(spec=Session, last_steps=[], evidence=[], snapshot=AsyncMock(side_effect=slow))
    with pytest.raises(runtime.LeaseRefused, match="wrong scope"):
        await rt.command(lid, "snapshot")
    assert run_pages.live_lease(conn, lid, now + ttl - 1)
    assert rt.fails[lid] == 1
    now += ttl
    with pytest.raises(runtime.LeaseRefused, match="not live"):
        await rt.command(lid, "snapshot")
