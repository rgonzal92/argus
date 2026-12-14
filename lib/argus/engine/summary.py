"""Read the Run facts shared by status, the report and the staged Jira comment."""

import json
import sqlite3

from argus.core import sanitize
from argus.core.enums import BugStatus, DraftAction, RunMode
from argus.core.enums import ObligationKind as K
from argus.core.enums import RunStatus as S
from argus.core.models import Bug, Draft, Event, JsonValue, Obligation, RunPage, RunRecord, Struct
from argus.engine import fsm, leases, obligations, sweeps, triage
from argus.engine.leases import Claim as Claim
from argus.engine.ports import ENV_WARNING, PREPASS_PAGE, TRANSITION_EVENT
from argus.engine.unverified import NO_LOG_CHECK
from argus.store import bugs, coverage, db, drafts, events, research, route_values, run_pages, signals

Conn = sqlite3.Connection
EVENTS = 30


class BugSummary(Struct, frozen=True):
    bug: Bug
    own_change: bool
    placement: str


class RunVerdict(Struct, frozen=True):
    run: RunRecord
    unlinked: tuple[str, ...]
    obligations: tuple[Obligation, ...]
    bugs: tuple[BugSummary, ...]
    sweep_partial: str
    sweep_left_out: int
    has_sweep_obligation: bool
    information: dict[str, int]
    screens: tuple[str, ...] = ()

    @property
    def doubts(self) -> dict[int, str]:
        return {
            o.obligation_id: o.waiver_reason for o in self.obligations if o.status == "UNVERIFIED" and o.waiver_reason
        }


class StatusSummary(Struct, frozen=True):
    verdict: RunVerdict
    tenant_confirmed: bool | None
    env_warning: str
    gate_waits: tuple[str, ...]
    pages: tuple[RunPage, ...]
    prepass_errors: dict[int, str]
    blocked_reasons: dict[tuple[int, str], str]
    learned_routes: dict[str, tuple[str, str, str]]
    events: tuple[Event, ...]
    next_step: str


class ReportSummary(Struct, frozen=True):
    verdict: RunVerdict
    draft: Draft | None
    env_warning: str
    check_evidence: dict[int, str]
    signals: tuple[signals.Signal, ...]
    next_step: str


def _verdict(conn: Conn, run: RunRecord, rows: list[Obligation]) -> RunVerdict:
    seen = bugs.run_sightings(conn, run.run_id)
    own = {s.bug_id for s in seen if s.own_change}
    via = triage.placed(conn, run.run_id) if seen else {}
    items = tuple(
        BugSummary(bug=b, own_change=key in own, placement=via.get(key, ""))
        for key in dict.fromkeys(s.bug_id for s in seen)
        if (b := bugs.get(conn, key))
    )
    partial, left = sweeps.outcome_note(conn, run.run_id)
    return RunVerdict(
        screens=screen_results(conn, run.run_id, rows),
        information=events.information(conn, run.run_id),
        run=run,
        unlinked=tuple(fsm.unlinked_reason(conn, run)),
        obligations=tuple(rows),
        bugs=items,
        sweep_partial=partial,
        sweep_left_out=left,
        has_sweep_obligation=any(o.kind is K.BACKEND_SWEEP for o in rows),
    )


def screen_results(conn: Conn, rid: str, rows: list[Obligation]) -> tuple[str, ...]:
    groups: dict[str, set[str]] = {}
    satisfied = obligations.alternatives(conn, rid, rows)
    lines = []
    checks_by_ref = {o.ref: o for o in rows if o.kind is K.ACCEPTANCE_CRITERION}
    for ac, group, ref, params, route in conn.execute(
        """SELECT s.criterion,s.alternative,s.ref,s.params,coalesce(p.route_pattern,'unknown') FROM screens s
        JOIN json_each(?) o ON o.key=s.ref LEFT JOIN pages p ON p.page_id=o.value
        WHERE s.run_id=? ORDER BY s.criterion,s.ref""",
        (json.dumps({ref: o.page_id for ref, o in checks_by_ref.items() if not o.archived}), rid),
    ):
        if not (o := checks_by_ref.get(ref)):
            continue
        route = str(route) + "".join(f" {k}={v}" for k, v in json.loads(params).items())
        status = o.status.value
        groups.setdefault(ac, set()).add("VERIFIED" if ref in satisfied else status)
        lines.append(f"{ac} {route} {status}" + (f" (alternative {group})" if group else ""))
    for ac, checks in groups.items():
        status = "FAILED" if "FAILED" in checks else "VERIFIED" if checks == {"VERIFIED"} else "UNVERIFIED"
        lines.append(f"{ac} overall {status}")
    return tuple(lines)


def env_warning(conn: sqlite3.Connection, run_id: str) -> str:
    """The last env check warning the Run's pre-pass went on despite (an unknown Build: build tracking is off)."""
    said = events.of_type(conn, ENV_WARNING, run_id=run_id)
    return str(said[-1].payload.get("warning") or "") if said else ""


def status(
    conn: Conn,
    run_id: str,
    *,
    with_events: bool = False,
    max_explorers: int = fsm.MAX_EXPLORERS,
    qa_tenant_id: str | None = None,
) -> StatusSummary:
    run = fsm.require(conn, run_id)
    rows = coverage.for_run(conn, run_id)
    if any(o.status == "N/A" for o in rows) and obligations.refresh_sweep(conn, run_id):
        rows = coverage.for_run(conn, run_id)
    waits: list[str] = []
    if run.status is S.AWAITING_PLAN_APPROVAL:
        waits = fsm.plan_gate(conn, run, rows=rows)
    elif run.status is S.AWAITING_CLOSE_DECISION:
        waits = fsm.close_gate(conn, run, rows=rows)
    pages = run_pages.for_run(conn, run_id)
    blocked = [(p.page_id, p.step) for p in pages if p.status == "BLOCKED"]
    results = leases.step_results(conn, run_id) if blocked else {}
    confirmed = None
    if qa_tenant_id:
        proof = conn.execute(
            "SELECT 1 FROM investigation WHERE run_id=? AND agency=?", (run_id, research.scope(qa_tenant_id))
        ).fetchone()
        confirmed = bool(proof) and not research.blocks(conn, run_id)[1]
    return StatusSummary(
        verdict=_verdict(conn, run, rows),
        tenant_confirmed=confirmed,
        env_warning=env_warning(conn, run_id),
        gate_waits=tuple(waits),
        pages=tuple(pages),
        prepass_errors={
            e.page_id: str(e.payload.get("error") or "")
            for e in events.of_type(conn, PREPASS_PAGE, run_id=run_id)
            if e.page_id is not None
        },
        blocked_reasons={k: leases.blocked_reason(results.get(k)) for k in blocked},
        learned_routes=route_values.learned(conn, [p.route for p in pages if ":" in p.route], run_id),
        events=tuple(events.recent(conn, run_id, EVENTS)) if with_events else (),
        next_step=fsm.next_step(conn, run_id, max_explorers=max_explorers, rows=rows),
    )


def report_data(
    conn: Conn, run_id: str, draft: Draft | None = None, *, max_explorers: int = fsm.MAX_EXPLORERS
) -> ReportSummary:
    run = fsm.require(conn, run_id)
    rows = coverage.for_run(conn, run_id)
    verdict = _verdict(conn, run, rows)
    found = tuple(
        s
        for pid in dict.fromkeys(p.page_id for p in run_pages.for_run(conn, run_id))
        for s in signals.active(conn, pid, limit=10)
    )
    return ReportSummary(
        verdict=verdict,
        draft=draft,
        env_warning=env_warning(conn, run_id),
        check_evidence=leases.check_evidence(conn, run_id, rows=verdict.obligations),
        signals=found,
        next_step=fsm.next_step(conn, run_id, max_explorers=max_explorers, rows=rows),
    )


def comment(conn: Conn, run: RunRecord) -> str:
    """The Jira comment report() stages: QA Status, each obligation with its Unverified reason or waiver, and the
    bugs the Run saw with what placed them."""
    v = _verdict(conn, run, coverage.for_run(conn, run.run_id))
    lines = [
        f"QA Status: {run.qa_status or 'none'} (build {run.build or 'unknown'}, argus {run.run_id})",
        *v.unlinked,
        "Coverage:",
        *v.screens,
    ]
    for o in v.obligations:
        detail = o.waiver_reason if o.status == "N/A" else f"{o.text} {o.waiver_reason or ''}".rstrip()
        lines.append(f"- {o.status} {o.kind} {o.ref}: {detail}")
    lines += [NO_LOG_CHECK] * (not v.has_sweep_obligation)
    lines += ["Bugs seen:"] * bool(v.bugs)
    for item in v.bugs:
        bug, mine = item.bug, item.own_change
        note = " (to check)" * (bug.status is BugStatus.SUSPECTED) + " [this change]" * mine
        note += item.placement
        lines.append(f"- {bug.jira_key or bug.bug_id} {bug.status}: {bug.title}{note}")
    return "\n".join(lines)


def report(
    conn: Conn, run_id: str, actor: str, *, restage: bool = False, checked: bool = False
) -> tuple[RunRecord, Draft | None]:
    """T13; stages a VERIFY Run's comment Draft (section 7 step 1), cleaned and masked; publishes nothing."""
    with db.write(conn):
        run, draft = fsm.require(conn, run_id), None
        if run.status is S.REPORTED and any(
            e.payload.get("transition") == "T13" for e in events.of_type(conn, TRANSITION_EVENT, run_id=run_id)
        ):
            return run, drafts.comment(conn, run_id, restage, checked)
        if restage:
            raise ValueError("report the Run before restaging")
        fsm.require(conn, run_id, live=True)
        if run.mode is RunMode.VERIFY and run.ticket_key:
            body: dict[str, JsonValue] = {"body": sanitize.mask(sanitize.clean(comment(conn, run)))}
            draft = drafts.stage(conn, DraftAction.COMMENT, run.ticket_key, body, run_id=run_id)
        payload: dict[str, JsonValue] = {"draft_id": draft.draft_id} if draft else {}
        return fsm.transition(conn, run_id, S.REPORTED, actor=actor, payload=payload), draft
