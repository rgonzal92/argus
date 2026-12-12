"""Browser runtime supervision (spec section 8.3): per-Lease Sessions with locks, timeout and breaker, Pre-pass
page checks, Bug reverification replay, session-backed `env check`, and Fixture seeding/teardown."""

import asyncio
import contextlib
import contextvars
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from sqlite3 import Connection
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from msgspec import structs
from playwright.async_api import Error, Page, StorageState, ViewportSize

from argus.core.config import ANON, SYSTEM_CLOCK, Clock, EnvConfig, GuardPolicy, Persona, SeedRecipe, WorkspaceSettings
from argus.core.enums import FixtureStatus, PrepassResult
from argus.core.jsondoc import SeedError
from argus.core.models import (
    BROWSER_EVIDENCE,
    BROWSER_STEP,
    BugObservation,
    EnvReport,
    Fixture,
    JsonValue,
    PageOutcome,
    PageTask,
    ReproPlan,
    ac_macro_id,
    sample_path,
)
from argus.integrations import audits, env_seed, locators, macros, monitors, probes, reach, watch
from argus.integrations.auth import Auth
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.envcheck import SIGNED_OUT, Answer, assess
from argus.integrations.netlayer import Blocked, StoreSink, is_auth_call
from argus.integrations.session import Session, SessionError
from argus.store import events, fixtures, navigation, observed, pages, route_values, run_pages, runs
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.write_queue import awrite

BREAKER = 5  # browser commands failing in a row on one lease before its commands are refused
COMMAND_S = 120.0  # one browser command's time limit, under the lease's 180 s TTL that its heartbeat renews
PREPASS_PROBES = ("nav_resilience", "auth_matrix")  # run on every page; the write probe skips itself until reviewed
States = Mapping[str, StorageState | None]
_PREPASS_STATES: contextvars.ContextVar[tuple[tuple[str, ...], dict[str, StorageState | None]] | None] = (
    contextvars.ContextVar("_prepass_states", default=None)
)


class LeaseRefused(Exception):
    """A browser runtime action refused for domain/lifecycle reasons; surface translates to Refused."""

    def __init__(self, reason: str, *, next_step: str = "") -> None:
        super().__init__(reason)
        self.reason, self.next_step = reason, next_step


class PageIntel(Protocol):
    """Read-only Code map facts for Probes (satisfied directly by codemap.impact.MapFacts)."""

    def oracles(self, page_id: int, personas: Sequence[Persona]) -> probes.Oracles: ...
    def constraints(self, page_id: int) -> Sequence[probes.Bound]: ...
    def contract(self, method: str, path: str) -> Sequence[str]: ...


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
                writes=lambda s: self._writes(s.lease.network.cfg.policy, s.run_id, base_url=s.base_url),
                oracles=self._oracles,
                constraints=lambda pid: self._intel.constraints(pid) if self._intel is not None else (),
            )
        )

    def _contract(self, method: str, path: str) -> Sequence[str]:
        return self._intel.contract(method, path) if self._intel is not None else ()

    def _oracles(self, page_id: int) -> probes.Oracles:
        """Who must be refused what on the page. A persona's roles are the configured ones plus those its own
        session has named (store/observed): observed roles add, they never take a configured role away."""
        personas = [
            structs.replace(p, roles=tuple(dict.fromkeys((*p.roles, *observed.roles(self.conn, p.name)))))
            for p in self._settings.config.auth.personas
        ]
        return self._intel.oracles(page_id, personas) if self._intel is not None else {}

    def _writes(
        self, policy: GuardPolicy, run_id: str | None, *, base_url: str | None = None, tenant: str | None = None
    ) -> env_seed.WriteEnv:
        cfg, cached = self._settings.config, _PREPASS_STATES.get()
        personas = cached[0] if cached is not None else self.auth.signed_personas()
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
            personas=personas,
            borrow=self.fresh,
            who=cfg.auth.check_path,
        )

    def _recipes(self, policy: GuardPolicy) -> tuple[SeedRecipe, ...]:
        """The configured recipes, and the discovered ones while the deny review was made with exactly them."""
        seed = self._settings.config.seed
        reviewed = policy.deny.reviewed_ms > 0 and policy.deny.seed_digest == seed.digest
        return seed.recipes + (seed.found if reviewed else ())

    def warm(self, now: float | None = None) -> list[str]:
        return self.auth.warm(now)

    async def keep_warm(self, now: float | None = None) -> None:
        await self.auth.keep_warm(now)

    async def pool(self) -> Pool:
        await self._pool.ensure_started()
        return self._pool

    @contextlib.contextmanager
    def cached_states(self, preset: States | None = None) -> Iterator[None]:
        """Cache Persona Vault decryptions across a Pre-pass (or inject explicit states in tests)."""
        shared = (
            (tuple(self.auth.signed_personas()), dict[str, StorageState | None]())
            if preset is None
            else (tuple(dict.fromkeys((ANON, *preset))), dict(preset))
        )
        tok = _PREPASS_STATES.set(shared)
        try:
            yield
        finally:
            _PREPASS_STATES.reset(tok)

    @contextlib.asynccontextmanager
    async def fresh(self, persona: str) -> AsyncIterator[Lease]:
        pool, cached = await self.pool(), _PREPASS_STATES.get()
        state = (
            (cached[1][persona] if persona in cached[1] else cached[1].setdefault(persona, self.auth.state(persona)))
            if cached is not None
            else self.auth.state(persona)
        )
        lease = await pool.lease(f"{persona}-{secrets.token_hex(4)}", state, persona=persona)
        try:
            # shortcut: roles are read off a JWT bearer only; an app with an opaque token keeps its configured roles.
            named = set[str]().union(*(watch.identity(watch.claims(b))[1] for b in lease.network.bearer.values()))
            if named - set(observed.roles(self.conn, persona)):
                async with awrite(self.conn):
                    observed.add_roles(self.conn, persona, named)
            yield lease
        finally:
            await pool.release(lease.lease_id)

    async def env_check(self, base_url: str, persona: str | None = None) -> EnvReport:
        if persona is None:
            persona = next((p for p in self.auth.signed_personas() if p != ANON), ANON)
        async with self.fresh(persona) as lease:
            report = await env_via(lease, base_url, self._settings.config.env)
        if SIGNED_OUT in report.detail and await self._refreshed(persona):
            async with self.fresh(persona) as lease:
                report = await env_via(lease, base_url, self._settings.config.env)
        return report

    async def _refreshed(self, persona: str) -> bool:
        """One silent refresh of the persona's session; the state cached for the pre-pass is read again after it."""
        alive = await self.auth.refresh(persona)
        if (cached := _PREPASS_STATES.get()) is not None:
            cached[1].pop(persona, None)
        return alive

    async def page_check(self, task: PageTask) -> PageOutcome:
        """`_page_check`, once more after one silent session refresh when the page ended on a sign-in screen. Only
        a sign-in the refresh cannot save reaches the engine as expired."""
        outcome = await self._page_check(task)
        if outcome.auth_expired and await self._refreshed(task.persona):
            outcome = await self._page_check(task)
        return outcome

    async def _page_check(self, task: PageTask) -> PageOutcome:
        """Pre-pass check of one page: reach it, compare visual baseline, scan, audit layout/WCAG, replay AC macros,
        and run PREPASS_PROBES with monitors attached. A Section skips nav_resilience. A route whose ':name' parts
        have no value in [app] route_params is opened only by its macro: without one it is an error, never clean."""
        base = self._settings.config.app.base_url
        mon: monitors.Monitor | None = None
        async with self.fresh(task.persona) as lease:
            try:
                mon = monitors.attach(
                    lease, self.conn, self.cas, run_id=task.run_id, build=task.build, contract=self._contract
                )
                page = await lease.page()
                await page.set_viewport_size(ViewportSize(width=1440, height=900))
                macro = navigation.macro_by_name(self.conn, task.macro) if task.macro else None
                path, unset = sample_path(
                    task.route, route_values.known(self.conn, self._settings.config.app.route_params)
                )
                reached, cfg, up = False, lease.network.cfg, route_values.above(self.conn, task.route)
                response = None
                if macro is not None:
                    replayed = await macros.replay(
                        self.conn, lease, macro, base_url=base, build=task.build, run_id=task.run_id
                    )
                    reached = replayed.ok
                    if not reached and pages.is_section(self.conn, task.page_id):
                        return PageOutcome(PrepassResult.ERROR, error=f"macro {macro.name} failed: {replayed.error}")
                if not reached and unset and up is not None:  # a link on the page above may hold the values
                    await page.goto(urljoin(base, up))
                    await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
                    await reach.learn(self.conn, page, cfg, persona=task.persona)
                    path, unset = sample_path(
                        task.route, route_values.known(self.conn, self._settings.config.app.route_params)
                    )
                if not reached:
                    if unset:  # never a made-up id: a page that loads for it would pass as this one
                        names, where = ", ".join(f":{n}" for n in unset), f"no link on {up}" if up else "no page above"
                        why = f"no value for {names}: no URL visited, {where} and no URL in the ticket names one"
                        return PageOutcome(PrepassResult.ERROR, error=f"{why}; set it under [app.route_params]")
                    response = await page.goto(urljoin(base, path))
                await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
                if not reached and (missing := await reach.not_found(page, response)):
                    return await self._not_found(lease, page, task, path, missing, up)
                await reach.learn(self.conn, page, cfg, persona=task.persona)
                shot = await audits.screenshot(page)
                if task.persona != ANON and is_auth_call(lease.network.cfg.policy, page.url):
                    why = f"{task.persona}'s sign-in expired: the page ended on a sign-in screen"
                    return PageOutcome(
                        PrepassResult.ERROR, evidence_cas=(self.cas.put(shot),), error=why, auth_expired=True
                    )
                look = await mon.audit_page(page, task.page_id, shot, tenant=look_key(task))
                passed = [
                    ac_macro_id(name)
                    for name in task.ac_macros
                    if (found := navigation.macro_by_name(self.conn, name))
                    and (
                        await macros.replay(
                            self.conn, lease, found, base_url=base, build=task.build, run_id=task.run_id
                        )
                    ).ok
                ]
                bad: list[BugObservation] = []
                if not unset and not pages.is_section(self.conn, task.page_id):
                    bad += (await probes.nav_resilience(lease, base_url=base, route=path)).findings
                writes = self._writes(lease.network.cfg.policy, task.run_id, tenant=task.tenant)
                bad += (
                    await probes.auth_matrix(writes, lease, oracles=self._oracles(task.page_id), page_id=task.page_id)
                ).findings
                hits = tuple(await mon.collect())
                traces = tuple(dict.fromkeys(c.trace_id for c in lease.network.calls if c.trace_id))
                failed = tuple(  # not one argus failed on purpose: a probe's fault is no finding of the page's
                    (c.trace_id, f"{c.call_key} -> {c.status or c.error or 'failed'}")
                    for c in lease.network.calls
                    if c.trace_id and not c.faulted and (c.status is None or c.status >= 400)
                )
                evidence = tuple(dict.fromkeys(c for h in hits for c in h.evidence_cas))
                if look.drifted:
                    evidence += (look.image_cas,)
                result = PrepassResult.ANOMALY if hits else PrepassResult.CLEAN
                return PageOutcome(
                    result,
                    hits,
                    tuple(bad),
                    ac_passed=tuple(passed),
                    trace_ids=traces,
                    evidence_cas=evidence,
                    failed_calls=failed,
                )
            finally:  # an early return, an error or a time limit still waits for the hits being recorded
                if mon is not None:
                    with contextlib.suppress(Exception):
                        await mon.settle()

    async def _not_found(
        self, lease: Lease, page: Page, task: PageTask, path: str, missing: str, up: str | None
    ) -> PageOutcome:
        """A planned URL the app says is not found: an error with the reason, never clean (its obligation stays
        open), the route's learned values forgotten, and the page reached through a link on the page above when one
        leads there, said in the error so the explorer starts from there."""
        shot = (self.cas.put(await audits.screenshot(page)),)
        async with awrite(self.conn):
            route_values.forget(self.conn, task.route)
        why = f"{path} was not found ({missing})"
        if up is None:
            return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; no page above to reach it from")
        await page.goto(urljoin(self._settings.config.app.base_url, up))
        await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
        hrefs = await reach.learn(self.conn, page, lease.network.cfg, persona=task.persona)
        if (href := reach.by_link(task.route, hrefs)) is None:
            return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; no link to it on {up}")
        await page.goto(href)
        await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
        if again := await reach.not_found(page, None):
            return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; its link on {up} too ({again})")
        reached = f"{why}; reached through a link on {up}: {urlsplit(href).path}"
        return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=reached)

    async def seed(self, run_id: str, kind: str) -> Fixture:
        recipe = next((r for r in self._recipes(self._settings.policy) if r.kind == kind), None)
        if recipe is None:
            hint = "add one under [seed] in .argus/config.toml"
            raise LeaseRefused(f"no seed recipe of kind {kind!r}", next_step=hint)
        async with self.fresh(recipe.persona) as lease:
            try:
                return await self._writes(self._settings.policy, run_id).seed(lease, recipe)
            except SeedError as e:
                raise LeaseRefused(str(e)) from None

    async def teardown(self, run_id: str) -> list[tuple[Fixture, FixtureStatus]]:
        if not (live := fixtures.live(self.conn, run_id)):
            return []
        seed_cfg = self._settings.config.seed
        persona_of = {r.kind: r.persona for r in (*seed_cfg.recipes, *seed_cfg.found)}
        persona_of |= {r.kind: r.persona for r in seed_cfg.restores}

        def persona(fx: Fixture) -> str:  # a restore row names its own, so a config edit after a crash cannot lose it
            return str(fx.teardown_args.get("persona") or persona_of.get(fx.kind, ANON))

        async with contextlib.AsyncExitStack() as stack:
            held = {p: await stack.enter_async_context(self.fresh(p)) for p in dict.fromkeys(map(persona, live))}
            return await env_seed.teardown(self.conn, lambda fx: held[persona(fx)].network, run_id)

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
        async with self.fresh(plan.persona) as lease:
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

    async def finish(self, lease_id: str, ac_macros: Sequence[str], *, source_run: str) -> None:
        async with self._locks.setdefault(lease_id, asyncio.Lock()):
            if (s := self.sessions.get(lease_id)) is not None:
                for name in ac_macros:
                    await s.harvest(name, source_run=source_run)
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
