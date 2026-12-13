"""Browser runtime supervision (spec section 8.3): per-Lease Sessions with locks, timeout and breaker, Pre-pass
page checks, Bug reverification replay, session-backed `env check`, and Fixture seeding/teardown."""

import asyncio
import contextlib
import contextvars
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from sqlite3 import Connection
from typing import Protocol
from urllib.parse import urljoin

from playwright.async_api import Error, StorageState, ViewportSize

from argus.core.config import SYSTEM_CLOCK, Clock, EnvConfig, GuardPolicy, SeedRecipe, WorkspaceSettings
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
)
from argus.integrations import env_seed, locators, macros, monitors, page_check, probes
from argus.integrations.auth import Auth
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.envcheck import Answer, assess
from argus.integrations.netlayer import Blocked, StoreSink, is_auth_call
from argus.integrations.session import Session, SessionError
from argus.store import events, fixtures, run_pages, runs
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.write_queue import awrite

BREAKER = 5  # browser commands failing in a row on one lease before its commands are refused
COMMAND_S = 120.0  # one browser command's time limit, under the lease's 180 s TTL that its heartbeat renews
PREPASS_PROBES = ("nav_resilience",)
_PREPASS_STATES: contextvars.ContextVar[list[StorageState] | None] = contextvars.ContextVar(
    "_prepass_states", default=None
)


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


class BrowserRuntime:
    """Supervises Explorer Sessions, Pre-pass checks, Bug replay, Fixtures and auth on one Pool."""

    def __init__(
        self,
        pool: Pool,
        auth: Auth,
        conn: Connection,
        cas: CAS,
        settings: WorkspaceSettings,
        *,
        intel: PageIntel | None = None,
        clock: Clock = SYSTEM_CLOCK,
        command_s: float = COMMAND_S,
        breaker: int = BREAKER,
    ) -> None:
        self._pool, self.auth, self.conn, self.cas, self._settings = pool, auth, conn, cas, settings
        self._intel = intel  # None: no code map facts, so no constraints
        self._clock, self.command_s, self.breaker = clock, command_s, breaker
        self.sessions: dict[str, Session] = {}
        self.fails: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.stopping = False
        self._run_probe = probes.dispatcher(
            probes.ProbeEnv(
                writes=lambda s: self._writes(s.lease.network.cfg.policy, s.run_id, base_url=s.base_url),
                constraints=lambda pid: self._intel.constraints(pid) if self._intel is not None else (),
            )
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
            self._recipes(policy),
            base_url if base_url is not None else cfg.app.base_url,
            run_id,
            restores=cfg.seed.restores,
            allowed_tenants=cfg.seed.allowed_tenants,
            tenant=tenant,
            who=cfg.auth.check_path,
        )

    def _recipes(self, policy: GuardPolicy) -> tuple[SeedRecipe, ...]:
        """The configured recipes, and the discovered ones while the deny review was made with exactly them."""
        seed = self._settings.config.seed
        reviewed = policy.deny.reviewed_ms > 0 and policy.deny.seed_digest == seed.digest
        return seed.recipes + (seed.found if reviewed else ())

    def warm(self, now: float | None = None) -> bool:
        return self.auth.warm(now)

    async def keep_warm(self, now: float | None = None) -> None:
        await self.auth.keep_warm(now)

    async def pool(self) -> Pool:
        await self._pool.ensure_started()
        return self._pool

    @contextlib.contextmanager
    def cached_states(self, preset: StorageState | None = None) -> Iterator[None]:
        """Share one vault decryption among parallel Pre-pass checks."""
        tok = _PREPASS_STATES.set([] if preset is None else [preset])
        try:
            yield
        finally:
            _PREPASS_STATES.reset(tok)

    @contextlib.asynccontextmanager
    async def fresh(self) -> AsyncIterator[Lease]:
        pool, cached = await self.pool(), _PREPASS_STATES.get()
        if cached is not None and not cached:
            cached.append(self.auth.state())
        state = cached[0] if cached else self.auth.state()
        lease = await pool.lease(secrets.token_hex(8), state)
        try:
            yield lease
        finally:
            await pool.release(lease.lease_id)

    async def env_check(self, base_url: str) -> EnvReport:
        async with self.fresh() as lease:
            report = await env_via(lease, base_url, self._settings.config.env)
        if report.signed_out and await self._refreshed():
            async with self.fresh() as lease:
                report = await env_via(lease, base_url, self._settings.config.env)
        return report

    async def _refreshed(self) -> bool:
        """One silent refresh of the session; the state cached for the pre-pass is read again after it."""
        alive = await self.auth.refresh()
        if (cached := _PREPASS_STATES.get()) is not None:
            cached.clear()
        return alive

    async def page_check(self, task: PageTask) -> PageOutcome:
        """`_page_check`, once more after one silent session refresh when the page ended on a sign-in screen. Only
        a sign-in the refresh cannot save reaches the engine as expired."""
        outcome = await self._page_check(task)
        if outcome.auth_expired and await self._refreshed():
            outcome = await self._page_check(task)
        return outcome

    async def _page_check(self, task: PageTask) -> PageOutcome:
        """Pre-pass check of one page (page_check.check) on a fresh lease with its monitors attached, then reach it,
        compare its visual baseline, scan, audit layout and WCAG, replay its AC macros and run PREPASS_PROBES."""
        cfg = self._settings.config
        mon: monitors.Monitor | None = None
        async with self.fresh() as lease:
            try:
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
        recipe = next((r for r in self._recipes(self._settings.policy) if r.kind == kind), None)
        if recipe is None:
            hint = "add one under [seed] in .argus/config.toml"
            raise LeaseRefused(f"no seed recipe of kind {kind!r}", next_step=hint)
        async with self.fresh() as lease:
            try:
                return await self._writes(self._settings.policy, run_id).seed(lease, recipe)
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

    async def session(self, lease_id: str) -> Session:
        if (s := self.sessions.get(lease_id)) is not None:
            self._pool.refresh_net_cfg()
            return s
        if self.stopping:
            raise LeaseRefused("the argus daemon is stopping; run the command again")
        page = run_pages.live_lease(self.conn, lease_id, now_ms())
        if page is None or (run := runs.get(self.conn, page.run_id)) is None:
            raise LeaseRefused(f"lease {lease_id} is not live", next_step="argus run claim-page <run>")
        actor, base, pool = f"explorer:{lease_id}", self._settings.config.app.base_url, await self.pool()
        rid, bld = run.run_id, run.build
        sink = StoreSink(self.conn, cas=self.cas, run_id=rid, actor=actor, build=bld)
        lease = await pool.lease(lease_id, self.auth.state(), sink=sink)
        try:
            mon = monitors.attach(lease, self.conn, self.cas, run_id=rid, build=bld, contract=self._contract)
            s = Session(
                lease,
                self.conn,
                self.cas,
                base_url=base,
                run_id=rid,
                build=bld,
                actor=actor,
                monitor=mon,
                run_probe=self._run_probe,
            )
        except BaseException:
            await pool.release(lease_id)
            raise
        return self.sessions.setdefault(lease_id, s)

    async def _heartbeat(self, lease_id: str) -> bool:
        async with awrite(self.conn):
            now = now_ms()
            return run_pages.live_lease(self.conn, lease_id, now) is not None and run_pages.heartbeat(
                self.conn, lease_id, now=now, ttl_ms=run_pages.LEASE_TTL_MS
            )

    async def _exec(self, lease_id: str, op: str, call: Callable[[Session], Awaitable[str]]) -> str:
        async with self._locks.setdefault(lease_id, asyncio.Lock()):
            if self.fails.get(lease_id, 0) >= self.breaker:
                why = f"{self.breaker} browser commands in a row failed on lease {lease_id}"
                raise LeaseRefused(why, next_step=f"argus run record-page {lease_id} --blocked")
            if not await self._heartbeat(lease_id):
                raise LeaseRefused(f"lease {lease_id} is not live", next_step="argus run claim-page <run>")
            s = await self.session(lease_id)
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
                case "goto":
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

    async def reproduce(self, plan: ReproPlan) -> tuple[bool | None, str, str | None]:
        """Replay the plan in a fresh context: whether the recorded failure showed again, or None and why no
        verdict could be reached; and the Evidence of the Monitor hit that matched, for the second Sighting."""
        if not plan.steps:
            return None, plan.skip_reason, None
        if not (plan.expect_texts or plan.match_keys):
            return (
                None,
                "nothing was recorded to look for (no --expect-text, no failed call's status or endpoint)",
                None,
            )
        async with self.fresh() as lease:
            mon = monitors.attach(
                lease, self.conn, self.cas, run_id=plan.run_id, build=plan.build, contract=self._contract
            )
            base = self._settings.config.app.base_url
            try:
                try:
                    for step in plan.steps:
                        await macros.run_step(
                            self.conn,
                            lease,
                            step,
                            base_url=base,
                            fallback_page_id=plan.page_id,
                            run_id=plan.run_id,
                        )
                        await lease.network.idle(quiet_ms=300)
                except (locators.LocatorMiss, Error, TimeoutError) as e:
                    did = " ".join(x for x in (step.op.value, step.target, step.value) if x)
                    return None, f"the step `{did}` failed: {macros.first_line(e)}", None
                page = await lease.page()
                try:
                    for text in plan.expect_texts:
                        await macros.wait_for_text(page, text, 3_000)
                    shown = True
                except TimeoutError:
                    shown = False
                matched = [
                    h
                    for h in await mon.collect(page)
                    if plan.match_keys and all(k in f"{h.sig_key} {h.message}" for k in plan.match_keys)
                ]
            finally:  # a step that failed still waits for the hits being recorded
                with contextlib.suppress(Exception):
                    await mon.settle()
        blob = next((c for h in matched for c in h.evidence_cas), None)
        return (bool(plan.expect_texts) and shown) or bool(matched), "", blob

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
        s = self.sessions.pop(lease_id, None)
        self._locks.pop(lease_id, None)
        self.fails.pop(lease_id, None)
        if s is not None and s.monitor is not None:
            with contextlib.suppress(Exception):
                await s.monitor.settle()
        if self._pool.started:
            await self._pool.release(lease_id)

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
        if self._pool.started:
            await self._pool.stop()
