"""Staging write-Probe provisioning and Fixture lifecycle tests (spec section 8.6):
- `core/jsondoc` pure helpers (`value_at`, `leaf_keys`, `resolve_baseline`, `restored_keys`)
- `WriteEnv` seam (single Staging write gate, Seed vs Restore recipe provisioning, aiming, Baseline capture/restore,
  cancellation shield, target serialization, lazy Persona Lease borrowing, leak-free unwinding)
- `seed`, `teardown`, and `watch_creates` against fakes and the Synthetic twin."""

import asyncio
import contextlib
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import msgspec
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Response

from argus.core.config import DenyPolicy, GuardPolicy, SeedCall, SeedRecipe
from argus.core.enums import FixtureStatus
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
from argus.store import db, events, fixtures, pages, signals
from argus.store.cas import CAS
from argus.store.db import now_ms
from synthetic_twin.app.server import Twin
from twin_browser import (
    BROWSER,
    DENY_HTTP,
    RESTORE_LIMITS,
    TwinStore,
    app_url,
    members_frame,
    new_run,
    seed_recipes,
)

BASE = "http://app.example.com"
ITEM = b'{"data": {"item": {"id": "1", "name": "drill", "maxLoans": 5, "loanDays": 14, "visibility": "PUBLIC"}}}'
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
            "INSERT INTO runs(run_id, mode, persona, tenant, created_ms, updated_ms)"
            " VALUES (?, 'EXPLORE', 'admin', ?, ?, ?)",
            (run_id, tenant, now_ms(), now_ms()),
        )
    return run_id


def _lease(net: _FakeNet, persona: str = "admin") -> Lease:
    return cast(Lease, SimpleNamespace(persona=persona, network=net))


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
        persona="admin",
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


def test_write_env_gate_refuses_all_modes_before_borrowing_any_lease(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cas, run_id = CAS(tmp_path / "cas"), _new_run(conn, "run_gate", tenant="south")
    pid = _record_captured(
        conn,
        cas,
        method="POST",
        url=BASE + "/graphql",
        path_pattern="/graphql",
        body={"operationName": "UpdateItem", "variables": {"id": "42", "name": "a"}},
        operation="UpdateItem",
    )
    borrowed: list[str] = []

    @contextlib.asynccontextmanager
    async def borrow(persona: str) -> AsyncIterator[Lease]:
        borrowed.append(persona)
        yield _lease(_FakeNet(200, b"{}"), persona)

    recipe = _create_recipe()
    primary = _lease(_FakeNet(200, b"{}"), "admin")

    async def check_refused(env: WriteEnv, needle: str) -> None:
        with pytest.raises(WriteRefused, match=needle):
            async with env.provision(primary, "UpdateItem"):
                pass
        with pytest.raises(WriteRefused, match=needle):
            async with env.matrix(primary, page_id=pid):
                pass
        with pytest.raises(WriteRefused, match=needle):
            async with env.watch_creates(primary):
                pass

    unreviewed = WriteEnv(conn, cas, UNREVIEWED, [recipe], BASE, run_id, personas=("admin", "readonly"), borrow=borrow)
    wrong_tenant = WriteEnv(
        conn,
        cas,
        REVIEWED,
        [recipe],
        BASE,
        run_id,
        allowed_tenants=("north",),
        personas=("admin", "readonly"),
        borrow=borrow,
    )
    no_run = WriteEnv(conn, cas, REVIEWED, [recipe], BASE, None, personas=("admin", "readonly"), borrow=borrow)
    asyncio.run(check_refused(unreviewed, "not been reviewed"))
    asyncio.run(check_refused(wrong_tenant, "allowed_tenants"))
    asyncio.run(check_refused(no_run, "needs a Run"))
    assert borrowed == []  # gate runs before any Persona Lease borrow or network call


def test_provision_aims_route_params_id_keys_and_scope_and_rejects_leaked_ids(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cas = CAS(tmp_path / "cas")
    gql = BASE + "/graphql"
    item = _create_recipe("item", stands_in_for=("UpdateItem", "UpdateLoanLimits"))
    member = SeedRecipe(
        kind="member",
        create=SeedCall(method="POST", url="/api/members", body={"name": "f"}),
        id_path="id",
        teardown=SeedCall(method="DELETE", url="/api/members/{id}"),
        persona="admin",
        stands_in_for=("DELETE /api/members/:memberId",),
    )

    async def run() -> None:
        run_id = _new_run(conn, "run_aim")
        net = _FakeNet(200, b'{"data": {"createItem": {"id": "105"}}, "id": "105"}')
        env = WriteEnv(conn, cas, REVIEWED, [item, member], BASE, run_id, restores=[RESTORE_LIMITS])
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
            conn, cas, REVIEWED, [], BASE, _new_run(conn, "run_aim_restore"), restores=[RESTORE_LIMITS]
        )
        _record_captured(
            conn,
            cas,
            method="POST",
            url=gql,
            path_pattern="/graphql",
            body={"operationName": "UpdateLoanLimits", "variables": {"input": {"maxLoans": 1}}},
            operation="UpdateLoanLimits",
        )
        with pytest.raises(WriteRefused, match="cannot replace"):
            async with restore_env.provision(_lease(_FakeNet(200, ITEM)), "UpdateLoanLimits"):
                pass

    asyncio.run(run())


def test_provision_restore_ledgers_baseline_rejects_live_or_racing_and_restores_on_cancel_and_timeout(
    conn: sqlite3.Connection, tmp_path: Path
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
            "operationName": "UpdateLoanLimits",
            "variables": {"branch": "south", "input": {"itemId": "2", "maxLoans": 3}},
        },
        operation="UpdateLoanLimits",
    )

    def restore_env(run_id: str, restore_s: float = 30.0) -> WriteEnv:
        return WriteEnv(conn, cas, REVIEWED, [], BASE, run_id, restores=[RESTORE_LIMITS], restore_s=restore_s)

    async def run() -> None:
        # 1. Baseline ledgered LIVE during probe, TORN_DOWN on exit, and LIVE/ORPHANED rivals rejected without reading
        run_id = _new_run(conn, "run_r1")
        net = _FakeNet(200, ITEM)
        async with restore_env(run_id).provision(_lease(net), "UpdateLoanLimits") as aimed:
            assert aimed.created_ids == ()
            assert aimed.body == {
                "operationName": "UpdateLoanLimits",
                "variables": {"branch": "north", "input": {"itemId": "1", "maxLoans": 3}},
            }
            [live_fx] = fixtures.live(conn, run_id)
            assert live_fx.teardown_args["restore"] is True and live_fx.teardown_args["persona"] == "admin"
            assert fixtures.remote_spans(conn, run_id) == []  # designated record stays out of sweep terms
            assert fixtures.live_target(conn, "item_limits", "1")
        assert not fixtures.live(conn, run_id) and net.sent == 2  # 1 read + 1 restore

        # Another process/Run holding the record LIVE is rejected before reading Staging
        with db.write(conn):
            fixtures.register(conn, Fixture(run_id, "item_limits", "1", "POST /graphql", {"restore": True}))
        rival_net = _FakeNet(200, ITEM)
        with pytest.raises(WriteRefused, match="LIVE"):
            async with restore_env(_new_run(conn, "run_r_rival")).provision(_lease(rival_net), "UpdateLoanLimits"):
                pass
        assert rival_net.sent == 0
        with db.write(conn):
            conn.execute("UPDATE fixtures_ledger SET status = 'TORN_DOWN'")

        # 2. Failed restore retries once, marks ORPHANED, logs fixture.orphaned, appends warning, blocks next capture
        run_fail = _new_run(conn, "run_r_fail")
        replies = iter([_Reply(200, ITEM), _Reply(500, b""), _Reply(500, b"")])
        fail_net = _FakeNet(on_request=lambda *_: next(replies))
        async with restore_env(run_fail).provision(_lease(fail_net), "UpdateLoanLimits") as aimed:
            pass
        assert fail_net.sent == 3 and aimed.warnings and "ORPHANED" in aimed.warnings[0]
        assert any(e.event_type == "fixture.orphaned" for e in events.for_run(conn, run_fail))
        with pytest.raises(WriteRefused, match="ORPHANED"):
            async with restore_env(_new_run(conn, "run_after_orphan")).provision(
                _lease(_FakeNet(200, ITEM)), "UpdateLoanLimits"
            ):
                pass
        with db.write(conn):
            conn.execute("UPDATE fixtures_ledger SET status = 'TORN_DOWN'")

        # 3. Racing writer between pre-check and ledger insert is caught inside awrite
        run_race, rival = _new_run(conn, "run_race"), _new_run(conn, "run_race_rival")

        def race_read(*_: object) -> _Reply:
            with db.write(conn):
                fixtures.register(conn, Fixture(rival, "item_limits", "1", "POST /graphql", {"restore": True}))
            return _Reply(200, ITEM)

        with pytest.raises(WriteRefused, match="LIVE"):
            async with restore_env(run_race).provision(_lease(_FakeNet(on_request=race_read)), "UpdateLoanLimits"):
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
            return _Reply(200, ITEM)

        cancel_net = _FakeNet(on_request=slow_restore)

        async def body() -> None:
            async with restore_env(run_cancel).provision(_lease(cancel_net), "UpdateLoanLimits"):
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
            return _Reply(200, ITEM)

        async with restore_env(run_stuck, restore_s=0.05).provision(
            _lease(_FakeNet(on_request=hung_restore)), "UpdateLoanLimits"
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
        body={"operationName": "UpdateLoanLimits", "variables": {"input": {"itemId": "1", "maxLoans": 3}}},
        operation="UpdateLoanLimits",
    )
    order: list[str] = []

    async def probe(name: str, run_id: str) -> None:
        env = WriteEnv(conn, cas, REVIEWED, [], BASE, run_id, restores=[RESTORE_LIMITS])
        async with env.provision(_lease(_FakeNet(200, ITEM)), "UpdateLoanLimits"):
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


def test_matrix_borrows_lazily_and_releases_on_partial_borrow_failure(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cas, run_id = CAS(tmp_path / "cas"), _new_run(conn, "run_matrix")
    pid = _record_captured(
        conn,
        cas,
        method="POST",
        url=BASE + "/graphql",
        path_pattern="/graphql",
        body={"operationName": "UpdateItem", "variables": {"id": "42"}},
        operation="UpdateItem",
    )
    borrowed, released = list[str](), list[str]()

    @contextlib.asynccontextmanager
    async def borrow_fails_second(persona: str) -> AsyncIterator[Lease]:
        if persona == "anon":
            raise RuntimeError("no context for anon")
        borrowed.append(persona)
        try:
            yield _lease(_FakeNet(200, b'{"data": {"createItem": {"id": "9"}}}'), persona)
        finally:
            released.append(persona)

    env = WriteEnv(
        conn,
        cas,
        REVIEWED,
        [_create_recipe()],
        BASE,
        run_id,
        personas=("admin", "readonly", "anon"),
        borrow=borrow_fails_second,
    )
    primary = _lease(_FakeNet(200, b'{"data": {"createItem": {"id": "9"}}}'), "admin")

    async def run() -> None:
        # Uncovered page_id borrows zero Leases
        empty_pid = pages.ensure_page(conn, "/empty")
        with pytest.raises(WriteRefused, match="no sensitive call"):
            async with env.matrix(primary, page_id=empty_pid):
                pass
        assert borrowed == []

        # Partial borrow failure unwinds already-borrowed Leases cleanly
        with pytest.raises(RuntimeError, match="no context for anon"):
            async with env.matrix(primary, page_id=pid) as matrix:
                async for _ in matrix:
                    pass
        assert borrowed == ["readonly"] and released == ["readonly"]

    asyncio.run(run())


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
    item = await seed(twin_store.conn, admin, recipes["item"], base_url=base, run_id=run_id)
    member = await seed(twin_store.conn, admin, recipes["member"], base_url=base, run_id=run_id)
    assert item.remote_id in twin.items["north"] and member.remote_id in twin.members
    assert item.teardown_args["body"] == {
        "operationName": "DeleteItem",
        "variables": {"branch": "north", "id": item.remote_id},
    }
    assert member.teardown_op == f"DELETE {twin.origin('members')}/api/members/{member.remote_id}"
    assert [f.fixture_id for f in fixtures.live(twin_store.conn, run_id)] == [member.fixture_id, item.fixture_id]

    twin.members.pop(member.remote_id)  # already gone: a 404 still counts as torn down
    done = await teardown(twin_store.conn, lambda _: admin.network, run_id)
    assert [(f.kind, s) for f, s in done] == [("member", FixtureStatus.TORN_DOWN), ("item", FixtureStatus.TORN_DOWN)]
    assert item.remote_id not in twin.items["north"] and not fixtures.live(twin_store.conn, run_id)


@BROWSER
async def test_a_teardown_that_keeps_failing_is_orphaned_after_one_retry(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    run_id, recipe = new_run(twin_store), seed_recipes(twin)["reservation"]
    denied = DENY_HTTP.path.replace("*", "undo")
    blocked = msgspec.structs.replace(recipe, teardown=SeedCall(method="POST", url=denied + "/{id}"))
    fx = await seed(twin_store.conn, admin, blocked, base_url=twin.origin("app"), run_id=run_id)
    admin.network.drain_blocks()
    done = await teardown(twin_store.conn, lambda _: admin.network, run_id)
    assert done == [(fx, FixtureStatus.ORPHANED)]
    assert len(admin.network.drain_blocks()) == 2  # the first try and one retry
    twin.reservations.pop(fx.remote_id)


@BROWSER
async def test_watch_creates_ledgers_what_the_page_creates(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    run_id, recipes = new_run(twin_store), list(seed_recipes(twin).values())
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog/items/1"))
    frame = members_frame(page)
    async with watch_creates(twin_store.conn, admin, recipes, base_url=twin.origin("app"), run_id=run_id) as w:
        await frame.get_by_test_id("reserve-btn").click()
        await frame.get_by_test_id("confirm-reserve").click()
        await frame.get_by_role("status").filter(has_text="Reserved").wait_for()
    assert [(f.kind, f.remote_id in twin.reservations) for f in w.created] == [("reservation", True)]
    await teardown(twin_store.conn, lambda _: admin.network, run_id)
    assert w.created[0].remote_id not in twin.reservations


@BROWSER
async def test_seed_refuses_a_response_without_an_id(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    recipe = seed_recipes(twin)["item"]
    wrong = msgspec.structs.replace(recipe, id_path="data.createItem.nope")
    before = set(twin.items["north"])
    with pytest.raises(SeedError, match="no id at"):
        await seed(twin_store.conn, admin, wrong, base_url=twin.origin("app"), run_id=new_run(twin_store))
    for stray in set(twin.items["north"]) - before:
        twin.items["north"].pop(stray)


@BROWSER
async def test_a_captured_baseline_is_written_back_and_survives_a_crash(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    base, item = twin.origin("app"), twin.items["north"]["1"]
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog/items/1/settings"))
    await members_frame(page).get_by_test_id("save-limits").click()
    await members_frame(page).get_by_role("status").filter(has_text="Saved").wait_for()
    await admin.network.idle()

    async def set_max_loans(n: int) -> None:
        inp = {"itemId": "1", "maxLoans": n}
        change = {"operationName": "UpdateLoanLimits", "variables": {"branch": "north", "input": inp}}
        assert (await send(admin.network, "POST", base + "/graphql", change))[0] == 200 and item["maxLoans"] == n

    run_id = new_run(twin_store)
    try:
        env = WriteEnv(twin_store.conn, twin_store.cas, REVIEWED, [], base, run_id, restores=[RESTORE_LIMITS])
        async with env.provision(admin, "UpdateLoanLimits"):
            assert len(fixtures.live(twin_store.conn, run_id)) == 1
            await set_max_loans(9)
        assert item["maxLoans"] == 5 and not fixtures.live(twin_store.conn, run_id)

        # Simulate a crash during restore (timeout=0): LIVE row stays for `seed teardown`
        crashed = new_run(twin_store)
        crashed_env = WriteEnv(
            twin_store.conn, twin_store.cas, REVIEWED, [], base, crashed, restores=[RESTORE_LIMITS], restore_s=0.0
        )
        async with crashed_env.provision(admin, "UpdateLoanLimits"):
            await set_max_loans(9)
        [row] = fixtures.live(twin_store.conn, crashed)
        assert row.teardown_args["persona"] == "admin" and row.teardown_args["restore"] is True
        done = await teardown(twin_store.conn, lambda _: admin.network, crashed)
        assert [s for _, s in done] == [FixtureStatus.TORN_DOWN] and item["maxLoans"] == 5
    finally:
        item["maxLoans"] = 5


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
    asyncio.run(responses(PARTIAL))  # created beside an errors[]: ledgered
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
