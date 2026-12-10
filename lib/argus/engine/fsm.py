"""The Run FSM (spec section 6.1, plus T15: re-plan from a Gate back to PLANNED).

TRANSITIONS is the whole graph as data. transition() is the only way a Run's status changes after it is
created: it checks the table, runs the transition's guard, moves the status with an UPDATE guarded by the
status it read, and appends the run.transition event, all inside the caller's write transaction, so a
refusal or a fault anywhere leaves the status and the ledger as they were.

A guard is looked up by name in GUARDS. A transition whose guard has no implementation is refused, never
waved through.
"""

import sqlite3
from collections.abc import Callable, Mapping

from argus.core.enums import RunStatus
from argus.core.models import JsonValue, RunRecord, Struct
from argus.store import events, runs
from argus.store.db import now_ms

S = RunStatus
TRANSITION_EVENT = "run.transition"
TERMINAL = frozenset({S.REPORTED, S.ABORTED})
BEFORE_CLOSED = (
    S.CREATED,
    S.HYDRATED,
    S.PLANNED,
    S.AWAITING_PLAN_APPROVAL,
    S.PREPASS_RUNNING,
    S.DISPATCHED,
    S.EXPLORING,
    S.AWAITING_CLOSE_DECISION,
)


class Transition(Struct, frozen=True):
    id: str  # 'T1' ... 'T15'
    trigger: str  # the command or event that takes it
    guard: str | None = None  # a key of GUARDS; None: the transition has no guard


# Returns the reasons the transition may not happen now; empty when it may. Called inside the write, with the
# Run as read there, the acting principal, and the payload the event will carry.
Guard = Callable[[sqlite3.Connection, RunRecord, str, Mapping[str, JsonValue]], list[str]]

TRANSITIONS: dict[tuple[RunStatus | None, RunStatus], Transition] = {
    (None, S.CREATED): Transition(id="T1", trigger="run start", guard="persona_signed_in"),
    (S.CREATED, S.HYDRATED): Transition(id="T2", trigger="plan hydrate", guard="dossier_stored"),
    (S.HYDRATED, S.PLANNED): Transition(id="T3", trigger="run plan", guard="plan_complete"),
    (S.PLANNED, S.AWAITING_PLAN_APPROVAL): Transition(id="T4", trigger="automatic"),
    (S.AWAITING_PLAN_APPROVAL, S.PREPASS_RUNNING): Transition(
        id="T5", trigger="automatic, or run plan --approve", guard="plan_gate"
    ),
    (S.PREPASS_RUNNING, S.DISPATCHED): Transition(id="T6", trigger="run prepass completes", guard="prepass_complete"),
    (S.PREPASS_RUNNING, S.AWAITING_PLAN_APPROVAL): Transition(
        id="T7", trigger="env check fails", guard="env_failure_recorded"
    ),
    (S.DISPATCHED, S.EXPLORING): Transition(
        id="T8", trigger="first run claim-page that returns a lease", guard="page_queued"
    ),
    (S.DISPATCHED, S.AWAITING_CLOSE_DECISION): Transition(id="T9", trigger="automatic", guard="nothing_queued"),
    (S.EXPLORING, S.AWAITING_CLOSE_DECISION): Transition(
        id="T10", trigger="run record-page on the last page", guard="exploration_done"
    ),
    (S.AWAITING_CLOSE_DECISION, S.CLOSED): Transition(id="T11", trigger="automatic, or run close", guard="close_gate"),
    (S.AWAITING_CLOSE_DECISION, S.EXPLORING): Transition(id="T12", trigger="run close --requeue"),
    (S.CLOSED, S.REPORTED): Transition(id="T13", trigger="run report", guard="no_live_fixtures"),
    **{(s, S.ABORTED): Transition(id="T14", trigger="run close --abort", guard="abort") for s in BEFORE_CLOSED},
    (S.AWAITING_PLAN_APPROVAL, S.PLANNED): Transition(id="T15", trigger="run plan --replan"),
    (S.AWAITING_CLOSE_DECISION, S.PLANNED): Transition(id="T15", trigger="run plan --replan"),
}

GUARDS: dict[str, Guard] = {}


class FsmError(Exception):
    pass


class IllegalTransition(FsmError):
    """The table has no edge from the Run's status to the requested one."""


class StaleStatus(FsmError):
    """The Run's status changed between the read and the guarded UPDATE."""


class GuardRefused(FsmError):
    def __init__(self, transition_id: str, reasons: list[str]) -> None:
        super().__init__(f"{transition_id} refused: {'; '.join(reasons)}")
        self.transition_id = transition_id
        self.reasons = reasons


def transition(
    conn: sqlite3.Connection,
    run_id: str,
    to: RunStatus,
    *,
    actor: str,
    payload: Mapping[str, JsonValue] | None = None,
    ts_ms: int | None = None,
) -> RunRecord:
    """Move the Run to `to` inside the caller's write and return it as it now is. The run.transition event
    carries `payload` plus 'transition', 'from' and 'to', which the payload cannot override. Raises
    IllegalTransition, GuardRefused or StaleStatus; the caller's write then rolls everything back."""
    if not conn.in_transaction:
        raise RuntimeError("a transition runs inside the caller's write transaction")
    run = runs.get(conn, run_id)
    if run is None:
        raise FsmError(f"no run {run_id}")
    t = TRANSITIONS.get((run.status, to))
    if t is None:
        raise IllegalTransition(f"{run_id}: no transition from {run.status} to {to}")
    body = dict(payload or {})
    if t.guard is not None:
        guard = GUARDS.get(t.guard)
        if guard is None:
            raise FsmError(f"{t.id}: guard {t.guard!r} is not implemented")
        reasons = guard(conn, run, actor, body)
        if reasons:
            raise GuardRefused(t.id, reasons)
    ts = ts_ms or now_ms()
    if not runs.set_status(conn, run_id, run.status, to, ts_ms=ts):
        raise StaleStatus(f"{run_id}: status changed from {run.status} before {t.id}")
    body |= {"transition": t.id, "from": run.status.value, "to": to.value}
    events.append(conn, run_id, actor, TRANSITION_EVENT, body, ts_ms=ts)
    after = runs.get(conn, run_id)
    if after is None:
        raise StaleStatus(f"{run_id} vanished during {t.id}")
    return after
