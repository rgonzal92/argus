"""The pre-pass (spec 6.2, 6.7): zero tokens. apply_env takes the env check (T7 on a failure), pending() lists
the pages still without a result for the Run's Build, record() stores one page's outcome, finish() takes T6 with
the dispatch policy. run() drives them, awaiting the injected check outside any write.

VERIFY needs a fresh Build before tenant preparation or page checks. EXPLORE can continue without one.
Only an unhealthy app takes T7. A yes to that hold applies to the same failure on the same Build.

The Build the env check read goes to build_change.seen: what another Build than the Run's means is its to say.

A sign-in that expires mid-pre-pass (spec 8.1) ends the page as an error and takes T7 on a run-scoped blocking
question about the expired session; nothing more is recorded until the human signs in again and answers. The next
apply_env puts the pages the expiry left in error back in the queue. The only engine module with an event loop."""

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from types import EllipsisType

from argus.core.enums import ObligationKind, ObligationStatus, PrepassResult, RunMode, RunStatus
from argus.core.models import (
    JsonValue,
    NavMacro,
    Obligation,
    RunPage,
    RunRecord,
    ac_macro_id,
    matches_assertion,
    ticket_result,
)
from argus.engine import build_change, decisions, fsm, hydrator, leases, obligations, triage
from argus.engine.ports import (
    ENV_WARNING,
    NET_TRACE,
    CodeFacts,
    EnvReport,
    PageCheck,
    PageOutcome,
    PageTask,
    ac_macro_name,
)
from argus.engine.ports import PREPASS_PAGE as PREPASS_PAGE  # its home; the name tests and callers know it by
from argus.store import coverage, db, events, navigation, research, run_pages, runs
from argus.store.db import now_ms

ACTOR = fsm.PREPASS
PAGE_CHECK_S = 60.0  # one page's check; past it the page is an error, so a hung page cannot hold every rerun
S, K, OB = RunStatus, ObligationKind, ObligationStatus


class PrepassError(Exception):
    pass


def _env_failed(conn: sqlite3.Connection, run: RunRecord, env: EnvReport, now: int) -> None:
    said = "no reply from the app" if env.no_reply else "the app answered unhealthy"
    why = f"{said}: {env.detail or 'unhealthy'}. Answer `yes` to go on anyway (argus will not hold again on this"
    why += " failure for this build), or fix it and answer anything else to check again."
    asks = f"env check failed on build {env.build or 'unknown'}: {why}"
    fsm.pause(conn, run.run_id, "env", asks, env.build, now, env.detail or "unhealthy")


def _warn(conn: sqlite3.Connection, run: RunRecord, env: EnvReport, now: int) -> None:
    """Log what the pre-pass went on despite, once per change of it ('' once a check has nothing to warn of)."""
    said = env.warning if env.healthy else "; ".join(filter(None, [env.detail, env.warning, "a human said go on"]))
    last = events.of_type(conn, ENV_WARNING, run_id=run.run_id)[-1:]
    if (said or last) and not (last and last[0].payload.get("warning") == said):
        events.append(conn, run.run_id, ACTOR, ENV_WARNING, {"warning": said, "build": env.build}, ts_ms=now)


def _signed_out(conn: sqlite3.Connection, run: RunRecord, now: int) -> None:
    say = "Run `argus auth login`, then answer yes to re-check"
    fsm.pause(conn, run.run_id, "sign-in", f"sign-in expired: {say} the pages it left in error.", run.build, now)


def _left_in_error(conn: sqlite3.Connection, run_id: str) -> list[int]:
    """Pages whose last pre-pass result is the error an expired sign-in left."""
    last = {e.page_id: e.payload for e in events.of_type(conn, PREPASS_PAGE, run_id=run_id)}
    return [p for p, body in last.items() if p is not None and body.get("auth_expired")]


def apply_env(conn: sqlite3.Connection, run_id: str, env: EnvReport, *, now: int | None = None) -> bool:
    """Return True to prepare the tenant for page checks or recovery. Unhealthy during the pre-pass: T7,
    unless a human said yes to the last pause on the same failure and Build. Then the Build it read goes to
    build_change.seen, which may make the Run wait, or start the pre-pass over on it; outside PREPASS_RUNNING
    that is all. Else prepass_started_ms is stamped, once, and a warning is logged."""
    now = now or now_ms()
    run = fsm.require(conn, run_id, missing=PrepassError)
    recovering = run.status in (S.DISPATCHED, S.EXPLORING) and research.issue(conn, run_id)
    if run.mode is RunMode.VERIFY and (run.status is S.PREPASS_RUNNING or recovering):
        # A later Build-change refusal must not roll back a successful detection.
        reason = "" if (env.build or "").strip() else env.build_error or "The version check returned no Build."
        with db.write(conn):
            research.set_block(conn, run_id, build=reason)
        if reason:
            return False
    with db.write(conn):
        run = fsm.require(conn, run_id, missing=PrepassError)
        running = run.status is S.PREPASS_RUNNING
        if running and not (env.healthy or decisions.env_waved_on(conn, run, env)):
            _env_failed(conn, run, env, now)
            return False
        if not build_change.seen(conn, run_id, env.build, now):
            return False
        if not running:
            return bool(recovering)
        if signed_out := _left_in_error(conn, run_id):  # after a start over these are in the queue already
            run_pages.reset_prepass(conn, run_id, signed_out)
        _warn(conn, run, env, now)
        if run.prepass_started_ms is None:
            runs.set_fields(conn, run_id, {"prepass_started_ms": now}, ts_ms=now)
        return True


def _replays(conn: sqlite3.Connection, run: RunRecord, page: RunPage, criteria: list[Obligation]) -> list[NavMacro]:
    """Recheck eligibility at recording time in case the expected result or its prerequisites changed."""
    return [
        saved
        for o in criteria
        if run.ticket_key
        and o.page_id == page.page_id
        and not o.hint
        and (saved := navigation.macro_by_name(conn, ac_macro_name(run.ticket_key, o.ref, o.text), run.run_id))
        and saved.target_page_id == page.page_id
        and saved.steps
        and not saved.writes
        and matches_assertion(saved.assert_text, saved.steps[-1].op, saved.steps[-1].value)
        and ticket_result(o.text, saved.assert_text)
        and not hydrator.preconditions(o.text)
        and not research.binding(conn, run.run_id, o.ref)
        and not research.needs_live(
            conn, subject := research.key(conn, run.run_id, o.ref, o.text), saved.assert_text, route=page.route
        )
        and not research.requires_updates(conn, subject)
        and not any(k == "data" for k, _, _ in research.facts(conn, subject))
    ]


def pending(conn: sqlite3.Connection, run_id: str) -> list[PageTask]:
    """The Run's pages without a pre-pass result, highest priority first, each with its macro and the macros
    recorded for its open acceptance criteria. An interrupted pre-pass resumes from these."""
    run = fsm.require(conn, run_id, missing=PrepassError)
    open_acs = coverage.for_run(conn, run_id, status=OB.OPEN, kind=K.ACCEPTANCE_CRITERION, active=True)
    return [
        PageTask(
            run_id=run_id,
            page_id=p.page_id,
            route=p.route,
            build=run.build,
            tenant=run.tenant,
            macro=macro.name if (macro := navigation.macro_for_page(conn, p.page_id, run_id=run_id)) else None,
            ac_macros=tuple(m.name for m in _replays(conn, run, p, open_acs)),
        )
        for p in run_pages.for_run(conn, run_id)
        if p.prepass is None and not p.step
    ]


def record(
    conn: sqlite3.Connection,
    run_id: str,
    page_id: int,
    outcome: PageOutcome,
    *,
    facts: CodeFacts,
    build: str | EllipsisType | None = ...,
    now: int = 0,
) -> bool:
    """Store one page's outcome in one write; False (nothing written) unless the Run is PREPASS_RUNNING and the page
    has no result yet. A hit or a finding makes a clean page an anomaly. Only a successful content check can
    verify a clean page. Each finding is observed (a SUSPECTED bug), each trace id logged as
    net.trace with the page's first service (and, for a call that failed, what failed), then prepass.page with the
    evidence and the first hits. The code map is asked first.
    An expired sign-in keeps only the error and its evidence (the rest is a sign-in screen's), then takes T7."""
    if outcome.auth_expired:
        outcome = PageOutcome(
            PrepassResult.ERROR, evidence_cas=outcome.evidence_cas, error=outcome.error, auth_expired=True
        )
    now, result = now or now_ms(), outcome.result
    if result is PrepassResult.CLEAN and (outcome.hits or outcome.findings):
        result = PrepassResult.ANOMALY
    cas, traces = next(iter(outcome.evidence_cas), None), list(dict.fromkeys(outcome.trace_ids))
    owns = [triage.own_change(conn, run_id, page_id, f, facts) for f in outcome.findings]
    service = next(iter(facts.services(page_id)), None)
    with db.write(conn):
        current = fsm.require(conn, run_id, missing=PrepassError)
        if current.status is not S.PREPASS_RUNNING or (build is not ... and current.build != build):
            return False
        target = next((p for p in run_pages.for_run(conn, run_id) if p.page_id == page_id and not p.step), None)
        if not target or target.prepass is not None:
            return False
        run_pages.set_prepass(conn, run_id, page_id, result)
        checks = obligations.prepass_checked(
            conn,
            run_id,
            page_id,
            clean=result is PrepassResult.CLEAN,
            passed={
                ref: m.steps[-1].value
                for m in _replays(
                    conn,
                    current,
                    target,
                    coverage.for_run(conn, run_id, status=OB.OPEN, kind=K.ACCEPTANCE_CRITERION, active=True),
                )
                if outcome.ac_passed.get(ref := ac_macro_id(m.name)) == m.assert_text
            }
            if outcome.ac_passed and result is not PrepassResult.ERROR
            else {},
            evidence_cas=cas,
            now=now,
        )
        trace = next(iter(traces), None)
        found = [
            triage.observe(
                conn,
                run_id,
                f,
                own_change=own,
                via=via,
                page_id=page_id,
                trace_id=trace,
                evidence_cas=cas,
                actor=ACTOR,
                hits=outcome.hits,
            )
            for f, (own, via) in zip(outcome.findings, owns, strict=True)
        ]
        failed = dict(outcome.failed_calls)
        if failed:
            events.backend(conn, run_id, "Pre-pass request failed")
        obligations.refresh_sweep(conn, run_id)
        for t in traces:
            body: dict[str, JsonValue] = {
                "trace_id": t,
                "page_id": page_id,
                "service": service,
                "failed": failed.get(t),
            }
            events.append(conn, run_id, ACTOR, NET_TRACE, body, page_id=page_id, trace_id=t, ts_ms=now)
        page: dict[str, JsonValue] = {"result": result.value, "cas": list(outcome.evidence_cas), "checks": checks}
        page |= {"hits": len(outcome.hits), "bugs": list(dict.fromkeys(found)), "error": outcome.error}
        page |= {"auth_expired": outcome.auth_expired, "found": [f"{h.kind}: {h.message}" for h in outcome.hits[:5]]}
        events.append(conn, run_id, ACTOR, PREPASS_PAGE, page, page_id=page_id, ts_ms=now)
        if outcome.auth_expired:
            _signed_out(conn, fsm.require(conn, run_id, missing=PrepassError), now)
        return True


def finish(conn: sqlite3.Connection, run_id: str, *, manual: EnvReport | None = None) -> RunRecord:
    """T6, the dispatch policy, then advance (T9 when nothing is queued), in one write. A Run no longer
    PREPASS_RUNNING (another process moved it) is returned as it is."""
    with db.write(conn):
        if (run := fsm.require(conn, run_id, missing=PrepassError)).status is not S.PREPASS_RUNNING:
            return run
        if not build_change.recheck(conn, run, manual):
            return fsm.require(conn, run_id)
        fsm.transition(conn, run_id, S.DISPATCHED, actor=ACTOR)
        leases.apply(conn, run_id)
        return fsm.advance(conn, run_id, manual=manual)


async def run(
    conn: sqlite3.Connection,
    run_id: str,
    env: EnvReport,
    check: PageCheck,
    *,
    facts: CodeFacts,
    concurrency: int = 1,
    history_loader: Callable[[str], Callable[[], None]] | None = None,
    prepare: Callable[[], Awaitable[None]] | None = None,
    manual_build: Callable[[], EnvReport | None] | None = None,
) -> RunRecord:
    """`run prepass`: the env check, then up to `concurrency` page checks at once, each awaited outside any write
    and recorded as it completes (a check that raises or runs past PAGE_CHECK_S records an error), then finish()
    once every page holds a result. An expired sign-in stops it: no further page is checked. Returns the Run; it
    stays put when the env check failed or another process moved it."""
    # shortcut: apply_env, record and finish each take the store's write lock by blocking (db.write) while this runs
    # on the daemon's event loop, so while another connection holds the lock, every command the daemon is serving
    # waits with them, up to the 5 s busy timeout. Writes are short; if the wait shows, open them with awrite.
    if not apply_env(conn, run_id, env):
        if research.blocks(conn, run_id)[0]:
            raise PrepassError("A known build is required before testing.")
        return fsm.require(conn, run_id, missing=PrepassError)
    if not prepare and research.issue(conn, run_id):
        raise PrepassError("Restore the configured QA agency before resuming")
    if prepare:
        await prepare()
    current = fsm.require(conn, run_id, missing=PrepassError)
    if current.status is not S.PREPASS_RUNNING or research.issue(conn, run_id):
        return current
    gate, stop = asyncio.Semaphore(max(1, concurrency)), asyncio.Event()

    ticket_key = current.ticket_key
    history: asyncio.Task[None] | None = None

    async def one(task: PageTask) -> None:
        nonlocal history
        async with gate:
            if stop.is_set():
                return
            if conn.in_transaction:
                raise RuntimeError("a page check never runs inside a store write")
            cap = asyncio.timeout(PAGE_CHECK_S)
            try:
                async with cap:
                    outcome = await check(task)
            except Exception as e:  # the page could not be checked: that is its result
                why = (
                    f"the page check took longer than {PAGE_CHECK_S:g} s"
                    if cap.expired()
                    else f"{type(e).__name__}: {e}"
                )
                outcome = PageOutcome(result=PrepassResult.ERROR, error=why[:500])
            if research.issue(conn, run_id):
                stop.set()
                return
            if history_loader and ticket_key and outcome.findings and not outcome.auth_expired:
                if history is None:
                    history = asyncio.create_task(asyncio.to_thread(history_loader(ticket_key)))
                await history
            record(conn, run_id, task.page_id, outcome, facts=facts, build=task.build)
            if outcome.auth_expired:
                stop.set()

    todo = pending(conn, run_id)  # pages without ':name' parts first: their links teach the others' values
    for wave in ([t for t in todo if ":" not in t.route], [t for t in todo if ":" in t.route]):
        await asyncio.gather(*(one(t) for t in wave))
    if fsm.require(conn, run_id, missing=PrepassError).status is S.PREPASS_RUNNING and not pending(conn, run_id):
        result = finish(conn, run_id, manual=manual_build() if manual_build else None)
        if research.blocks(conn, run_id)[0]:
            raise PrepassError("A known build is required before testing.")
        return result
    return fsm.require(conn, run_id, missing=PrepassError)
