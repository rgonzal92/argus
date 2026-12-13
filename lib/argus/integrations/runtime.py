"""Browser runtime supervision (spec section 8.3): per-Lease Sessions with locks, timeout and breaker, Pre-pass
page checks, Bug reverification replay, session-backed `env check`, and Fixture seeding/teardown."""

import asyncio
import contextlib
import contextvars
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from sqlite3 import Connection
from typing import Protocol
from urllib.parse import urljoin

from playwright.async_api import Error, StorageState, ViewportSize

from argus.core.auth import AuthStatus, LoginResult
from argus.core.config import SYSTEM_CLOCK, Clock, EnvConfig, GuardPolicy, WorkspaceSettings
from argus.core.enums import FixtureStatus
from argus.core.jsondoc import SeedError
from argus.core.models import (
    BROWSER_EVIDENCE,
    BROWSER_STEP,
    EnvReport,
    Fixture,
    JsonValue,
    PageOutcome,
    PageTask,
    ReproPlan,
    RunRecord,
)
from argus.integrations import env_seed, macros, monitors, page_check, probes
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.envcheck import Answer, assess
from argus.integrations.netlayer import Blocked, StoreSink, is_auth_call, origin_of
from argus.integrations.session import LeaseBrowser, Session, SessionError
from argus.store import events, fixtures, research, run_pages, runs
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.write_queue import awrite

BREAKER = 5  # browser commands failing in a row on one lease before its commands are refused
COMMAND_S = 120.0  # one browser command's time limit, under the lease's 180 s TTL that its heartbeat renews
PREPASS_PROBES = ("nav_resilience",)


class LeaseRefused(Exception):
    """A browser runtime action refused for domain/lifecycle reasons; surface translates to Refused."""

    def __init__(self, reason: str, *, next_step: str = "") -> None:
        super().__init__(reason)
        self.reason, self.next_step = reason, next_step


class PageIntel(Protocol):
    """Read-only Code map facts for Probes (satisfied directly by codemap.impact.MapFacts)."""

    def constraints(self, page_id: int) -> Sequence[probes.Bound]: ...
    def contract(self, method: str, path: str, status: int = 200) -> Sequence[str]: ...


def look_key(task: PageTask) -> str:
    """Do not compare new captures to a previous account's visual baseline."""
    return f"{task.tenant or ''}|v3"


async def env_via(lease: Lease, base: str, env: EnvConfig) -> EnvReport:
    """`env check` through the Workspace session and network layer, redirects not followed."""

    async def get(path: str) -> Answer | None:
        if not path:
            return None
        url = urljoin(base, path)
        try:
            resp = await lease.network.request("GET", url, max_redirects=0, timeout_ms=5_000)
        except (Blocked, Error) as e:
            return Answer(url=url, error=macros.first_line(e)[:200])
        try:
            to = urljoin(url, where) if (where := resp.headers.get("location", "")) else ""
            body = await resp.body() if 200 <= resp.status < 300 else b""
            sign_in = bool(to) and is_auth_call(lease.network.cfg.policy, to)
            return Answer(url=url, status=resp.status, body=body, location=to, sign_in=sign_in)
        finally:
            await resp.dispose()

    return assess(env, await get(env.version_path), await get(env.health_path), session=True)


Settle = Callable[[], Awaitable[None]]
Verdict = tuple[bool | None, str, str | None]


class AuthPort(Protocol):
    def warm(self, now: float | None = None) -> bool: ...
    def warm_until(self) -> float: ...
    def reset_warm(self) -> None: ...
    async def keep_warm(self, now: float | None = None) -> None: ...
    async def refresh(self) -> bool: ...
    def state(self) -> StorageState: ...
    async def login(self) -> LoginResult: ...
    async def status(self) -> AuthStatus: ...


class RuntimeDriver(Protocol):
    async def pool(self) -> Pool: ...
    def cached_states(self, preset: StorageState | None = None) -> contextlib.AbstractContextManager[None]: ...
    def refresh_net_cfg(self) -> None: ...
    def invalidate(self) -> None: ...
    async def page_check(self, task: PageTask) -> PageOutcome: ...
    async def env_check(self, base_url: str) -> EnvReport: ...
    async def seed(self, run_id: str, kind: str) -> Fixture: ...
    async def verify_restore(self, run_id: str, fixture_id: int) -> None: ...
    async def teardown(self, run_id: str) -> list[tuple[Fixture, FixtureStatus]]: ...
    async def reproduce(self, plan: ReproPlan) -> Verdict: ...
    async def open_session(self, lease_id: str, run: RunRecord) -> tuple[Session, Settle]: ...
    async def release_lease(self, lease_id: str) -> None: ...
    async def close(self) -> None: ...


class PoolDriver:
    def refresh_net_cfg(self) -> None:
        self._pool.refresh_net_cfg()

    def __init__(
        self,
        pool: Pool,
        auth: AuthPort,
        conn: Connection,
        cas: CAS,
        settings: WorkspaceSettings,
        *,
        intel: PageIntel | None = None,
    ) -> None:
        self._pool, self.auth, self.conn, self.cas, self._settings = pool, auth, conn, cas, settings
        self._intel = intel
        self._prepared: dict[str, str] = {}
        self._switch = asyncio.Lock()
        self._states: contextvars.ContextVar[list[StorageState] | None] = contextvars.ContextVar(
            "prepass_states", default=None
        )

    def _contract(self, method: str, path: str, status: int = 200) -> Sequence[str]:
        return self._intel.contract(method, path, status) if self._intel is not None else ()

    def _writes(
        self, policy: GuardPolicy, run_id: str | None, *, base_url: str | None = None, tenant: str | None = None
    ) -> env_seed.WriteEnv:
        cfg = self._settings.config
        return env_seed.WriteEnv(
            self.conn,
            self.cas,
            policy,
            cfg.seed,
            base_url if base_url is not None else cfg.app.base_url,
            run_id,
            tenant=tenant,
            who=cfg.auth.check_path,
        )

    async def pool(self) -> Pool:
        await self._pool.ensure_started()
        return self._pool

    @contextlib.contextmanager
    def cached_states(self, preset: StorageState | None = None) -> Iterator[None]:
        """Share one vault decryption among parallel Pre-pass checks."""
        tok = self._states.set([] if preset is None else [preset])
        try:
            yield
        finally:
            self._states.reset(tok)

    @contextlib.asynccontextmanager
    async def fresh(self) -> AsyncIterator[Lease]:
        pool, cached = await self.pool(), self._states.get()
        if cached is not None and not cached:
            cached.append(self.auth.state())
        state = cached[0] if cached else self.auth.state()
        lease = await pool.lease(secrets.token_hex(8), state)
        try:
            yield lease
        finally:
            await pool.release(lease.lease_id)

    def invalidate(self) -> None:
        if (cached := self._states.get()) is not None:
            cached.clear()

    async def env_check(self, base_url: str) -> EnvReport:
        async with self.fresh() as lease:
            return await env_via(lease, base_url, self._settings.config.env)

    async def tenant(self, lease: Lease, run_id: str, *, prepare: bool = False) -> None:
        app = self._settings.config.app
        expected = app.qa_tenant_id
        if not expected:
            return
        selectors = [n for k, n, _ in research.facts(self.conn, "") if k == "tenant"]
        run = runs.get(self.conn, run_id)
        if not run or (run.tenant and run.tenant != expected) or len(selectors) != 1:
            raise LeaseRefused("QA tenant conflict or missing source-confirmed local switch")
        page = await lease.page()
        old = lease.network.research
        lease.network.research = True
        try:
            async with self._switch:
                if page.url == "about:blank":
                    if run_id in self._prepared and not self._pool.warm():
                        await page.add_init_script(self._prepared[run_id])
                    await page.goto(app.base_url)
                control = page.get_by_test_id(selectors[0])

                async def active() -> str:
                    await control.wait_for(state="visible", timeout=5000)
                    if origin_of(page.url) != origin_of(app.base_url) or not await control.evaluate(
                        "e=>e.tagName==='SELECT'"
                    ):
                        raise LeaseRefused("Cannot verify QA tenant control")
                    return await control.input_value()

                async def matches() -> bool:
                    try:
                        return await active() == expected
                    except Error:
                        return False

                lease.tenant_matches = matches
                if await active() != expected:
                    if not prepare or run_id in self._prepared:
                        raise LeaseRefused("QA tenant mismatch. Lease blocked.")
                    before = tuple(lease.network.blocks)
                    await control.select_option(value=expected, timeout=5000)
                    await lease.network.idle()
                    if any(
                        b not in before and b.method not in ("GET", "HEAD", "OPTIONS") for b in lease.network.blocks
                    ):
                        raise LeaseRefused("Tenant switch attempted a write. Lease blocked.")
                    await page.reload()
                    if await active() != expected:
                        raise LeaseRefused("QA tenant switch did not persist")
                if prepare and run_id not in self._prepared:
                    keys = await page.evaluate(
                        "id=>Object.keys(localStorage).filter(k=>localStorage.getItem(k)===id)", expected
                    )
                    if len(keys) > 1:
                        keys = []
                    self._prepared[run_id] = (
                        f"if (window===top && location.origin===new URL({json.dumps(app.base_url)}).origin) "
                        f"for(const key of {json.dumps(keys)}) if(localStorage.getItem(key)===null) "
                        f"localStorage.setItem(key,{json.dumps(expected)})"
                    )
        except Error:
            raise LeaseRefused("Cannot confirm active QA tenant. Lease blocked.") from None
        finally:
            lease.network.research = old

    async def page_check(self, task: PageTask) -> PageOutcome:
        """Pre-pass check of one page (page_check.check) on a fresh lease with its monitors attached, then reach it,
        compare its visual baseline, scan, audit layout and WCAG, replay its AC macros and run PREPASS_PROBES."""
        cfg = self._settings.config
        mon: monitors.LeaseMonitor | None = None
        async with self.fresh() as lease:
            try:
                if cfg.app.qa_tenant_id:
                    await self.tenant(lease, task.run_id, prepare=True)
                mon = monitors.attach(
                    lease, self.conn, self.cas, run_id=task.run_id, build=task.build, contract=self._contract
                )
                page = await lease.page()
                await page.set_viewport_size(ViewportSize(width=1440, height=900))
                browser = page_check.LeasePage(
                    self.conn,
                    lease,
                    page,
                    mon,
                    task,
                    base_url=cfg.app.base_url,
                    look_key=look_key(task),
                )
                return await page_check.check(
                    self.conn, self.cas, browser, task, base_url=cfg.app.base_url, route_params=cfg.app.route_params
                )
            finally:  # an early return, an error or a time limit still waits for the hits being recorded
                if mon is not None:
                    with contextlib.suppress(Exception):
                        await mon.settle()

    async def seed(self, run_id: str, kind: str) -> Fixture:
        if (run := runs.get(self.conn, run_id)) and run.historical:
            raise LeaseRefused("Historical Runs cannot create fixtures. Start a new Run.")
        writes = self._writes(self._settings.policy, run_id)
        if not any(r.kind == kind for r in writes.active_recipes):
            hint = "add one under [seed] in .argus/config.toml"
            raise LeaseRefused(f"no seed recipe of kind {kind!r}", next_step=hint)
        async with self.fresh() as lease:
            try:
                return await writes.seed_one(lease, kind)
            except SeedError as e:
                raise LeaseRefused(str(e)) from None

    async def verify_restore(self, run_id: str, fixture_id: int) -> None:
        async with self.fresh() as lease:
            try:
                await self._writes(self._settings.policy, run_id).verify_restore(lease, fixture_id)
            except SeedError as e:
                raise LeaseRefused(str(e)) from None

    async def teardown(self, run_id: str) -> list[tuple[Fixture, FixtureStatus]]:
        if not fixtures.live(self.conn, run_id):
            return []
        async with self.fresh() as lease:
            return await env_seed.teardown(self.conn, lambda _: lease.network, run_id)

    async def open_session(self, lease_id: str, run: RunRecord) -> tuple[Session, Settle]:
        actor, base, pool = f"explorer:{lease_id}", self._settings.config.app.base_url, await self.pool()
        rid, bld = run.run_id, run.build
        sink = StoreSink(self.conn, cas=self.cas, run_id=rid, actor=actor, build=bld)
        lease = await pool.lease(lease_id, self.auth.state(), sink=sink)
        try:
            await self.tenant(lease, rid)
            mon = monitors.attach(lease, self.conn, self.cas, run_id=rid, build=bld, contract=self._contract)
            s = Session(
                LeaseBrowser(lease, self.conn, base, rid, bld, actor, mon),
                self.conn,
                self.cas,
                base_url=base,
                run_id=rid,
                build=bld,
                actor=actor,
                run_probe=probes.dispatcher(
                    lease,
                    probes.ProbeEnv(
                        writes=lambda s: self._writes(lease.network.cfg.policy, s.run_id, base_url=s.base_url),
                        constraints=lambda pid: self._intel.constraints(pid) if self._intel is not None else (),
                    ),
                ),
            )
        except BaseException:
            await pool.release(lease_id)
            raise
        return s, mon.settle

    async def release_lease(self, lease_id: str) -> None:
        if self._pool.started:
            await self._pool.release(lease_id)

    async def close(self) -> None:
        if self._pool.started:
            await self._pool.stop()

    async def reproduce(self, plan: ReproPlan) -> Verdict:
        if (skip := page_check.skip_replay(plan)) is not None:
            return None, skip, None
        async with self.fresh() as lease:
            mon = monitors.attach(
                lease, self.conn, self.cas, run_id=plan.run_id, build=plan.build, contract=self._contract
            )
            try:
                adapter = page_check.LeaseRepro(self.conn, lease, mon, self._settings.config.app.base_url, plan)
                return await page_check.reproduce(adapter, plan)
            finally:
                with contextlib.suppress(Exception):
                    await mon.settle()


class BrowserRuntime:
    """Supervises Explorer Sessions, Pre-pass checks, Bug replay, Fixtures and auth on one Pool."""

    def __init__(
        self,
        pool: Pool,
        auth: AuthPort,
        conn: Connection,
        cas: CAS,
        settings: WorkspaceSettings,
        *,
        driver: RuntimeDriver | None = None,
        intel: PageIntel | None = None,
        clock: Clock = SYSTEM_CLOCK,
        command_s: float = COMMAND_S,
        breaker: int = BREAKER,
    ) -> None:
        self.auth, self.conn = auth, conn
        self.driver: RuntimeDriver = (
            driver if driver is not None else PoolDriver(pool, auth, conn, cas, settings, intel=intel)
        )
        self._settle: dict[str, Settle] = {}
        self._clock, self.command_s, self.breaker = clock, command_s, breaker
        self.sessions: dict[str, Session] = {}
        self.fails: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.stopping = False

    def warm(self, now: float | None = None) -> bool:
        return self.auth.warm(now)

    async def keep_warm(self, now: float | None = None) -> None:
        await self.auth.keep_warm(now)

    async def pool(self) -> Pool:
        return await self.driver.pool()

    def cached_states(self, preset: StorageState | None = None) -> contextlib.AbstractContextManager[None]:
        return self.driver.cached_states(preset)

    async def _with_refresh[T](self, call: Callable[[], Awaitable[T]], expired: Callable[[T], bool]) -> T:
        result = await call()
        if expired(result):
            alive = await self.auth.refresh()
            self.driver.invalidate()
            if alive:
                return await call()
        return result

    async def page_check(self, task: PageTask) -> PageOutcome:
        return await self._with_refresh(lambda: self.driver.page_check(task), lambda out: out.auth_expired)

    async def env_check(self, base_url: str) -> EnvReport:
        return await self._with_refresh(lambda: self.driver.env_check(base_url), lambda out: out.signed_out)

    async def seed(self, run_id: str, kind: str) -> Fixture:
        return await self.driver.seed(run_id, kind)

    async def verify_restore(self, run_id: str, fixture_id: int) -> None:
        await self.driver.verify_restore(run_id, fixture_id)

    async def teardown(self, run_id: str) -> list[tuple[Fixture, FixtureStatus]]:
        return await self.driver.teardown(run_id)

    async def reproduce(self, plan: ReproPlan) -> Verdict:
        return await self.driver.reproduce(plan)

    async def session(self, lease_id: str) -> Session:
        if (s := self.sessions.get(lease_id)) is not None:
            self.driver.refresh_net_cfg()
            return s
        if self.stopping:
            raise LeaseRefused("the argus daemon is stopping; run the command again")
        page = run_pages.live_lease(self.conn, lease_id, now_ms())
        if page is None or (run := runs.get(self.conn, page.run_id)) is None:
            raise LeaseRefused(f"lease {lease_id} is not live", next_step="argus run claim-page <run>")
        s, settle = await self.driver.open_session(lease_id, run)
        self._settle[lease_id] = settle
        self.sessions[lease_id] = s
        return s

    async def _heartbeat(self, lease_id: str) -> bool:
        async with awrite(self.conn):
            now = now_ms()
            return run_pages.heartbeat(self.conn, lease_id, now=now, ttl_ms=run_pages.LEASE_TTL_MS)

    async def _exec(self, lease_id: str, op: str, call: Callable[[Session], Awaitable[str]]) -> str:
        async with self._locks.setdefault(lease_id, asyncio.Lock()):
            if self.fails.get(lease_id, 0) >= self.breaker:
                why = f"{self.breaker} browser commands in a row failed on lease {lease_id}"
                raise LeaseRefused(why, next_step=f"argus run record-page {lease_id} --blocked")
            if not await self._heartbeat(lease_id):
                raise LeaseRefused(f"lease {lease_id} is not live", next_step="argus run claim-page <run>")
            s = await self.session(lease_id)
            if isinstance(adapter := getattr(s, "browser", None), LeaseBrowser):
                if op == "lookup":
                    adapter.lease.network.research = True
                if adapter.lease.network.research and op in ("probe", "eval"):
                    raise LeaseRefused("Only read-only browsing during criterion research")
            limit = asyncio.timeout(self.command_s)
            failed: Exception | None = None
            try:
                async with limit:
                    out = await call(s)
            except (SessionError, Error, TimeoutError) as e:
                failed = e
            taken = [(st.op.value, st.target, st.value) for st in s.last_steps]
            taken += [("eval", "", "")] if op == "eval" and failed is None else []  # an assertion: no macro step
            kept, s.evidence = list(dict.fromkeys(s.evidence)), []  # also a failed command's: its blobs exist
            if taken or kept:  # the steps taken, also by a command that failed after them
                async with awrite(self.conn):
                    if kept:  # named in an event, so gc keeps the blob as long as the Run's other evidence
                        ev: dict[str, JsonValue] = {"lease_id": lease_id, "cas": list(kept)}
                        events.append(self.conn, str(s.run_id), s.actor, BROWSER_EVIDENCE, ev, page_id=s.page_id)
                    for o, target, value in taken:
                        body: dict[str, JsonValue] = {"lease_id": lease_id, "op": o, "target": target, "value": value}
                        events.append(self.conn, str(s.run_id), s.actor, BROWSER_STEP, body, page_id=s.page_id)
            if failed is not None:
                if lease_id in self.sessions:  # not once drop() has run: it would count a dead lease forever
                    self.fails[lease_id] = self.fails.get(lease_id, 0) + 1
                why = f"did not finish within {self.command_s:g} s" if limit.expired() else macros.first_line(failed)
                raise LeaseRefused(f"{op}: {why}", next_step=f"argus browser snapshot {lease_id}")
            self.fails.pop(lease_id, None)  # a success resets the count
        return out

    async def command(
        self, lease_id: str, op: str, *args: str, scope: str | None = None, depth: int | None = None
    ) -> str:
        def call(s: Session) -> Awaitable[str]:
            match op:
                case "goto" | "lookup":
                    return s.goto(args[0])
                case "snapshot":
                    return s.snapshot(scope, depth or None)
                case "click":
                    return s.click(args[0])
                case "fill":
                    return s.fill(args[0], args[1])
                case "select":
                    return s.select(args[0], args[1])
                case "press":
                    return s.press(args[0])
                case "wait":
                    return s.wait(args[0])
                case "eval":
                    return s.eval(args[0], scope)
                case "screenshot":
                    return s.screenshot(scope)
            raise LeaseRefused(f"unknown browser op: {op}")

        return await self._exec(lease_id, op, call)

    async def batch(self, lease_id: str, steps: list[tuple[str, str, str]]) -> str:
        return await self._exec(lease_id, "batch", lambda s: s.batch(steps))

    async def probe(self, lease_id: str, name: str, form: str | None = None) -> str:
        return await self._exec(lease_id, "probe", lambda s: s.probe(name, form))

    def reached(self, lease_id: str) -> tuple[int | None, str] | None:
        """Where the lease's browser is now: (the stored page, None on a page the store lacks; its URL path). None
        with no session."""
        s = self.sessions.get(lease_id)
        return (s.page_id, s.path) if s is not None else None

    async def finish(self, lease_id: str, ac_macros: dict[str, str | None], *, source_run: str) -> None:
        async with self._locks.setdefault(lease_id, asyncio.Lock()):
            if (s := self.sessions.get(lease_id)) is not None:
                for name, text in ac_macros.items():
                    await s.harvest(name, source_run=source_run, assert_text=text)
            await self.drop(lease_id)

    async def drop(self, lease_id: str) -> None:
        self.sessions.pop(lease_id, None)
        self._locks.pop(lease_id, None)
        self.fails.pop(lease_id, None)
        if settle := self._settle.pop(lease_id, None):
            with contextlib.suppress(Exception):
                await settle()
        await self.driver.release_lease(lease_id)

    async def drop_dead(self, now: int) -> list[str]:
        live = {p.lease_id for p in run_pages.live_leases(self.conn, now)}
        dead = [
            lease_id for lease_id in dict.fromkeys([*self.sessions, *self._locks, *self.fails]) if lease_id not in live
        ]
        for lease_id in dead:
            await self.drop(lease_id)
        return dead

    async def stop_sessions(self) -> None:
        self.stopping = True
        for lease_id in list(self.sessions):
            await self.drop(lease_id)

    async def close(self) -> None:
        self.auth.reset_warm()
        for lease_id in list(self.sessions):
            await self.drop(lease_id)
        await self.driver.close()
