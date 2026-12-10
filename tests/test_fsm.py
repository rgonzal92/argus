"""engine/fsm.py: the transition table of spec section 6.1 (plus T15, replan) and transition()."""

import sqlite3
from collections.abc import Mapping

import pytest

from argus.core.enums import RunMode, RunStatus
from argus.core.models import JsonValue, RunRecord
from argus.engine import fsm
from argus.engine.fsm import TRANSITIONS, FsmError, GuardRefused, IllegalTransition, StaleStatus
from argus.store import db, events, runs

S = RunStatus
BEFORE_CLOSED = [s for s in S if s not in (S.CLOSED, S.REPORTED, S.ABORTED)]


def _run_at(conn: sqlite3.Connection, status: RunStatus) -> str:
    run = runs.create(conn, mode=RunMode.VERIFY, persona="admin", ticket_key="DEMO-7", ts_ms=1)
    conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (status.value, run.run_id))
    return run.run_id


def _status(conn: sqlite3.Connection, run_id: str) -> RunStatus:
    run = runs.get(conn, run_id)
    assert run
    return run.status


# ---------------------------------------------------------------- the table


def test_the_table_is_spec_6_1_plus_replan() -> None:
    by_id: dict[str, set[tuple[RunStatus | None, RunStatus]]] = {}
    for key, t in TRANSITIONS.items():
        by_id.setdefault(t.id, set()).add(key)
    assert by_id == {
        "T1": {(None, S.CREATED)},
        "T2": {(S.CREATED, S.HYDRATED)},
        "T3": {(S.HYDRATED, S.PLANNED)},
        "T4": {(S.PLANNED, S.AWAITING_PLAN_APPROVAL)},
        "T5": {(S.AWAITING_PLAN_APPROVAL, S.PREPASS_RUNNING)},
        "T6": {(S.PREPASS_RUNNING, S.DISPATCHED)},
        "T7": {(S.PREPASS_RUNNING, S.AWAITING_PLAN_APPROVAL)},
        "T8": {(S.DISPATCHED, S.EXPLORING)},
        "T9": {(S.DISPATCHED, S.AWAITING_CLOSE_DECISION)},
        "T10": {(S.EXPLORING, S.AWAITING_CLOSE_DECISION)},
        "T11": {(S.AWAITING_CLOSE_DECISION, S.CLOSED)},
        "T12": {(S.AWAITING_CLOSE_DECISION, S.EXPLORING)},
        "T13": {(S.CLOSED, S.REPORTED)},
        "T14": {(s, S.ABORTED) for s in BEFORE_CLOSED},
        "T15": {(S.AWAITING_PLAN_APPROVAL, S.PLANNED), (S.AWAITING_CLOSE_DECISION, S.PLANNED)},
    }
    assert TRANSITIONS[(S.PLANNED, S.AWAITING_PLAN_APPROVAL)].guard is None
    assert all(t.trigger for t in TRANSITIONS.values())
    assert not [k for k in TRANSITIONS if k[0] in fsm.TERMINAL]


# ---------------------------------------------------------------- transition()


def test_transition_needs_the_callers_write(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED)
    with pytest.raises(RuntimeError, match="transaction"):
        fsm.transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor="coordinator")
    assert _status(conn, run_id) is S.PLANNED


def test_an_unguarded_transition_moves_the_status_and_logs_it(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED)
    with db.write(conn):
        run = fsm.transition(
            conn, run_id, S.AWAITING_PLAN_APPROVAL, actor="coordinator", payload={"note": "auto"}, ts_ms=42
        )
    assert (run.status, run.updated_ms) == (S.AWAITING_PLAN_APPROVAL, 42)
    assert runs.get(conn, run_id) == run
    (ev,) = events.for_run(conn, run_id)
    assert (ev.event_type, ev.actor, ev.ts_ms) == ("run.transition", "coordinator", 42)
    assert ev.payload == {"note": "auto", "transition": "T4", "from": "PLANNED", "to": "AWAITING_PLAN_APPROVAL"}


def test_reserved_payload_keys_cannot_be_overridden(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED)
    with db.write(conn):
        fsm.transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor="human", payload={"to": "CLOSED"})
    assert events.for_run(conn, run_id)[0].payload["to"] == "AWAITING_PLAN_APPROVAL"


@pytest.mark.parametrize(
    ("frm", "to"),
    [
        (S.CREATED, S.CLOSED),
        (S.REPORTED, S.ABORTED),
        (S.ABORTED, S.CREATED),
        (S.CLOSED, S.ABORTED),
        (S.CREATED, S.CREATED),
    ],
)
def test_a_transition_outside_the_table_changes_nothing(
    conn: sqlite3.Connection, frm: RunStatus, to: RunStatus
) -> None:
    run_id = _run_at(conn, frm)
    with pytest.raises(IllegalTransition), db.write(conn):
        fsm.transition(conn, run_id, to, actor="human")
    assert _status(conn, run_id) is frm
    assert events.for_run(conn, run_id) == []


def test_an_unknown_run_is_refused(conn: sqlite3.Connection) -> None:
    with pytest.raises(FsmError, match="no run"), db.write(conn):
        fsm.transition(conn, "run_missing", S.HYDRATED, actor="coordinator")


def _guard(reasons: list[str], seen: list[tuple[str, str, Mapping[str, JsonValue]]]) -> fsm.Guard:
    def guard(conn: sqlite3.Connection, run: RunRecord, actor: str, payload: Mapping[str, JsonValue]) -> list[str]:
        seen.append((run.run_id, actor, payload))
        return reasons

    return guard


def test_a_refusing_guard_rolls_the_write_back(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    name = TRANSITIONS[(S.CREATED, S.HYDRATED)].guard
    assert name
    seen: list[tuple[str, str, Mapping[str, JsonValue]]] = []
    monkeypatch.setitem(fsm.GUARDS, name, _guard(["no dossier stored"], seen))
    run_id = _run_at(conn, S.CREATED)
    with pytest.raises(GuardRefused) as err, db.write(conn):
        conn.execute("INSERT INTO meta VALUES ('k', 'v')")  # the caller's own work in the same write
        fsm.transition(conn, run_id, S.HYDRATED, actor="coordinator", payload={"x": 1})
    assert err.value.reasons == ["no dossier stored"] and "T2" in str(err.value)
    assert seen == [(run_id, "coordinator", {"x": 1})]
    assert _status(conn, run_id) is S.CREATED
    assert events.for_run(conn, run_id) == []
    assert conn.execute("SELECT count(*) FROM meta").fetchone()[0] == 0


def test_a_passing_guard_lets_the_transition_through(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    name = TRANSITIONS[(S.CREATED, S.HYDRATED)].guard
    assert name
    seen: list[tuple[str, str, Mapping[str, JsonValue]]] = []
    monkeypatch.setitem(fsm.GUARDS, name, _guard([], seen))
    run_id = _run_at(conn, S.CREATED)
    with db.write(conn):
        fsm.transition(conn, run_id, S.HYDRATED, actor="coordinator")
    assert _status(conn, run_id) is S.HYDRATED and len(seen) == 1
    assert [e.payload["transition"] for e in events.for_run(conn, run_id)] == ["T2"]


def test_a_guard_without_an_implementation_refuses(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fsm, "GUARDS", {})
    run_id = _run_at(conn, S.CREATED)
    with pytest.raises(FsmError, match="not implemented"), db.write(conn):
        fsm.transition(conn, run_id, S.HYDRATED, actor="coordinator")
    assert _status(conn, run_id) is S.CREATED


def test_a_status_changed_under_the_guard_is_stale(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """The UPDATE is guarded by the status read: a change in between is caught, not overwritten."""
    name = TRANSITIONS[(S.CREATED, S.HYDRATED)].guard
    assert name

    def racing(c: sqlite3.Connection, run: RunRecord, actor: str, payload: Mapping[str, JsonValue]) -> list[str]:
        c.execute("UPDATE runs SET status = 'ABORTED' WHERE run_id = ?", (run.run_id,))
        return []

    monkeypatch.setitem(fsm.GUARDS, name, racing)
    run_id = _run_at(conn, S.CREATED)
    with pytest.raises(StaleStatus), db.write(conn):
        fsm.transition(conn, run_id, S.HYDRATED, actor="coordinator")
    assert _status(conn, run_id) is S.CREATED
    assert events.for_run(conn, run_id) == []
