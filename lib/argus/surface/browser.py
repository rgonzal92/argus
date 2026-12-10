"""The daemon's browser commands (spec section 8.3). Only the daemon imports this module: it calls `hub_for(ctx)`, and
`shutdown()` on exit. The hub starts one headless Pool on the system channel on first use and keeps, per explorer
lease, a Session with monitors, a lock and a breaker: BREAKER failures in a row refuse the lease's commands until its
page is recorded blocked. A verb that is a macro step logs browser.step {lease_id, op, target, value} (the intent the
session resolved; a secret fill masked). `bug reverify` replays them in a fresh context: the bug recurs when the text
of an EXPECT_OP step (`run record-page --expect-text`) shows again or a monitor hit names its status, endpoint and
error class (OVERNIGHT-QUESTIONS 62)."""

import asyncio
import contextlib
import json
import re
import secrets
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from sqlite3 import Connection
from typing import cast
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, Page, StorageState, ViewportSize

from argus.codemap import impact
from argus.codemap.impact import MapFacts
from argus.core.config import ANON, EnvConfig, GuardPolicy, Persona, SeedRecipe
from argus.core.enums import FixtureStatus, MacroOp, PrepassResult, SignalKind
from argus.core.models import BugObservation, Fixture, JsonValue, MacroStep, ProbeResult
from argus.core.sanitize import MASK, mask
from argus.engine import fsm, hydrator, leases, prepass, triage
from argus.engine.ports import BROWSER_STEP, EXPECT_OP, EnvReport, PageCheck, PageOutcome, PageTask
from argus.integrations import audits, env_seed, jira, locators, macros, monitors, probes
from argus.integrations.browser_pool import (
    SIGNED_IN,
    AuthCheck,
    Lease,
    Pool,
    ProfileError,
    WaitForHuman,
    check_sign_in,
    find_channel,
    sign_in,
    suggest_check,
    summarize,
)
from argus.integrations.netlayer import Block, Blocked, NetConfig, StoreSink, is_auth_call, net_config
from argus.integrations.session import Session, SessionError
from argus.integrations.vault import VaultError
from argus.store import bugs, db, events, fixtures, navigation, pages, run_pages, runs
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.surface.context import EXIT_FAILED, Args, AsyncHandler, Ctx, Failure, Refused, Reply, Unavailable
from argus.surface.envcheck import Answer, assess, checked_base
from argus.views import run as view
from argus.views import setup

BREAKER = 5  # browser commands failing in a row on one lease before its commands are refused
COMMAND_S = 120.0  # one browser command's time limit, under the lease's 180 s TTL that its heartbeat renews
STEP_OPS = frozenset(op.value for op in MacroOp)
AUTHORIZE = "Authorize"  # the code map's guard for a C# [Authorize] attribute: 'Authorize' or 'Authorize:<roles>'
PREPASS_PROBES = ("nav_resilience", "auth_matrix")  # run on every page; the write probe skips itself until reviewed
LOGIN_HEADLESS = False  # `auth login` shows the browser to the person; tests sign in headless through a callback
LOGIN_TIMEOUT_S = 600.0  # how long `auth login` waits for the person to sign in and close the window
KEEP_ALIVE_S = 600.0  # how often a warm persona's origins are reloaded and its state exported to the vault
States = Mapping[str, StorageState | None]  # persona -> sign-in state


def _path(route: str) -> str:
    return re.sub(r":\w+", "1", route)


def oracles(conn: Connection, page_id: int, personas: Sequence[Persona]) -> probes.Oracles:
    """Who must be refused each operation and REST call the page reaches (probes.Oracles; anon is always due a
    refusal and is not listed). A persona is due one when it lists `roles` and holds none of the comma-separated
    roles of an `[Authorize]` guard the call reaches ('Authorize:admin,staff'). A persona without roles and a guard
    without any ('Authorize') set no expectation."""
    known, out = [p for p in personas if p.roles], dict[str, frozenset[str]]()
    for node_id, _, _, kind, name in impact.dependencies(conn, page_id) if known else []:
        if kind not in ("operation", "api_client"):
            continue
        guards = [d[4].partition(":") for d in impact.dependencies(conn, None, [node_id]) if d[3] == "guard"]
        needs = [{r.strip() for r in roles.split(",")} - {""} for head, _, roles in guards if head == AUTHORIZE]
        if refused := frozenset(p.name for p in known for need in needs if need and not need & set(p.roles)):
            out[name] = refused
    return out


def look_key(task: PageTask) -> str:
    """The visual_baselines.tenant a page's look is kept under: '<tenant>|<persona>', since what a page shows
    depends on who looks (no schema change: the column was the tenant alone)."""
    return f"{task.tenant or ''}|{task.persona}"


def page_check(
    pool: Pool,
    states: States,
    base: str,
    conn: Connection,
    cas: CAS,
    recipes: Sequence[SeedRecipe] = (),
    personas: Sequence[Persona] = (),
) -> PageCheck:
    """The pre-pass check of one page: reach it (its macro, or its route), compare it with its visual baseline (the
    first look stores it), replay the criteria's macros, scan it, audit layout and WCAG, and run PREPASS_PROBES (the
    auth matrix with the page's oracles for `personas`), with the monitors attached; report the hits, the findings
    and the trace ids the page sent. A Section skips nav_resilience: it has no URL of its own. A signed-in persona
    whose page ends on a sign-in URL (is_auth_call, the rule `auth status` reads redirects with; no extra request)
    has an expired sign-in: auth_expired, nothing else."""

    async def lease_as(persona: str) -> Lease:
        return await pool.lease(f"prepass-{secrets.token_hex(4)}", states.get(persona), persona=persona)

    async def nav(task: PageTask, lease: Lease) -> ProbeResult:
        return await probes.nav_resilience(lease, base_url=base, route=_path(task.route))

    async def matrix(task: PageTask, lease: Lease) -> ProbeResult:
        w = probes.Writes(conn, cas, pool.net_cfg.policy, recipes, base, task.run_id)
        others = {ANON, *states} - {task.persona} if w.policy.deny.reviewed_ms else set()
        extra: dict[str, Lease] = {}
        try:
            for p in others:  # one by one inside the try: a lease that fails to open leaves none behind
                extra[p] = await lease_as(p)
            mine, due = {task.persona: lease, **extra}, oracles(conn, task.page_id, personas)
            return await probes.auth_matrix(w, mine, captured_as=task.persona, oracles=due, page_id=task.page_id)
        finally:
            for other in extra.values():
                await pool.release(other.lease_id)

    async def check(task: PageTask) -> PageOutcome:
        lease = await lease_as(task.persona)
        run_probe = {"nav_resilience": nav, "auth_matrix": matrix}
        try:
            mon = monitors.attach(lease, conn, cas, run_id=task.run_id, build=task.build)
            page = await lease.page()
            await page.set_viewport_size(ViewportSize(width=1440, height=900))
            macro = navigation.macro_by_name(conn, task.macro) if task.macro else None
            if macro is None:
                await page.goto(urljoin(base, _path(task.route)))
            else:
                replayed = await macros.replay(conn, lease, macro, base_url=base, build=task.build, run_id=task.run_id)
                if not replayed.ok:
                    if pages.is_section(conn, task.page_id):
                        return PageOutcome(PrepassResult.ERROR, error=f"macro {macro.name} failed: {replayed.error}")
                    await page.goto(urljoin(base, _path(task.route)))
            await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
            shot = await page.screenshot()
            if task.persona != ANON and is_auth_call(pool.net_cfg.policy, page.url):
                why = f"{task.persona}'s sign-in expired: the page ended on a sign-in screen"
                return PageOutcome(PrepassResult.ERROR, evidence_cas=(cas.put(shot),), error=why, auth_expired=True)
            look = audits.perceptual_diff(conn, cas, task.page_id, "1440x900", shot, tenant=look_key(task))
            moved = f"{look.ratio:.1%} differs from the baseline"
            drift = audits.Finding(
                kind=SignalKind.VISUAL_DRIFT, rule="baseline", selector="", frame_url=page.url, message=moved
            )
            passed = []
            for name in task.ac_macros:
                found = navigation.macro_by_name(conn, name)
                if found and (await macros.replay(conn, lease, found, base_url=base, run_id=task.run_id)).ok:
                    passed.append(name.rsplit(":", 2)[1])  # ac:<ticket>:<AC id>:<text hash>
            await mon.scan(page)
            audited = [*await audits.layout(page), *await audits.wcag(page)]
            await mon.report(page, [drift, *audited] if look.drifted else audited)
            bad: list[BugObservation] = []
            url_less = pages.is_section(conn, task.page_id)  # a Section in an iframe shell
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
        finally:
            await pool.release(lease.lease_id)

    return check


class BrowserHub:
    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.sessions: dict[str, Session] = {}
        self.fails: dict[str, int] = {}  # browser commands failed in a row, by lease
        self._locks: dict[str, asyncio.Lock] = {}
        self._pool: Pool | None = None
        self._starting = asyncio.Lock()
        self.stopping = False  # the daemon is stopping: no session opens any more
        self.signing_in: set[str] = set()  # personas whose `auth login` waits for the window to close
        self.signed: dict[str, float] = {}  # persona -> time.monotonic() of its last sign-in
        self.kept: dict[str, float] = {}  # persona -> time.monotonic() of its last keep-alive (or sign-in)

    def _net_cfg(self) -> NetConfig:
        cfg = net_config(self.ctx.config, self.ctx.policy, frozenset(pages.mutation_names(self.ctx.db())))
        if self._pool is not None:
            self._pool.update_net_cfg(cfg)
        return cfg

    async def start_pool(self) -> Pool:
        """A new headless pool on the configured system channel, or the other one, keeping persona profiles in
        `<data dir>/profiles`; the caller stops it."""
        cfg, conn = self.ctx.config, self.ctx.db()
        if (channel := find_channel(cfg.browser.channel)) is None:
            raise Unavailable("no system Chrome or Edge is installed", next_step="argus admin doctor")
        sink, profiles = StoreSink(conn, cas=self.ctx.cas), self.ctx.data_dir / "profiles"
        pool = Pool(self._net_cfg(), sink, profiles=profiles)
        await pool.start(channel, self.ctx.data_dir / "browsers")
        return pool

    def warm_until(self, persona: str) -> float:
        """When the persona's browser cools down (time.monotonic()): keep_warm_hours after its last sign-in or use."""
        used = self._pool.used.get(persona, 0.0) if self._pool else 0.0
        return max(self.signed.get(persona, 0.0), used) + self.ctx.config.auth.keep_warm_hours * 3600

    def warm(self, now: float) -> list[str]:
        """The personas whose browser is open and kept warm at `now`: signed in or used within keep_warm_hours, or
        leased. While one is, the daemon does not exit idle."""
        if (pool := self._pool) is None:
            return []
        leased = {pool.get(lease_id).persona for lease_id in pool.leases()}
        return [p for p in pool.warm() if p in leased or now < self.warm_until(p)]

    async def keep_warm(self, now: float) -> None:
        """The watchdog's chore: close each persona's browser that cooled down, and every KEEP_ALIVE_S reload a warm
        one's origins (a silent sign-on or token refresh runs) and export its state to the vault."""
        if (pool := self._pool) is None:
            return
        self._net_cfg()
        warm = self.warm(now)
        for p in pool.warm():
            if p not in warm:
                await pool.close_profile(p)
                log(f"argusd: session {p}: cooled down; its profile is closed until its next use")
            elif now - self.kept.get(p, 0.0) >= KEEP_ALIVE_S:
                self.kept[p] = now  # a failing keep-alive waits for the next interval too
                state = await pool.keep_alive(p, self.ctx.config.auth.origins)
                self.ctx.vault.put(p, json.dumps(state).encode())
                log(f"argusd: session {p}: kept alive; {session_text(state)}")

    def _signed_personas(self) -> tuple[str, ...]:
        saved = self.ctx.vault.names()
        return (ANON, *(p.name for p in self.ctx.config.auth.personas if p.name in saved))

    async def pool(self) -> Pool:
        async with self._starting:
            if self._pool is None:
                self._pool = await self.start_pool()
                env = probes.ProbeEnv(
                    recipes=lambda: self.ctx.config.seed.recipes,
                    oracles=lambda page_id: oracles(self.ctx.db(), page_id, self.ctx.config.auth.personas),
                    constraints=lambda page_id: impact.constraints(self.ctx.db(), page_id),
                    personas=self._signed_personas,
                    lease_for=self.lease_for,
                    release=self.release,
                )
                probes.register(env)
            else:
                self._net_cfg()
            return self._pool

    def state(self, persona: str) -> StorageState | None:
        try:
            return None if persona == ANON else cast(StorageState, json.loads(self.ctx.vault.get(persona)))
        except VaultError:
            raise Unavailable(f"persona {persona} is not signed in", next_step=f"argus auth login {persona}") from None

    async def lease_for(self, persona: str) -> Lease:
        """A context of the persona's own, outside any explorer lease; give it back with release()."""
        name = f"{persona}-{secrets.token_hex(4)}"
        return await (await self.pool()).lease(name, self.state(persona), persona=persona)

    async def release(self, lease: Lease) -> None:
        await (await self.pool()).release(lease.lease_id)

    @contextlib.asynccontextmanager
    async def fresh(self, persona: str) -> AsyncIterator[Lease]:
        lease = await self.lease_for(persona)
        try:
            yield lease
        finally:
            await self.release(lease)

    async def page_check(self, task: PageTask) -> PageOutcome:
        """engine.ports.PageCheck for `run prepass`, as every signed-in persona and anon."""
        cfg, states = self.ctx.config, {p: self.state(p) for p in self._signed_personas()}
        pool, conn, base = await self.pool(), self.ctx.db(), cfg.app.base_url
        return await page_check(pool, states, base, conn, self.ctx.cas, cfg.seed.recipes, cfg.auth.personas)(task)

    async def session(self, lease_id: str) -> Session:
        """The lease's session, opened on its first command as the Run's persona, monitors attached."""
        if (s := self.sessions.get(lease_id)) is not None:
            self._net_cfg()
            return s
        if self.stopping:
            raise Refused("the argus daemon is stopping; run the command again")
        conn, cas = self.ctx.db(), self.ctx.cas
        page = next((p for p in run_pages.live_leases(conn, now_ms()) if p.lease_id == lease_id), None)
        if page is None or (run := runs.get(conn, page.run_id)) is None:
            raise Refused(f"lease {lease_id} is not live", next_step="argus run claim-page <run>")
        actor, base, pool = f"explorer:{lease_id}", self.ctx.config.app.base_url, await self.pool()
        rid, bld = run.run_id, run.build
        sink = StoreSink(conn, cas=cas, run_id=rid, actor=actor, build=bld)
        lease = await pool.lease(lease_id, self.state(run.persona), persona=run.persona, sink=sink)
        try:
            mon = monitors.attach(lease, conn, cas, run_id=rid, build=bld)
            s = Session(lease, conn, cas, base_url=base, run_id=rid, build=bld, actor=actor, drain=mon.drain)
            s.settle = mon.settle
        except BaseException:
            await pool.release(lease_id)
            raise
        return self.sessions.setdefault(lease_id, s)

    async def run(self, lease_id: str, op: str, argv: list[str], call: Callable[[Session], Awaitable[str]]) -> str:
        """One command on the lease's session, under its lock and breaker, within COMMAND_S (a command still running
        then is cancelled and counts as a failure); a macro step is logged as browser.step."""
        conn = self.ctx.db()
        if self.fails.get(lease_id, 0) >= BREAKER:
            why = f"{BREAKER} browser commands in a row failed on lease {lease_id}"
            raise Refused(why, next_step=f"argus run record-page {lease_id} --blocked")
        if not leases.heartbeat(conn, lease_id):
            raise Refused(f"lease {lease_id} is not live", next_step="argus run claim-page <run>")
        async with self._locks.setdefault(lease_id, asyncio.Lock()):
            s = await self.session(lease_id)
            before, limit = len(s.steps), asyncio.timeout(COMMAND_S)
            try:
                async with limit:
                    out = await call(s)
            except (SessionError, Error, TimeoutError) as e:
                self.fails[lease_id] = self.fails.get(lease_id, 0) + 1
                why = f"did not finish within {COMMAND_S:g} s" if limit.expired() else macros.first_line(e)
                raise Refused(f"{op}: {why}", next_step=f"argus browser snapshot {lease_id}") from None
            self.fails[lease_id] = 0
            if op in STEP_OPS:
                taken = s.steps[-1] if len(s.steps) > before and op != MacroOp.GOTO else None
                if op in ("goto", "click", "fill", "select"):  # a target, then the value of fill and select
                    target, value = argv[0], argv[1] if len(argv) > 1 else ""
                else:
                    target, value = "", argv[0]
                target = taken.step.target if taken else target  # the intent the session resolved
                value = MASK if op == MacroOp.FILL and (taken is None or taken.secret) else value
                step: dict[str, JsonValue] = {"lease_id": lease_id, "op": op, "target": target, "value": value}
                with db.write(conn):
                    events.append(conn, str(s.run_id), s.actor, BROWSER_STEP, step, page_id=s.page_id)
        return out

    async def reproduce(self, run_id: str, bug_id: str, steps: list[dict[str, JsonValue]]) -> bool | None:
        """Replay a bug's steps in a fresh context: did it fail the same way? None when they did not replay, or when
        nothing (an expected text; a status, endpoint or error class) says what failing looks like."""
        conn = self.ctx.db()
        if (run := runs.get(conn, run_id)) is None or (bug := bugs.get(conn, bug_id)) is None:
            raise Refused(f"no run {run_id} or bug {bug_id}")
        texts = [str(s.get("value")) for s in steps if s.get("op") == EXPECT_OP]
        keys = [str(v) for v in (bug.http_status, bug.endpoint, bug.error_class) if v]
        if not (texts or keys):
            return None
        async with self.fresh(run.persona) as lease:
            mon = monitors.attach(lease, conn, self.ctx.cas, run_id=run_id, build=run.build)
            base = self.ctx.config.app.base_url
            try:
                for s in (s for s in steps if s.get("op") in STEP_OPS):
                    step = MacroStep(op=MacroOp(str(s["op"])), target=str(s.get("target")), value=str(s.get("value")))
                    await macros.run_step(conn, lease, step, base_url=base, fallback_page_id=bug.page_id, run_id=run_id)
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
        return (bool(texts) and shown) or hit

    async def finish(self, lease_id: str, ac_macros: Sequence[str], *, source_run: str) -> None:
        """A recorded or released lease (the daemon, from record-page's reply): its steps since the last goto become
        the macro of each criterion it verified, then its session and context close."""
        async with self._locks.setdefault(lease_id, asyncio.Lock()):  # after a browser command in flight
            if (s := self.sessions.get(lease_id)) is not None:
                for name in ac_macros:
                    s.harvest(name, source_run=source_run)
            await self.drop(lease_id)

    async def drop(self, lease_id: str) -> None:
        """Close the lease's session and context (the daemon, once the page is recorded)."""
        s = self.sessions.pop(lease_id, None)
        self._locks.pop(lease_id, None)
        self.fails.pop(lease_id, None)
        if s is not None and s.settle is not None:
            with contextlib.suppress(Exception):
                await s.settle()
        if self._pool is not None:
            await self._pool.release(lease_id)

    async def drop_dead(self, now: int) -> list[str]:
        """The watchdog's reaper: drop each session, or lock of a session that never opened, whose lease is not live
        at `now`; returns their lease ids."""
        live = {p.lease_id for p in run_pages.live_leases(self.ctx.db(), now)}
        dead = [lease_id for lease_id in dict.fromkeys([*self.sessions, *self._locks]) if lease_id not in live]
        for lease_id in dead:
            await self.drop(lease_id)
        return dead

    async def stop_sessions(self) -> None:
        """The daemon is stopping: close every session, failing the commands in flight on it, and open none more.
        The pool stays up for the other requests in flight; close() stops it."""
        self.stopping = True
        for lease_id in list(self.sessions):
            await self.drop(lease_id)

    async def close(self) -> None:
        self.signed.clear()
        for lease_id in list(self.sessions):
            await self.drop(lease_id)
        if (pool := self._pool) is not None:
            self._pool = None
            await pool.stop()


_HUB: BrowserHub | None = None


def hub_for(ctx: Ctx) -> BrowserHub:
    """The daemon's hub, made on first use. One workspace per daemon: shutdown() before serving another."""
    global _HUB
    _HUB = _HUB or BrowserHub(ctx)
    return _HUB


async def stop_sessions() -> None:
    """The daemon stops: close the hub's sessions, when a hub was made, before it waits for the requests in flight."""
    if _HUB is not None:
        await _HUB.stop_sessions()


async def shutdown() -> None:
    """Close the hub, when one was made: its sessions, then its pool."""
    global _HUB
    hub, _HUB = _HUB, None
    if hub is not None:
        await hub.close()


def _verb(op: str, argc: int) -> AsyncHandler:
    """`browser <op>`, which takes `argc` positionals after the lease."""

    async def verb(ctx: Ctx, args: Args) -> str:
        """`browser <op> <args> --lease L` (or the lease first); snapshot, screenshot: [--scope S]; snapshot: --depth"""
        scoped = op in ("snapshot", "screenshot")
        lease = args.opt("--lease")
        scope = args.opt("--scope") if scoped else None
        depth = args.int_opt("--depth", 0) if op == "snapshot" else 0
        least = argc + (lease is None)  # the lease id first, when not given as --lease
        rest = args.finish(least, least + (scoped and scope is None))  # the scope last, when not given as --scope
        lease_id = lease or rest.pop(0)
        rest += [scope] if scope else []
        kw = {"depth": depth} if depth else {}
        return await hub_for(ctx).run(lease_id, op, rest, lambda s: cast(Awaitable[str], getattr(s, op)(*rest, **kw)))

    return verb


browser_goto = _verb("goto", 1)
browser_snapshot = _verb("snapshot", 0)
browser_click = _verb("click", 1)
browser_fill = _verb("fill", 2)
browser_select = _verb("select", 2)
browser_press = _verb("press", 1)
browser_wait = _verb("wait", 1)
browser_eval = _verb("eval", 1)
browser_screenshot = _verb("screenshot", 0)


async def probe(ctx: Ctx, args: Args) -> str:
    """`probe <name> --lease L [--form F]`, or `probe <lease> <name> [form]`."""
    lease = args.opt("--lease")
    form = args.opt("--form")
    least = 1 + (lease is None)  # the lease id first, when not given as --lease
    rest = args.finish(least, least + (form is None))  # the form last, when not given as --form
    lease_id = lease or rest.pop(0)
    rest += [form] if form else []
    return await hub_for(ctx).run(lease_id, "probe", rest, lambda s: s.probe(*rest))


async def env_via(lease: Lease, base: str, env: EnvConfig) -> EnvReport:
    """`env check` through the lease's session and network layer, redirects not followed: a single sign-on app
    redirects a cookie-less request to sign-in, and only a session's redirect there means signed out."""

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


async def env_check(ctx: Ctx, args: Args) -> Reply:
    """`env check` on the daemon: through the session of the first [auth] persona that is signed in (anon, with no
    cookies, when none is). The `--no-daemon` form is cmd_run.env_check, with no session."""
    args.finish(0, 0)
    base, saved = checked_base(ctx), ctx.vault.names()
    persona = next((p.name for p in ctx.config.auth.personas if p.name in saved), ANON)
    async with hub_for(ctx).fresh(persona) as lease:
        report = await env_via(lease, base, ctx.config.env)
    return Reply(out=view.env(report), exit=0 if report.healthy else EXIT_FAILED)


async def run_prepass(ctx: Ctx, args: Args) -> str:
    """`run prepass <run> [--max-s 100]`: env check through the Run persona's session, ticket drift, then page
    checks until done or out of time; rerun to resume with the pages still without a result."""
    max_s = args.int_opt("--max-s", 100)
    (run_id,) = args.finish(1, 1)
    conn, cfg = ctx.db(), ctx.config
    if (run := runs.get(conn, run_id)) is None:
        raise Refused(f"no run {run_id}", next_step="argus run status")
    async with hub_for(ctx).fresh(run.persona) as lease:
        env = await env_via(lease, checked_base(ctx), cfg.env)
    if run.ticket_key:  # read as plan hydrate read it, with the [jira.fields] ids, or the hash differs
        mapped = cfg.jira.fields.mapped()
        raw = await asyncio.to_thread(jira.view, run.ticket_key, list(mapped.values()))
        hydrator.check_drift(conn, run_id, hydrator.ticket_from_json(raw, mapped))
    try:
        async with asyncio.timeout(max_s):
            n = cfg.browser.max_explorers
            run = await prepass.run(conn, run_id, env, hub_for(ctx).page_check, facts=MapFacts(conn), concurrency=n)
    except TimeoutError:
        return view.paused(run_id, max_s, len(prepass.pending(conn, run_id)))
    head = f"run {run_id}: {run.status}, build {run.build or 'unknown'}, {env.detail or 'healthy'}"
    return view.status(conn, run_id, head=head)


_Torn = list[tuple[Fixture, FixtureStatus]]


async def _teardown(ctx: Ctx, run_id: str) -> _Torn:
    """The Run's fixtures removed newest first, each as the persona of its kind's recipe (anon for a kind no recipe
    names any more), on one lease per persona."""
    if not (live := fixtures.live(ctx.db(), run_id)):
        return []
    persona_of = {r.kind: r.persona for r in ctx.config.seed.recipes}
    hub, held = hub_for(ctx), dict[str, Lease]()
    try:
        for persona in dict.fromkeys(persona_of.get(fx.kind, ANON) for fx in live):
            held[persona] = await hub.lease_for(persona)
        return await env_seed.teardown(ctx.db(), lambda fx: held[persona_of.get(fx.kind, ANON)].network, run_id)
    finally:
        for lease in held.values():
            await hub.release(lease)


def _torn(done: _Torn, *, orphans_only: bool = False) -> str:
    """One line per fixture; one left ORPHANED names the call that would remove it, for the person to make."""
    return "".join(
        f"{fx.kind} {fx.remote_id}: {status}"
        + (f" (remove it by hand: {fx.teardown_op})\n" if status is FixtureStatus.ORPHANED else "\n")
        for fx, status in done
        if status is FixtureStatus.ORPHANED or not orphans_only
    )


async def seed_setup(ctx: Ctx, args: Args) -> str:
    """`seed setup <run> <kind>`: create one record by the kind's recipe, in the Run's fixtures ledger."""
    run_id, kind = args.finish(2, 2)
    if (recipe := next((r for r in ctx.config.seed.recipes if r.kind == kind), None)) is None:
        raise Refused(f"no seed recipe of kind {kind!r}", next_step="add one under [seed] in .argus/config.toml")
    async with hub_for(ctx).fresh(recipe.persona) as lease:
        try:
            fx = await env_seed.seed(ctx.db(), lease, recipe, base_url=ctx.config.app.base_url, run_id=run_id)
        except env_seed.SeedError as e:
            raise Refused(str(e)) from None
    return f"seeded {kind} {fx.remote_id} for {run_id}\nnext: argus seed teardown {run_id}\n"


async def seed_teardown(ctx: Ctx, args: Args) -> str:
    (run_id,) = args.finish(1, 1)
    return _torn(await _teardown(ctx, run_id)) or f"{run_id}: no live fixtures\n"


async def run_abort(ctx: Ctx, args: Args) -> str:
    """`run close --abort <run> "<reason>"`: tear the Run's fixtures down, then T14; the fixtures left ORPHANED
    come first in the output."""
    run_id, *why = args.finish(1)
    conn, done = ctx.db(), _Torn()

    async def teardown() -> None:
        done.extend(await _teardown(ctx, run_id))

    try:
        run = await fsm.abort_with_teardown(conn, run_id, " ".join(why), fsm.HUMAN, teardown)
    except fsm.FsmError as e:
        raise Refused(str(e), next_step=f'argus run close --abort {run_id} "<why>"') from None
    return _torn(done, orphans_only=True) + view.status(conn, run_id, head=f"run {run_id}: {run.status}")


async def bug_reverify(ctx: Ctx, args: Args) -> str:
    """`bug reverify <bug>`: the second strike, replaying its latest explorer sighting's steps in a fresh context."""
    (bug_id,) = args.finish(1, 1)
    conn = ctx.db()
    if not (seen := [e for e in events.of_type(conn, triage.BUG_OBSERVED) if e.payload.get("bug_id") == bug_id]):
        raise Refused(f"bug {bug_id} was not seen in any Run", next_step="argus bug search")
    run_id = seen[-1].run_id
    steps = triage.steps_for(conn, run_id, bug_id)
    again = await hub_for(ctx).reproduce(run_id, bug_id, steps) if steps else None
    with db.write(conn):
        status = triage.record_reverify(conn, run_id, bug_id, again)
        fsm.advance(conn, run_id)
    return view.reverified(conn, run_id, bug_id, status, again)


def human_signs_in(policy: GuardPolicy) -> WaitForHuman:
    """Returns once the person closes the sign-in window (or the browser quits with it), within LOGIN_TIMEOUT_S;
    sign_in then takes the cookies it left. Refused when the window was closed still on a sign-in URL, a blank page
    or an error page: the person gave up. No sign-in host need be visited: a single sign-on may need none."""

    async def wait(page: Page) -> None:
        closed = asyncio.Event()
        page.on("close", lambda _: closed.set())
        page.context.on("close", lambda _: closed.set())
        if page.is_closed():
            closed.set()
        try:
            async with asyncio.timeout(LOGIN_TIMEOUT_S):
                await closed.wait()
        except TimeoutError:
            raise Refused(f"the sign-in window was not closed within {LOGIN_TIMEOUT_S:g} s") from None
        shown = page.url  # the last URL it showed; a refused sign-in leaves Chrome's error page
        if urlsplit(shown).scheme not in ("http", "https") or is_auth_call(policy, shown):
            raise Refused("the sign-in window was closed before signing in")

    return wait


def log(line: str) -> None:
    """A line for .argus/daemon.log (the daemon's stderr), masked."""
    print(mask(line), file=sys.stderr)


def session_text(state: StorageState) -> str:
    """What a sign-in holds, masked: cookie domains, counts and expiries, localStorage key counts, no values."""
    found = summarize(state)
    return setup.session_text(found.cookies, found.local_storage, time.time())


def _clock(monotonic: float) -> str:
    return time.strftime("%H:%M", time.localtime(time.time() + monotonic - time.monotonic()))


def _refused(blocked: Sequence[Block], policy: GuardPolicy) -> list[str]:
    """The hosts sign-in's network layer refused, the host and method only, and whether each refusal was a
    navigation (a form submission is one) or a sign-in call: only those may name a host to add (setup.refused_hosts)."""
    return setup.refused_hosts(
        [
            (b.rule, urlsplit(b.url).netloc, b.method, b.resource == "document" or is_auth_call(policy, b.url))
            for b in blocked
        ]
    )


def _sign_in_row(ctx: Ctx, persona: str, checks: Sequence[AuthCheck], state: StorageState, warm: str) -> setup.SignIn:
    """A persona's checks, and its cookies on the app's origins and sign-in hosts only (setup.cookie_hosts)."""
    app = ctx.config.app
    urls = [*ctx.config.auth.origins, app.base_url, *(f"//{h}" for h in app.auth_hosts)]
    hosts = [h for h in (urlsplit(u).hostname for u in urls) if h]
    jar = [(c.get("domain", ""), c.get("expires", -1)) for c in state.get("cookies", [])]
    return setup.SignIn(
        name=persona,
        checks=tuple((c.origin, c.verdict, c.detail) for c in checks),
        cookies=setup.cookie_hosts(jar, hosts, time.time()),
        warm_until=warm,
    )


async def auth_login(ctx: Ctx, args: Args) -> Reply:
    """`auth login <persona>`: the person signs in, in a window on the persona's browser profile; argus visits every
    origin in the background, keeps the profile open (warm) in the daemon and puts the state in the vault. Then the
    [auth] check runs as `auth status` makes it; when it does not say signed in, suggest_check tries the GETs the
    app answered 2xx during sign-in with the session and without. Exits 1 unless every origin's check passes."""
    (persona,) = args.finish(1, 1)
    hub = hub_for(ctx)
    if persona in hub.signing_in:
        raise Failure(f"auth login {persona}: a sign-in is already in progress", next_step="close its browser window")

    def save(name: str, state: StorageState) -> None:
        ctx.vault.put(name, json.dumps(state).encode())

    hub.signing_in.add(persona)
    blocked: list[Block] = []
    seen: list[str] = []
    try:
        pool = await hub.pool()
        log(f"argusd: session {persona}: sign-in window open")
        state = await sign_in(
            pool,
            persona,
            ctx.config.auth.origins,
            human_signs_in(ctx.policy),
            save,
            headless=LOGIN_HEADLESS,
            blocked=blocked,
            seen=seen,
        )
    except (Refused, ValueError, Error, ProfileError) as e:
        why = e.reason if isinstance(e, Refused) else f"auth login {persona}: {macros.first_line(e)}"
        raise Refused("\n".join([why, *_refused(blocked, ctx.policy)])) from None
    finally:
        hub.signing_in.discard(persona)
    hub.signed[persona] = hub.kept[persona] = time.monotonic()
    log(f"argusd: session {persona}: signed in; {session_text(state)}")
    suggested = None
    async with hub.fresh(persona) as lease:
        checks = await check_sign_in(lease, ctx.config.auth)
        if not (ok := all(c.verdict == SIGNED_IN for c in checks)):
            async with hub.fresh(ANON) as bare:  # a context with no cookies
                suggested = await suggest_check(lease, bare, seen)
    row = _sign_in_row(ctx, persona, checks, state, _clock(hub.warm_until(persona)))
    text = setup.signed_in(row, _refused(blocked, ctx.policy), suggested)
    return Reply(out=text + "\n", exit=0 if ok else EXIT_FAILED)


async def auth_status(ctx: Ctx, args: Args) -> Reply:
    """`auth status [persona...]`: each origin's check per signed-in persona (auth.check_method on auth.check_path),
    its cookies on the app's hosts and until when argus keeps it warm. Exits 1 unless every persona is signed in
    everywhere."""
    hub, saved, rows = hub_for(ctx), ctx.vault.names(), []
    for p in args.finish() or [p.name for p in ctx.config.auth.personas]:
        if p in hub.signing_in or p not in saved:
            rows.append(setup.SignIn(name=p, state=setup.IN_PROGRESS if p in hub.signing_in else "not signed in"))
            continue
        async with hub.fresh(p) as lease:
            checks = await check_sign_in(lease, ctx.config.auth)
            state = await lease.context.storage_state()
        log(f"argusd: session {p}: checked; {session_text(state)}")
        warm = _clock(hub.warm_until(p)) if p in (await hub.pool()).warm() else ""
        rows.append(_sign_in_row(ctx, p, checks, state, warm))
    text, ok = setup.auth_status(rows)
    return Reply(out=text, exit=0 if ok else EXIT_FAILED)
