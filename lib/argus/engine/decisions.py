"""Decisions, including which questions still hold a Gate and how a Run can resume."""

import re
import sqlite3
from collections.abc import Callable, Mapping
from typing import Literal

from argus.core.enums import ObligationKind
from argus.core.models import Decision, EnvReport, JsonValue, Obligation, RunRecord
from argus.engine import obligations
from argus.engine.ports import BUILD_CHANGED, TRANSITION_EVENT
from argus.store import bugs, coverage, db, decisions, events
from argus.store.decisions import Gate as Gate
from argus.store.decisions import answered_for as answered_for
from argus.store.decisions import approved_pages as approved_pages
from argus.store.decisions import get as get

Conn = sqlite3.Connection
Payload = Mapping[str, JsonValue]
UNSETTLED = "is not settled"
Pause = Literal["env", "build", "sign-in"]  # why T7 was taken: an unhealthy app, another Build, an expired sign-in
_YES = frozenset({"yes", "y", "own", "ok", "continue", "proceed"})
PLAN_GATE: Gate = "plan"
CLOSE_GATE: Gate = "close"
SWEEP = "backend applicability"


def affirmative(text: str) -> bool:
    """A human's answer read as a yes: its first word is yes, y, own, ok, continue or proceed."""
    words = re.findall(r"[a-z]+", text.lower())
    return bool(words) and words[0] in _YES


class DecisionError(Exception):
    """An unknown decision or an answer from the wrong Run."""


class RunScopedDecision(DecisionError):
    """A Run's own question must be answered through that Run so its Gate and side effects apply."""

    def __init__(self, decision_id: int, run_id: str) -> None:
        super().__init__(f"decision {decision_id} is {run_id}'s own question: answer it through the Run")
        self.decision_id = decision_id
        self.run_id = run_id


def park(
    conn: Conn,
    question: str,
    *,
    page_id: int | None = None,
    ticket_key: str | None = None,
    tenant: str | None = None,
    assumption: str | None = None,
    ts_ms: int | None = None,
) -> int:
    """Park a non-blocking workspace Decision."""
    with db.write(conn):
        return decisions.ask(
            conn, question, page_id=page_id, ticket_key=ticket_key, tenant=tenant, assumption=assumption, ts_ms=ts_ms
        )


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
        if e.event_type == BUILD_CHANGED and body.get("continued") and isinstance(old := body.get("from"), str):
            build = old
        if e.event_type == TRANSITION_EVENT and body.get("transition") == "T7":
            result.append(body if "pause" in body else {"pause": _shape(body, build), **body})
    return result[::-1]


def build_refused(conn: Conn, run: RunRecord) -> bool:
    """The Run's last pause asked about another Build, and a human said no to it."""
    found = pauses(conn, run)
    last = found[-1] if found else {}
    asked = pause_decision(conn, last)
    return bool(last.get("pause") == "build" and asked and asked.answer and not affirmative(asked.answer))


def criterion_question(key: str, ac_id: str, text: str) -> str:
    return f"{key} {ac_id} {UNSETTLED}: {text}"


def ask_ticket(
    conn: Conn,
    ticket_key: str | None,
    question: str,
    *,
    page_id: int | None = None,
    tenant: str | None = None,
    blocking: bool = True,
    assumption: str | None = None,
    ts_ms: int | None = None,
) -> int:
    return decisions.ask(
        conn,
        question,
        ticket_key=ticket_key,
        page_id=page_id,
        tenant=tenant,
        blocking=blocking,
        assumption=assumption,
        ts_ms=ts_ms,
    )


def confirm_sweep(conn: Conn, run_id: str, required: bool | None, *, enabled: bool = True) -> None:
    if not enabled:
        obligations.disable_sweep(conn, run_id)
    pending = enabled and obligations.plan_sweep(conn, run_id, required)
    if pending:
        decisions.ask(
            conn,
            "The changes do not establish whether the backend is involved. "
            "Does this Run need a backend log check? Reply yes to check or no for N/A.",
            assumption=SWEEP,
            run_id=run_id,
            gate=PLAN_GATE,
            blocking=True,
        )
    conn.execute(
        "UPDATE decisions SET blocking=? WHERE run_id=? AND assumption=? AND answer IS NULL", (pending, run_id, SWEEP)
    )


def confirm_pages(conn: Conn, run_id: str) -> None:
    """Check retained pages too. A restored declaration retires its question without inventing a reply."""
    approved = approved_pages(conn, run_id)
    rows = conn.execute(
        """SELECT DISTINCT page_id,route_pattern FROM run_pages JOIN pages USING(page_id)
        WHERE run_id=? AND NOT EXISTS (
            SELECT 1 FROM page_nodes pn JOIN code_nodes USING(node_id) JOIN repos USING(repo_id)
            WHERE pn.page_id=pages.page_id AND role='frontend' AND head_sha IS NOT NULL AND kind='route')""",
        (run_id,),
    )
    pending = [
        decisions.ask(
            conn,
            f"No current route declaration for {route}. Include this page in this Run? Reply yes to include it.",
            assumption=decisions.PAGE_CONFIRM + route,
            run_id=run_id,
            page_id=pid,
            gate=PLAN_GATE,
            blocking=True,
        )
        for pid, route in rows
        if pid not in approved
    ]
    decisions.pending_pages(conn, run_id, pending)


def ask_unplaced_bug(
    conn: Conn, run_id: str, bug_id: str, question: str, *, page_id: int | None = None, ts_ms: int | None = None
) -> int:
    return decisions.ask(
        conn, question, page_id=page_id, blocking=True, run_id=run_id, gate=CLOSE_GATE, bug_id=bug_id, ts_ms=ts_ms
    )


def ask_pause(conn: Conn, run_id: str, question: str, *, ts_ms: int | None = None) -> int:
    return decisions.ask(conn, question, run_id=run_id, gate=PLAN_GATE, blocking=True, ts_ms=ts_ms)


def record_answer(
    conn: Conn, decision_id: int, text: str, *, run_id: str | None = None, ts_ms: int | None = None
) -> Decision:
    asked = get(conn, decision_id)
    if asked is None:
        raise DecisionError(f"no decision {decision_id}")
    if asked.run_id is not None and asked.run_id != run_id:
        if run_id is None:
            raise RunScopedDecision(decision_id, asked.run_id)
        raise DecisionError(f"decision {decision_id} is {asked.run_id}'s, not {run_id}'s")
    if asked.run_id and asked.page_id and (asked.assumption or "").startswith(decisions.PAGE_CONFIRM):
        if text.strip().lower() != "yes":
            raise DecisionError("Page not approved. Reply yes to include it or abort this Run.")
        text = "yes"
    if asked.run_id and asked.assumption == SWEEP:
        text = text.strip().lower()
        if not asked.blocking or asked.answer is not None:
            raise DecisionError("This backend question is no longer pending")
        if text not in {"yes", "no"}:
            raise DecisionError("Reply yes to check backend logs or no for N/A")
        obligations.plan_sweep(conn, asked.run_id, text == "yes", human=True)
    decisions.answer(conn, decision_id, text, ts_ms=ts_ms)
    if asked.run_id and asked.bug_id:
        bugs.set_own_change(conn, bug_id=asked.bug_id, run_id=asked.run_id, own_change=affirmative(text))
    answered = get(conn, decision_id)
    assert answered is not None
    return answered


def answer_standalone(conn: Conn, decision_id: int, text: str, *, ts_ms: int | None = None) -> Decision:
    with db.write(conn):
        return record_answer(conn, decision_id, text, ts_ms=ts_ms)


def bug_ruling(conn: Conn, run_id: str, bug_id: str) -> bool | None:
    ruling = decisions.for_bug(conn, run_id, bug_id)
    return affirmative(ruling.answer) if ruling and ruling.answer else None


def open_blocking(
    conn: Conn,
    run: RunRecord,
    *,
    gate: Gate | None = None,
    run_only: bool = False,
    rows: list[Obligation] | None = None,
) -> list[Decision]:
    found = decisions.open_blocking(conn, run.ticket_key, run.run_id, gate=gate, run_only=run_only)
    key = run.ticket_key
    if not key or not found or run_only or gate == CLOSE_GATE:
        return found
    if rows is None:
        rows = coverage.for_run(conn, run.run_id)
    if not rows:
        return found
    active = {
        criterion_question(key, o.ref, o.text)
        for o in rows
        if not o.archived and o.kind is ObligationKind.ACCEPTANCE_CRITERION
    }
    return [
        d
        for d in found
        if d.run_id
        or not d.question.startswith(f"{key} AC-")
        or f" {UNSETTLED}: " not in d.question
        or d.question in active
    ]


def pause_decision(conn: Conn, pause_payload: Payload) -> Decision | None:
    value = pause_payload.get("decision")
    return get(conn, value) if isinstance(value, int) else None


def pause_approved(
    conn: Conn, run: RunRecord, kind: Pause, *, match: Callable[[Payload], bool] | None = None, after_seq: int = 0
) -> bool:
    found = pauses(conn, run, after_seq=after_seq)
    if not found or found[-1]["pause"] != kind or (match and not match(found[-1])):
        return False
    asked = pause_decision(conn, found[-1])
    return bool(asked and asked.answer and affirmative(asked.answer))


def env_waved_on(conn: Conn, run: RunRecord, env: EnvReport, *, after_seq: int = 0) -> bool:
    return pause_approved(
        conn,
        run,
        "env",
        after_seq=after_seq,
        match=lambda p: p.get("env") == (env.detail or "unhealthy") and p.get("build") == env.build,
    )
