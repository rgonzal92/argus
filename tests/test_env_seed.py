"""Staging write-Probe provisioning and Fixture lifecycle tests (spec section 8.6):
- `core/jsondoc` pure helpers (`value_at`, `leaf_keys`, `resolve_baseline`, `restored_keys`)
- `WriteEnv` seam (single Staging write gate, Seed vs Restore recipe provisioning, aiming, Baseline capture/restore,
  cancellation shield, target serialization, leak-free unwinding)
- `seed`, `teardown`, and `watch_creates` against fakes and the Synthetic twin."""

import asyncio
import base64
import dataclasses
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import msgspec
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Response

from argus.core.config import DenyPolicy, GuardPolicy, SeedCall, SeedConfig, SeedRecipe
from argus.core.enums import FixtureStatus, RunMode
from argus.core.jsondoc import MISSING, SeedError, leaf_keys, raw_at, resolve_baseline, restored_keys, value_at
from argus.core.models import ApiCall, Fixture, JsonValue, encode_json
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import (
    CreateWatch,
    WriteEnv,
    WriteRefused,
    aenter,
    call_matches,
    seed,
    send,
    teardown,
    watch_creates,
)
from argus.integrations.netlayer import Block, Blocked, Net
from argus.store import db, events, fixtures, pages, runs, signals
from argus.store.cas import CAS
from argus.store.db import now_ms
from synthetic_twin.app.server import LIVE_UNIT, Twin
from twin_browser import (
    BROWSER,
    DENY_HTTP,
    RESTORE_UNIT_SETTINGS,
    TwinStore,
    _gql,
    app_url,
    main_frame,
    new_run,
    seed_recipes,
)

BASE = "http://app.example.com"
UNIT = (  # UnitDetail as the restore recipe reads it: the baseline is data.unit.settings
    b'{"data": {"unit": {"id": "TEST-UNIT-01", "settings": {"airflowLimit": 120, "alias": "bench",'
    b' "commissionedAt": "2026-01-01T00:00:00Z", "purgeDuration": "PT15M", "fanSpeed": 60, "enabledStages": [],'
    b' "tags": [], "notes": "", "ecoMode": false}}}}'
)
REVIEWED = GuardPolicy(version=1, staging_hosts=("app.example.com",), deny=DenyPolicy(reviewed_ms=1))
UNREVIEWED = GuardPolicy(version=1, staging_hosts=("app.example.com",), deny=DenyPolicy(reviewed_ms=0))


# ---------------------------------------------------------------- without a browser


def test_value_at_reads_dotted_paths() -> None:
    doc = {"data": {"createItem": {"id": 7}, "list": [{"id": "a"}], "flag": True}}
    assert value_at(doc, "data.createItem.id") == "7" and value_at(doc, "data.list.0.id") == "a"
    assert value_at(doc, "data.flag") is None and value_at(doc, "data.missing.id") is None


def test_call_matches_operations_and_routes() -> None:
    assert call_matches("ReserveItem", "POST", "http://app.example.com/graphql", "ReserveItem")
    assert not call_matches("ReserveItem", "POST", "http://app.example.com/graphql", "")
    assert call_matches("DELETE /api/members/:memberId", "DELETE", "http://app.example.com/api/members/12", "")
    assert not call_matches("DELETE /api/members/:memberId", "GET", "http://app.example.com/api/members/12", "")
    assert not call_matches("DELETE /api/members/:memberId", "DELETE", "http://app.example.com/api/members", "")
    for member in ("ct-1001", "u_8f3k2", "ord_2024_00017"):  # a ':param' takes any one segment, not just an id shape
        assert call_matches(
            "DELETE /api/members/:memberId", "DELETE", f"http://app.example.com/api/members/{member}", ""
        )
    assert not call_matches("DELETE /api/members/:memberId", "DELETE", "http://app.example.com/api/members/ct-1/x", "")
    assert not call_matches("DELETE /api/members/:memberId", "DELETE", "http://app.example.com/api/teams/ct-1001", "")
    assert call_matches("GET /api/members/12", "GET", "http://app.example.com/api/members/13", "")  # ids as before


def test_leaf_keys_counts_scalar_lists_and_empty_containers_as_values() -> None:
    doc = {"A": 1, "tags": ["x", "y"], "e": [], "o": {}, "n": {"B": 2}, "rows": [{"c": 3}, {"c": 4}]}
    assert leaf_keys(doc) == ["a", "tags", "e", "o", "b", "c", "c"]


def test_restored_keys_walks_json_trees_for_baseline_placeholders() -> None:
    doc = {
        "operationName": "Update",
        "variables": {
            "branch": "north",
            "input": {
                "itemId": "{id}",
                "maxLoans": "{baseline.maxLoans}",
                "label": "note: {baseline.name}",
                "literal": "{baseline",
                "nested": [{"quota": "{baseline.q}"}, {"plain": "ok"}],
            },
            'quoted"key': "{baseline.raw}",
        },
    }
    assert restored_keys(doc) == frozenset({"maxloans", "label", "quota", 'quoted"key'})
    assert restored_keys(None) == frozenset() and restored_keys({"a": 1}) == frozenset()


def test_resolve_baseline_keeps_json_types_and_fills_text() -> None:
    base = {"maxLoans": 5, "open": True, "note": None, "owner": {"id": "7"}, "name": "drill", "tags": ["a"]}
    body = {
        "n": "{baseline.maxLoans}",
        "b": "{baseline.open}",
        "z": "{baseline.note}",
        "o": "{baseline.owner}",
        "first": "{baseline.tags.0}",
        "all": "{baseline}",
        "t": "item {id}: {baseline.name} x{baseline.maxLoans} {baseline.open}",
        "k": [3, "{id}", False],
    }
    assert resolve_baseline(body, base, "1") == {
        "n": 5,
        "b": True,
        "z": None,
        "o": {"id": "7"},
        "first": "a",
        "all": base,
        "t": "item 1: drill x5 true",
        "k": [3, "1", False],
    }
    with pytest.raises(SeedError, match="nope"):
        resolve_baseline({"x": "{baseline.nope}"}, base, "1")
    with pytest.raises(SeedError, match="owner"):
        resolve_baseline("in {baseline.owner}", base, "1")  # an object cannot go into text


def test_a_target_id_is_filled_as_written_never_expanded_again() -> None:
    assert resolve_baseline("id={id}", {"secret": "X"}, "{baseline.secret}") == "id={baseline.secret}"


def test_a_non_ascii_digit_is_not_a_list_index() -> None:
    assert raw_at([1, 2], "²") is MISSING and raw_at([1, 2], "1") == 2


class _Reply:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self._body = status, body

    async def body(self) -> bytes:
        return self._body

    async def dispose(self) -> None:
        pass


class _FakeNet:
    """Minimal Network adapter: replies from a constant or callable, recording sent calls."""

    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        *,
        on_request: Callable[[str, str, bytes | None], object] | None = None,
    ) -> None:
        self.status, self.reply, self.on_request = status, body, on_request
        self.sent = 0
        self.calls: list[tuple[str, str, bytes | None]] = []
        self.bearer: dict[str, str] = {}

    async def request(self, method: str, url: str, body: bytes | None = None, **_: object) -> _Reply:
        self.sent += 1
        self.calls.append((method, url, body))
        if self.on_request is not None:
            res = self.on_request(method, url, body)
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, _Reply):
                return res
        return _Reply(self.status, self.reply)


def _new_run(conn: sqlite3.Connection, run_id: str, tenant: str | None = None) -> str:
    with db.write(conn):
        conn.execute(
            "INSERT INTO runs(run_id, mode, tenant, created_ms, updated_ms) VALUES (?, 'EXPLORE', ?, ?, ?)",
            (run_id, tenant, now_ms(), now_ms()),
        )
    return run_id


def _lease(net: _FakeNet) -> Lease:
    return cast(Lease, SimpleNamespace(network=net, tenants=set[str]()))


def _jwt(payload: dict[str, object]) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"Bearer e30.{body}.sig"


def test_the_live_tenant_check_reads_the_token_or_asks_once_and_refuses_what_it_cannot_prove(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    def env(who: str = "") -> WriteEnv:
        return WriteEnv(
            conn,
            CAS(tmp_path / "cas"),
            REVIEWED,
            SeedConfig(allowed_tenants=("north",), recipes=()),
            BASE,
            "r1",
            who=who,
        )

    def refused(e: WriteEnv, lease: Lease, body: JsonValue = None) -> str:
        with pytest.raises(WriteRefused) as caught:
            asyncio.run(e.live(lease, body))
        return str(caught.value)

    token = _FakeNet()
    token.bearer[BASE] = _jwt({"sub": "u1", "tenant_id": "north", "roles": ["admin"]})
    asyncio.run(env().live(_lease(token)))  # a fresh lease that loaded no page: the token says it
    assert token.sent == 0
    assert "['south'] is not in seed.allowed_tenants" in refused(
        env(), _lease(token), {"variables": {"orgId": "south"}}
    )

    token.bearer[BASE] = _jwt({"tid": "south"})
    assert "['south'] is not in seed.allowed_tenants" in refused(env(), _lease(token))

    opaque = _FakeNet(200, b'{"user": {"organizationId": "north"}, "organizations": [{"id": "south"}]}')
    opaque.bearer[BASE] = "Bearer not-a-jwt"
    assert "its tenant is unknown" in refused(env(), _lease(opaque)) and opaque.sent == 0
    asked = _lease(opaque)
    asyncio.run(env("/me").live(asked))
    asyncio.run(env("/me").live(asked))  # kept on the lease: asked once
    assert opaque.calls == [("GET", BASE + "/me", None)]
    assert "its tenant is unknown" in refused(env("/me"), _lease(_FakeNet(200, b"<html>sign in</html>")))

    asyncio.run(dataclasses.replace(env(), seed=SeedConfig()).live(_lease(_FakeNet())))  # no allowlist: no check


def _record_captured(
    conn: sqlite3.Connection,
    cas: CAS,
    *,
    method: str,
    url: str,
    path_pattern: str,
    body: JsonValue = None,
    operation: str = "",
    route: str = "/settings",
) -> int:
    sample: dict[str, JsonValue] = {"url": url}
    if body is not None:
        sample["body"] = encode_json(body).decode()
    req_cas = cas.put(encode_json(sample))
    with db.write(conn):
        pid = pages.ensure_page(conn, route)
        signals.upsert_api_call(
            conn,
            ApiCall(
                page_id=pid,
                method=method,
                path_pattern=path_pattern,
                operation=operation,
                is_write=True,
                sensitive=True,
                request_cas=req_cas,
            ),
        )
    return pid


def _create_recipe(kind: str = "item", stands_in_for: tuple[str, ...] = ("UpdateItem",)) -> SeedRecipe:
    create = SeedCall(
        method="POST", url="/graphql", body={"operationName": "CreateItem", "variables": {"branch": "north"}}
    )
    undo = SeedCall(
        method="POST",
        url="/graphql",
        body={"operationName": "DeleteItem", "variables": {"branch": "north", "id": "{id}"}},
    )
    return SeedRecipe(
        kind=kind,
        create=create,
        id_path="data.createItem.id",
        teardown=undo,
        stands_in_for=stands_in_for,
    )


def test_teardown_counts_a_graphql_error_as_not_removed(conn: sqlite3.Connection) -> None:
    recipe = _create_recipe()

    def run_with(net: _FakeNet) -> FixtureStatus:
        run_id = _new_run(conn, f"run_{net.status}_{len(net.reply)}")
        asyncio.run(aenter(conn, recipe, "7", BASE, run_id))
        [(_, status)] = asyncio.run(teardown(conn, lambda _: cast(Net, net), run_id))
        return status

    refused = _FakeNet(200, b'{"errors": [{"message": "forbidden"}]}')
    assert run_with(refused) is FixtureStatus.ORPHANED and refused.sent == 2  # the first try and one retry
    assert run_with(_FakeNet(200, b'{"data": {"deleteItem": true}}')) is FixtureStatus.TORN_DOWN
    assert run_with(_FakeNet(404)) is FixtureStatus.TORN_DOWN  # already gone
    assert run_with(_FakeNet(410)) is FixtureStatus.TORN_DOWN


def test_a_create_that_may_have_landed_without_an_id_is_logged_orphaned(conn: sqlite3.Connection) -> None:
    recipe = _create_recipe()

    def orphaned_after(name: str, net: _FakeNet) -> list[str]:
        run_id = _new_run(conn, f"run_{name}")
        with pytest.raises(SeedError):
            asyncio.run(seed(conn, _lease(net), recipe, base_url=BASE, run_id=run_id))
        assert not fixtures.live(conn, run_id)
        return [str(e.payload["missed"]) for e in events.for_run(conn, run_id) if e.event_type == "fixture.orphaned"]

    def timeout(*_: object) -> _Reply:
        raise PlaywrightError("Timeout 10000ms exceeded")

    def blocked(method: str, url: str, *_: object) -> _Reply:
        raise Blocked(Block(rule="deny.http", entry="POST /graphql", method=method, url=url))

    [timed_out] = orphaned_after("timeout", _FakeNet(on_request=timeout))
    assert "item: POST /graphql got no response" in timed_out and "Timeout" in timed_out
    [no_id] = orphaned_after("noid", _FakeNet(200, b'{"data": {"createItem": {}}}'))
    assert "item: POST /graphql returned no id" in no_id
    assert orphaned_after("403", _FakeNet(403, b'{"error": "forbidden"}')) == []  # refused: nothing was created
    assert orphaned_after("blocked", _FakeNet(on_request=blocked)) == []  # never sent


# ---------------------------------------------------------------- WriteEnv seam (without a browser)


def test_write_gate_refuses_before_network_calls(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cas, run_id = CAS(tmp_path / "cas"), _new_run(conn, "run_gate", tenant="south")
    _record_captured(
        conn,
        cas,
        method="POST",
        url=BASE + "/graphql",
        path_pattern="/graphql",
        body={"operationName": "UpdateItem", "variables": {"id": "42", "name": "a"}},
        operation="UpdateItem",
    )
    net = _FakeNet(200, b"{}")
    primary = _lease(net)
    recipe = _create_recipe()

    async def check_refused(env: WriteEnv, needle: str) -> None:
        with pytest.raises(WriteRefused, match=needle):
            async with env.provision(primary, "UpdateItem"):
                pass
        with pytest.raises(WriteRefused, match=needle):
            async with env.watch_creates(primary):
                pass

    unreviewed = WriteEnv(conn, cas, UNREVIEWED, SeedConfig(recipes=(recipe,)), BASE, run_id)
    wrong_tenant = WriteEnv(
        conn, cas, REVIEWED, SeedConfig(allowed_tenants=("north",), recipes=(recipe,)), BASE, run_id
    )
    no_run = WriteEnv(conn, cas, REVIEWED, SeedConfig(recipes=(recipe,)), BASE, None)
    asyncio.run(check_refused(unreviewed, "not been reviewed"))
    asyncio.run(check_refused(wrong_tenant, "allowed_tenants"))
    with pytest.raises(WriteRefused, match="not been reviewed"):
        asyncio.run(unreviewed.seed_one(primary, recipe.kind))
    asyncio.run(check_refused(no_run, "needs a Run"))
    assert net.sent == 0


def test_provision_proves_the_tenant_of_the_lease_that_sends_the_writes_too(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cas, run_id = CAS(tmp_path / "cas"), _new_run(conn, "run_two_leases", tenant="north")
    body: JsonValue = {"operationName": "UpdateItem", "variables": {"id": "42", "name": "a"}}
    _record_captured(
        conn, cas, method="POST", url=BASE + "/graphql", path_pattern="/graphql", body=body, operation="UpdateItem"
    )
    seeder, sender = _FakeNet(200, b'{"data": {"createItem": {"id": "105"}}}'), _FakeNet(200, b"{}")
    seeder.bearer[BASE], sender.bearer[BASE] = _jwt({"tenant_id": "north"}), _jwt({"tenant_id": "south"})

    env = WriteEnv(
        conn, cas, REVIEWED, SeedConfig(allowed_tenants=("north",), recipes=(_create_recipe(),)), BASE, run_id
    )

    async def provision(lease: Lease) -> None:
        async with env.provision(lease, "UpdateItem"):
            pass

    with pytest.raises(WriteRefused, match=r"session: tenant \['south'\] is not in seed.allowed_tenants"):
        asyncio.run(provision(_lease(sender)))
    assert (seeder.sent, sender.sent) == (0, 0)  # refused before the record is created
    asyncio.run(provision(_lease(seeder)))  # both sessions in the tenant: the record is created
    assert seeder.sent > 0


def test_provision_aims_route_params_id_keys_and_scope_and_rejects_leaked_ids(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cas = CAS(tmp_path / "cas")
    gql = BASE + "/graphql"
    item = _create_recipe("item", stands_in_for=("UpdateItem", "UpdateUnitSettings"))
    member = SeedRecipe(
        kind="member",
        create=SeedCall(method="POST", url="/api/members", body={"name": "f"}),
        id_path="id",
        teardown=SeedCall(method="DELETE", url="/api/members/{id}"),
        stands_in_for=("DELETE /api/members/:memberId",),
    )

    async def run() -> None:
        run_id = _new_run(conn, "run_aim")
        net = _FakeNet(200, b'{"data": {"createItem": {"id": "105"}}, "id": "105"}')
        env = WriteEnv(
            conn, cas, REVIEWED, SeedConfig(restores=(RESTORE_UNIT_SETTINGS,), recipes=(item, member)), BASE, run_id
        )
        primary = _lease(net)

        _record_captured(
            conn,
            cas,
            method="POST",
            url=gql,
            path_pattern="/graphql",
            body={"operationName": "UpdateItem", "variables": {"branch": "south", "id": "42", "name": "x"}},
            operation="UpdateItem",
        )
        with pytest.raises(WriteRefused, match="no captured call"):
            async with env.provision(primary, "UpdateItem", page_id=9999):
                pass
        assert net.sent == 0
        async with env.provision(primary, "UpdateItem") as aimed:
            assert aimed.url == gql and aimed.created_ids == ("105",)
            assert aimed.body == {
                "operationName": "UpdateItem",
                "variables": {"branch": "north", "id": "105", "name": "x"},
            }
            assert aimed.mutable_fields == frozenset({"operationname", "name"})
            assert aimed.with_field("name", "bad") == {
                "operationName": "UpdateItem",
                "variables": {"branch": "north", "id": "105", "name": "bad"},
            }

        _record_captured(
            conn,
            cas,
            method="DELETE",
            url=BASE + "/api/members/7",
            path_pattern="/api/members/:id",
            route="/members",
        )
        async with env.provision(primary, "DELETE /api/members/:memberId") as aimed:
            assert aimed.url == BASE + "/api/members/105" and aimed.body is None

        # Captured id remaining elsewhere in the call -> refused, with created fixture id preserved
        _record_captured(
            conn,
            cas,
            method="POST",
            url=gql,
            path_pattern="/graphql",
            body={"operationName": "UpdateItem", "variables": {"id": "42", "target": "42"}},
            operation="UpdateItem",
        )
        with pytest.raises(WriteRefused, match="cannot replace") as exc:
            async with env.provision(primary, "UpdateItem"):
                pass
        assert exc.value.created_ids == ("105",)

        # Designated record (RestoreRecipe) requires a bound id position; matching value alone is not enough
        restore_env = WriteEnv(
            conn,
            cas,
            REVIEWED,
            SeedConfig(restores=(RESTORE_UNIT_SETTINGS,), recipes=()),
            BASE,
            _new_run(conn, "run_aim_restore"),
        )
        _record_captured(
            conn,
            cas,
            method="POST",
            url=gql,
            path_pattern="/graphql",
            body={"operationName": "UpdateUnitSettings", "variables": {"input": {"airflowLimit": 150}}},
            operation="UpdateUnitSettings",
        )
        with pytest.raises(WriteRefused, match="cannot replace"):
            async with restore_env.provision(_lease(_FakeNet(200, UNIT)), "UpdateUnitSettings"):
                pass

    asyncio.run(run())


@pytest.mark.parametrize("failure", [404, 410, 500])
def test_provision_restore_ledgers_baseline_rejects_live_or_racing_and_restores_on_cancel_and_timeout(
    conn: sqlite3.Connection, tmp_path: Path, failure: int
) -> None:
    cas = CAS(tmp_path / "cas")
    gql = BASE + "/graphql"
    _record_captured(
        conn,
        cas,
        method="POST",
        url=gql,
        path_pattern="/graphql",
        body={
            "operationName": "UpdateUnitSettings",
            "variables": {"input": {"unitId": "unit-02", "airflowLimit": 150}},
        },
        operation="UpdateUnitSettings",
    )

    def restore_env(run_id: str, restore_s: float = 30.0) -> WriteEnv:
        return WriteEnv(
            conn,
            cas,
            REVIEWED,
            SeedConfig(restores=(RESTORE_UNIT_SETTINGS,), recipes=()),
            BASE,
            run_id,
            restore_s=restore_s,
        )

    async def run() -> None:
        # 1. Baseline ledgered LIVE during probe, TORN_DOWN on exit, and LIVE/ORPHANED rivals rejected without reading
        run_id = _new_run(conn, "run_r1")
        net = _FakeNet(200, UNIT)
        async with restore_env(run_id).provision(_lease(net), "UpdateUnitSettings") as aimed:
            assert aimed.created_ids == ()
            assert aimed.body == {
                "operationName": "UpdateUnitSettings",
                "variables": {"input": {"unitId": LIVE_UNIT, "airflowLimit": 150}},
            }
            [live_fx] = fixtures.live(conn, run_id)
            assert live_fx.teardown_args["restore"] is True and "persona" not in live_fx.teardown_args
            assert fixtures.remote_spans(conn, run_id) == []  # designated record stays out of sweep terms
            assert fixtures.live_target(conn, "unit_settings", LIVE_UNIT)
        assert not fixtures.live(conn, run_id) and net.sent == 2  # 1 read + 1 restore

        # Another process/Run holding the record LIVE is rejected before reading Staging
        with db.write(conn):
            fixtures.register(conn, Fixture(run_id, "unit_settings", LIVE_UNIT, "POST /graphql", {"restore": True}))
        rival_net = _FakeNet(200, UNIT)
        with pytest.raises(WriteRefused, match="LIVE"):
            async with restore_env(_new_run(conn, "run_r_rival")).provision(_lease(rival_net), "UpdateUnitSettings"):
                pass
        assert rival_net.sent == 0
        with db.write(conn):
            conn.execute("UPDATE fixtures_ledger SET status = 'TORN_DOWN'")

        # 2. Failed restore retries once, marks ORPHANED, logs fixture.orphaned, appends warning, blocks next capture
        run_fail = _new_run(conn, "run_r_fail")
        replies = iter([_Reply(200, UNIT), _Reply(failure, b""), _Reply(failure, b"")])
        fail_net = _FakeNet(on_request=lambda *_: next(replies))
        async with restore_env(run_fail).provision(_lease(fail_net), "UpdateUnitSettings") as aimed:
            pass
        assert fail_net.sent == 3 and aimed.warnings and "ORPHANED" in aimed.warnings[0]
        assert any(e.event_type == "fixture.orphaned" for e in events.for_run(conn, run_fail))
        with pytest.raises(WriteRefused, match="ORPHANED"):
            async with restore_env(_new_run(conn, "run_after_orphan")).provision(
                _lease(_FakeNet(200, UNIT)), "UpdateUnitSettings"
            ):
                pass
        [orphan] = fixtures.live(conn, run_fail, status=FixtureStatus.ORPHANED)
        assert orphan.fixture_id and orphan.status is FixtureStatus.ORPHANED
        assert f"seed verify-restore {run_fail} {orphan.fixture_id}" in aimed.warnings[0]
        with pytest.raises(WriteRefused, match="baseline"):
            await restore_env(run_fail).verify_restore(
                _lease(_FakeNet(200, UNIT.replace(b"120", b"121"))), orphan.fixture_id
            )
        repaired = _FakeNet(200, UNIT)
        with pytest.raises(WriteRefused, match="matching restore recipe"):
            await WriteEnv(conn, cas, REVIEWED, SeedConfig(recipes=()), BASE, run_fail).verify_restore(
                _lease(repaired), orphan.fixture_id
            )
        await restore_env(run_fail).verify_restore(_lease(repaired), orphan.fixture_id)
        with pytest.raises(WriteRefused, match="no such orphaned restore"):
            await restore_env(run_fail).verify_restore(_lease(repaired), orphan.fixture_id)
        assert repaired.sent == 1 and not fixtures.live_target(conn, "unit_settings", LIVE_UNIT)

        # 3. Racing writer between pre-check and ledger insert is caught inside awrite
        run_race, rival = _new_run(conn, "run_race"), _new_run(conn, "run_race_rival")

        def race_read(*_: object) -> _Reply:
            with db.write(conn):
                fixtures.register(conn, Fixture(rival, "unit_settings", LIVE_UNIT, "POST /graphql", {"restore": True}))
            return _Reply(200, UNIT)

        with pytest.raises(WriteRefused, match="LIVE"):
            async with restore_env(run_race).provision(_lease(_FakeNet(on_request=race_read)), "UpdateUnitSettings"):
                pass
        assert not fixtures.live(conn, run_race)
        with db.write(conn):
            conn.execute("UPDATE fixtures_ledger SET status = 'TORN_DOWN'")

        # 4. Cancelled probe still completes its restore before CancelledError lands
        run_cancel = _new_run(conn, "run_cancel")
        calls = [0]

        async def slow_restore(*_: object) -> _Reply:
            calls[0] += 1
            if calls[0] == 2:
                await asyncio.sleep(0.15)
                return _Reply(200, b'{"data": {}}')
            return _Reply(200, UNIT)

        cancel_net = _FakeNet(on_request=slow_restore)

        async def body() -> None:
            async with restore_env(run_cancel).provision(_lease(cancel_net), "UpdateUnitSettings"):
                await asyncio.sleep(5.0)

        task = asyncio.get_running_loop().create_task(body())
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancel_net.sent == 2 and not fixtures.live(conn, run_cancel)

        # 5. Restore exceeding restore_s leaves the fixture LIVE for `seed teardown`
        run_stuck = _new_run(conn, "run_stuck")
        stuck_calls = [0]

        async def hung_restore(*_: object) -> _Reply:
            stuck_calls[0] += 1
            if stuck_calls[0] == 2:
                await asyncio.sleep(5.0)
            return _Reply(200, UNIT)

        async with restore_env(run_stuck, restore_s=0.05).provision(
            _lease(_FakeNet(on_request=hung_restore)), "UpdateUnitSettings"
        ) as aimed:
            pass
        assert len(fixtures.live(conn, run_stuck)) == 1 and aimed.warnings and "LIVE" in aimed.warnings[0]

    asyncio.run(run())


def test_provision_serializes_concurrent_restores_across_event_loops(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cas = CAS(tmp_path / "cas")
    _record_captured(
        conn,
        cas,
        method="POST",
        url=BASE + "/graphql",
        path_pattern="/graphql",
        body={
            "operationName": "UpdateUnitSettings",
            "variables": {"input": {"unitId": LIVE_UNIT, "airflowLimit": 150}},
        },
        operation="UpdateUnitSettings",
    )
    order: list[str] = []

    async def probe(name: str, run_id: str) -> None:
        env = WriteEnv(conn, cas, REVIEWED, SeedConfig(restores=(RESTORE_UNIT_SETTINGS,), recipes=()), BASE, run_id)
        async with env.provision(_lease(_FakeNet(200, UNIT)), "UpdateUnitSettings"):
            order.append(f"{name} in")
            await asyncio.sleep(0.02)
            order.append(f"{name} out")

    async def both(suffix: int) -> None:
        await asyncio.gather(
            probe("a", _new_run(conn, f"run_lock_a_{suffix}")),
            probe("b", _new_run(conn, f"run_lock_b_{suffix}")),
        )

    for i in range(2):  # each event loop gets its own target lock
        order.clear()
        asyncio.run(both(i))
        assert order == ["a in", "a out", "b in", "b out"]


def test_ledger_writes_wait_for_another_writer_without_blocking_the_loop(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    run_id = _new_run(conn, "run_contended")
    created = _FakeNet(200, b'{"data": {"createItem": {"id": "9"}}}')
    recipe = _create_recipe()
    other = db.connect(tmp_path / "argus.db")
    ticks = [0]

    async def tick() -> None:
        while True:
            await asyncio.sleep(0.01)
            ticks[0] += 1

    async def contended() -> Fixture:
        ticker = asyncio.get_running_loop().create_task(tick())
        other.execute("BEGIN IMMEDIATE")
        asyncio.get_running_loop().call_later(0.3, other.execute, "COMMIT")
        try:
            return await seed(conn, _lease(created), recipe, base_url=BASE, run_id=run_id)
        finally:
            ticker.cancel()

    try:
        item = asyncio.run(contended())
    finally:
        other.close()
    assert ticks[0] >= 10 and [f.remote_id for f in fixtures.live(conn, run_id)] == ["9"] and item.kind == "item"


# ---------------------------------------------------------------- in the browser


@BROWSER
async def test_seed_registers_the_resolved_teardown_and_teardown_is_lifo(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    run_id, recipes, base = new_run(twin_store), seed_recipes(twin), twin.origin("app")
    unit = await seed(twin_store.conn, admin, recipes["unit"], base_url=base, run_id=run_id)
    transfer = await seed(twin_store.conn, admin, recipes["config_transfer"], base_url=base, run_id=run_id)
    assert unit.remote_id in twin.units and transfer.remote_id in twin.config_transfers
    assert unit.teardown_args["body"] == _gql("DeleteUnit", id=unit.remote_id).body
    assert transfer.teardown_op == f"DELETE {twin.origin('config_tool')}/api/config-transfers/{transfer.remote_id}"
    assert [f.fixture_id for f in fixtures.live(twin_store.conn, run_id)] == [transfer.fixture_id, unit.fixture_id]

    twin.patch("configTransfers", transfer.remote_id, None)  # already gone: a 404 still counts as torn down
    done = await teardown(twin_store.conn, lambda _: admin.network, run_id)
    assert [(f.kind, s) for f, s in done] == [
        ("config_transfer", FixtureStatus.TORN_DOWN),
        ("unit", FixtureStatus.TORN_DOWN),
    ]
    assert unit.remote_id not in twin.units and not fixtures.live(twin_store.conn, run_id)


@BROWSER
async def test_a_teardown_that_keeps_failing_is_orphaned_after_one_retry(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    run_id, recipe = new_run(twin_store), seed_recipes(twin)["unit_check"]
    denied = DENY_HTTP.path.replace("*", "undo")
    blocked = msgspec.structs.replace(recipe, teardown=SeedCall(method="POST", url=denied + "/{id}"))
    fx = await seed(twin_store.conn, admin, blocked, base_url=twin.origin("app"), run_id=run_id)
    admin.network.drain_blocks()
    done = await teardown(twin_store.conn, lambda _: admin.network, run_id)
    assert done == [(fx, FixtureStatus.ORPHANED)]
    assert len(admin.network.drain_blocks()) == 2  # the first try and one retry
    twin.patch("unitChecks", fx.remote_id, None)


@BROWSER
async def test_watch_creates_ledgers_what_the_page_creates(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    run_id, recipes = new_run(twin_store), list(seed_recipes(twin).values())
    page = await admin.page()
    await page.goto(app_url(twin, f"/devices/units/{LIVE_UNIT}/overview"))
    frame = main_frame(page)
    async with watch_creates(twin_store.conn, admin, recipes, base_url=twin.origin("app"), run_id=run_id) as w:
        await frame.get_by_test_id("UnitOverview-scheduleCheck-button").click()
        await frame.get_by_test_id("ConfirmCheckDialog-confirm-button").click()
        await frame.get_by_test_id("Toast-message-display").filter(has_text="Check scheduled").wait_for()
    assert [(f.kind, f.remote_id in twin.unit_checks) for f in w.created] == [("unit_check", True)]
    await teardown(twin_store.conn, lambda _: admin.network, run_id)
    assert w.created[0].remote_id not in twin.unit_checks


@BROWSER
async def test_seed_refuses_a_response_without_an_id(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    recipe = seed_recipes(twin)["unit"]
    wrong = msgspec.structs.replace(recipe, id_path="data.createUnit.nope")
    before = set(twin.units)
    with pytest.raises(SeedError, match="no id at"):
        await seed(twin_store.conn, admin, wrong, base_url=twin.origin("app"), run_id=new_run(twin_store))
    for stray in set(twin.units) - before:
        twin.patch("units", stray, None)


@BROWSER
async def test_a_captured_baseline_is_written_back_and_survives_a_crash(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    base = twin.origin("app")
    page = await admin.page()
    await page.goto(app_url(twin, f"/devices/units/{LIVE_UNIT}/settings"))
    frame = main_frame(page)
    await frame.get_by_test_id("UnitSettings-edit-button").click()
    await frame.get_by_test_id("UnitSettings-save-button").click()
    await frame.get_by_test_id("Toast-message-display").filter(has_text="Settings saved").wait_for()
    await admin.network.idle()
    baseline: dict[str, Any] = twin.units[LIVE_UNIT]["settings"]

    def airflow() -> int:
        return int(twin.units[LIVE_UNIT]["settings"]["airflowLimit"])

    async def set_airflow(n: int) -> None:
        change = _gql("UpdateUnitSettings", input={"unitId": LIVE_UNIT, "airflowLimit": n}).body
        assert (await send(admin.network, "POST", base + "/graphql", change))[0] == 200 and airflow() == n

    run_id, other = new_run(twin_store), 199 if baseline["airflowLimit"] != 199 else 198
    try:
        env = WriteEnv(
            twin_store.conn,
            twin_store.cas,
            REVIEWED,
            SeedConfig(restores=(RESTORE_UNIT_SETTINGS,), recipes=()),
            base,
            run_id,
        )
        async with env.provision(admin, "UpdateUnitSettings"):
            assert len(fixtures.live(twin_store.conn, run_id)) == 1
            await set_airflow(other)
        assert twin.units[LIVE_UNIT]["settings"] == baseline and not fixtures.live(twin_store.conn, run_id)

        # Simulate a crash during restore (timeout=0): LIVE row stays for `seed teardown`
        crashed = new_run(twin_store)
        crashed_env = WriteEnv(
            twin_store.conn,
            twin_store.cas,
            REVIEWED,
            SeedConfig(restores=(RESTORE_UNIT_SETTINGS,), recipes=()),
            base,
            crashed,
            restore_s=0.0,
        )
        async with crashed_env.provision(admin, "UpdateUnitSettings"):
            await set_airflow(other)
        [row] = fixtures.live(twin_store.conn, crashed)
        assert "persona" not in row.teardown_args and row.teardown_args["restore"] is True
        done = await teardown(twin_store.conn, lambda _: admin.network, crashed)
        assert [s for _, s in done] == [FixtureStatus.TORN_DOWN] and twin.units[LIVE_UNIT]["settings"] == baseline
    finally:
        twin.patch("units", LIVE_UNIT, {"settings": baseline})


# ---------------------------------------------------------------- a GraphQL refusal creates nothing


REFUSED = b'{"data": {"createItem": null}, "errors": [{"message": "duplicate"}]}'
PARTIAL = b'{"data": {"createItem": {"id": "9"}}, "errors": [{"message": "audit log write failed"}]}'


def test_a_seed_refused_with_a_graphql_error_is_no_orphan(conn: sqlite3.Connection) -> None:
    run_id = _new_run(conn, "run_refused")
    with pytest.raises(SeedError, match="HTTP 200, no id"):
        asyncio.run(seed(conn, _lease(_FakeNet(200, REFUSED)), _create_recipe(), base_url=BASE, run_id=run_id))
    assert not [e for e in events.for_run(conn, run_id) if e.event_type == "fixture.orphaned"]
    fx = asyncio.run(seed(conn, _lease(_FakeNet(200, PARTIAL)), _create_recipe(), base_url=BASE, run_id=run_id))
    assert (fx.kind, fx.remote_id) == ("item", "9")  # GraphQL allows data beside errors[]: the record exists


def test_a_watched_create_is_ledgered_or_missed_never_dropped(conn: sqlite3.Connection) -> None:
    recipe, run_id = _create_recipe(), _new_run(conn, "run_watched")
    watch = CreateWatch(conn, cast(Net, None), [recipe], base_url=BASE, run_id=run_id)

    def reply(body: bytes) -> Response:
        r = _Reply(200, body)
        r.url, r.request = BASE + "/graphql", SimpleNamespace(method="POST")  # type: ignore[attr-defined]
        return cast(Response, r)

    async def responses(*bodies: bytes) -> None:
        for body in bodies:
            watch._spawn(watch._record(reply(body), recipe))
        await watch.settle()

    asyncio.run(responses(REFUSED))  # the server refused it: nothing was created, nothing is missed
    assert (watch.created, watch.missed) == ([], [])
    asyncio.run(responses(PARTIAL, PARTIAL))  # created beside an errors[]: ledgered
    assert [(f.kind, f.remote_id) for f in watch.created] == [("item", "9")] and watch.missed == []
    watch.created.clear()

    with db.write(conn):
        conn.execute(
            "CREATE TEMP TRIGGER fail_fixture_insert BEFORE INSERT ON fixtures_ledger"
            " BEGIN SELECT RAISE(ABORT, 'disk I/O error'); END"
        )
    try:
        asyncio.run(responses(b'{"data": {"createItem": {"id": "7"}}}'))
    finally:
        with db.write(conn):
            conn.execute("DROP TRIGGER IF EXISTS temp.fail_fixture_insert")
    assert watch.created == [] and watch.missed == ["item 7: created, not ledgered (disk I/O error)"]


@BROWSER
async def test_the_live_tenant_check_asks_the_twin_who_the_session_is(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    def env(*allowed: str) -> WriteEnv:
        base = twin.origin("app")
        return WriteEnv(
            twin_store.conn,
            twin_store.cas,
            REVIEWED,
            SeedConfig(allowed_tenants=tuple(allowed), recipes=()),
            base,
            "r1",
            who="/me",
        )

    await env("org-central").live(admin)  # a fresh lease, no page loaded
    admin.tenants.clear()
    with pytest.raises(WriteRefused, match=r"session: tenant \['org-central'\] is not in seed.allowed_tenants"):
        await env("org-utc").live(admin)
    assert not [c for c in admin.network.calls if c.is_write]


def test_seed_cancelled_during_request_warns(conn: sqlite3.Connection) -> None:
    def cancel(*_: object) -> _Reply:
        raise asyncio.CancelledError

    run = _new_run(conn, "run_cancel")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(seed(conn, _lease(_FakeNet(on_request=cancel)), _create_recipe(), base_url=BASE, run_id=run))
    assert any(e.event_type == "fixture.orphaned" for e in events.for_run(conn, run))
    assert not conn.execute("SELECT 1 FROM pending_seeds").fetchall()


@pytest.mark.parametrize("extra", [{}, {"airflowLimit": 150}])
def test_restore_requires_unique_matching_paths(
    conn: sqlite3.Connection, tmp_path: Path, extra: dict[str, int]
) -> None:
    cas = CAS(tmp_path / "cas")
    _record_captured(
        conn,
        cas,
        method="POST",
        url=BASE + "/graphql",
        path_pattern="/graphql",
        operation="UpdateUnitSettings",
        body={"variables": {"input": {"unitId": "unit-02", **extra}, "other": {"airflowLimit": 150}}},
    )
    env = WriteEnv(
        conn, cas, REVIEWED, SeedConfig(restores=(RESTORE_UNIT_SETTINGS,), recipes=()), BASE, _new_run(conn, "run_path")
    )
    net = _FakeNet(200, UNIT)

    async def run() -> None:
        async with env.provision(_lease(net), "UpdateUnitSettings"):
            pass

    with pytest.raises(WriteRefused, match="airflowLimit"):
        asyncio.run(run())
    assert net.sent == 0


@pytest.mark.parametrize("error", [asyncio.CancelledError, sqlite3.OperationalError])
def test_seed_interrupted_before_registration_keeps_id(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    def interrupt(*_: object) -> None:
        raise error

    run = _new_run(conn, "run_interrupted")
    monkeypatch.setattr(fixtures, "register", interrupt)
    with pytest.raises(asyncio.CancelledError if error is asyncio.CancelledError else SeedError):
        asyncio.run(seed(conn, _lease(_FakeNet(200, PARTIAL)), _create_recipe(), base_url=BASE, run_id=run))
    [warning] = [e for e in events.for_run(conn, run) if e.event_type == "fixture.orphaned"]
    assert "item 9" in str(warning.payload["missed"]) and not fixtures.pending(conn, run)


def test_seed_requires_the_reviewed_discovery_digest(conn: sqlite3.Connection, tmp_path: Path) -> None:
    manual, found = _create_recipe(), _create_recipe("other")
    config = SeedConfig(recipes=(manual,), found=(found,))
    run = _new_run(conn, "run_seed")
    env = WriteEnv(conn, CAS(tmp_path / "cas"), REVIEWED, config, BASE, run)
    assert env.active_recipes == (manual,)
    with pytest.raises(WriteRefused, match="no seed recipe"):
        asyncio.run(env.seed_one(_lease(_FakeNet()), found.kind))
    policy = msgspec.structs.replace(REVIEWED, deny=msgspec.structs.replace(REVIEWED.deny, seed_digest=config.digest))
    assert dataclasses.replace(env, policy=policy).active_recipes == (manual, found)
    expired = msgspec.structs.replace(policy, deny=msgspec.structs.replace(policy.deny, reviewed_ms=0))
    assert dataclasses.replace(env, policy=expired).active_recipes == (manual,)


@pytest.mark.asyncio
async def test_create_watch_filters_and_books_each_id_once(conn: sqlite3.Connection, tmp_path: Path) -> None:
    lease = Mock()
    rid = runs.create(conn, mode=RunMode.EXPLORE).run_id
    recipe = msgspec.structs.replace(_create_recipe(), created_by=("CreateItem",))
    lease.network.faulted.return_value = False
    lease.network.shape.return_value = Mock(method="POST", operation="CreateItem")
    url = "https://example.test/graphql"
    env = WriteEnv(conn, CAS(tmp_path / "cas"), REVIEWED, SeedConfig(recipes=(recipe,)), url, rid)
    async with env.watch_creates(lease) as watch:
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


@pytest.mark.asyncio
async def test_manual_seed_and_missing_create_coverage(conn: sqlite3.Connection, tmp_path: Path) -> None:
    env = WriteEnv(
        conn, CAS(tmp_path / "cas"), REVIEWED, SeedConfig(recipes=(_create_recipe(),)), BASE, _new_run(conn, "run_new")
    )
    lease = _lease(_FakeNet(200, b'{"data":{"createItem":{"id":"42"}}}'))
    assert (await env.seed_one(lease, "item")).remote_id == "42"
    with pytest.raises(WriteRefused, match="no recipe"):
        async with env.watch_creates(lease):
            pytest.fail("no coverage")
    with pytest.raises(WriteRefused, match="no active"):
        await dataclasses.replace(env, run_id="missing").seed_one(lease, "item")
