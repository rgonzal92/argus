"""The pre-pass (spec 6.2, 6.7): zero tokens. apply_env takes the env check (T7 on a failure or a Build change),
pending() lists the pages still without a result for the Run's Build, record() stores one page's outcome,
finish() takes T6 with the dispatch policy. run() drives them, awaiting the injected check outside any write.

Only an unhealthy app holds a Run (T7 on a run-scoped blocking question). An env check warning, such as a version
path that holds no Build, does not: the pre-pass goes on with the Build unknown (build tracking off) and logs
env.warning. A yes to an env hold lets the next check with the same failure on the same Build go on the same way.

A Build change waits at the plan Gate on a run-scoped blocking question naming both Builds. Answering it is a
human's call: a yes lets the Gate pass (fsm.answer advances), and the next apply_env with that Build is the hook
that continues: every pre-pass result is discarded and every VERIFIED obligation reopens, in one write. Anything
else is a refusal, and the Run is aborted instead.

A sign-in that expires mid-pre-pass (spec 8.1) ends the page as an error and takes T7 on a run-scoped blocking
question that names the persona; nothing more is recorded until the human signs in again and answers. The next
apply_env puts the pages the expiry left in error back in the queue. The only engine module with an event loop."""

import asyncio
import sqlite3

import msgspec

from argus.core.enums import ObligationKind, ObligationStatus, PrepassResult, ResolvedBy, RunStatus
from argus.core.models import Decision, JsonValue, RunRecord
from argus.engine import dispatcher, fsm, triage, unverified
from argus.engine.hydrator import DRIFT_REF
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
from argus.store import coverage, db, decisions, events, navigation, run_pages, runs
from argus.store.db import now_ms

ACTOR = "prepass"
BUILD_CHANGED = fsm.BUILD_CHANGED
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
    return (
        f"The Build changed from {old} to {new} since the Run was planned. Answer `yes` to re-check every page on"
        f" {new} and reopen what the old Build decided, or run `argus run close --abort {run_id} <reason>`."
    )


def _holds(conn: sqlite3.Connection, run_id: str) -> list[dict[str, JsonValue]]:
    return [
        e.payload
        for e in events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)
        if e.payload.get("transition") == "T7"
    ]


def _build_decision(conn: sqlite3.Connection, run_id: str, new: str) -> Decision | None:
    """The latest Build-change Decision for `new` since the Run last switched Builds, if any."""
    after = max(
        (e.seq for e in events.of_type(conn, BUILD_CHANGED, run_id=run_id) if e.payload.get("continued")), default=0
    )
    t7s = [
        e.payload.get("decision")
        for e in events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id, after_seq=after)
        if e.payload.get("transition") == "T7" and e.payload.get("build") == new and e.payload.get("env") is None
    ]
    return decisions.get(conn, t7s[-1]) if t7s and isinstance(t7s[-1], int) else None


def _hold(
    conn: sqlite3.Connection,
    run: RunRecord,
    question: str,
    build: str | None,
    now: int,
    failure: str | None = None,
) -> None:
    """T7 with a new plan-Gate blocking question. Its event names the Build, the decision and any env failure."""
    question_id = decisions.ask(conn, question, run_id=run.run_id, gate="plan", blocking=True, ts_ms=now)
    body: dict[str, JsonValue] = {"build": build, "decision": question_id, "env": failure}
    fsm.transition(conn, run.run_id, S.AWAITING_PLAN_APPROVAL, actor=ACTOR, payload=body, ts_ms=now)


def _env_failed(conn: sqlite3.Connection, run: RunRecord, env: EnvReport, now: int) -> None:
    said = "no reply from the app" if env.no_reply else "the app answered unhealthy"
    why = f"{said}: {env.detail or 'unhealthy'}. Answer `yes` to go on anyway (argus will not hold again on this"
    why += " failure for this build), or fix it and answer anything else to check again."
    build = env.build or "unknown"
    _hold(conn, run, f"env check failed on build {build}: {why}", env.build, now, env.detail or "unhealthy")


def _waved_on(conn: sqlite3.Connection, run: RunRecord, env: EnvReport) -> bool:
    """The human answered yes to the Run's last env hold, on this failure for this Build."""
    last = (_holds(conn, run.run_id) or [{}])[-1]
    asked = decisions.get(conn, held) if isinstance(held := last.get("decision"), int) else None
    same = last.get("env") == (env.detail or "unhealthy") and last.get("build") == env.build
    return same and asked is not None and asked.answer is not None and fsm.affirmative(asked.answer)


def _warn(conn: sqlite3.Connection, run: RunRecord, env: EnvReport, now: int) -> None:
    """Log what the pre-pass went on despite, once per change of it ('' once a check has nothing to warn of)."""
    said = env.warning if env.healthy else "; ".join(filter(None, [env.detail, env.warning, "a human said go on"]))
    last = events.of_type(conn, ENV_WARNING, run_id=run.run_id)[-1:]
    if (said or last) and not (last and last[0].payload.get("warning") == said):
        events.append(conn, run.run_id, ACTOR, ENV_WARNING, {"warning": said, "build": env.build}, ts_ms=now)


def _signed_out(conn: sqlite3.Connection, run: RunRecord, now: int) -> None:
    p = run.persona
    say = f"persona '{p}' was signed out during the pre-pass. Run `argus auth login {p}`, then answer yes to re-check"
    _hold(conn, run, f"sign-in expired: {say} the pages it left in error.", run.build, now)


def _left_in_error(conn: sqlite3.Connection, run_id: str) -> list[int]:
    """Pages whose last pre-pass result is the error an expired sign-in left."""
    last = {e.page_id: e.payload for e in events.of_type(conn, PREPASS_PAGE, run_id=run_id)}
    return [p for p, body in last.items() if p is not None and body.get("auth_expired")]


def _changed(conn: sqlite3.Connection, run: RunRecord, new: str, now: int) -> None:
    body: dict[str, JsonValue] = {"from": run.build, "to": new, "continued": True}
    events.append(conn, run.run_id, ACTOR, BUILD_CHANGED, body, ts_ms=now)


def apply_env(conn: sqlite3.Connection, run_id: str, env: EnvReport, *, now: int | None = None) -> bool:
    """Take `env check` in one write; True when the pre-pass may check pages. Outside PREPASS_RUNNING a Build
    change is only logged. Unhealthy: T7, unless a human said yes to the last hold on the same failure and Build.
    Another Build than the Run's: T7 until a human answers yes, then the pre-pass starts over on it; without
    --review the first such change of a Run starts over with no question. Else the Build
    is set (an unknown one leaves the Run's as it is) and prepass_started_ms stamped, once; a warning is logged."""
    now = now or now_ms()
    with db.write(conn):
        run = _run(conn, run_id)
        new = env.build if env.build and run.build and env.build != run.build else None
        healthy = env.healthy or (run.status is S.PREPASS_RUNNING and _waved_on(conn, run, env))
        if run.status is not S.PREPASS_RUNNING or not healthy:
            if run.status is S.PREPASS_RUNNING:
                _env_failed(conn, run, env, now)
            elif new:
                fsm.build_seen(conn, run, new, now)
            return False
        if new:
            # without --review the first Build change of a Run starts the pre-pass over by itself; a second one holds
            went_on = [e for e in events.of_type(conn, BUILD_CHANGED, run_id=run_id) if e.payload.get("continued")]
            asked = _build_decision(conn, run_id, new) if run.review or went_on else None
            if (run.review or went_on) and not (asked and asked.answer):
                _hold(conn, run, build_question(run_id, str(run.build), new), new, now)
                return False
            if asked and not fsm.affirmative(asked.answer or ""):
                raise PrepassError(f"{run_id}: continuing on build {new} was refused; abort the Run instead")
            explored = coverage.for_run(conn, run_id, status=OB.UNVERIFIED, kind=K.ACCEPTANCE_CRITERION)
            run_pages.reset_prepass(conn, run_id)
            coverage.reopen_for_build(conn, run_id, ts_ms=now)
            for o in explored:  # the ticket is as unsettled on the new Build: a reopened criterion keeps its hint
                if hint := unverified.hint_of(o.waiver_reason):
                    coverage.note(conn, o.obligation_id, hint)
            coverage.delete_dropped(conn, run_id, K.DRIFT, keep=[DRIFT_REF])  # no result is from two Builds now
            _changed(conn, run, new, now)
        elif signed_out := _left_in_error(conn, run_id):
            run_pages.reset_prepass(conn, run_id, signed_out)
        _warn(conn, run, env, now)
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
    for p in (p for p in run_pages.for_run(conn, run_id) if p.prepass is None and not p.step):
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
        if _run(conn, run_id).status is not S.PREPASS_RUNNING:
            return False
        if not any(p.page_id == page_id and p.prepass is None and not p.step for p in run_pages.for_run(conn, run_id)):
            return False
        run_pages.set_prepass(conn, run_id, page_id, result)
        for o in coverage.for_run(conn, run_id, status=OB.OPEN):
            clean_page = result is PrepassResult.CLEAN and o.kind is K.IMPACTED_PAGE and o.page_id == page_id
            if clean_page or (o.kind is K.ACCEPTANCE_CRITERION and o.ref in outcome.ac_passed):
                coverage.resolve(conn, o.obligation_id, OB.VERIFIED, ResolvedBy.PREPASS, evidence_cas=cas, ts_ms=now)
        trace = next(iter(traces), None)
        found = [
            triage.observe(
                conn, run_id, f, own_change=own, via=via, page_id=page_id, trace_id=trace, evidence_cas=cas, actor=ACTOR
            )
            for f, (own, via) in zip(outcome.findings, owns, strict=True)
        ]
        failed = dict(outcome.failed_calls)
        for t in traces:
            body: dict[str, JsonValue] = {
                "trace_id": t,
                "page_id": page_id,
                "service": service,
                "failed": failed.get(t),
            }
            events.append(conn, run_id, ACTOR, NET_TRACE, body, page_id=page_id, trace_id=t, ts_ms=now)
        page: dict[str, JsonValue] = {"result": result.value, "cas": list(outcome.evidence_cas)}
        page |= {"hits": len(outcome.hits), "bugs": list(dict.fromkeys(found)), "error": outcome.error}
        page |= {"auth_expired": outcome.auth_expired, "found": [f"{h.kind}: {h.message}" for h in outcome.hits[:5]]}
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

    todo = pending(conn, run_id)  # pages without ':name' parts first: their links teach the others' values
    for wave in ([t for t in todo if ":" not in t.route], [t for t in todo if ":" in t.route]):
        await asyncio.gather(*(one(t) for t in wave))
    if _run(conn, run_id).status is S.PREPASS_RUNNING and not pending(conn, run_id):
        return finish(conn, run_id)
    return _run(conn, run_id)
