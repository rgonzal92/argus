"""The Run FSM (spec section 6; plus T15: re-plan from a Gate back to PLANNED). transition() is the only way a
Run's status changes after it is created: table check, guard (by name in GUARDS; a missing one refuses), an
UPDATE guarded by the status read, and the run.transition event, all in the caller's write. A Gate (6.4) is its
list of reasons to wait; advance() takes the automatic steps. Each command opens its own write."""

import re
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import nullcontext
from typing import Literal

from argus.core import sanitize
from argus.core.enums import BudgetMode, BugStatus, DraftAction, QAStatus, RunMode
from argus.core.enums import ObligationKind as K
from argus.core.enums import ObligationStatus as O
from argus.core.enums import PageQueueStatus as Q
from argus.core.enums import RunStatus as S
from argus.core.models import Decision, Draft, JsonValue, Obligation, RunPage, RunRecord, Struct
from argus.engine import obligations
from argus.engine.ports import BUG_OBSERVED, BUG_REVERIFIED, SWEEP_RECORDED
from argus.engine.unverified import NO_LOG_CHECK
from argus.store import bugs, coverage, db, decisions, drafts, events, fixtures, run_pages, runs
from argus.store.db import now_ms
from argus.store.decisions import Gate

Conn = sqlite3.Connection
Payload = Mapping[str, JsonValue]
TRANSITION_EVENT = "run.transition"
AUTO_PASS_EVENT, APPROVED_EVENT, STARTED_EVENT = "gate.auto_pass", "gate.approved", "run.started"
WAIVED_EVENT, RELEASED_EVENT = "obligation.waived", "lease.released"
AUTO, COORDINATOR, HUMAN = "daemon", "coordinator", "human"  # actors: argus on its own, the session, a person
PREPASS = "prepass"  # the actor of what the pre-pass does
Pause = Literal["env", "build", "sign-in"]  # why T7 was taken: an unhealthy app, another Build, an expired sign-in
CONFIRMED = frozenset({BugStatus.CONFIRMED, BugStatus.FILED, BugStatus.REGRESSED})  # FILED: CONFIRMED first
NO_REASON, REVIEW = "a human gives a reason", "the Run was started with --review"
TERMINAL = frozenset({S.REPORTED, S.ABORTED})
BEFORE_CLOSED = tuple(s for s in S if s not in (S.CLOSED, *TERMINAL))  # in declaration order
_YES = frozenset({"yes", "y", "own", "ok", "continue", "proceed"})
MAX_EXPLORERS = 3  # live leases across all Runs, unless browser.max_explorers says otherwise
PLAN_GATE: Gate = "plan"
CLOSE_GATE: Gate = "close"


def affirmative(text: str) -> bool:
    """A human's answer read as a yes: its first word is yes, y, own, ok, continue or proceed."""
    words = re.findall(r"[a-z]+", text.lower())
    return bool(words) and words[0] in _YES


class Transition(Struct, frozen=True):
    id: str  # 'T1' ... 'T15'
    trigger: str  # the command or event that takes it
    guard: str | None = None  # a key of GUARDS; None: the transition has no guard


# (conn, Run as read in the write, actor, event payload) -> reasons the transition may not happen now; [] if it may.
Guard = Callable[[Conn, RunRecord, str, Payload], list[str]]
T = Transition

TRANSITIONS: dict[tuple[S | None, S], Transition] = {
    (None, S.CREATED): T(id="T1", trigger="run start", guard="persona_signed_in"),
    (S.CREATED, S.HYDRATED): T(id="T2", trigger="plan hydrate", guard="dossier_stored"),
    (S.HYDRATED, S.PLANNED): T(id="T3", trigger="run plan", guard="plan_complete"),
    (S.PLANNED, S.AWAITING_PLAN_APPROVAL): T(id="T4", trigger="automatic"),
    (S.AWAITING_PLAN_APPROVAL, S.PREPASS_RUNNING): T(id="T5", trigger="automatic or --approve", guard="plan_gate"),
    (S.PREPASS_RUNNING, S.DISPATCHED): T(id="T6", trigger="run prepass completes", guard="prepass_complete"),
    (S.PREPASS_RUNNING, S.AWAITING_PLAN_APPROVAL): T(
        id="T7", trigger="env check fails or the sign-in expires", guard="env_failure_recorded"
    ),
    (S.DISPATCHED, S.EXPLORING): T(id="T8", trigger="first run claim-page that returns a lease", guard="page_queued"),
    (S.DISPATCHED, S.AWAITING_CLOSE_DECISION): T(id="T9", trigger="automatic", guard="nothing_queued"),
    (S.EXPLORING, S.AWAITING_CLOSE_DECISION): T(id="T10", trigger="last record-page", guard="exploration_done"),
    (S.AWAITING_CLOSE_DECISION, S.CLOSED): T(id="T11", trigger="automatic, or run close", guard="close_gate"),
    (S.AWAITING_CLOSE_DECISION, S.EXPLORING): T(id="T12", trigger="run close --requeue"),
    (S.CLOSED, S.REPORTED): T(id="T13", trigger="run report", guard="no_live_fixtures"),
    **{(s, S.ABORTED): T(id="T14", trigger="run close --abort", guard="abort") for s in BEFORE_CLOSED},
    (S.AWAITING_PLAN_APPROVAL, S.PLANNED): T(id="T15", trigger="run plan --replan"),
    (S.AWAITING_CLOSE_DECISION, S.PLANNED): T(id="T15", trigger="run plan --replan"),
}


class FsmError(Exception):
    pass


class IllegalTransition(FsmError):
    """The table has no edge from the Run's status to the requested one, or the Run is terminal."""


class StaleStatus(FsmError):
    """The Run's status changed between the read and the guarded UPDATE."""


class GuardRefused(FsmError):
    def __init__(self, transition_id: str, reasons: list[str]) -> None:
        super().__init__(f"{transition_id} refused: {'; '.join(reasons)}")
        self.transition_id = transition_id
        self.reasons = reasons


class RunScopedDecision(FsmError):
    """A Run's own question must be answered through that Run so its Gate and side effects apply."""

    def __init__(self, decision_id: int, run_id: str) -> None:
        super().__init__(f"decision {decision_id} is {run_id}'s own question: answer it through the Run")
        self.decision_id = decision_id
        self.run_id = run_id


def _get(conn: Conn, run_id: str, *, live: bool = False) -> RunRecord:
    run = runs.get(conn, run_id)
    if run is None:
        raise FsmError(f"no run {run_id}")
    if live and run.status in TERMINAL:
        raise IllegalTransition(f"{run_id} is {run.status}: it takes no more commands")
    return run


def _check(conn: Conn, t: Transition, run: RunRecord, actor: str, body: Payload) -> None:
    if t.guard and t.guard not in GUARDS:
        raise FsmError(f"{t.id}: guard {t.guard!r} is not implemented")
    if t.guard and (reasons := GUARDS[t.guard](conn, run, actor, body)):
        raise GuardRefused(t.id, reasons)


def transition(
    conn: Conn, run_id: str, to: S, *, actor: str, payload: Payload | None = None, ts_ms: int | None = None
) -> RunRecord:
    """Move the Run to `to` in the caller's write; the event carries `payload` plus 'transition', 'from' and 'to'
    (not overridable). Raises IllegalTransition, GuardRefused or StaleStatus, and the caller's write rolls back."""
    if not conn.in_transaction:
        raise RuntimeError("a transition runs inside the caller's write transaction")
    run = _get(conn, run_id)
    t = TRANSITIONS.get((run.status, to))
    if t is None:
        raise IllegalTransition(f"{run_id}: no transition from {run.status} to {to}")
    body = dict(payload or {})
    _check(conn, t, run, actor, body)
    ts = ts_ms or now_ms()
    if not runs.set_status(conn, run_id, run.status, to, ts_ms=ts):
        raise StaleStatus(f"{run_id}: status changed from {run.status} before {t.id}")
    body |= {"transition": t.id, "from": run.status.value, "to": to.value}
    events.append(conn, run_id, actor, TRANSITION_EVENT, body, ts_ms=ts)
    return _get(conn, run_id)


def _pages(conn: Conn, run_id: str, *statuses: Q) -> list[RunPage]:
    return [p for p in run_pages.for_run(conn, run_id) if p.status in statuses]


def _open(conn: Conn, run_id: str, kind: K | None = None) -> list[Obligation]:
    return coverage.for_run(conn, run_id, status=O.OPEN, kind=kind)


def open_ambiguities(conn: Conn, run: RunRecord, *, gate: Gate | None = None, run_only: bool = False) -> list[Decision]:
    """Unanswered blocking ambiguities for `run`, optionally narrowed to one Gate or to the Run's own questions."""
    return decisions.open_blocking(conn, run.ticket_key, run.run_id, gate=gate, run_only=run_only)


def _asks(conn: Conn, run: RunRecord, gate: Gate) -> list[Decision]:
    """The questions that hold `run` at a Gate. Without --review only the Run's own do (the environment, the Build,
    sign-in): a ticket's open question never holds, its criterion was recorded UNVERIFIED at plan time instead, so
    the Run ends BLOCKED and the human answers afterwards."""
    return open_ambiguities(conn, run, gate=gate, run_only=not run.review)


def _unchecked(conn: Conn, run: RunRecord) -> list[str]:
    """SUSPECTED bugs sighted in this Run with no bug.reverified event here at or after their last sighting."""
    sightings = bugs.run_sightings(conn, run.run_id)  # oldest first, so each bug keeps its last sighting
    last = {s.bug_id: s.ts_ms for s in sightings if s.bug_status is BugStatus.SUSPECTED}
    observed = {str(e.payload.get("bug_id")): e.seq for e in events.of_type(conn, BUG_OBSERVED, run_id=run.run_id)}
    tried = {str(e.payload.get("bug_id")): e for e in events.of_type(conn, BUG_REVERIFIED, run_id=run.run_id)}
    return [
        b
        for b, ts in last.items()
        if b not in tried or (tried[b].seq < observed[b] if b in observed else tried[b].ts_ms < ts)
    ]


def _approved(conn: Conn, run: RunRecord) -> bool:
    """A human approved the Gate the Run waits at since it last arrived there."""
    moves = events.of_type(conn, TRANSITION_EVENT, run_id=run.run_id)
    arrived = max((e.seq for e in moves if e.payload.get("to") == run.status), default=0)
    return bool(events.of_type(conn, APPROVED_EVENT, run_id=run.run_id, after_seq=arrived))


def _unless(ok: object, reason: str) -> list[str]:
    return [] if ok else [reason]


def busy(conn: Conn, run: RunRecord) -> list[str]:
    busy = _pages(conn, run.run_id, Q.QUEUED, Q.CLAIMED)
    return _unless(not busy, f"{len(busy)} page(s) still QUEUED or CLAIMED")


def _sweep_not_run(conn: Conn, run_id: str) -> bool:
    """The Run's last recorded sweep found no log source: its OPEN obligation waits at the close Gate."""
    swept = events.of_type(conn, SWEEP_RECORDED, run_id=run_id)
    return bool(swept) and swept[-1].payload.get("outcome") == O.OPEN.value


def _explored(conn: Conn, run: RunRecord) -> list[str]:
    unchecked = [f"suspected bug {b} has had no second-strike attempt" for b in _unchecked(conn, run)]
    swept = not _open(conn, run.run_id, K.BACKEND_SWEEP) or _sweep_not_run(conn, run.run_id)
    return busy(conn, run) + unchecked + _unless(swept, "the backend sweep obligation is OPEN")


def _no_fixtures(conn: Conn, run: RunRecord) -> list[str]:
    if fixtures.pending(conn, run.run_id):
        return ["fixture creation in progress"]
    live = fixtures.live(conn, run.run_id)
    return _unless(not live, f"{len(live)} live fixture(s) must be torn down first")


def _planned(conn: Conn, run: RunRecord) -> list[str]:
    acs = run.mode is RunMode.EXPLORE or coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)
    pages = _unless(run_pages.for_run(conn, run.run_id), "no page is planned")
    return pages + _unless(acs, "no acceptance criterion has a coverage obligation")


def _still_open(opened: list[Obligation]) -> list[str]:
    return [f"obligation {o.obligation_id} ({o.kind} {o.ref}) is OPEN" for o in opened]


def _ask_reasons(found: list[Decision]) -> list[str]:
    return [f"blocking question {d.decision_id} is unanswered: {d.question}" for d in found]


# T1's payload is {"signed_in": bool} from the surface; T14's is {"reason": str}. T8 follows the claim that takes
# the page, so a CLAIMED page counts. T5 also passes a Gate a human approved unless a blocking question is open.
GUARDS: dict[str, Guard] = {
    "persona_signed_in": lambda c, r, a, p: _unless(r.persona and p.get("signed_in") is True, "persona not signed in"),
    "dossier_stored": lambda c, r, a, p: (
        _unless(r.dossier_cas, "no ticket dossier is stored")
        + _unless(r.mode is RunMode.EXPLORE or r.ticket_hash, "the ticket was neither read nor pasted")
    ),
    "plan_complete": lambda c, r, a, p: _planned(c, r),
    "plan_gate": lambda c, r, a, p: _ask_reasons(_asks(c, r, "plan")) if _approved(c, r) else plan_gate(c, r),
    "prepass_complete": lambda c, r, a, p: [
        f"no pre-pass result yet for {pg.route}"
        for pg in run_pages.for_run(c, r.run_id)
        if pg.prepass is None and not pg.step
    ],
    "env_failure_recorded": lambda c, r, a, p: _unless(
        open_ambiguities(c, r, gate="plan", run_only=True), "no env failure recorded"
    ),
    "page_queued": lambda c, r, a, p: _unless(_pages(c, r.run_id, Q.QUEUED, Q.CLAIMED), "no page is QUEUED"),
    "nothing_queued": lambda c, r, a, p: busy(c, r),
    "exploration_done": lambda c, r, a, p: _explored(c, r),
    "close_gate": lambda c, r, a, p: close_gate(c, r, manual=True),
    "no_live_fixtures": lambda c, r, a, p: _no_fixtures(c, r),
    "abort": lambda c, r, a, p: _unless(str(p.get("reason") or "").strip(), NO_REASON) + _no_fixtures(c, r),
}


def plan_gate(conn: Conn, run: RunRecord) -> list[str]:
    """6.4: an unanswered blocking question of the Run (env, Build; not an unplaced bug's), and with --review of
    the ticket too; drift; --review. Empty: pass."""
    drift = [f"drift (obligation {o.obligation_id}): re-plan or proceed" for o in _open(conn, run.run_id, K.DRIFT)]
    return _ask_reasons(_asks(conn, run, "plan")) + drift + _unless(not run.review, REVIEW)


def close_gate(conn: Conn, run: RunRecord, *, settling: bool = False, manual: bool = False) -> list[str]:
    """6.4: an OPEN obligation (drift is one), the Run's own close-Gate blocking question (an unplaced bug), a
    SUSPECTED bug with no second-strike attempt (a sweep at the close Gate finds one), --review."""
    questions = _ask_reasons(open_ambiguities(conn, run, gate="close"))
    unchecked = [f"suspected bug {b} has had no second-strike attempt" for b in _unchecked(conn, run)]
    opened = [o for o in _open(conn, run.run_id) if not settling or not obligations.can_settle(o)]
    if fixtures.pending(conn, run.run_id):
        return ["fixture creation in progress"]
    return _still_open(opened) + questions + unchecked + _unless(manual or not run.review, REVIEW)


def _result(conn: Conn, run: RunRecord) -> tuple[QAStatus | None, list[str]]:
    if run.mode is RunMode.EXPLORE:
        return None, []
    own = {s.bug_id for s in bugs.run_sightings(conn, run.run_id) if s.own_change and s.bug_status in CONFIRMED}
    owed = coverage.for_run(conn, run.run_id)
    failed = [o for o in owed if o.status is O.FAILED]
    linked = {o.bug_id for o in failed}
    if any(o.kind is K.BACKEND_SWEEP for o in failed):
        for event in events.of_type(conn, SWEEP_RECORDED, run_id=run.run_id):
            if isinstance(ids := event.payload.get("bug_ids"), list):
                linked.update(b for b in ids if isinstance(b, str))
    missing = sorted(own - linked)
    if own & linked:
        return QAStatus.FAILED, missing
    if missing or any(o.status is not O.VERIFIED for o in owed):
        return QAStatus.BLOCKED, missing
    return QAStatus.PASSED, []


def qa_status(conn: Conn, run: RunRecord) -> QAStatus | None:
    return _result(conn, run)[0]


def unlinked_reason(conn: Conn, run: RunRecord) -> list[str]:
    if run.qa_status:
        for e in events.of_type(conn, TRANSITION_EVENT, run_id=run.run_id):
            if e.payload.get("transition") == "T11" and isinstance(ids := e.payload.get("unlinked_bugs"), list) and ids:
                return ["Confirmed ticket bugs with no failed obligation: " + ", ".join(map(str, ids))]
    return []


def _close(conn: Conn, run: RunRecord, actor: str) -> RunRecord:
    status, missing = _result(conn, run)
    if status is not None:
        runs.set_fields(conn, run.run_id, {"qa_status": status.value})
    return transition(
        conn, run.run_id, S.CLOSED, actor=actor, payload={"unlinked_bugs": [*missing]} if missing else None
    )


def advance(conn: Conn, run_id: str) -> RunRecord:
    """In the caller's write, take T4, T5 and T11 (Gate empty), T9 and T10 until none applies; return the Run."""
    if not conn.in_transaction:
        raise RuntimeError("advance runs inside the caller's write transaction")
    while True:
        s = (run := _get(conn, run_id)).status
        if s is S.PLANNED:
            transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor=AUTO)
        elif s is S.AWAITING_PLAN_APPROVAL and not plan_gate(conn, run):
            events.append(conn, run_id, AUTO, AUTO_PASS_EVENT, {"gate": "plan"})
            transition(conn, run_id, S.PREPASS_RUNNING, actor=AUTO)
        elif (s is S.DISPATCHED and not busy(conn, run)) or (s is S.EXPLORING and not _explored(conn, run)):
            transition(conn, run_id, S.AWAITING_CLOSE_DECISION, actor=AUTO)
        elif s is S.AWAITING_CLOSE_DECISION and not close_gate(conn, run, settling=True):
            obligations.closing(conn, run_id)
            events.append(conn, run_id, AUTO, AUTO_PASS_EVENT, {"gate": "close"})
            _close(conn, run, AUTO)
        else:
            return run


def start(
    conn: Conn,
    *,
    mode: RunMode,
    persona: str,
    signed_in: bool,
    ticket_key: str | None = None,
    targets: Sequence[str] = (),
    tenant: str | None = None,
    budget: BudgetMode,
    review: bool = False,
) -> RunRecord:
    """T1. The surface says whether the persona is signed in. EXPLORE targets live in the run.started event."""
    if mode is RunMode.EXPLORE and not targets:
        raise ValueError("an EXPLORE run needs at least one target page")
    t, body = TRANSITIONS[(None, S.CREATED)], {"signed_in": signed_in}
    with nullcontext() if conn.in_transaction else db.write(conn):
        run = runs.create(
            conn, mode=mode, persona=persona, ticket_key=ticket_key, tenant=tenant, budget=budget, review=review
        )
        _check(conn, t, run, COORDINATOR, body)
        moved: dict[str, JsonValue] = {**body, "transition": t.id, "from": None, "to": run.status.value}
        events.append(conn, run.run_id, COORDINATOR, TRANSITION_EVENT, moved, ts_ms=run.created_ms)
        started: dict[str, JsonValue] = {"mode": mode.value, "budget": budget.value, "targets": list(targets)}
        events.append(conn, run.run_id, COORDINATOR, STARTED_EVENT, started, ts_ms=run.created_ms)
    return run


def approve(conn: Conn, run_id: str, actor: str) -> RunRecord:
    """T5 by a human, refused only by an unanswered blocking question. Proceeding past drift waives it (6.7)."""
    with db.write(conn):
        if _get(conn, run_id).status is S.PLANNED:
            transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor=AUTO)
        events.append(conn, run_id, actor, APPROVED_EVENT, {"gate": "plan"})
        obligations.approved(conn, run_id, actor)
        transition(conn, run_id, S.PREPASS_RUNNING, actor=actor)
        return advance(conn, run_id)


def answer(conn: Conn, run_id: str, decision_id: int, text: str) -> RunRecord:
    """Store a Decision's answer, then advance: a Gate with nothing left to decide passes on its own. The answer to
    an unplaced bug's question (triage) sets its sightings' own_change here: a yes makes it the ticket's own."""
    with db.write(conn):
        _get(conn, run_id, live=True)
        if (asked := decisions.get(conn, decision_id)) is None:
            raise FsmError(f"no decision {decision_id}")
        if asked.run_id not in (None, run_id):
            raise FsmError(f"decision {decision_id} is {asked.run_id}'s, not {run_id}'s")
        decisions.answer(conn, decision_id, text)
        if asked.run_id == run_id and asked.bug_id is not None:
            bugs.set_own_change(conn, asked.bug_id, run_id, affirmative(text))
        return advance(conn, run_id)


def answer_standalone(conn: Conn, decision_id: int, text: str) -> None:
    """Store an answer to a workspace Decision (refuses a Run's own question, which must go through `answer`)."""
    with db.write(conn):
        if (asked := decisions.get(conn, decision_id)) is None:
            raise FsmError(f"no decision {decision_id}")
        if asked.run_id is not None:
            raise RunScopedDecision(decision_id, asked.run_id)
        decisions.answer(conn, decision_id, text)


def park(
    conn: Conn,
    question: str,
    *,
    page_id: int | None = None,
    ticket_key: str | None = None,
    tenant: str | None = None,
    assumption: str | None = None,
) -> int:
    """Park a non-blocking workspace Decision."""
    with db.write(conn):
        return decisions.ask(
            conn, question, page_id=page_id, ticket_key=ticket_key, tenant=tenant, assumption=assumption
        )


def waive(conn: Conn, run_id: str, obligation_id: int, reason: str, actor: str) -> RunRecord:
    """A human waives one of the Run's OPEN obligations with a reason, then advance."""
    with db.write(conn):
        _get(conn, run_id, live=True)
        reason = reason.strip()
        if not obligations.waive(conn, run_id, obligation_id, reason):
            raise FsmError(f"{obligation_id} is not an OPEN obligation of {run_id}")
        events.append(conn, run_id, actor, WAIVED_EVENT, {"obligation_id": obligation_id, "reason": reason})
        return advance(conn, run_id)


def requeue(conn: Conn, run_id: str, *, actor: str = HUMAN) -> RunRecord:
    """T12: the pages of the OPEN obligations go back to QUEUED with their attempts reset."""
    with db.write(conn):
        _get(conn, run_id, live=True)
        steps = {(p.page_id, p.step) for p in run_pages.for_run(conn, run_id)}
        own = [(o.page_id, o.ref if (o.page_id, o.ref) in steps else "") for o in _open(conn, run_id) if o.page_id]
        pages = sorted({p for p, _ in own})
        if not pages or not run_pages.requeue(conn, run_id, set(own)):
            raise FsmError(f"{run_id}: no OPEN obligation has a page to re-queue")
        obligations.exploration_resumed(conn, run_id)
        transition(conn, run_id, S.EXPLORING, actor=actor, payload={"pages": list(pages)})
        return advance(conn, run_id)


def close(conn: Conn, run_id: str, actor: str) -> RunRecord:
    """T11 by a human: refused while an obligation is OPEN or the Run's close-Gate blocking question is unanswered."""
    with db.write(conn):
        run = _get(conn, run_id, live=True)
        return _close(conn, run, actor)


def abort(conn: Conn, run_id: str, reason: str, actor: str) -> RunRecord:
    """T14: refused while the Run has a LIVE fixture; abort_with_teardown removes them first. Every lease the Run
    holds ends with it: the page goes back to QUEUED (unexplored, not BLOCKED), logged as lease.released."""
    with db.write(conn):
        for p in _pages(conn, run_id, Q.CLAIMED):
            if p.lease_id and run_pages.release(conn, p.lease_id):
                ended: dict[str, JsonValue] = {"lease_id": p.lease_id, "attempts": p.attempts, "to": Q.QUEUED.value}
                events.append(conn, run_id, actor, RELEASED_EVENT, ended | {"reason": "aborted"}, page_id=p.page_id)
        runs.set_fields(conn, run_id, {"abort_reason": reason})
        return transition(conn, run_id, S.ABORTED, actor=actor, payload={"reason": reason})


async def abort_with_teardown(
    conn: Conn, run_id: str, reason: str, actor: str, teardown: Callable[[], Awaitable[object]]
) -> RunRecord:
    """T14 after awaiting `teardown` outside any write; tears nothing down for an abort it would refuse."""
    if conn.in_transaction:
        raise RuntimeError("teardown runs outside any write transaction")
    if (_get(conn, run_id).status, S.ABORTED) not in TRANSITIONS:
        raise IllegalTransition(f"{run_id}: no transition to {S.ABORTED} from its status")
    if not reason.strip():
        raise GuardRefused("T14", [NO_REASON])
    await teardown()
    return abort(conn, run_id, reason, actor)


def placed(conn: Conn, run_id: str) -> dict[str, str]:
    """By bug id, what placed each bug the Run saw in the code, as a note for the report, the comment and `bug
    show`: the sighting event's `via`, or that the code map could not place it (`own_change` None). A sighting with
    neither (one from before `via`, or an EXPLORE Run's) has no note."""
    return {
        str(p["bug_id"]): f" (placed by {p['via']})" if p.get("via") else " (the code map could not place it)"
        for p in (e.payload for e in events.of_type(conn, BUG_OBSERVED, run_id=run_id))
        if p.get("via") or p.get("own_change", 0) is None
    }


def comment(conn: Conn, run: RunRecord) -> str:
    """The Jira comment report() stages: QA Status, each obligation with its Unverified reason or waiver, and the
    bugs the Run saw with what placed them."""
    obligations, sightings = coverage.for_run(conn, run.run_id), bugs.run_sightings(conn, run.run_id)
    lines = [
        f"QA Status: {run.qa_status or 'none'} (build {run.build or 'unknown'}, argus {run.run_id})",
        *unlinked_reason(conn, run),
        "Coverage:",
    ]
    lines += [f"- {o.status} {o.kind} {o.ref}: {o.text} {o.waiver_reason or ''}".rstrip() for o in obligations]
    lines += [NO_LOG_CHECK] * (not any(o.kind is K.BACKEND_SWEEP for o in obligations))
    lines += ["Bugs seen:"] * bool(sightings)
    notes = placed(conn, run.run_id)
    own = {s.bug_id for s in sightings if s.own_change}
    for bug in filter(None, (bugs.get(conn, b) for b in dict.fromkeys(s.bug_id for s in sightings))):
        mine = bug.bug_id in own
        note = " (to check)" * (bug.status is BugStatus.SUSPECTED) + " [this change]" * mine
        note += notes.get(bug.bug_id, "")
        lines.append(f"- {bug.jira_key or bug.bug_id} {bug.status}: {bug.title}{note}")
    return "\n".join(lines)


def report(
    conn: Conn, run_id: str, actor: str, *, restage: bool = False, checked: bool = False
) -> tuple[RunRecord, Draft | None]:
    """T13; stages a VERIFY Run's comment Draft (section 7 step 1), cleaned and masked; publishes nothing."""
    with db.write(conn):
        run, draft = _get(conn, run_id), None
        if run.status is S.REPORTED and any(
            e.payload.get("transition") == "T13" for e in events.of_type(conn, TRANSITION_EVENT, run_id=run_id)
        ):
            return run, drafts.comment(conn, run_id, restage, checked)
        if restage:
            raise ValueError("report the Run before restaging")
        _get(conn, run_id, live=True)
        if run.mode is RunMode.VERIFY and run.ticket_key:
            body: dict[str, JsonValue] = {"body": sanitize.mask(sanitize.clean(comment(conn, run)))}
            draft = drafts.stage(conn, DraftAction.COMMENT, run.ticket_key, body, run_id=run_id)
        payload: dict[str, JsonValue] = {"draft_id": draft.draft_id} if draft else {}
        return transition(conn, run_id, S.REPORTED, actor=actor, payload=payload), draft


def _replanned(conn: Conn, run_id: str) -> bool:
    return any(e.payload.get("transition") == "T15" for e in events.of_type(conn, TRANSITION_EVENT, run_id=run_id))


def pause(
    conn: Conn, run_id: str, why: Pause, question: str, build: str | None, now: int, failure: str | None = None
) -> None:
    """T7 in the caller's write: the Run waits at the plan Gate on a new blocking Ambiguity of its own. The event
    says why (`pause`) and names the Build, the Decision and, for an unhealthy app, the failure."""
    asked = decisions.ask(conn, question, run_id=run_id, gate=PLAN_GATE, blocking=True, ts_ms=now)
    body: dict[str, JsonValue] = {"pause": why, "build": build, "decision": asked, "env": failure}
    transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor=PREPASS, payload=body, ts_ms=now)


def _shape(body: Payload, build: str | None) -> Pause:
    """Why a T7 event written before its `pause` field made the Run wait, read from what it names."""
    if body.get("env") is not None:
        return "env"
    return "sign-in" if body.get("build") in (None, build) else "build"


def pauses(conn: Conn, run: RunRecord, *, after_seq: int = 0) -> list[Payload]:
    """The Run's T7 events, oldest first, each with its `pause`: as written, else read from its shape."""
    build = run.build
    result: list[Payload] = []
    for e in reversed(events.for_run(conn, run.run_id, after_seq)):
        body = e.payload
        if e.event_type == "env.build_changed" and body.get("continued") and isinstance(old := body.get("from"), str):
            build = old
        if e.event_type == TRANSITION_EVENT and body.get("transition") == "T7":
            result.append(body if "pause" in body else {"pause": _shape(body, build), **body})
    return result[::-1]


def _build_refused(conn: Conn, run: RunRecord) -> bool:
    """The Run's last pause asked about another Build, and a human said no to it."""
    found = pauses(conn, run)
    last = found[-1] if found else {}
    asked = decisions.get(conn, d) if isinstance(d := last.get("decision"), int) else None
    return bool(last.get("pause") == "build" and asked and asked.answer and not affirmative(asked.answer))


def limiting_lease(conn: Conn, run: RunRecord, now: int, limit: int) -> RunPage | None:
    """The live Lease to wait for when a claim would exceed either limit."""
    busy = run_pages.live_leases(conn, now)
    own = next((p for p in busy if p.run_id == run.run_id), None)
    if len(busy) >= limit:
        return own or busy[0]
    return own if run.budget is BudgetMode.LEAN else None


def next_step(conn: Conn, run_id: str, *, max_explorers: int = MAX_EXPLORERS) -> str:
    """The one command that moves the Run forward now (6.7). A claim that cannot succeed (max_explorers leases
    live across all Runs, or a lean Run holding one) is not offered: recording a live lease, the Run's own
    first, is what frees one."""
    run, r = _get(conn, run_id), run_id
    s, opened = run.status, _open(conn, run_id)
    if s in TERMINAL:
        return f"nothing: {r} is {s}"
    closing = s is S.AWAITING_CLOSE_DECISION
    asks = _asks(conn, run, CLOSE_GATE if closing else PLAN_GATE)
    if (closing or s is S.AWAITING_PLAN_APPROVAL) and asks:
        return f"argus run plan {r} --answer {asks[0].decision_id} <answer>"
    at_gate = s in (S.AWAITING_PLAN_APPROVAL, S.AWAITING_CLOSE_DECISION) and not run.review
    if at_gate and not _replanned(conn, r) and any(o.kind is K.DRIFT for o in opened):
        return f"argus run plan {r} --replan"  # the criteria changed: one re-plan per Run needs no human
    claimed, now = _pages(conn, r, Q.CLAIMED), now_ms()
    live = [p for p in claimed if (p.lease_expires_ms or 0) > now]  # a claim re-queues the expired ones
    if s in (S.DISPATCHED, S.EXPLORING) and (_pages(conn, r, Q.QUEUED) or len(live) < len(claimed)):
        if held := limiting_lease(conn, run, now, max_explorers):
            return f"argus run record-page {held.lease_id}"
        return f"argus run claim-page {r}"
    if s is S.EXPLORING and live:
        return f"argus run record-page {live[0].lease_id}"
    if (closing or s is S.EXPLORING) and (unchecked := _unchecked(conn, run)):
        return f"argus bug reverify {unchecked[0]} --run {r}"
    if (closing or s is S.EXPLORING) and any(o.kind is K.BACKEND_SWEEP for o in opened) and not _sweep_not_run(conn, r):
        return f"argus run close --sweep {r}"
    if (
        closing
        and any(o.page_id is not None for o in opened)
        and not any(o.kind in (K.DRIFT, K.BACKEND_SWEEP) for o in opened)
    ):
        return f"argus run close --requeue {r}"
    opened.sort(key=lambda o: o.kind not in (K.DRIFT, K.BACKEND_SWEEP))
    if closing and opened:
        return f"argus run close {r} --waive {opened[0].obligation_id} <reason>"
    if s is S.PREPASS_RUNNING and _build_refused(conn, run):  # the pre-pass refuses to go on: only abort is left
        return f"argus run close --abort {r} <reason>"
    if s is S.CLOSED and fixtures.live(conn, r):  # T13 refuses the report while a fixture is LIVE
        return f"argus seed teardown {r}"
    go = {S.CREATED: "plan hydrate", S.HYDRATED: "run plan", S.PREPASS_RUNNING: "run prepass", S.CLOSED: "run report"}
    go |= {S.PLANNED: "run plan --approve", S.AWAITING_PLAN_APPROVAL: "run plan --approve"}
    return f"argus {go.get(s, 'run close' if s is S.AWAITING_CLOSE_DECISION else 'run status')} {r}"
