"""Environment seeding (spec section 8.6): records argus creates in the app, and their removal.

`seed` creates one record from a seed recipe through the network layer (opening the recipe's warm route first),
reads its id at the recipe's `id_path` and enters it in `fixtures_ledger` with its teardown call resolved.
`watch_creates` does the same for records the page itself creates while it runs, for any call a recipe lists in
`created_by`. `teardown` removes a Run's LIVE fixtures newest first: a 2xx without a GraphQL errors[], a 404 or a
410 marks a fixture TORN_DOWN, anything else ORPHANED after one retry. Teardown only touches what the ledger holds."""

import asyncio
import contextlib
import sqlite3
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from typing import Any
from urllib.parse import urljoin, urlsplit

import msgspec
from playwright.async_api import APIResponse, Error, Response

from argus.core.config import SeedCall, SeedRecipe
from argus.core.enums import FixtureStatus
from argus.core.fingerprint import normalize_route
from argus.core.models import Fixture, JsonValue, encode_json
from argus.integrations.browser_pool import Lease
from argus.integrations.netlayer import Blocked, Net, classify
from argus.store import db, events, fixtures
from argus.store.write_queue import awrite

GONE = frozenset({404, 410})  # the record is already gone: nothing left to remove
JSON_HEADERS = {"content-type": "application/json"}
WARM_QUIET_MS = 300


class SeedError(Exception):
    """A record could not be created, or its id was not in the response."""


def _route_key(path: str) -> str:
    """A path or route pattern with every parameter (':itemId', '42') reduced to ':id'."""
    return "/".join(":id" if s.startswith(":") else s for s in normalize_route(path).split("/"))


def call_matches(key: str, method: str, url: str, operation: str) -> bool:
    """Does a recipe entry (an operation name, or 'METHOD /path' with ':param' segments) name this call?"""
    want_method, sep, path = key.partition(" ")
    if sep and path.startswith("/"):
        return want_method in ("*", method.upper()) and _route_key(path) == _route_key(urlsplit(url).path or "/")
    return bool(operation) and key == operation


def value_at(doc: object, path: str) -> str | None:
    """The scalar at a dotted path ('data.createItem.id'; a number indexes a list) as text, or None."""
    for part in path.split("."):
        if isinstance(doc, dict):
            doc = doc.get(part)
        elif isinstance(doc, list) and part.isdigit() and int(part) < len(doc):
            doc = doc[int(part)]
        else:
            return None
    return str(doc) if isinstance(doc, str | int) and not isinstance(doc, bool) and str(doc) else None


def _fill(value: JsonValue, remote_id: str) -> JsonValue:
    if isinstance(value, str):
        return value.replace("{id}", remote_id)
    if isinstance(value, list):
        return [_fill(v, remote_id) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, remote_id) for k, v in value.items()}
    return value


def enter(conn: sqlite3.Connection, recipe: SeedRecipe, remote_id: str, base_url: str, run_id: str) -> Fixture:
    """Enter a created record in the ledger with the recipe's teardown call, its '{id}' resolved."""
    call = recipe.teardown
    url = urljoin(base_url, call.url.replace("{id}", remote_id))
    args: dict[str, JsonValue] = {"method": call.method, "url": url, "body": _fill(call.body, remote_id)}
    fx = Fixture(
        run_id=run_id, kind=recipe.kind, remote_id=remote_id, teardown_op=f"{call.method} {url}", teardown_args=args
    )
    with db.write(conn):
        return msgspec.structs.replace(fx, fixture_id=fixtures.register(conn, fx))


def parse_json(raw: bytes) -> JsonValue:
    try:
        doc: JsonValue = msgspec.json.decode(raw)
    except msgspec.DecodeError:
        return None
    return doc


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
    if recipe.warm_route:
        page = await lease.page()
        await page.goto(urljoin(base_url, recipe.warm_route))
        await lease.network.idle(WARM_QUIET_MS)
    call: SeedCall = recipe.create
    url = urljoin(base_url, call.url)
    try:
        status, raw = await send(lease.network, call.method, url, call.body)
    except Blocked as e:
        raise SeedError(f"seed {recipe.kind}: {e}") from None
    except Error as e:
        _orphaned(conn, run_id, f"{recipe.kind}: {call.method} {urlsplit(url).path} got no response ({e})")
        raise SeedError(f"seed {recipe.kind}: {e}") from None
    remote_id = value_at(parse_json(raw), recipe.id_path) if 200 <= status < 300 else None
    if remote_id is None:
        if 200 <= status < 300:
            _orphaned(conn, run_id, f"{recipe.kind}: {call.method} {urlsplit(url).path} returned no id")
        raise SeedError(f"seed {recipe.kind}: HTTP {status}, no id at {recipe.id_path!r}")
    return enter(conn, recipe, remote_id, base_url, run_id)


def _orphaned(conn: sqlite3.Connection, run_id: str, *missed: str) -> None:
    """A record argus may have created and cannot remove: the person removes it by hand."""
    with db.write(conn):
        events.append(conn, run_id, "daemon", "fixture.orphaned", {"missed": list(missed)})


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
            remote_id = value_at(parse_json(await response.body()), recipe.id_path)
        except Error:
            remote_id = None
        if remote_id is None:
            self.missed.append(f"{recipe.kind}: {response.request.method} {urlsplit(response.url).path} returned no id")
        else:
            self.created.append(enter(self.conn, recipe, remote_id, self.base_url, self.run_id))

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
            _orphaned(conn, run_id, *watch.missed)


async def _undo(net: Net, fx: Fixture) -> bool:
    args = fx.teardown_args
    try:
        status, raw = await send(net, str(args["method"]), str(args["url"]), args.get("body"))
    except (Blocked, Error):
        return False
    return accepted(status, raw) or status in GONE


async def teardown(
    conn: sqlite3.Connection, net_for: Callable[[Fixture], Net], run_id: str
) -> list[tuple[Fixture, FixtureStatus]]:
    """Remove the Run's LIVE fixtures, last created first, each through `net_for(fixture)`: a lease of the persona
    of the recipe of its kind."""
    out = []
    for fx in fixtures.live(conn, run_id):
        net = net_for(fx)
        status = FixtureStatus.TORN_DOWN if await _undo(net, fx) or await _undo(net, fx) else FixtureStatus.ORPHANED
        async with awrite(conn):
            fixtures.mark(conn, fx.fixture_id, status)
        out.append((fx, status))
    return out
