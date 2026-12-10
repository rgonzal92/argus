"""The pre-pass (spec 6.2, 6.7): zero tokens. apply_env takes the env check (T7 on a failure or a Build change),
pending() lists the pages still without a result for the Run's Build, record() stores one page's outcome,
finish() takes T6 with the dispatch policy. run() drives them, awaiting the injected check outside any write.

A Build change waits at the plan Gate on a run-scoped blocking question naming both Builds. Answering it is a
human's call: a yes lets the Gate pass (fsm.answer advances), and the next apply_env with that Build is the hook
that continues: every pre-pass result is discarded and every VERIFIED obligation reopens, in one write. Anything
else is a refusal, and the Run is aborted instead.

A sign-in that expires mid-pre-pass (spec 8.1) ends the page as an error and takes T7 on a run-scoped blocking
question that names the persona; nothing more is recorded until the human signs in again and answers. The next
apply_env puts the pages the expiry left in error back in the queue. The only engine module with an event loop."""

import asyncio
import sqlite3
from collections.abc import Callable

import msgspec

from argus.core.enums import ObligationKind, ObligationStatus, PrepassResult, ResolvedBy, RunStatus
from argus.core.models import JsonValue, RunRecord
from argus.engine import dispatcher, fsm, triage
from argus.engine.ports import NET_TRACE, CodeFacts, EnvReport, PageCheck, PageOutcome, PageTask, ac_macro_name
from argus.store import coverage, db, decisions, events, navigation, run_pages, runs
from argus.store.db import now_ms

ACTOR = "prepass"
PREPASS_PAGE, BUILD_CHANGED = "prepass.page", "env.build_changed"
PAGE_CHECK_S = 60.0  # one page's check; past it the page is an error, so a hung page cannot hold every rerun
S, K, OB = RunStatus, ObligationKind, ObligationStatus


class PrepassError(Exception):
    pass


def _run(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    run = runs.get(conn, run_id)
    if run is None:
        raise PrepassError(f"no run {run_id}")
    return run


def build_question(run_id: str, old: str, new: str) -> str:
    return decisions.run_question(
        run_id,
        f"The Build changed from {old} to {new} since the Run was planned. Answer `yes` to re-check every page on"
        f" {new} and reopen the verified obligations, or run `argus run close --abort {run_id} <reason>`.",
    )


def _hold(
    conn: sqlite3.Connection, run: RunRecord, question: Callable[[int], str], build: str | None, now: int
) -> None:
    """T7 with a new blocking question, numbered by the Run's T7s so that an earlier hold's answered question cannot
    stand in for this one."""
    moves = events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run.run_id)
    n = 1 + sum(e.payload.get("transition") == "T7" for e in moves)
    decisions.ask(conn, decisions.run_question(run.run_id, question(n)), blocking=True, ts_ms=now)
    fsm.transition(conn, run.run_id, S.AWAITING_PLAN_APPROVAL, actor=ACTOR, payload={"build": build}, ts_ms=now)


def _env_failed(conn: sqlite3.Connection, run: RunRecord, env: EnvReport, now: int) -> None:
    why = f"{env.detail or 'unhealthy'}; answer when healthy."
    _hold(conn, run, lambda n: f"env check {n} failed on build {env.build or 'unknown'}: {why}", env.build, now)


def _signed_out(conn: sqlite3.Connection, run: RunRecord, now: int) -> None:
    p = run.persona
    say = f"persona '{p}' was signed out during the pre-pass. Run `argus auth login {p}`, then answer yes to re-check"
    _hold(conn, run, lambda n: f"sign-in {n} expired: {say} the pages it left in error.", run.build, now)


def _left_in_error(conn: sqlite3.Connection, run_id: str) -> list[int]:
    """Pages whose last pre-pass result is the error an expired sign-in left."""
    last = {e.page_id: e.payload for e in events.of_type(conn, PREPASS_PAGE, run_id=run_id)}
    return [p for p, body in last.items() if p is not None and body.get("auth_expired")]


def _changed(conn: sqlite3.Connection, run: RunRecord, new: str, continued: bool, now: int) -> None:
    body: dict[str, JsonValue] = {"from": run.build, "to": new, "continued": continued}
    events.append(conn, run.run_id, ACTOR, BUILD_CHANGED, body, ts_ms=now)


def apply_env(conn: sqlite3.Connection, run_id: str, env: EnvReport, *, now: int | None = None) -> bool:
    """Take `env check` in one write; True when the pre-pass may check pages. Outside PREPASS_RUNNING a Build
    change is only logged. Unhealthy: T7. Another Build than the Run's: T7 until a human answers yes, then the
    pre-pass starts over on it. Else the Build is set and prepass_started_ms stamped, once."""
    now = now or now_ms()
    with db.write(conn):
        run = _run(conn, run_id)
        new = env.build if env.build and run.build and env.build != run.build else None
        if run.status is not S.PREPASS_RUNNING or not env.healthy:
            if run.status is S.PREPASS_RUNNING:
                _env_failed(conn, run, env, now)
            elif new:
                _changed(conn, run, new, False, now)
            return False
        if new:
            asked = decisions.get(conn, decisions.ask(conn, build_question(run_id, str(run.build), new), blocking=True))
            if not (asked and asked.answer):
                fsm.transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor=ACTOR, payload={"build": new}, ts_ms=now)
                return False
            if not fsm.affirmative(asked.answer):
                raise PrepassError(f"{run_id}: continuing on build {new} was refused; abort the Run instead")
            run_pages.reset_prepass(conn, run_id)
            coverage.reopen_verified(conn, run_id, ts_ms=now)
            _changed(conn, run, new, True, now)
        elif signed_out := _left_in_error(conn, run_id):
            run_pages.reset_prepass(conn, run_id, signed_out)
        fields: dict[str, str | int | None] = {"build": env.build} if env.build else {}
        if run.prepass_started_ms is None:
            fields["prepass_started_ms"] = now
        if fields:
            runs.set_fields(conn, run_id, fields, ts_ms=now)
        return True


def pending(conn: sqlite3.Connection, run_id: str) -> list[PageTask]:
    """The Run's pages without a pre-pass result, highest priority first, each with its macro and the macros
    recorded for its open acceptance criteria. An interrupted pre-pass resumes from these."""
    run = _run(conn, run_id)
    open_acs = coverage.for_run(conn, run_id, status=OB.OPEN, kind=K.ACCEPTANCE_CRITERION)
    tasks = []
    for p in (p for p in run_pages.for_run(conn, run_id) if p.prepass is None):
        macro = navigation.macro_for_page(conn, p.page_id)
        key, mine = run.ticket_key, [o for o in open_acs if o.page_id == p.page_id]
        names = [ac_macro_name(key, o.ref, o.text) for o in mine] if key else []
        acs = tuple(n for n in names if navigation.macro_by_name(conn, n))
        task = PageTask(run_id=run_id, page_id=p.page_id, route=p.route, build=run.build, persona=run.persona)
        tasks.append(msgspec.structs.replace(task, tenant=run.tenant, macro=macro and macro.name, ac_macros=acs))
    return tasks


def record(
    conn: sqlite3.Connection, run_id: str, page_id: int, outcome: PageOutcome, *, facts: CodeFacts, now: int = 0
) -> bool:
    """Store one page's outcome in one write; False (nothing written) unless the Run is PREPASS_RUNNING and the page
    has no result yet. A hit or a finding makes a clean page an anomaly. Clean: its impacted_page obligation is
    VERIFIED. Passed criteria are VERIFIED. Each finding is observed (a SUSPECTED bug), each trace id logged as
    net.trace with the page's first service, then prepass.page with the evidence. The code map is asked first.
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
        if _run(conn, run_id).status is not S.PREPASS_RUNNING:
            return False
        if not any(p.page_id == page_id and p.prepass is None for p in run_pages.for_run(conn, run_id)):
            return False
        run_pages.set_prepass(conn, run_id, page_id, result)
        for o in coverage.for_run(conn, run_id, status=OB.OPEN):
            clean_page = result is PrepassResult.CLEAN and o.kind is K.IMPACTED_PAGE and o.page_id == page_id
            if clean_page or (o.kind is K.ACCEPTANCE_CRITERION and o.ref in outcome.ac_passed):
                coverage.resolve(conn, o.obligation_id, OB.VERIFIED, ResolvedBy.PREPASS, evidence_cas=cas, ts_ms=now)
        trace = next(iter(traces), None)
        found = [
            triage.observe(
                conn, run_id, f, own_change=own, page_id=page_id, trace_id=trace, evidence_cas=cas, actor=ACTOR
            )
            for f, own in zip(outcome.findings, owns, strict=True)
        ]
        for t in traces:
            body: dict[str, JsonValue] = {"trace_id": t, "page_id": page_id, "service": service}
            events.append(conn, run_id, ACTOR, NET_TRACE, body, page_id=page_id, trace_id=t, ts_ms=now)
        page: dict[str, JsonValue] = {"result": result.value, "cas": list(outcome.evidence_cas)}
        page |= {"hits": len(outcome.hits), "bugs": list(dict.fromkeys(found)), "error": outcome.error}
        page["auth_expired"] = outcome.auth_expired
        events.append(conn, run_id, ACTOR, PREPASS_PAGE, page, page_id=page_id, ts_ms=now)
        if outcome.auth_expired:
            _signed_out(conn, _run(conn, run_id), now)
        return True


def finish(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    """T6, the dispatch policy, then advance (T9 when nothing is queued), in one write. A Run no longer
    PREPASS_RUNNING (another process moved it) is returned as it is."""
    with db.write(conn):
        if (run := _run(conn, run_id)).status is not S.PREPASS_RUNNING:
            return run
        fsm.transition(conn, run_id, S.DISPATCHED, actor=ACTOR)
        dispatcher.apply(conn, run_id)
        return fsm.advance(conn, run_id)


async def run(
    conn: sqlite3.Connection, run_id: str, env: EnvReport, check: PageCheck, *, facts: CodeFacts, concurrency: int = 1
) -> RunRecord:
    """`run prepass`: the env check, then up to `concurrency` page checks at once, each awaited outside any write
    and recorded as it completes (a check that raises or runs past PAGE_CHECK_S records an error), then finish()
    once every page holds a result. An expired sign-in stops it: no further page is checked. Returns the Run; it
    stays put when the env check failed or another process moved it."""
    if not apply_env(conn, run_id, env):
        return _run(conn, run_id)
    gate, stop = asyncio.Semaphore(max(1, concurrency)), asyncio.Event()

    async def one(task: PageTask) -> None:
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
            record(conn, run_id, task.page_id, outcome, facts=facts)
            if outcome.auth_expired:
                stop.set()

    await asyncio.gather(*(one(t) for t in pending(conn, run_id)))
    if _run(conn, run_id).status is S.PREPASS_RUNNING and not pending(conn, run_id):
        return finish(conn, run_id)
    return _run(conn, run_id)
