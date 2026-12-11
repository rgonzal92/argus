"""Environment seeding (spec section 8.6): records argus creates in the app, and their removal.

`seed` creates one record from a seed recipe through the network layer (opening the recipe's warm route first),
reads its id at the recipe's `id_path` and enters it in `fixtures_ledger` with its teardown call resolved.
`watch_creates` does the same for records the page itself creates while it runs, for any call a recipe lists in
`created_by`. `teardown` removes a Run's LIVE fixtures newest first: a 2xx without a GraphQL errors[], a 404 or a
410 marks a fixture TORN_DOWN, anything else ORPHANED after one retry. Teardown only touches what the ledger holds.

A designated record that cannot be created (a restore recipe) is probed in place: `capture_baseline` reads it and
enters the call that writes that baseline back as a LIVE fixture before anything changes it, so `teardown` after a
crash restores it like any other fixture; `restore_finally` writes it back when the probe ends. A record some Run
still holds LIVE is never captured: its value may be a probe's, not the baseline."""

import asyncio
import contextlib
import sqlite3
import weakref
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from typing import Any
from urllib.parse import urljoin, urlsplit

import msgspec
from playwright.async_api import APIResponse, Error, Response

from argus.core.config import RestoreRecipe, SeedCall, SeedRecipe
from argus.core.enums import FixtureStatus
from argus.core.fingerprint import normalize_route
from argus.core.jsondoc import MISSING, SeedError, parse_json, raw_at, resolve_baseline, value_at
from argus.core.models import Fixture, JsonValue, encode_json
from argus.integrations.browser_pool import Lease
from argus.integrations.netlayer import Blocked, Net, classify
from argus.store import events, fixtures
from argus.store.write_queue import awrite

GONE = frozenset({404, 410})  # the record is already gone: nothing left to remove
JSON_HEADERS = {"content-type": "application/json"}
WARM_QUIET_MS = 300
RESTORE_S = 30.0  # how long a probe waits for its restore; past that the LIVE row is left for `seed teardown`
_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _route_key(path: str) -> str:
    """A path or route pattern with every parameter (':itemId', '42') reduced to ':id'."""
    return "/".join(":id" if s.startswith(":") else s for s in normalize_route(path).split("/"))


def call_matches(key: str, method: str, url: str, operation: str) -> bool:
    """Does a recipe entry (an operation name, or 'METHOD /path' with ':param' segments) name this call?"""
    want_method, sep, path = key.partition(" ")
    if sep and path.startswith("/"):
        return want_method in ("*", method.upper()) and _route_key(path) == _route_key(urlsplit(url).path or "/")
    return bool(operation) and key == operation


async def aenter(conn: sqlite3.Connection, recipe: SeedRecipe, remote_id: str, base_url: str, run_id: str) -> Fixture:
    """Enter a created record in the ledger with the recipe's teardown call, its '{id}' resolved. Waits for the
    write lock without blocking the event loop."""
    call = recipe.teardown
    url = urljoin(base_url, call.url.replace("{id}", remote_id))
    args: dict[str, JsonValue] = {
        "method": call.method,
        "url": url,
        "body": resolve_baseline(call.body, MISSING, remote_id),
    }
    fx = Fixture(run_id, recipe.kind, remote_id, f"{call.method} {url}", args)
    async with awrite(conn):
        return msgspec.structs.replace(fx, fixture_id=fixtures.register(conn, fx))


def accepted(status: int, raw: bytes) -> bool:
    """A 2xx without a GraphQL errors[]."""
    return 200 <= status < 300 and not (isinstance(doc := parse_json(raw), dict) and doc.get("errors"))


async def send(net: Net, method: str, url: str, body: JsonValue = None) -> tuple[int, bytes]:
    """A direct JSON call through the network layer: (status, body). Raises Blocked or a Playwright Error."""
    data = encode_json(body) if body is not None else None
    resp: APIResponse = await net.request(method, url, body=data, headers=JSON_HEADERS if data else None)
    try:
        return resp.status, await resp.body()
    finally:
        await resp.dispose()


async def seed(conn: sqlite3.Connection, lease: Lease, recipe: SeedRecipe, *, base_url: str, run_id: str) -> Fixture:
    """Create one record as the recipe says, on a lease of the recipe's persona, and enter it in the ledger. A create
    that went out but may have landed without argus learning its id (no response, or a 2xx without one) is logged
    as a fixture.orphaned event before the SeedError; a refused or never-sent one is not."""
    await _warm(lease, base_url, recipe.warm_route)
    call: SeedCall = recipe.create
    url = urljoin(base_url, call.url)
    try:
        status, raw = await send(lease.network, call.method, url, call.body)
    except Blocked as e:
        raise SeedError(f"seed {recipe.kind}: {e}") from None
    except Error as e:
        await _orphaned(conn, run_id, f"{recipe.kind}: {call.method} {urlsplit(url).path} got no response ({e})")
        raise SeedError(f"seed {recipe.kind}: {e}") from None
    remote_id = value_at(parse_json(raw), recipe.id_path) if 200 <= status < 300 else None  # an id: it exists
    if remote_id is None:
        if accepted(status, raw):  # an id-less GraphQL errors[] is a refusal: nothing was created
            await _orphaned(conn, run_id, f"{recipe.kind}: {call.method} {urlsplit(url).path} returned no id")
        raise SeedError(f"seed {recipe.kind}: HTTP {status}, no id at {recipe.id_path!r}")
    return await aenter(conn, recipe, remote_id, base_url, run_id)


async def _warm(lease: Lease, base_url: str, route: str) -> None:
    if route:
        await (await lease.page()).goto(urljoin(base_url, route))
        await lease.network.idle(WARM_QUIET_MS)


async def _orphaned(conn: sqlite3.Connection, run_id: str, *missed: str) -> None:
    """A record argus may have created, or changed, and cannot undo: the person undoes it by hand."""
    async with awrite(conn):
        events.append(conn, run_id, "daemon", "fixture.orphaned", {"missed": list(missed)})


@contextlib.asynccontextmanager
async def target_lock(kind: str, target_id: str) -> AsyncIterator[None]:
    """Hold a designated record from its capture to its restore, so no other probe on this event loop captures a
    probe's value as the baseline. Each loop has its own locks (a lock is bound to the loop that first uses it)."""
    locks = _LOCKS.setdefault(asyncio.get_running_loop(), {})
    async with locks.setdefault((kind, target_id), asyncio.Lock()):
        yield


async def capture_baseline(
    conn: sqlite3.Connection, lease: Lease, recipe: RestoreRecipe, *, base_url: str, run_id: str
) -> Fixture:
    """Read the designated record on a lease of the recipe's persona and enter the call that writes its baseline
    back as a LIVE fixture, before anything changes it. SeedError when the read fails or has no baseline, or while
    any Run holds the record LIVE (checked before the read, and again as the row goes in)."""
    tid, read, call, where = recipe.target_id, recipe.read, recipe.restore, f"restore {recipe.kind} {recipe.target_id}"
    held = SeedError(f"{where}: a Run holds it LIVE or ORPHANED, its value may be a probe's; restore it first")
    if fixtures.live_target(conn, recipe.kind, tid):
        raise held
    await _warm(lease, base_url, recipe.warm_route)
    try:
        status, raw = await send(
            lease.network,
            read.method,
            urljoin(base_url, read.url.replace("{id}", tid)),
            resolve_baseline(read.body, MISSING, tid),
        )
    except (Blocked, Error) as e:
        raise SeedError(f"{where}: {e}") from None
    got = raw_at(parse_json(raw), recipe.baseline_path) if accepted(status, raw) else MISSING
    if got is MISSING or got is None:
        raise SeedError(f"{where}: HTTP {status}, no baseline at {recipe.baseline_path!r}")
    url = urljoin(base_url, call.url.replace("{id}", tid))
    fx = Fixture(
        run_id,
        recipe.kind,
        tid,
        f"{call.method} {url}",
        {
            "method": call.method,
            "url": url,
            "body": resolve_baseline(call.body, got, tid),
            "persona": recipe.persona,  # teardown after a crash replays it as this persona
            "restore": True,  # fixtures.remote_ids leaves the designated record out of the log sweep
        },
        tenant=recipe.tenant or None,
    )
    async with awrite(conn):
        if fixtures.live_target(conn, recipe.kind, tid):
            raise held
        return msgspec.structs.replace(fx, fixture_id=fixtures.register(conn, fx))


class CreateWatch:
    """Records created by the page's own calls while the watch runs; see `watch_creates`."""

    def __init__(
        self, conn: sqlite3.Connection, net: Net, recipes: Sequence[SeedRecipe], *, base_url: str, run_id: str
    ) -> None:
        self.conn, self.network, self.recipes, self.base_url, self.run_id = conn, net, recipes, base_url, run_id
        self.created: list[Fixture] = []
        self.missed: list[str] = []  # creating calls whose response carried no id
        self._tasks: set[asyncio.Task[None]] = set()

    def _on_response(self, response: Response) -> None:
        req = response.request
        if self.network.faulted(req) or not 200 <= response.status < 300:
            return
        shape = classify(self.network.cfg, req.method, req.url, req.post_data_buffer)
        for recipe in self.recipes:
            if any(call_matches(k, shape.method, req.url, shape.operation) for k in recipe.created_by):
                self._spawn(self._record(response, recipe))
                return

    async def _record(self, response: Response, recipe: SeedRecipe) -> None:
        try:
            raw = await response.body()
        except Error:
            raw = b""
        if not 200 <= response.status < 300:
            return
        if (remote_id := value_at(parse_json(raw), recipe.id_path)) is None:  # an id: created, even beside errors[]
            if accepted(response.status, raw):  # an id-less GraphQL errors[] is a refusal: nothing was created
                self.missed.append(
                    f"{recipe.kind}: {response.request.method} {urlsplit(response.url).path} returned no id"
                )
        else:
            try:
                self.created.append(await aenter(self.conn, recipe, remote_id, self.base_url, self.run_id))
            except (sqlite3.Error, SeedError) as e:  # settle() would drop it: the person removes it by hand
                self.missed.append(f"{recipe.kind} {remote_id}: created, not ledgered ({e})")

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def settle(self) -> None:
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


@contextlib.asynccontextmanager
async def watch_creates(
    conn: sqlite3.Connection, lease: Lease, recipes: Sequence[SeedRecipe], *, base_url: str, run_id: str
) -> AsyncIterator[CreateWatch]:
    """Ledger every record the lease's pages create, by a call a recipe lists in `created_by`, until the block ends
    and its responses are read. A create whose response holds no id goes to `missed` and a fixture.orphaned event."""
    watch = CreateWatch(conn, lease.network, recipes, base_url=base_url, run_id=run_id)
    lease.context.on("response", watch._on_response)
    try:
        yield watch
    finally:
        lease.context.remove_listener("response", watch._on_response)
        await watch.settle()
        if watch.missed:
            await _orphaned(conn, run_id, *watch.missed)


async def _undo(net: Net, fx: Fixture) -> bool:
    args = fx.teardown_args
    try:
        status, raw = await send(net, str(args["method"]), str(args["url"]), args.get("body"))
    except (Blocked, Error):
        return False
    # shortcut: a 404 or 410 counts as done, so a deleted designated record counts as restored.
    return accepted(status, raw) or status in GONE


async def restore_one(conn: sqlite3.Connection, net: Net, fx: Fixture) -> FixtureStatus:
    """Undo one fixture (a removal, or a baseline written back), retrying once, and mark it TORN_DOWN or ORPHANED;
    an orphaned restore is logged as fixture.orphaned with the call to make by hand."""
    status = FixtureStatus.TORN_DOWN if await _undo(net, fx) or await _undo(net, fx) else FixtureStatus.ORPHANED
    async with awrite(conn):
        fixtures.mark(conn, fx.fixture_id, status)
    if status is FixtureStatus.ORPHANED and fx.teardown_args.get("restore") is True:
        await _orphaned(conn, fx.run_id, f"{fx.kind} {fx.remote_id}: restore failed ({fx.teardown_op})")
    return status


async def restore_finally(conn: sqlite3.Connection, net: Net, fx: Fixture) -> FixtureStatus:
    """`restore_one` for a probe's `finally`: run to its end even when the probe is cancelled meanwhile (the cancel
    goes on after it), within RESTORE_S. Past that it is stopped and the fixture stays LIVE for `teardown`."""
    task = asyncio.get_running_loop().create_task(restore_one(conn, net, fx))
    try:
        await asyncio.wait({task}, timeout=RESTORE_S)
    except asyncio.CancelledError:
        await asyncio.wait({task}, timeout=RESTORE_S)  # the lease the restore runs on stays open until it is done
        raise
    finally:
        task.cancel()  # a no-op once it is done
    return task.result() if task.done() and not task.cancelled() else FixtureStatus.LIVE


async def teardown(
    conn: sqlite3.Connection, net_for: Callable[[Fixture], Net], run_id: str
) -> list[tuple[Fixture, FixtureStatus]]:
    """Remove the Run's LIVE fixtures, last created first, each through `net_for(fixture)`: a lease of the persona
    of the recipe of its kind (a restore fixture names its persona in its teardown_args)."""
    return [(fx, await restore_one(conn, net_for(fx), fx)) for fx in fixtures.live(conn, run_id)]
