"""Browser runtime supervision (spec section 8.3): per-Lease Sessions with locks, timeout and breaker, Pre-pass
page checks, Bug reverification replay, session-backed `env check`, and Fixture seeding/teardown."""

import asyncio
import contextlib
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from sqlite3 import Connection
from typing import Protocol
from urllib.parse import urljoin

from playwright.async_api import Error, StorageState, ViewportSize

from argus.core.config import ANON, SYSTEM_CLOCK, Clock, EnvConfig, Persona, SeedRecipe, WorkspaceSettings
from argus.core.enums import FixtureStatus, MacroOp, PrepassResult, SignalKind
from argus.core.jsondoc import SeedError
from argus.core.models import (
    BROWSER_STEP,
    EXPECT_OP,
    BugObservation,
    EnvReport,
    Fixture,
    JsonValue,
    MacroStep,
    PageOutcome,
    PageTask,
    ProbeResult,
)
from argus.integrations import audits, env_seed, locators, macros, monitors, probes
from argus.integrations.auth import Auth
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.envcheck import Answer, assess
from argus.integrations.netlayer import Blocked, StoreSink, is_auth_call
from argus.integrations.session import Session, SessionError
from argus.store import bugs, events, fixtures, navigation, pages, run_pages, runs, signals
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.write_queue import awrite

BREAKER = 5  # browser commands failing in a row on one lease before its commands are refused
COMMAND_S = 120.0  # one browser command's time limit, under the lease's 180 s TTL that its heartbeat renews
STEP_OPS = frozenset(op.value for op in MacroOp)
PREPASS_PROBES = ("nav_resilience", "auth_matrix")  # run on every page; the write probe skips itself until reviewed
States = Mapping[str, StorageState | None]
PageCheck = Callable[[PageTask], Awaitable[PageOutcome]]


class LeaseRefused(Exception):
    """A browser runtime action refused for domain/lifecycle reasons; surface translates to Refused."""

    def __init__(self, reason: str, *, next_step: str = "") -> None:
        super().__init__(reason)
        self.reason, self.next_step = reason, next_step


class PageIntel(Protocol):
    """Read-only Code map facts for Probes (satisfied directly by codemap.impact.MapFacts)."""

    def oracles(self, page_id: int, personas: Sequence[Persona]) -> probes.Oracles: ...
    def constraints(self, page_id: int) -> Sequence[probes.Bound]: ...


def sample_path(route: str) -> str:
    """A path the browser can load for a route pattern: '/items/:id' -> '/items/1'."""
    return re.sub(r":\w+", "1", route)


def look_key(task: PageTask) -> str:
    """The visual_baselines.tenant a page's look is kept under: '<tenant>|<persona>|v2'. v2: canvases masked and
    animations stopped, so a v1 (unmasked) baseline is not compared and each page re-baselines quietly once."""
    return f"{task.tenant or ''}|{task.persona}|v2"


async def env_via(lease: Lease, base: str, env: EnvConfig) -> EnvReport:
    """`env check` through a Persona's session and network layer, redirects not followed."""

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


def page_check(
    pool: Pool,
    states: States,
    base: str,
    conn: Connection,
    cas: CAS,
    recipes: Sequence[SeedRecipe] = (),
    oracles_for: Callable[[int], probes.Oracles] | None = None,
    allowed_tenants: Sequence[str] = (),
) -> PageCheck:
    """Pre-pass check of one page: reach it, compare visual baseline, scan, audit layout/WCAG, replay AC macros,
    and run PREPASS_PROBES with monitors attached. A Section skips nav_resilience."""

    async def lease_as(persona: str) -> Lease:
        return await pool.lease(f"prepass-{secrets.token_hex(4)}", states.get(persona), persona=persona)

    async def nav(task: PageTask, lease: Lease) -> ProbeResult:
        return await probes.nav_resilience(lease, base_url=base, route=sample_path(task.route))

    async def matrix(task: PageTask, lease: Lease) -> ProbeResult:
        w = probes.Writes(
            conn,
            cas,
            pool.net_cfg.policy,
            recipes,
            base,
            task.run_id,
            allowed_tenants=allowed_tenants,
            tenant=task.tenant,
        )
        due = oracles_for(task.page_id) if oracles_for is not None else {}
        return await probes.run_auth_matrix(
            w,
            lease,
            personas=(ANON, *states),
            lease_for=lease_as,
            release=lambda other: pool.release(other.lease_id),
            oracles=due,
            page_id=task.page_id,
        )

    async def check(task: PageTask) -> PageOutcome:
        lease = await lease_as(task.persona)
        run_probe = {"nav_resilience": nav, "auth_matrix": matrix}
        mon: monitors.Monitor | None = None
        try:
            mon = monitors.attach(lease, conn, cas, run_id=task.run_id, build=task.build)
            page = await lease.page()
            await page.set_viewport_size(ViewportSize(width=1440, height=900))
            macro = navigation.macro_by_name(conn, task.macro) if task.macro else None
            if macro is None:
                await page.goto(urljoin(base, sample_path(task.route)))
            else:
                replayed = await macros.replay(conn, lease, macro, base_url=base, build=task.build, run_id=task.run_id)
                if not replayed.ok:
                    if pages.is_section(conn, task.page_id):
                        return PageOutcome(PrepassResult.ERROR, error=f"macro {macro.name} failed: {replayed.error}")
                    await page.goto(urljoin(base, sample_path(task.route)))
            await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
            shot = await audits.screenshot(page)
            if task.persona != ANON and is_auth_call(pool.net_cfg.policy, page.url):
                why = f"{task.persona}'s sign-in expired: the page ended on a sign-in screen"
                return PageOutcome(PrepassResult.ERROR, evidence_cas=(cas.put(shot),), error=why, auth_expired=True)
            looked = signals.has_baseline(conn, task.page_id)  # before this look stores one
            look = audits.perceptual_diff(
                conn, cas, task.page_id, "1440x900", shot, tenant=look_key(task), build=task.build
            )
            drift = audits.Finding(
                kind=SignalKind.VISUAL_DRIFT,
                rule="baseline",
                selector="",
                frame_url=page.url,
                message=f"{look.ratio:.1%} differs from the baseline",
            )
            await mon.scan(page)
            # WCAG: a page's first look ever is its baseline; after that only a finding not stored before is news.
            # Stored where the monitor records: a Section's on its host page.
            on = pages.page_for_path(conn, page.url) or task.page_id
            stored = signals.known_keys(conn, on, kinds=(SignalKind.WCAG,))
            prior = {audits.wcag_key(k) for _, k in stored if not k.startswith("locator:")}  # locators.py's own
            wcag = await audits.wcag(page)
            first = not looked and not prior
            mon.record_baseline(page.url, [f for f in wcag if first or f.sig_key in prior])
            audited = [*await audits.layout(page), *[f for f in wcag if not first and f.sig_key not in prior]]
            await mon.report(page, [drift, *audited] if look.drifted else audited)
            # After the audits, which look at this page: a criterion's macro may go elsewhere. The monitor still
            # reports what it raises there, on the page it raised it.
            passed = [  # ac:<ticket>:<AC id>:<text hash>
                name.rsplit(":", 2)[1]
                for name in task.ac_macros
                if (found := navigation.macro_by_name(conn, name))
                and (await macros.replay(conn, lease, found, base_url=base, build=task.build, run_id=task.run_id)).ok
            ]
            bad: list[BugObservation] = []
            url_less = pages.is_section(conn, task.page_id)
            for name in PREPASS_PROBES:
                if name != "nav_resilience" or not url_less:
                    bad += (await run_probe[name](task, lease)).findings
            await mon.settle()
            hits = tuple(mon.drain())
            traces = tuple(dict.fromkeys(c.trace_id for c in lease.network.calls if c.trace_id))
            evidence = tuple(dict.fromkeys(c for h in hits for c in h.evidence_cas))
            if look.drifted:
                evidence += (look.image_cas,)
            result = PrepassResult.ANOMALY if hits else PrepassResult.CLEAN
            return PageOutcome(
                result, hits, tuple(bad), ac_passed=tuple(passed), trace_ids=traces, evidence_cas=evidence
            )
        finally:  # an early return, an error or a time limit still waits for the hits being recorded
            if mon is not None:
                with contextlib.suppress(Exception):
                    await mon.settle()
            await pool.release(lease.lease_id)

    return check


class BrowserRuntime:
    """Supervises Explorer Sessions, Pre-pass checks, Bug replay, Fixtures and Persona auth on one Pool."""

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
        self._intel = intel  # None: no code map facts, so no oracles and no constraints
        self._clock, self.command_s, self.breaker = clock, command_s, breaker
        self.sessions: dict[str, Session] = {}
        self.fails: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.stopping = False
        self._run_probe = probes.dispatcher(
            probes.ProbeEnv(
                recipes=lambda: self._settings.config.seed.recipes,
                restores=lambda: self._settings.config.seed.restores,
                allowed_tenants=lambda: self._settings.config.seed.allowed_tenants,
                oracles=lambda pid: (
                    self._intel.oracles(pid, self._settings.config.auth.personas) if self._intel is not None else {}
                ),
                constraints=lambda pid: self._intel.constraints(pid) if self._intel is not None else (),
                personas=self.auth.signed_personas,
                lease_for=self.lease_for,
                release=self.release,
            )
        )

    def warm(self, now: float | None = None) -> list[str]:
        return self.auth.warm(now)

    async def keep_warm(self, now: float | None = None) -> None:
        await self.auth.keep_warm(now)

    async def pool(self) -> Pool:
        await self._pool.ensure_started()
        return self._pool

    async def lease_for(self, persona: str) -> Lease:
        name = f"{persona}-{secrets.token_hex(4)}"
        return await (await self.pool()).lease(name, self.auth.state(persona), persona=persona)

    async def release(self, lease: Lease) -> None:
        await (await self.pool()).release(lease.lease_id)

    @contextlib.asynccontextmanager
    async def fresh(self, persona: str) -> AsyncIterator[Lease]:
        lease = await self.lease_for(persona)
        try:
            yield lease
        finally:
            await self.release(lease)

    async def env_check(self, base_url: str, persona: str | None = None) -> EnvReport:
        if persona is None:
            persona = next((p for p in self.auth.signed_personas() if p != ANON), ANON)
        async with self.fresh(persona) as lease:
            return await env_via(lease, base_url, self._settings.config.env)

    async def page_check(self, task: PageTask) -> PageOutcome:
        cfg = self._settings.config
        states = {p: self.auth.state(p) for p in self.auth.signed_personas()}
        check = page_check(
            await self.pool(),
            states,
            cfg.app.base_url,
            self.conn,
            self.cas,
            cfg.seed.recipes,
            lambda pid: self._intel.oracles(pid, cfg.auth.personas) if self._intel is not None else {},
            cfg.seed.allowed_tenants,
        )
        return await check(task)

    async def seed(self, run_id: str, kind: str) -> Fixture:
        recipe = next((r for r in self._settings.config.seed.recipes if r.kind == kind), None)
        if recipe is None:
            hint = "add one under [seed] in .argus/config.toml"
            raise LeaseRefused(f"no seed recipe of kind {kind!r}", next_step=hint)
        async with self.fresh(recipe.persona) as lease:
            try:
                return await env_seed.seed(
                    self.conn, lease, recipe, base_url=self._settings.config.app.base_url, run_id=run_id
                )
            except SeedError as e:
                raise LeaseRefused(str(e)) from None

    async def teardown(self, run_id: str) -> list[tuple[Fixture, FixtureStatus]]:
        if not (live := fixtures.live(self.conn, run_id)):
            return []
        seed_cfg = self._settings.config.seed
        persona_of = {r.kind: r.persona for r in seed_cfg.recipes} | {r.kind: r.persona for r in seed_cfg.restores}

        def persona(fx: Fixture) -> str:  # a restore row names its own, so a config edit after a crash cannot lose it
            return str(fx.teardown_args.get("persona") or persona_of.get(fx.kind, ANON))

        held: dict[str, Lease] = {}
        try:
            for p in dict.fromkeys(map(persona, live)):
                held[p] = await self.lease_for(p)
            return await env_seed.teardown(self.conn, lambda fx: held[persona(fx)].network, run_id)
        finally:
            for lease in held.values():
                await self.release(lease)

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
        lease = await pool.lease(lease_id, self.auth.state(run.persona), persona=run.persona, sink=sink)
        try:
            mon = monitors.attach(lease, self.conn, self.cas, run_id=rid, build=bld)
            s = Session(
                lease,
                self.conn,
                self.cas,
                base_url=base,
                run_id=rid,
                build=bld,
                actor=actor,
                drain=mon.drain,
                settle=mon.settle,
                scan=mon.scan,
                run_probe=self._run_probe,
            )
        except BaseException:
            await pool.release(lease_id)
            raise
        return self.sessions.setdefault(lease_id, s)

    async def _heartbeat(self, lease_id: str) -> bool:
        now = now_ms()
        async with awrite(self.conn):
            return run_pages.live_lease(self.conn, lease_id, now) is not None and run_pages.heartbeat(
                self.conn, lease_id, now=now, ttl_ms=run_pages.LEASE_TTL_MS
            )

    async def _exec(self, lease_id: str, op: str, call: Callable[[Session], Awaitable[str]]) -> str:
        if self.fails.get(lease_id, 0) >= self.breaker:
            why = f"{self.breaker} browser commands in a row failed on lease {lease_id}"
            raise LeaseRefused(why, next_step=f"argus run record-page {lease_id} --blocked")
        if not await self._heartbeat(lease_id):
            raise LeaseRefused(f"lease {lease_id} is not live", next_step="argus run claim-page <run>")
        async with self._locks.setdefault(lease_id, asyncio.Lock()):
            s = await self.session(lease_id)
            limit = asyncio.timeout(self.command_s)
            failed: Exception | None = None
            try:
                async with limit:
                    out = await call(s)
            except (SessionError, Error, TimeoutError) as e:
                failed = e
            if s.last_steps:  # the steps taken, also by a command that failed after them
                async with awrite(self.conn):
                    for step in s.last_steps:
                        body: dict[str, JsonValue] = {
                            "lease_id": lease_id,
                            "op": step.op.value,
                            "target": step.target,
                            "value": step.value,
                        }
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
                    return s.eval(args[0])
                case "screenshot":
                    return s.screenshot(scope)
            raise LeaseRefused(f"unknown browser op: {op}")

        return await self._exec(lease_id, op, call)

    async def batch(self, lease_id: str, steps: list[tuple[str, str, str]]) -> str:
        return await self._exec(lease_id, "batch", lambda s: s.batch(steps))

    async def probe(self, lease_id: str, name: str, form: str | None = None) -> str:
        return await self._exec(lease_id, "probe", lambda s: s.probe(name, form))

    async def reproduce(self, run_id: str, bug_id: str, steps: list[dict[str, JsonValue]]) -> bool | None:
        if (run := runs.get(self.conn, run_id)) is None or (bug := bugs.get(self.conn, bug_id)) is None:
            raise LeaseRefused(f"no run {run_id} or bug {bug_id}")
        texts = [str(s.get("value")) for s in steps if s.get("op") == EXPECT_OP]
        keys = [str(v) for v in (bug.http_status, bug.endpoint, bug.error_class) if v]
        if not (texts or keys):
            return None
        async with self.fresh(run.persona) as lease:
            mon = monitors.attach(lease, self.conn, self.cas, run_id=run_id, build=run.build)
            base = self._settings.config.app.base_url
            try:
                try:
                    for s in (s for s in steps if s.get("op") in STEP_OPS):
                        step = MacroStep(
                            op=MacroOp(str(s["op"])), target=str(s.get("target")), value=str(s.get("value"))
                        )
                        await macros.run_step(
                            self.conn, lease, step, base_url=base, fallback_page_id=bug.page_id, run_id=run_id
                        )
                        await lease.network.idle(quiet_ms=300)
                except (locators.LocatorMiss, Error, TimeoutError):
                    return None
                page = await lease.page()
                try:
                    for text in texts:
                        await macros.wait_for_text(page, text, 3_000)
                    shown = True
                except TimeoutError:
                    shown = False
                await mon.scan(page)
                await mon.settle()
                hit = bool(keys) and any(all(k in f"{h.sig_key} {h.message}" for k in keys) for h in mon.drain())
            finally:  # a step that failed still waits for the hits being recorded
                with contextlib.suppress(Exception):
                    await mon.settle()
        return (bool(texts) and shown) or hit

    async def finish(self, lease_id: str, ac_macros: Sequence[str], *, source_run: str) -> None:
        async with self._locks.setdefault(lease_id, asyncio.Lock()):
            if (s := self.sessions.get(lease_id)) is not None:
                for name in ac_macros:
                    s.harvest(name, source_run=source_run)
            await self.drop(lease_id)

    async def drop(self, lease_id: str) -> None:
        s = self.sessions.pop(lease_id, None)
        self._locks.pop(lease_id, None)
        self.fails.pop(lease_id, None)
        if s is not None and s.settle is not None:
            with contextlib.suppress(Exception):
                await s.settle()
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
