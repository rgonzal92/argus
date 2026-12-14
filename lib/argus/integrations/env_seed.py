"""Staging write-Probe target provisioning and Fixture lifecycle (spec section 8.6).

`WriteEnv` is the single Staging write gate (Deny list review, `seed.allowed_tenants`, Run id) and target
provisioner for write Probes: `provision` aims a captured call at a freshly seeded Fixture or a Baseline-protected
designated record (holding a per-record lock and restoring on cancellation). The ledger also tracks records the
Page's UI creates. `seed` and `teardown` manage explicit Fixtures and crashed-Baseline restores."""

import asyncio
import base64
import contextlib
import json
import re
import sqlite3
import weakref
from collections.abc import AsyncIterator, Callable, Collection, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import msgspec
from playwright.async_api import APIResponse, Error, Response

from argus.core.config import GuardPolicy, RestoreRecipe, SeedCall, SeedConfig, SeedRecipe
from argus.core.enums import FixtureStatus, RunStatus
from argus.core.fingerprint import normalize_route
from argus.core.ids import new_id
from argus.core.jsondoc import (
    MISSING,
    SeedError,
    leaf_keys,
    parse_json,
    raw_at,
    resolve_baseline,
    restored_keys,
    value_at,
)
from argus.core.models import ApiCall, Fixture, JsonValue, encode_json
from argus.integrations.browser_pool import Lease
from argus.integrations.netlayer import Blocked, Net
from argus.store import events, fixtures, runs
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.signals import sensitive_calls
from argus.store.write_queue import awrite

DEPTH = 8
TENANT = re.compile(r"(tenant|org(ani[sz]ation)?)(_?id)?|tid", re.IGNORECASE)


def claims(bearer: str) -> JsonValue:
    """The payload of a JWT bearer header, read and never verified: the server did that. {} for an opaque token."""
    parts = bearer.rpartition(" ")[2].split(".")
    with contextlib.suppress(ValueError):
        if len(parts) == 3:
            found: JsonValue = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            return found
    return {}


def tenants(doc: JsonValue, depth: int = 0) -> set[str]:
    """A list of organizations is not proof of the session's current Tenant."""
    found = set[str]()
    for key, value in doc.items() if isinstance(doc, dict) and depth < DEPTH else ():
        if isinstance(value, dict):
            found |= tenants(value, depth + 1)
        elif TENANT.fullmatch(key) and isinstance(value, (str, int)):
            found.add(str(value))
    return found


GONE = frozenset({404, 410})  # the record is already gone: nothing left to remove
JSON_HEADERS = {"content-type": "application/json"}
WARM_QUIET_MS = 300
RESTORE_S = 30.0  # how long a probe waits for its restore; past that the LIVE row is left for `seed teardown`
_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)
_Cap = tuple[ApiCall, str, JsonValue, str]  # (call, url, body, key)


class WriteRefused(SeedError):
    """Staging write gate, recipe coverage, Tenant rule, Restore safety, or aiming refused a write Probe."""

    def __init__(self, reason: str, *, created_ids: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.created_ids = created_ids


@dataclass
class ProvisionedTarget:
    """One captured write call aimed at a seeded Fixture or Baseline-protected designated record."""

    call: ApiCall
    url: str
    body: JsonValue
    key: str
    mutable_fields: frozenset[str]
    created_ids: tuple[str, ...] = ()
    warnings: list[str] = field(default_factory=list)

    def with_field(self, key: str, value: JsonValue) -> JsonValue:
        return _set_key(self.body, key, value)


def call_matches(key: str, method: str, url: str, operation: str) -> bool:
    """Does a recipe entry (an operation name, or 'METHOD /path' with ':param' segments) name this call? A
    ':param' takes any one segment of the call's path, whatever the id looks like."""
    want_method, sep, path = key.partition(" ")
    if sep and path.startswith("/"):
        want, got = (  # every parameter (':itemId', '42') reduced to ':id'
            [":id" if s.startswith(":") else s for s in normalize_route(p).split("/")]
            for p in (path, urlsplit(url).path or "/")
        )
        return (
            want_method in ("*", method.upper())
            and len(want) == len(got)
            and all(w in (g, ":id") for w, g in zip(want, got, strict=True))
        )
    return bool(operation) and key == operation


def _check_fields(body: JsonValue, restore: JsonValue, fixed: set[str], *, restoring: bool) -> None:
    seen: set[str] = set()

    def visit(doc: JsonValue, template: JsonValue, path: tuple[str, ...]) -> None:
        if not isinstance(doc, dict):
            raise WriteRefused("cannot verify field paths in this request")
        for name, value in doc.items():
            key = name.lower()
            if key in seen:
                raise WriteRefused(f"ambiguous field {name}")
            seen.add(key)
            expected = template.get(name) if isinstance(template, dict) else None
            if isinstance(value, dict) and value:
                visit(value, expected, (*path, name))
            elif isinstance(value, list) and any(isinstance(v, (list, dict)) for v in value):
                raise WriteRefused(f"ambiguous list field {name}")
            elif (
                restoring
                and key not in fixed
                and (path or name not in {"operationName", "query"})
                and (not isinstance(expected, str) or not restored_keys({name: expected}))
            ):
                raise WriteRefused(f"restore does not undo field {'.'.join((*path, name))}")

    if body is not None:
        visit(body, restore, ())


def _set_key(doc: JsonValue, key: str, value: JsonValue) -> JsonValue:
    if isinstance(doc, dict):
        return {k: value if k.lower() == key.lower() else _set_key(v, key, value) for k, v in doc.items()}
    return [_set_key(v, key, value) for v in doc] if isinstance(doc, list) else doc


def _scalars(doc: JsonValue, key: str = "") -> set[str]:
    if isinstance(doc, dict):
        return set[str]().union(*(_scalars(v, "" if k.lower() == key.lower() else key) for k, v in doc.items()))
    if isinstance(doc, list):
        return set[str]().union(*(_scalars(v, key) for v in doc))
    return {str(doc)} if not key and isinstance(doc, str | int) and not isinstance(doc, bool) else set()


def _scope(recipe: SeedRecipe | RestoreRecipe) -> dict[str, JsonValue]:
    made = recipe.create.body if isinstance(recipe, SeedRecipe) else recipe.read.body
    scope = made.get("variables") if isinstance(made, dict) else None
    return {
        k: v
        for k, v in (scope.items() if isinstance(scope, dict) else ())
        if not isinstance(v, dict | list) and "{id}" not in str(v)
    }


def _id_keys(recipe: SeedRecipe | RestoreRecipe) -> set[str]:
    return {k for k in (recipe.bind_var, "id", f"{recipe.kind}Id") if k}


def _aim(cap: _Cap, recipe: SeedRecipe | RestoreRecipe, key: str, remote_id: str) -> tuple[str, JsonValue] | None:
    parts, (_, sep, route) = urlsplit(cap[1]), key.partition(" ")
    segs, want = parts.path.split("/"), route.split("/") if sep and route.startswith("/") else []
    params = {i for i, part in enumerate(want) if part[:1] == ":" and i < len(segs)}
    old, body = {segs[i] for i in params}, cap[2]
    url = parts._replace(path="/".join(remote_id if i in params else s for i, s in enumerate(segs))).geturl()
    for k in _id_keys(recipe):
        old, body = old | _scalars(body, k), _set_key(body, k, remote_id)
    for k, v in _scope(recipe).items():
        body = _set_key(body, k, v)
    now = _scalars(body) | set(urlsplit(url).path.split("/"))
    return (
        (url, body)
        if (old or isinstance(recipe, SeedRecipe)) and remote_id in now and not (old - {remote_id}) & now
        else None
    )


def _covering[R: SeedRecipe | RestoreRecipe](
    recipes: Sequence[R], cap: _Cap, creates: bool = True
) -> tuple[R, str] | None:
    return next(
        (
            (r, k)
            for r in recipes
            for k in (*r.stands_in_for, *(r.created_by if creates and isinstance(r, SeedRecipe) else ()))
            if call_matches(k, cap[0].method, cap[1], cap[0].operation)
        ),
        None,
    )


def _captured(conn: sqlite3.Connection, cas: CAS, page_id: int | None, target: str = "") -> list[_Cap]:
    out: list[_Cap] = []
    for c in sensitive_calls(conn, page_id):
        sample = parse_json(cas.get(c.request_cas)) if c.request_cas else None
        if (
            isinstance(sample, dict)
            and isinstance(url := sample.get("url"), str)
            and (not target or call_matches(target, c.method, url, c.operation))
        ):
            body = parse_json(sample["body"].encode()) if isinstance(sample.get("body"), str) else None
            out.append((c, url, body, c.operation or f"{c.method} {c.path_pattern}"))
    return out


async def aenter(conn: sqlite3.Connection, recipe: SeedRecipe, remote_id: str, base_url: str, run_id: str) -> Fixture:
    """Enter a created record in the ledger with the recipe's teardown call, its '{id}' resolved."""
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
    """Create one record as the recipe says, on the signed-in Lease, and enter it in the ledger."""
    token = new_id("seed", now_ms())
    async with awrite(conn):
        run = runs.get(conn, run_id)
        if not run or run.status in (RunStatus.ABORTED, RunStatus.REPORTED, RunStatus.CLOSED):
            raise WriteRefused(f"no active Run {run_id}")
        conn.execute("INSERT INTO pending_seeds VALUES(?,?)", (run_id, token))
    try:
        result = await _create(conn, lease, recipe, base_url, run_id)
    except (SeedError, Error, asyncio.CancelledError):
        async with awrite(conn):
            conn.execute("DELETE FROM pending_seeds WHERE token=?", (token,))
        raise
    async with awrite(conn):
        conn.execute("DELETE FROM pending_seeds WHERE token=?", (token,))
    return result


async def _create(conn: sqlite3.Connection, lease: Lease, recipe: SeedRecipe, base_url: str, run_id: str) -> Fixture:
    await _warm(lease, base_url, recipe.warm_route)
    call: SeedCall = recipe.create
    url = urljoin(base_url, call.url)
    try:
        status, raw = await send(lease.network, call.method, url, call.body)
    except asyncio.CancelledError:
        await _orphaned(conn, run_id, f"{recipe.kind}: creation interrupted after sending request")
        raise
    except Blocked as e:
        raise SeedError(f"seed {recipe.kind}: {e}") from None
    except Error as e:
        await _orphaned(conn, run_id, f"{recipe.kind}: {call.method} {urlsplit(url).path} got no response ({e})")
        raise SeedError(f"seed {recipe.kind}: {e}") from None
    remote_id = value_at(parse_json(raw), recipe.id_path) if 200 <= status < 300 else None
    if remote_id is None:
        async with awrite(conn):
            events.backend(conn, run_id, "Test record creation failed")
        if accepted(status, raw):
            await _orphaned(conn, run_id, f"{recipe.kind}: {call.method} {urlsplit(url).path} returned no id")
        raise SeedError(f"seed {recipe.kind}: HTTP {status}, no id at {recipe.id_path!r}")
    try:
        return await aenter(conn, recipe, remote_id, base_url, run_id)
    except (asyncio.CancelledError, sqlite3.Error, SeedError) as e:
        await _orphaned(conn, run_id, f"{recipe.kind} {remote_id}: created, not ledgered")
        if isinstance(e, asyncio.CancelledError):
            raise
        raise SeedError(f"failed to register {recipe.kind} {remote_id} for cleanup: {e}") from e


async def _warm(lease: Lease, base_url: str, route: str) -> None:
    if route:
        await (await lease.page()).goto(urljoin(base_url, route))
        await lease.network.idle(WARM_QUIET_MS)


async def _orphaned(conn: sqlite3.Connection, run_id: str, *missed: str) -> None:
    async with awrite(conn):
        events.append(conn, run_id, "daemon", "fixture.orphaned", {"missed": list(missed)})


@contextlib.asynccontextmanager
async def _target_lock(kind: str, target_id: str) -> AsyncIterator[None]:
    locks = _LOCKS.setdefault(asyncio.get_running_loop(), {})
    async with locks.setdefault((kind, target_id), asyncio.Lock()):
        yield


async def _restore_args(lease: Lease, recipe: RestoreRecipe, base_url: str) -> dict[str, JsonValue]:
    tid, read, call, where = recipe.target_id, recipe.read, recipe.restore, f"restore {recipe.kind} {recipe.target_id}"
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
    args: dict[str, JsonValue] = {
        "method": call.method,
        "url": url,
        "body": resolve_baseline(call.body, got, tid),
        "restore": True,
    }
    return args


async def _capture_baseline(
    conn: sqlite3.Connection, lease: Lease, recipe: RestoreRecipe, *, base_url: str, run_id: str
) -> Fixture:
    tid, call, where = recipe.target_id, recipe.restore, f"restore {recipe.kind} {recipe.target_id}"
    held = SeedError(f"{where}: a Run holds it LIVE or ORPHANED, its value may be a probe's; restore it first")
    if fixtures.live_target(conn, recipe.kind, tid):
        raise held
    args = await _restore_args(lease, recipe, base_url)
    url = args["url"]
    fx = Fixture(run_id, recipe.kind, tid, f"{call.method} {url}", args, tenant=recipe.tenant or None)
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
        self._seen: set[tuple[str, str]] = set()
        self.created, self.missed, self._tasks = list[Fixture](), list[str](), set[asyncio.Task[None]]()

    def _on_response(self, response: Response) -> None:
        req = response.request
        if self.network.faulted(req) or not 200 <= response.status < 300:
            return
        shape = self.network.shape(req)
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
        if (remote_id := value_at(parse_json(raw), recipe.id_path)) is None:
            if accepted(response.status, raw):
                self.missed.append(
                    f"{recipe.kind}: {response.request.method} {urlsplit(response.url).path} returned no id"
                )
        elif (recipe.kind, remote_id) not in self._seen:
            self._seen.add((recipe.kind, remote_id))
            try:
                self.created.append(await aenter(self.conn, recipe, remote_id, self.base_url, self.run_id))
            except (sqlite3.Error, SeedError) as e:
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
    """Ledger every record the Lease's pages create via a recipe's `created_by` calls."""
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
    return accepted(status, raw) or (status in GONE and args.get("restore") is not True)


async def _restore_one(conn: sqlite3.Connection, net: Net, fx: Fixture) -> FixtureStatus:
    status = FixtureStatus.TORN_DOWN if await _undo(net, fx) or await _undo(net, fx) else FixtureStatus.ORPHANED
    async with awrite(conn):
        fixtures.mark(conn, fx.fixture_id, status)
    if status is FixtureStatus.ORPHANED and fx.teardown_args.get("restore") is True:
        await _orphaned(
            conn, fx.run_id, f"{fx.kind} {fx.remote_id}: fixture {fx.fixture_id} restore failed ({fx.teardown_op})"
        )
    return status


async def _restore_finally(
    conn: sqlite3.Connection, net: Net, fx: Fixture, *, timeout_s: float = RESTORE_S
) -> FixtureStatus:
    task = asyncio.get_running_loop().create_task(_restore_one(conn, net, fx))
    try:
        await asyncio.wait({task}, timeout=timeout_s)
    except asyncio.CancelledError:
        await asyncio.wait({task}, timeout=timeout_s)
        raise
    finally:
        task.cancel()
    return task.result() if task.done() and not task.cancelled() else FixtureStatus.LIVE


async def teardown(
    conn: sqlite3.Connection, net_for: Callable[[Fixture], Net], run_id: str
) -> list[tuple[Fixture, FixtureStatus]]:
    """Remove the Run's LIVE Fixtures, newest first, each through `net_for(fixture)`."""
    return [(fx, await _restore_one(conn, net_for(fx), fx)) for fx in fixtures.live(conn, run_id)]


_UNKNOWN_TENANT = (
    "its tenant is unknown (no tenant claim in its bearer token, none in the [auth] check_path reply);"
    " set [auth] check_path to the app's who-am-I call"
)


@dataclass(frozen=True)
class WriteEnv:
    """Single Staging write gate and target provisioner for write Probes."""

    conn: sqlite3.Connection
    cas: CAS
    policy: GuardPolicy
    seed: SeedConfig
    base_url: str
    run_id: str | None
    tenant: str | None = None
    restore_s: float = RESTORE_S
    who: str = ""  # [auth] check_path: the call that says who a session is

    @property
    def active_recipes(self) -> tuple[SeedRecipe, ...]:
        deny = self.policy.deny
        reviewed = deny.reviewed_ms > 0 and deny.seed_digest == self.seed.digest
        return self.seed.recipes + (self.seed.found if reviewed else ())

    async def live(self, lease: Lease, body: JsonValue = None) -> None:
        """With seed.allowed_tenants set: refuse unless the session about to write is in the list, and the write
        names no tenant outside it. The session's tenant is read off its bearer token (a JWT's payload), else off
        one `who` call through this lease; it does not depend on a page having loaded. Unknown is refused."""
        if not (allowed := set(self.seed.allowed_tenants)):
            return
        if not lease.tenants:
            docs = [claims(b) for b in lease.network.bearer.values()]
            # shortcut: the who call is a GET; an app whose only who-am-I call is a POST needs a JWT bearer.
            with contextlib.suppress(Blocked, Error):
                if self.who:
                    docs.append(parse_json((await send(lease.network, "GET", urljoin(self.base_url, self.who)))[1]))
            lease.tenants.update(*(tenants(d) for d in docs))
        wrong = sorted((lease.tenants | tenants(body)) - allowed)
        if wrong or not lease.tenants:
            why = f"tenant {wrong} is not in seed.allowed_tenants" if wrong else _UNKNOWN_TENANT
            raise WriteRefused(f"session: {why}; no write probe runs")

    async def verify_restore(self, lease: Lease, fixture_id: int) -> None:
        run = self._gate()
        fx = next(
            (f for f in fixtures.live(self.conn, run, status=FixtureStatus.ORPHANED) if f.fixture_id == fixture_id),
            None,
        )
        if not fx or fx.teardown_args.get("restore") is not True:
            raise WriteRefused("no such orphaned restore")
        matches = [
            r
            for r in self.seed.restores
            if (r.kind, r.target_id, r.tenant or None) == (fx.kind, fx.remote_id, fx.tenant)
        ]
        if len(matches) != 1 or (fx.tenant and fx.tenant != self._tenant()):
            raise WriteRefused("need the matching restore recipe and tenant")
        async with _target_lock(fx.kind, fx.remote_id):
            await self.live(lease)
            current = await _restore_args(lease, matches[0], self.base_url)
            encode = msgspec.json.Encoder(order="sorted").encode
            if encode(current) != encode(fx.teardown_args):
                raise WriteRefused("record does not match its original baseline")
            async with awrite(self.conn):
                if not fixtures.confirm_restore(self.conn, run, fixture_id):
                    raise WriteRefused("restore already resolved")
                events.append(self.conn, run, "human", "fixture.restore_verified", {"fixture_id": fixture_id})

    async def seed_one(self, lease: Lease, kind: str) -> Fixture:
        """`argus seed`: the same gate as a write probe, then one record of the recipe's kind."""
        run = self._gate()
        recipe = next((r for r in self.active_recipes if r.kind == kind), None)
        if recipe is None:
            raise WriteRefused(f"no seed recipe of kind {kind!r}")
        await self.live(lease)
        return await seed(self.conn, lease, recipe, base_url=self.base_url, run_id=run)

    def _tenant(self) -> str | None:
        run = runs.get(self.conn, self.run_id) if self.tenant is None and self.run_id else None
        return run.tenant if run else self.tenant

    def _gate(self) -> str:
        if self.policy.deny.reviewed_ms <= 0:
            raise WriteRefused("the deny list has not been reviewed (admin setup --deny-reviewed); no write probe runs")
        if self.run_id and (run := runs.get(self.conn, self.run_id)) and run.historical:
            raise WriteRefused("Historical Runs cannot create fixtures. Start a new Run.")
        # the Run's --tenant label; `live` then proves the session that sends the write
        if self.seed.allowed_tenants and self.run_id and (tenant := self._tenant()) not in self.seed.allowed_tenants:
            raise WriteRefused(f"tenant {tenant or '(none)'!r} is not in seed.allowed_tenants; no write probe runs")
        if not self.run_id:
            raise WriteRefused("a write probe needs a Run to ledger its records")
        return self.run_id

    @contextlib.asynccontextmanager
    async def provision(
        self, lease: Lease, target: str, *, fields: Collection[str] | None = None, page_id: int | None = None
    ) -> AsyncIterator[ProvisionedTarget]:
        """Gate, cover, aim, and provision one captured write target (Seed recipe preferred over Restore recipe)."""
        run = self._gate()
        if not (caps := _captured(self.conn, self.cas, page_id, target)):
            raise WriteRefused(f"no captured call for {target!r}")
        cap = max(caps, key=lambda item: (item[0].last_seen_ms, item[0].call_id))
        cover: tuple[SeedRecipe | RestoreRecipe, str] | None = _covering(
            self.active_recipes, cap, creates=False
        ) or _covering(self.seed.restores, cap)
        if cover is None:
            raise WriteRefused(f"no seed recipe stands in for {cap[3]}; its writes could not be undone")
        recipe, key = cover
        if isinstance(recipe, RestoreRecipe) and recipe.tenant and recipe.tenant != self._tenant():
            raise WriteRefused(f"{recipe.kind} belongs to tenant {recipe.tenant!r}, not the Run's")
        ids = {k.lower() for k in _id_keys(recipe)}
        fixed = ids | {k.lower() for k in _scope(recipe)}
        only = restored_keys(recipe.restore.body) if isinstance(recipe, RestoreRecipe) else None
        mutable = frozenset(k for k in leaf_keys(cap[2]) if k not in fixed and (only is None or k in only))
        if fields is not None and not ({f.lower() for f in fields} & mutable):
            raise WriteRefused(f"no constraint names a field of {cap[3]} the probe may change")
        restore_aimed: tuple[str, JsonValue] | None = None
        if isinstance(recipe, RestoreRecipe):
            if (restore_aimed := _aim(cap, recipe, key, recipe.target_id)) is None:
                raise WriteRefused(f"{cap[3]}: {recipe.kind} {recipe.target_id} cannot replace its record")
            leaves = leaf_keys(restore_aimed[1])
            extra = set(leaves) - (only or set()) - fixed - {"operationname", "query"}
            if extra or sum(map(ids.__contains__, leaves)) > 1:
                why = f"also writes {sorted(extra)}" if extra else "names another record's id too"
                raise WriteRefused(f"{cap[3]} {why}, which {recipe.kind}'s restore does not undo")
        _check_fields(
            cap[2],
            recipe.restore.body if isinstance(recipe, RestoreRecipe) else None,
            fixed,
            restoring=isinstance(recipe, RestoreRecipe),
        )
        async with contextlib.AsyncExitStack() as stack:
            await self.live(lease, cap[2])
            if isinstance(recipe, RestoreRecipe):
                assert restore_aimed is not None
                await stack.enter_async_context(_target_lock(recipe.kind, recipe.target_id))
                try:
                    fx = await _capture_baseline(self.conn, lease, recipe, base_url=self.base_url, run_id=run)
                except SeedError as e:
                    raise WriteRefused(str(e)) from None
                out = ProvisionedTarget(cap[0], restore_aimed[0], restore_aimed[1], cap[3], mutable)
                try:
                    yield out
                finally:
                    if (
                        restored := await _restore_finally(self.conn, lease.network, fx, timeout_s=self.restore_s)
                    ) is not FixtureStatus.TORN_DOWN:
                        next_step = (
                            f"repair by hand, then argus seed verify-restore {run} {fx.fixture_id}"
                            if restored is FixtureStatus.ORPHANED
                            else f"argus seed teardown {run}"
                        )
                        out.warnings.append(f"{fx.kind} {fx.remote_id} not restored: {restored}. {next_step}")
            else:
                try:
                    fx = await seed(self.conn, lease, recipe, base_url=self.base_url, run_id=run)
                except SeedError as e:
                    raise WriteRefused(str(e)) from None
                await stack.aclose()
                if (aimed := _aim(cap, recipe, key, fx.remote_id)) is None:
                    raise WriteRefused(
                        f"{cap[3]}: the seeded id cannot replace the captured one", created_ids=(fx.remote_id,)
                    )
                yield ProvisionedTarget(cap[0], aimed[0], aimed[1], cap[3], mutable, created_ids=(fx.remote_id,))

    @contextlib.asynccontextmanager
    async def watch_creates(self, lease: Lease) -> AsyncIterator[CreateWatch]:
        """Gate and watch UI-created records covered by `created_by` recipes."""
        run = self._gate()
        if not (creating := [r for r in self.active_recipes if r.created_by]):
            raise WriteRefused("has no recipe to undo it")
        await self.live(lease)
        async with watch_creates(self.conn, lease, creating, base_url=self.base_url, run_id=run) as watch:
            yield watch
