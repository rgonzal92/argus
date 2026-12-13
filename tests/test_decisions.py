import ast
import re
import sqlite3
from pathlib import Path

import pytest

from argus.core.enums import ObligationKind
from argus.core.enums import RunStatus as S
from argus.core.models import JsonValue
from argus.engine import decisions as policy
from argus.engine import fsm
from argus.store import bugs, coverage, db, decisions, events
from test_fsm import _run, _run_at, _status
from test_triage import KEY, Facts, _observe, _reverify
from test_triage import _run as review_run


def test_only_current_criteria_hold_the_gate(conn: sqlite3.Connection) -> None:
    run = review_run(conn, review=True)
    q = policy.criterion_question(KEY, f"AC-{1}", "TBD")
    asked = policy.ask_ticket(conn, KEY, q)
    assert [d.decision_id for d in policy.open_blocking(conn, run)] == [asked]
    coverage.add(conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, f"AC-{1}", "TBD")
    assert policy.open_blocking(conn, run)
    coverage.add(conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, f"AC-{1}", "clear")
    assert not policy.open_blocking(conn, run)
    assert decisions.open_blocking(conn, KEY, run.run_id)


def test_answer_scope(conn: sqlite3.Connection) -> None:
    free = policy.park(conn, "why?")
    assert policy.answer_standalone(conn, free, "because").answer == "because"
    run = review_run(conn)
    held = policy.ask_pause(conn, run.run_id, "go on?")
    with pytest.raises(policy.RunScopedDecision):
        policy.answer_standalone(conn, held, "yes")
    with pytest.raises(policy.DecisionError):
        policy.record_answer(conn, held, "yes", run_id="other")


@pytest.mark.parametrize("own", [True, False])
def test_ruling_survives_both_strikes(conn: sqlite3.Connection, own: bool) -> None:
    run = review_run(conn, review=True)
    bug = _observe(conn, run.run_id, facts=Facts())
    [asked] = policy.open_blocking(conn, run)
    fsm.answer(conn, run.run_id, asked.decision_id, "yes" if own else "no")
    opposing = Facts(placed={"a"}, touched=set() if own else {"a"})
    for strike in (1, 2):
        _observe(conn, run.run_id, facts=opposing)
        _observe(conn, run.run_id, facts=Facts())
        assert [s.own_change for s in bugs.run_sightings(conn, run.run_id)] == [own] * strike
        assert not policy.open_blocking(conn, run)
        if strike == 1:
            _reverify(conn, run.run_id, bug, True)


def test_a_pause_says_why_the_run_waits_and_an_older_one_is_read_by_its_shape(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PREPASS_RUNNING)
    conn.execute("UPDATE runs SET build = 'a' WHERE run_id = ?", (run_id,))
    older: list[tuple[dict[str, JsonValue], str]] = [  # T7 as it was written before the `pause` field
        ({"build": "a", "decision": 1, "env": "health: HTTP 500"}, "env"),
        ({"build": "b", "decision": 2, "env": None}, "build"),  # another Build than the Run's
        ({"build": "a", "decision": 3, "env": None}, "sign-in"),
        ({"build": None, "decision": 4, "env": None}, "sign-in"),  # the Build was unknown
    ]
    with db.write(conn):
        for body, _ in older:
            events.append(conn, run_id, fsm.PREPASS, fsm.TRANSITION_EVENT, {**body, "transition": "T7"})
    run = _run(conn, run_id)
    assert [p["pause"] for p in policy.pauses(conn, run)] == [why for _, why in older]
    with db.write(conn):  # written now: the field says it, whatever the shape
        fsm.pause(conn, run_id, "sign-in", "sign-in expired: sign in again", "b", 7)
    last = policy.pauses(conn, run)[-1]
    assert (last["pause"], last["build"], last["env"], last["transition"]) == ("sign-in", "b", None, "T7")
    assert events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)[-1].actor == fsm.PREPASS
    assert _status(conn, run_id) is S.AWAITING_PLAN_APPROVAL and decisions.get(conn, int(str(last["decision"])))
    assert [p["decision"] for p in policy.pauses(conn, run, after_seq=2)] == [3, 4, last["decision"]]


LIB = Path(__file__).resolve().parents[1] / "lib" / "argus"
WRITES = {"ask", "answer"}
_SQL_WRITE = re.compile(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+decisions\b", re.IGNORECASE)


def _decision_writes(source: str) -> list[str]:
    """Where a source writes an decision: a call of one of store/decisions.py's write functions (through the
    module, under any name it is imported as, or imported by name), or SQL that writes the table."""
    tree = ast.parse(source)
    froms = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    modules = {a.asname or a.name for n in froms if n.module == "argus.store" for a in n.names if a.name == "decisions"}
    found = [
        f"{n.lineno}: {n.value.id}.{n.attr}"
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and n.attr in WRITES and isinstance(n.value, ast.Name) and n.value.id in modules
    ]
    found += [
        f"{n.lineno}: import {a.name}"
        for n in froms
        if n.module == "argus.store.decisions"
        for a in n.names
        if a.name in WRITES
    ]
    found += [
        f"{n.lineno}: SQL"
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and _SQL_WRITE.search(n.value)
    ]
    return sorted(found)


def test_only_the_engine_writes_decisions() -> None:
    # shortcut: sees the names above only; a write through getattr or a re-export is not seen.
    own = {LIB / "engine" / "decisions.py", LIB / "store" / "decisions.py", LIB / "store" / "db.py"}  # db: migrations
    found = {
        str(p.relative_to(LIB)): hits
        for p in sorted(LIB.rglob("*.py"))
        if p not in own and (hits := _decision_writes(p.read_text(encoding="utf-8")))
    }
    assert found == {}, f"an decision is written through engine/decisions.py: {found}"
