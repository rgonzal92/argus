"""Environment seeding (spec section 8.6) against the twin: a recipe creates a record through the network layer and
enters it in the fixtures ledger with its teardown resolved; records the page itself creates are entered too;
teardown removes LIVE fixtures newest first, counts an already-gone record as torn down and orphans one it cannot
remove after one retry. A designated record's baseline is captured and its restore ledgered LIVE before anything
changes it, written back in a probe's finally (even when cancelled), and by teardown after a crash."""

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import msgspec
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Response

from argus.core.config import SeedCall, SeedRecipe
from argus.core.enums import FixtureStatus
from argus.core.jsondoc import MISSING, SeedError, leaf_keys, raw_at, resolve_baseline, value_at
from argus.core.models import Fixture
from argus.integrations import env_seed
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import (
    CreateWatch,
    aenter,
    call_matches,
    capture_baseline,
    restore_finally,
    restore_one,
    seed,
    send,
    target_lock,
    teardown,
    watch_creates,
)
from argus.integrations.netlayer import Block, Blocked, Net
from argus.store import db, events, fixtures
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
        asyncio.run(aenter(conn, recipe, "7", "http://app.example.com", run_id))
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

    def orphaned_after(net: _FakeNet) -> list[str]:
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
        return [str(e.payload["missed"]) for e in events.for_run(conn, run_id) if e.event_type == "fixture.orphaned"]

    [timed_out] = orphaned_after(_TimedOut(0))
    assert "item: POST /graphql got no response" in timed_out and "Timeout" in timed_out
    [no_id] = orphaned_after(_FakeNet(200, b'{"data": {"createItem": {}}}'))
    assert "item: POST /graphql returned no id" in no_id
    assert orphaned_after(_FakeNet(403, b'{"error": "forbidden"}')) == []  # refused: nothing was created
    assert orphaned_after(_Blocking(0)) == []  # never sent


# ---------------------------------------------------------------- baseline restore, without a browser


def _new_run(conn: sqlite3.Connection, run_id: str) -> str:
    with db.write(conn):
        conn.execute(
            "INSERT INTO runs(run_id, mode, persona, created_ms, updated_ms) VALUES (?, 'EXPLORE', 'admin', ?, ?)",
            (run_id, now_ms(), now_ms()),
        )
    return run_id


def _on(net: _FakeNet) -> Lease:
    return cast(Lease, SimpleNamespace(network=net))


def _capture(conn: sqlite3.Connection, run_id: str, net: _FakeNet | None = None) -> Fixture:
    return asyncio.run(
        capture_baseline(conn, _on(net or _FakeNet(200, ITEM)), RESTORE_LIMITS, base_url=BASE, run_id=run_id)
    )


def test_leaf_keys_counts_scalar_lists_and_empty_containers_as_values() -> None:
    doc = {"A": 1, "tags": ["x", "y"], "e": [], "o": {}, "n": {"B": 2}, "rows": [{"c": 3}, {"c": 4}]}
    assert leaf_keys(doc) == ["a", "tags", "e", "o", "b", "c", "c"]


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


def test_capture_baseline_ledgers_the_restore_before_any_write(conn: sqlite3.Connection) -> None:
    run_id = _new_run(conn, "run_capture")
    fx = _capture(conn, run_id)
    body = {
        "operationName": "UpdateLoanLimits",
        "variables": {
            "branch": "north",
            "input": {"itemId": "1", "maxLoans": 5, "loanDays": 14, "visibility": "PUBLIC"},
        },
    }
    assert (fx.kind, fx.remote_id, fx.teardown_op) == ("item_limits", "1", f"POST {BASE}/graphql")
    assert fx.teardown_args == {
        "method": "POST",
        "url": f"{BASE}/graphql",
        "body": body,
        "persona": "admin",
        "restore": True,
    }
    assert fixtures.live(conn, run_id) == [fx]
    assert fixtures.remote_ids(conn, run_id) == []  # the designated record's id is no sweep term
    assert fixtures.live_target(conn, "item_limits", "1") and not fixtures.live_target(conn, "item_limits", "2")

    held = _FakeNet(200, ITEM)
    with pytest.raises(SeedError, match="LIVE"):  # another Run may have changed it: its value is no baseline
        _capture(conn, _new_run(conn, "run_other"), held)
    assert held.sent == 0
    with db.write(conn):
        fixtures.mark(conn, fx.fixture_id, FixtureStatus.ORPHANED)
    with pytest.raises(SeedError, match="ORPHANED"):  # its restore failed: the record may still hold a probe's value
        _capture(conn, _new_run(conn, "run_after_orphan"), held)
    assert held.sent == 0
    conn.execute("UPDATE fixtures_ledger SET status = 'TORN_DOWN' WHERE fixture_id = ?", (fx.fixture_id,))
    for reply in (b'{"data": {"item": null}}', b'{"errors": [{"message": "no"}]}'):
        with pytest.raises(SeedError, match="no baseline"):
            _capture(conn, run_id, _FakeNet(200, reply))
    assert not fixtures.live(conn, run_id)
    assert not [e for e in events.for_run(conn, run_id) if e.event_type == "fixture.orphaned"]  # a read changes nothing


def test_capture_baseline_checks_again_when_it_ledgers(conn: sqlite3.Connection) -> None:
    """A capture in another process can ledger the record between the first check and this one's row."""
    run_id, rival = _new_run(conn, "run_late"), _new_run(conn, "run_rival")

    class _Racing(_FakeNet):
        async def request(self, method: str, url: str, **kw: object) -> _Reply:
            with db.write(conn):
                fixtures.register(conn, Fixture(rival, "item_limits", "1", "POST /graphql", {"restore": True}))
            return await super().request(method, url, **kw)

    with pytest.raises(SeedError, match="LIVE"):
        _capture(conn, run_id, _Racing(200, ITEM))
    assert not fixtures.live(conn, run_id)


def test_restore_one_marks_the_ledger_and_orphans_after_one_retry(conn: sqlite3.Connection) -> None:
    run_id = _new_run(conn, "run_restore")
    fx = _capture(conn, run_id)
    refused = _FakeNet(500)
    assert asyncio.run(restore_one(conn, cast(Net, refused), fx)) is FixtureStatus.ORPHANED and refused.sent == 2
    [missed] = [e.payload["missed"] for e in events.for_run(conn, run_id) if e.event_type == "fixture.orphaned"]
    assert "item_limits 1: restore failed" in str(missed) and "POST " in str(missed)
    with db.write(conn):
        conn.execute("UPDATE fixtures_ledger SET status = 'LIVE' WHERE fixture_id = ?", (fx.fixture_id,))
    assert asyncio.run(restore_one(conn, cast(Net, _FakeNet(200, b"{}")), fx)) is FixtureStatus.TORN_DOWN
    assert not fixtures.live(conn, run_id)


class _Slow(_FakeNet):
    def __init__(self, status: int, body: bytes = b"", delay_s: float = 0.2) -> None:
        super().__init__(status, body)
        self.delay_s = delay_s

    async def request(self, method: str, url: str, **kw: object) -> _Reply:
        await asyncio.sleep(self.delay_s)
        return await super().request(method, url, **kw)


def test_a_cancelled_probe_restores_before_the_cancel_lands(conn: sqlite3.Connection) -> None:
    run_id = _new_run(conn, "run_cancelled")
    fx, slow = _capture(conn, run_id), _Slow(200, b'{"data": {}}')

    async def cancel_midway() -> None:
        task = asyncio.get_running_loop().create_task(restore_finally(conn, cast(Net, slow), fx))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_midway())
    assert slow.sent == 1 and not fixtures.live(conn, run_id)  # restored and TORN_DOWN, then the cancel


def test_a_restore_past_its_time_stays_live_for_seed_teardown(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _new_run(conn, "run_stuck")
    fx = _capture(conn, run_id)
    monkeypatch.setattr(env_seed, "RESTORE_S", 0.05)
    assert asyncio.run(restore_finally(conn, cast(Net, _Slow(200, b"{}", 5.0)), fx)) is FixtureStatus.LIVE
    assert fixtures.live(conn, run_id) == [fx]


def test_target_lock_holds_one_designated_record_at_a_time() -> None:
    order: list[str] = []

    async def probe(name: str) -> None:
        async with target_lock("item_limits", "1"):
            order.append(f"{name} in")
            await asyncio.sleep(0.01)
            order.append(f"{name} out")

    async def both() -> None:
        await asyncio.gather(probe("a"), probe("b"))

    for _ in range(2):  # each event loop gets its own locks
        order.clear()
        asyncio.run(both())
        assert order == ["a in", "a out", "b in", "b out"]


def test_ledger_writes_wait_for_another_writer_without_blocking_the_loop(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    run_id = _new_run(conn, "run_contended")
    created = _FakeNet(200, b'{"data": {"createItem": {"id": "9"}}}')
    gql = SeedCall(method="POST", url="/graphql", body={"operationName": "CreateItem"})
    undo = SeedCall(method="POST", url="/graphql", body={"operationName": "DeleteItem", "variables": {"id": "{id}"}})
    recipe = SeedRecipe(kind="item", create=gql, id_path="data.createItem.id", teardown=undo, persona="admin")
    other = db.connect(tmp_path / "argus.db")
    ticks = [0]

    async def tick() -> None:
        while True:
            await asyncio.sleep(0.01)
            ticks[0] += 1

    async def contended() -> list[Fixture]:
        ticker = asyncio.get_running_loop().create_task(tick())
        other.execute("BEGIN IMMEDIATE")
        asyncio.get_running_loop().call_later(0.3, other.execute, "COMMIT")
        try:
            return [
                await capture_baseline(conn, _on(_FakeNet(200, ITEM)), RESTORE_LIMITS, base_url=BASE, run_id=run_id),
                await seed(conn, _on(created), recipe, base_url=BASE, run_id=run_id),
            ]
        finally:
            ticker.cancel()

    try:
        restore, item = asyncio.run(contended())
    finally:
        other.close()
    assert ticks[0] >= 10 and [f.remote_id for f in fixtures.live(conn, run_id)] == ["9", "1"]
    assert (restore.kind, item.kind) == ("item_limits", "item")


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


@BROWSER
async def test_a_captured_baseline_is_written_back_and_survives_a_crash(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    base, item = twin.origin("app"), twin.items["north"]["1"]

    async def set_max_loans(n: int) -> None:
        inp = {"itemId": "1", "maxLoans": n}
        change = {"operationName": "UpdateLoanLimits", "variables": {"branch": "north", "input": inp}}
        assert (await send(admin.network, "POST", base + "/graphql", change))[0] == 200 and item["maxLoans"] == n

    run_id = new_run(twin_store)
    try:
        fx = await capture_baseline(twin_store.conn, admin, RESTORE_LIMITS, base_url=base, run_id=run_id)
        assert fixtures.live(twin_store.conn, run_id) == [fx]
        await set_max_loans(9)
        assert await restore_one(twin_store.conn, admin.network, fx) is FixtureStatus.TORN_DOWN
        assert item["maxLoans"] == 5 and not fixtures.live(twin_store.conn, run_id)

        crashed = new_run(twin_store)  # captured and changed, then killed before its finally ran
        await capture_baseline(twin_store.conn, admin, RESTORE_LIMITS, base_url=base, run_id=crashed)
        await set_max_loans(9)
        [row] = fixtures.live(twin_store.conn, crashed)
        assert row.teardown_args["persona"] == "admin" and row.teardown_args["restore"] is True
        done = await teardown(twin_store.conn, lambda _: admin.network, crashed)  # what `seed teardown` replays
        assert [s for _, s in done] == [FixtureStatus.TORN_DOWN] and item["maxLoans"] == 5
    finally:
        item["maxLoans"] = 5


# ---------------------------------------------------------------- a GraphQL refusal creates nothing


def _create_recipe() -> SeedRecipe:
    create = SeedCall(method="POST", url="/graphql", body={"operationName": "CreateItem"})
    undo = SeedCall(method="POST", url="/graphql", body={"operationName": "DeleteItem", "variables": {"id": "{id}"}})
    return SeedRecipe(kind="item", create=create, id_path="data.createItem.id", teardown=undo, persona="admin")


REFUSED = b'{"data": {"createItem": null}, "errors": [{"message": "duplicate"}]}'
PARTIAL = b'{"data": {"createItem": {"id": "9"}}, "errors": [{"message": "audit log write failed"}]}'


def test_a_seed_refused_with_a_graphql_error_is_no_orphan(conn: sqlite3.Connection) -> None:
    run_id = _new_run(conn, "run_refused")
    with pytest.raises(SeedError, match="HTTP 200, no id"):
        asyncio.run(seed(conn, _on(_FakeNet(200, REFUSED)), _create_recipe(), base_url=BASE, run_id=run_id))
    assert not [e for e in events.for_run(conn, run_id) if e.event_type == "fixture.orphaned"]
    fx = asyncio.run(seed(conn, _on(_FakeNet(200, PARTIAL)), _create_recipe(), base_url=BASE, run_id=run_id))
    assert (fx.kind, fx.remote_id) == ("item", "9")  # GraphQL allows data beside errors[]: the record exists


def test_a_watched_create_is_ledgered_or_missed_never_dropped(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    async def ledger_fails(*_: object) -> Fixture:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(env_seed, "aenter", ledger_fails)
    asyncio.run(responses(b'{"data": {"createItem": {"id": "7"}}}'))
    assert watch.created == [] and watch.missed == ["item 7: created, not ledgered (disk I/O error)"]
