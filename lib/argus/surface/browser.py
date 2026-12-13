"""The daemon's browser CLI handlers (spec section 8.3). Thin adapter over `integrations.runtime.BrowserRuntime`
and `integrations.auth.Auth`: parses arguments, attaches the runtime to `ctx.browser` on first use, translates
runtime/auth errors to CLI exit codes, and renders views. Imports no playwright."""

import asyncio
import contextlib
import sys
from collections.abc import Iterator

from argus.codemap.impact import MapFacts
from argus.core.config import SYSTEM_CLOCK, Clock
from argus.core.enums import FixtureStatus
from argus.core.models import Fixture, RunRecord, encode_json
from argus.core.sanitize import fence, mask
from argus.engine import fsm, hydrator, prepass, summary, triage
from argus.integrations.auth import Auth, AuthInProgress, AuthRefused, NotSignedIn, SignInWaiter
from argus.integrations.browser_pool import ChannelUnavailable, Pool
from argus.integrations.netlayer import StoreSink, net_config
from argus.integrations.runtime import BREAKER, COMMAND_S, BrowserRuntime, LeaseRefused
from argus.integrations.session import batch_steps
from argus.store import pages, research, runs
from argus.surface.context import (
    EXIT_FAILED,
    Args,
    AsyncHandler,
    Ctx,
    Failure,
    Refused,
    Reply,
    Unavailable,
    Usage,
    checked_base,
)
from argus.views import run as view
from argus.views import setup

_Torn = list[tuple[Fixture, FixtureStatus]]


def log(line: str) -> None:
    """A line for .argus/daemon.log (the daemon's stderr), masked."""
    print(mask(line), file=sys.stderr)


@contextlib.contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except ChannelUnavailable as e:
        raise Unavailable(str(e), next_step="argus admin doctor") from None
    except NotSignedIn as e:
        raise Unavailable(str(e), next_step="argus auth login") from None
    except LeaseRefused as e:
        raise Refused(e.reason, next_step=e.next_step) from None
    except AuthInProgress as e:
        raise Failure(str(e), next_step="close its browser window") from None
    except AuthRefused as e:
        raise Refused("\n".join([e.reason, *setup.refused_hosts_text(e.refused)])) from None


def build_runtime(
    ctx: Ctx,
    *,
    waiter: SignInWaiter | None = None,
    clock: Clock = SYSTEM_CLOCK,
    command_s: float = COMMAND_S,
    breaker: int = BREAKER,
) -> BrowserRuntime:
    """Create and attach a BrowserRuntime to `ctx.browser`."""
    conn = ctx.db()
    pool = Pool(
        lambda: net_config(ctx.config, ctx.policy, frozenset(pages.mutation_names(conn)), ctx.vault.hosts()),
        StoreSink(conn, cas=ctx.cas),
        profiles=ctx.profile,
        browsers_dir=ctx.data_dir / "browsers",
        channel=lambda: ctx.config.browser.channel,
        clock=clock,
    )
    auth = Auth(pool, ctx.vault, ctx, waiter=waiter, clock=clock, log=log)
    rt = BrowserRuntime(
        pool, auth, conn, ctx.cas, ctx, intel=MapFacts(conn), clock=clock, command_s=command_s, breaker=breaker
    )
    ctx.browser = rt
    return rt


def runtime_for(
    ctx: Ctx,
    *,
    waiter: SignInWaiter | None = None,
    clock: Clock = SYSTEM_CLOCK,
    command_s: float = COMMAND_S,
    breaker: int = BREAKER,
) -> BrowserRuntime:
    """Return `ctx.browser` as a BrowserRuntime, building one on first use (or when overrides are given)."""
    default = waiter is None and clock is SYSTEM_CLOCK and command_s == COMMAND_S and breaker == BREAKER
    if default and isinstance(ctx.browser, BrowserRuntime):
        return ctx.browser
    return build_runtime(ctx, waiter=waiter, clock=clock, command_s=command_s, breaker=breaker)


def _verb(op: str, argc: int) -> AsyncHandler:
    """`browser <op>`, which takes `argc` positionals after the lease."""

    async def verb(ctx: Ctx, args: Args) -> str:
        """`browser <op> <args> --lease L` (or the lease first); snapshot, screenshot: [--scope S]; snapshot: --depth;
        eval: --scope S as an option only, so that a scope never takes the expression's place"""
        lookup = op == "goto" and args.flag("--lookup")
        scoped = op in ("snapshot", "screenshot")
        lease = args.opt("--lease")
        scope = args.opt("--scope") if scoped or op in ("eval", "wait") else None
        depth = args.int_opt("--depth", 0) if op == "snapshot" else 0
        least = argc + (lease is None)
        rest = args.finish(least, least + (scoped and scope is None))
        lease_id = lease or rest.pop(0)
        if scoped and scope is None and rest:
            scope = rest.pop(0)
        with _errors():
            return await runtime_for(ctx).command(
                lease_id, "lookup" if lookup else op, *rest, scope=scope, depth=depth or None
            )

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


async def browser_batch(ctx: Ctx, args: Args) -> str:
    """`browser batch <steps> --lease L` (or the lease first): the steps, a JSON list, '@<path>' or inline."""
    lease = args.opt("--lease")
    rest = args.finish(2 - (lease is not None), 2 - (lease is not None))
    lease_id = lease or rest.pop(0)
    if rest != ["-"]:
        raise Usage("browser batch takes its steps as a JSON list: inline, or '@<path>' to a file")
    try:
        steps = batch_steps(args.stdin())
    except ValueError as e:
        raise Usage(str(e)) from None
    with _errors():
        return await runtime_for(ctx).batch(lease_id, steps)


async def probe(ctx: Ctx, args: Args) -> str:
    """`probe <name> --lease L [--form F]`, or `probe <lease> <name> [form]`."""
    lease, form = args.opt("--lease"), args.opt("--form")
    least = 1 + (lease is None)
    rest = args.finish(least, least + (form is None))
    lease_id = lease or rest.pop(0)
    name = rest.pop(0)
    with _errors():
        return await runtime_for(ctx).probe(lease_id, name, form or (rest[0] if rest else None))


async def env_check(ctx: Ctx, args: Args) -> Reply:
    """`env check` on the daemon: through the Workspace session."""
    args.finish(0, 0)
    base = checked_base(ctx)
    with _errors():
        report = await runtime_for(ctx).env_check(base)
    return Reply(out=view.env(report), exit=0 if report.healthy else EXIT_FAILED)


async def run_prepass(ctx: Ctx, args: Args) -> str:
    """`run prepass <run> [--max-s 100]`: env check, ticket drift, then page checks until done or out of time."""
    max_s = args.int_opt("--max-s", 100)
    (run_id,) = args.finish(1, 1)
    conn, cfg = ctx.db(), ctx.config
    if (run := runs.get(conn, run_id)) is None:
        raise Refused(f"no run {run_id}", next_step="argus run status")
    rt, base = runtime_for(ctx), checked_base(ctx)
    with _errors():
        env = await rt.env_check(base)

    def check_ticket(run: RunRecord) -> tuple[str, str]:
        return hydrator.check_drift_for(ctx.db(), ctx.cas, run, ctx.ticket)

    kind, error = await asyncio.to_thread(check_ticket, run)
    note = error or view.drift(run, kind)
    lead = f"{note}\n" if note else ""
    try:
        async with asyncio.timeout(max_s):
            n = cfg.browser.max_explorers
            with _errors(), rt.cached_states():
                facts = MapFacts(conn)
                if research.issue(conn, run_id) and run.status in ("EXPLORING", "DISPATCHED"):
                    if not cfg.app.qa_tenant_id:
                        raise Refused("Restore the configured QA agency before resuming")
                    await rt.confirm_run(run_id)
                    return view.status(summary.status(conn, run_id, max_explorers=n))
                run = await prepass.run(
                    conn,
                    run_id,
                    env,
                    rt.page_check,
                    facts=facts,
                    concurrency=n,
                    history_loader=facts.history_loader,
                    prepare=(lambda: rt.confirm_run(run_id)) if cfg.app.qa_tenant_id else None,
                )
    except TimeoutError:
        return lead + view.paused(run_id, max_s, len(prepass.pending(conn, run_id)))
    except (prepass.PrepassError, fsm.FsmError) as e:
        raise Refused(str(e), next_step=fsm.next_step(conn, run_id, max_explorers=cfg.browser.max_explorers)) from None
    said = fence(env.detail) if env.detail else "healthy"
    head = f"{lead}run {run_id}: {run.status}, build {run.build or 'unknown'}, {said}"
    return view.status(summary.status(conn, run_id, max_explorers=ctx.config.browser.max_explorers), head=head)


def _torn(done: _Torn, *, orphans_only: bool = False) -> str:
    return "".join(
        f"{fx.kind} {fx.remote_id}: {status}"
        + (
            f" (repair by hand, then argus seed verify-restore {fx.run_id} {fx.fixture_id})\n"
            if status is FixtureStatus.ORPHANED and fx.teardown_args.get("restore")
            else f" (remove it by hand: {fx.teardown_op})\n"
            if status is FixtureStatus.ORPHANED
            else "\n"
        )
        for fx, status in done
        if status is FixtureStatus.ORPHANED or not orphans_only
    )


async def seed_setup(ctx: Ctx, args: Args) -> str:
    """`seed setup <run> <kind>`: create one record by the kind's recipe, in the Run's fixtures ledger."""
    run_id, kind = args.finish(2, 2)
    with _errors():
        fx = await runtime_for(ctx).seed(run_id, kind)
    return f"seeded {kind} {fx.remote_id} for {run_id}\nnext: argus seed teardown {run_id}\n"


async def seed_verify_restore(ctx: Ctx, args: Args) -> str:
    run_id, number = args.finish(2, 2)
    if not number.isascii() or not number.isdigit():
        raise Usage("expected a numeric fixture id")
    with _errors():
        await runtime_for(ctx).verify_restore(run_id, int(number))
    return f"fixture {number}: original values verified"


async def seed_teardown(ctx: Ctx, args: Args) -> str:
    (run_id,) = args.finish(1, 1)
    with _errors():
        done = await runtime_for(ctx).teardown(run_id)
    return _torn(done) or f"{run_id}: no live fixtures\n"


async def run_abort(ctx: Ctx, args: Args) -> str:
    """`run close --abort <run> "<reason>"`: tear the Run's fixtures down, then T14."""
    run_id, *why = args.finish(1)
    conn, done = ctx.db(), _Torn()

    async def teardown() -> None:
        done.extend(await runtime_for(ctx).teardown(run_id))

    try:
        with _errors():
            run = await fsm.abort_with_teardown(conn, run_id, " ".join(why), fsm.HUMAN, teardown)
    except fsm.FsmError as e:
        raise Refused(str(e), next_step=f'argus run close --abort {run_id} "<why>"') from None
    return _torn(done, orphans_only=True) + view.status(
        summary.status(conn, run_id, max_explorers=ctx.config.browser.max_explorers), head=f"run {run_id}: {run.status}"
    )


async def bug_reverify(ctx: Ctx, args: Args) -> str:
    """`bug reverify <bug>`: replay its latest Sighting's reproduction plan in a fresh context. A plan with no
    steps (a backend sweep's bug, say) opens no browser and says why."""
    run_id = args.opt("--run")
    (bug_id,) = args.finish(1, 1)
    conn = ctx.db()
    try:
        plan = triage.repro_plan(conn, bug_id, run_id=run_id, route_params=ctx.config.app.route_params)
    except ValueError as e:
        raise Refused(str(e)) from None
    if plan is None:
        raise Refused(f"bug {bug_id} was not seen in any Run", next_step="argus bug search")
    with _errors():
        again, why, blob = await runtime_for(ctx).reproduce(plan) if plan.steps else (None, plan.skip_reason, None)
    status = triage.record_reverify(conn, plan.run_id, bug_id, again, evidence_cas=blob)  # no verdict: Gate moves on
    return view.reverified(
        bug_id, status, again, why, summary.status(conn, plan.run_id, max_explorers=ctx.config.browser.max_explorers)
    )


async def auth_login(ctx: Ctx, args: Args) -> Reply:
    args.finish(0, 0)
    with _errors():
        result = await runtime_for(ctx).auth.login()
    out = setup.signed_in(result, ctx.config.auth.check_path)
    return Reply(out=out + "\n", exit=0 if result.ok else EXIT_FAILED)


async def auth_status(ctx: Ctx, args: Args) -> Reply:
    as_json = args.flag("--json")
    args.finish(0, 0)
    with _errors():
        row = await runtime_for(ctx).auth.status()
    if as_json:
        return Reply(out=encode_json(row).decode() + "\n", exit=0 if row.signed_in else EXIT_FAILED)
    text, ok = setup.auth_status(row, ctx.config.auth.check_path)
    return Reply(out=text, exit=0 if ok else EXIT_FAILED)
