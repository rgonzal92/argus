"""Environment seeding (spec section 8.6) against the twin: a recipe creates a record through the network layer and
enters it in the fixtures ledger with its teardown resolved; records the page itself creates are entered too;
teardown removes LIVE fixtures newest first, counts an already-gone record as torn down and orphans one it cannot
remove after one retry."""

import asyncio
import sqlite3
from types import SimpleNamespace
from typing import cast

import msgspec
import pytest
from playwright.async_api import Error as PlaywrightError

from argus.core.config import SeedCall, SeedRecipe
from argus.core.enums import FixtureStatus
from argus.core.models import JsonValue
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import SeedError, call_matches, enter, seed, teardown, value_at, watch_creates
from argus.integrations.netlayer import Block, Blocked, Net
from argus.store import db, events, fixtures
from argus.store.db import now_ms
from synthetic_twin.app.server import Twin
from twin_browser import *  # noqa: F403
from twin_browser import BROWSER, DENY_HTTP, TwinStore, app_url, members_frame, new_run, seed_recipes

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


class _Reply:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self._body = status, body

    async def body(self) -> bytes:
        return self._body

    async def dispose(self) -> None:
        pass


class _FakeNet:
    """Answers every call with one status and body, and counts the calls."""

    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status, self.reply, self.sent = status, body, 0

    async def request(self, method: str, url: str, **_: object) -> _Reply:
        self.sent += 1
        return _Reply(self.status, self.reply)


def test_teardown_counts_a_graphql_error_as_not_removed(conn: sqlite3.Connection) -> None:
    gql = SeedCall(method="POST", url="/graphql", body={"operationName": "DeleteItem", "variables": {"id": "{id}"}})
    recipe = SeedRecipe(kind="item", create=gql, id_path="data.id", teardown=gql, persona="admin")

    def run_with(net: _FakeNet) -> FixtureStatus:
        run_id = f"run_{net.status}_{len(net.reply)}"
        with db.write(conn):
            conn.execute(
                "INSERT INTO runs(run_id, mode, persona, created_ms, updated_ms) VALUES (?, 'EXPLORE', 'admin', ?, ?)",
                (run_id, now_ms(), now_ms()),
            )
        enter(conn, recipe, "7", "http://app.example.com", run_id)
        [(_, status)] = asyncio.run(teardown(conn, lambda _: cast(Net, net), run_id))
        return status

    refused = _FakeNet(200, b'{"errors": [{"message": "forbidden"}]}')
    assert run_with(refused) is FixtureStatus.ORPHANED and refused.sent == 2  # the first try and one retry
    assert run_with(_FakeNet(200, b'{"data": {"deleteItem": true}}')) is FixtureStatus.TORN_DOWN
    assert run_with(_FakeNet(404)) is FixtureStatus.TORN_DOWN  # already gone


class _TimedOut(_FakeNet):
    async def request(self, method: str, url: str, **_: object) -> _Reply:
        self.sent += 1
        raise PlaywrightError("Timeout 10000ms exceeded")


class _Blocking(_FakeNet):
    async def request(self, method: str, url: str, **_: object) -> _Reply:
        raise Blocked(Block(rule="deny.http", entry="POST /graphql", method=method, url=url))


def test_a_create_that_may_have_landed_without_an_id_is_logged_orphaned(conn: sqlite3.Connection) -> None:
    create = SeedCall(method="POST", url="/graphql", body={"operationName": "CreateItem"})
    undo = SeedCall(method="POST", url="/graphql", body={"operationName": "DeleteItem", "variables": {"id": "{id}"}})
    recipe = SeedRecipe(kind="item", create=create, id_path="data.createItem.id", teardown=undo, persona="admin")

    def orphaned_after(net: _FakeNet) -> list[JsonValue]:
        run_id = f"run_{type(net).__name__}_{net.status}"
        with db.write(conn):
            conn.execute(
                "INSERT INTO runs(run_id, mode, persona, created_ms, updated_ms) VALUES (?, 'EXPLORE', 'admin', ?, ?)",
                (run_id, now_ms(), now_ms()),
            )
        lease = cast(Lease, SimpleNamespace(network=net))
        with pytest.raises(SeedError):
            asyncio.run(seed(conn, lease, recipe, base_url="http://app.example.com", run_id=run_id))
        assert not fixtures.live(conn, run_id)
        return [e.payload["missed"] for e in events.for_run(conn, run_id) if e.event_type == "fixture.orphaned"]

    [[timed_out]] = orphaned_after(_TimedOut(0))
    assert "item: POST /graphql" in str(timed_out) and "Timeout" in str(timed_out)
    [[no_id]] = orphaned_after(_FakeNet(200, b'{"data": {"createItem": {}}}'))
    assert "no id" in str(no_id)
    assert orphaned_after(_FakeNet(403, b'{"error": "forbidden"}')) == []  # refused: nothing was created
    assert orphaned_after(_Blocking(0)) == []  # never sent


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
    for stray in set(twin.items["north"]) - before:  # created, but argus could not tell which record it was
        twin.items["north"].pop(stray)
