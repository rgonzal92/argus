"""The daemon's browser commands (spec section 8.3). Only the daemon imports this module: it calls `hub_for(ctx)`, and
`shutdown()` on exit. The hub starts one headless Pool on the system channel on first use and keeps, per explorer
lease, a Session with monitors, a lock and a breaker: BREAKER failures in a row refuse the lease's commands until its
page is recorded blocked. A verb that is a macro step logs browser.step {lease_id, op, target, value} (the intent the
session resolved; a secret fill masked). `bug reverify` replays them in a fresh context: the bug recurs when the text
of an EXPECT_OP step (`run record-page --expect-text`) shows again or a monitor hit names its status, endpoint and
error class (OVERNIGHT-QUESTIONS 62)."""

import asyncio
import contextlib
import re
import secrets
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from sqlite3 import Connection
from typing import cast
from urllib.parse import urljoin

from playwright.async_api import Error, StorageState, ViewportSize

from argus.codemap import impact
from argus.codemap.impact import MapFacts
from argus.core.config import ANON, SYSTEM_CLOCK, Clock, EnvConfig, Persona, SeedRecipe
from argus.core.enums import FixtureStatus, MacroOp, PrepassResult, SignalKind
from argus.core.models import BugObservation, Fixture, JsonValue, MacroStep, ProbeResult, encode_json
from argus.core.sanitize import MASK, mask
from argus.engine import fsm, hydrator, leases, prepass, triage
from argus.engine.ports import BROWSER_STEP, EXPECT_OP, EnvReport, PageCheck, PageOutcome, PageTask
from argus.integrations import audits, env_seed, jira, locators, macros, monitors, probes
from argus.integrations.auth import (
    Auth,
    AuthInProgress,
    AuthRefused,
    PersonaNotSignedIn,
    SignInWaiter,
)
from argus.integrations.browser_pool import ChannelUnavailable, Lease, Pool
from argus.integrations.netlayer import Blocked, NetConfig, StoreSink, is_auth_call, net_config
from argus.integrations.session import Session, SessionError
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
    def __init__(self, ctx: Ctx, *, waiter: SignInWaiter | None = None, clock: Clock = SYSTEM_CLOCK) -> None:
        self.ctx = ctx
        self.sessions: dict[str, Session] = {}
        self.fails: dict[str, int] = {}  # browser commands failed in a row, by lease
        self._locks: dict[str, asyncio.Lock] = {}
        self._probes_wired = False
        self.stopping = False  # the daemon is stopping: no session opens any more
        self._pool = Pool(
            self._net_cfg,
            StoreSink(ctx.db(), cas=ctx.cas),
            profiles=ctx.data_dir / "profiles",
            browsers_dir=ctx.data_dir / "browsers",
            channel=lambda: ctx.config.browser.channel,
            clock=clock,
        )
        self.auth = Auth(self._pool, ctx.vault, ctx, waiter=waiter, clock=clock, log=log)

    def _net_cfg(self) -> NetConfig:
        return net_config(self.ctx.config, self.ctx.policy, frozenset(pages.mutation_names(self.ctx.db())))

    def warm(self, now: float | None = None) -> list[str]:
        return self.auth.warm(now)

    async def keep_warm(self, now: float | None = None) -> None:
        await self.auth.keep_warm(now)

    async def pool(self) -> Pool:
        try:
            await self._pool.ensure_started()
        except ChannelUnavailable as e:
            raise Unavailable(str(e), next_step="argus admin doctor") from None
        if not self._probes_wired:
            self._probes_wired = True
            env = probes.ProbeEnv(
                recipes=lambda: self.ctx.config.seed.recipes,
                oracles=lambda page_id: oracles(self.ctx.db(), page_id, self.ctx.config.auth.personas),
                constraints=lambda page_id: impact.constraints(self.ctx.db(), page_id),
                personas=self.auth.signed_personas,
                lease_for=self.lease_for,
                release=self.release,
            )
            probes.register(env)
        return self._pool

    def state(self, persona: str) -> StorageState | None:
        try:
            return self.auth.state(persona)
        except PersonaNotSignedIn as e:
            raise Unavailable(str(e), next_step=f"argus auth login {persona}") from None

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
        cfg, states = self.ctx.config, {p: self.state(p) for p in self.auth.signed_personas()}
        pool, conn, base = await self.pool(), self.ctx.db(), cfg.app.base_url
        return await page_check(pool, states, base, conn, self.ctx.cas, cfg.seed.recipes, cfg.auth.personas)(task)

    async def session(self, lease_id: str) -> Session:
        """The lease's session, opened on its first command as the Run's persona, monitors attached."""
        if (s := self.sessions.get(lease_id)) is not None:
            self._pool.refresh_net_cfg()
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
        if self._pool.started:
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
        self.auth.reset_warm()
        for lease_id in list(self.sessions):
            await self.drop(lease_id)
        if self._pool.started:
            await self._pool.stop()


_HUB: BrowserHub | None = None


def hub_for(ctx: Ctx, *, waiter: SignInWaiter | None = None, clock: Clock = SYSTEM_CLOCK) -> BrowserHub:
    """The daemon's hub, made on first use. One workspace per daemon: shutdown() before serving another."""
    global _HUB
    if _HUB is None or waiter is not None or clock is not SYSTEM_CLOCK:
        _HUB = BrowserHub(ctx, waiter=waiter, clock=clock)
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
        raw = await asyncio.to_thread(jira.view_for, run.ticket_key, cfg.jira)
        hydrator.check_drift(conn, run_id, hydrator.ticket_from_json(raw))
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


def log(line: str) -> None:
    """A line for .argus/daemon.log (the daemon's stderr), masked."""
    print(mask(line), file=sys.stderr)


async def auth_login(ctx: Ctx, args: Args) -> Reply:
    """`auth login <persona>`: interactive sign-in on the persona's profile, multi-origin visit and check."""
    (persona,) = args.finish(1, 1)
    try:
        result = await hub_for(ctx).auth.login(persona)
    except ChannelUnavailable as e:
        raise Unavailable(str(e), next_step="argus admin doctor") from None
    except AuthInProgress as e:
        raise Failure(str(e), next_step="close its browser window") from None
    except AuthRefused as e:
        raise Refused("\n".join([e.reason, *setup.refused_hosts_text(e.refused)])) from None
    return Reply(out=setup.signed_in(result) + "\n", exit=0 if result.ok else EXIT_FAILED)


async def auth_status(ctx: Ctx, args: Args) -> Reply:
    """`auth status [--json] [persona...]`: live origin checks, cookies per host and Warm profile deadline."""
    as_json = args.flag("--json")
    try:
        rows = await hub_for(ctx).auth.status(args.finish())
    except ChannelUnavailable as e:
        raise Unavailable(str(e), next_step="argus admin doctor") from None
    except PersonaNotSignedIn as e:
        raise Unavailable(str(e), next_step=f"argus auth login {e.persona}") from None
    if as_json:
        ok = all(r.signed_in for r in rows)
        return Reply(out=encode_json(rows).decode() + "\n", exit=0 if ok else EXIT_FAILED)
    text, ok = setup.auth_status(rows)
    return Reply(out=text, exit=0 if ok else EXIT_FAILED)
