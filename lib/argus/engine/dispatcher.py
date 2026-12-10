"""The dispatch policy (spec 6.3, decision 21): the budget decides only which pages get an explorer. decide() is
the table as a pure function; apply() writes it at the end of the pre-pass; brief() is what an explorer is
handed for one page, capped by the budget and fenced as evidence."""

import sqlite3
import statistics
from collections.abc import Iterable

from argus.core.enums import (
    BudgetMode,
    BugStatus,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PrepassResult,
    TokenKind,
)
from argus.core.models import JsonValue, RunPage, RunRecord, Struct, encode_json
from argus.core.observability import logs_for_trace, rfc3339
from argus.core.sanitize import est_tokens, fence, for_model
from argus.engine.ports import NET_TRACE
from argus.store import bugs, coverage, decisions, events, navigation, run_pages, runs

Q, C = PageQueueStatus.QUEUED, PageQueueStatus.CLEARED
BRIEF_CAP = {BudgetMode.LEAN: 600, BudgetMode.STANDARD: 1200, BudgetMode.DEEP: 1200}
HISTORY_RUNS = 20
# Bugs an explorer should know about and leave alone; FIXED and INVALID ones are history.
_KNOWN = (BugStatus.SUSPECTED, BugStatus.CONFIRMED, BugStatus.FILED, BugStatus.REGRESSED)
# The fence wraps the capped text, so the text is capped that much lower to keep the whole brief under the cap.
_FENCE_TOKENS = est_tokens(fence("", "0" * 12)) + 1


class PageRow(Struct, frozen=True):
    """What the policy reads about one queued page after the pre-pass."""

    page_id: int
    prepass: PrepassResult | None
    open_ac: bool  # an acceptance-criterion obligation on the page is still OPEN
    navigation: bool  # the page has cached locators or a macro


def decide(budget: BudgetMode, rows: Iterable[PageRow]) -> dict[int, PageQueueStatus]:
    """{page_id: QUEUED | CLEARED}. lean: only open-AC pages (one explorer at a time, enforced at claim);
    standard: an open AC, a pre-pass anomaly or error, or no cached navigation; deep: every page."""
    out: dict[int, PageQueueStatus] = {}
    for r in rows:
        if budget is BudgetMode.DEEP:
            explore = True
        elif budget is BudgetMode.LEAN:
            explore = r.open_ac
        else:
            explore = r.open_ac or not r.navigation or r.prepass is not PrepassResult.CLEAN
        out[r.page_id] = Q if explore else C
    return out


def _saved_value(conn: sqlite3.Connection) -> int:
    costs = events.explorer_page_costs(conn, last_runs=HISTORY_RUNS)
    return round(statistics.median(costs)) if costs else 0


def apply(conn: sqlite3.Connection, run_id: str) -> dict[int, PageQueueStatus]:
    """Decide the Run's QUEUED pages inside the caller's write: set their statuses and add one prepass_saved
    token row per CLEARED page, valued at the median explorer page cost of the last 20 Runs (0 without any).
    Pages already claimed, done or blocked are left alone. Returns the decision."""
    if not conn.in_transaction:
        raise RuntimeError("dispatch is applied inside the caller's write transaction")
    run = runs.get(conn, run_id)
    if run is None:
        raise LookupError(f"no run {run_id}")
    open_ac = {
        o.page_id
        for o in coverage.for_run(conn, run_id, status=ObligationStatus.OPEN, kind=ObligationKind.ACCEPTANCE_CRITERION)
    }
    rows = [
        PageRow(
            page_id=p.page_id,
            prepass=p.prepass,
            open_ac=p.page_id in open_ac,
            navigation=navigation.has_navigation(conn, p.page_id),
        )
        for p in run_pages.for_run(conn, run_id, status=Q)
    ]
    decided = decide(run.budget, rows)
    run_pages.set_status_many(conn, run_id, decided)
    cleared = [page_id for page_id, s in decided.items() if s is C]
    if cleared:
        value = _saved_value(conn)
        for page_id in cleared:
            events.record_tokens(conn, TokenKind.PREPASS_SAVED, value, run_id=run_id, page_id=page_id)
    return decided


def _trace_lines(conn: sqlite3.Connection, run: RunRecord, page: RunPage, service_label: str | None) -> list[str]:
    """Each trace id the pre-pass saw on the page, with the query_loki_logs arguments when the event names
    its service and a service label is configured."""
    lines: list[str] = []
    seen: set[str] = set()
    for e in events.of_type(conn, NET_TRACE, run_id=run.run_id, page_id=page.page_id):
        trace = e.trace_id or str(e.payload.get("trace_id") or "")
        if not trace or trace in seen:
            continue
        seen.add(trace)
        service = e.payload.get("service")
        if service_label and isinstance(service, str):
            try:
                q = logs_for_trace(service_label, service, trace, e.ts_ms)
            except ValueError:
                pass
            else:
                args: dict[str, JsonValue] = {
                    "logql": q.logql,
                    "startRfc3339": q.start_rfc3339,
                    "endRfc3339": q.end_rfc3339,
                }
                args |= {"limit": q.limit, "direction": q.direction}
                lines.append(f"- {trace}: query_loki_logs {encode_json(args).decode()}")
                continue
        lines.append(f"- {trace} at {rfc3339(e.ts_ms)}")
    return lines


def brief(
    conn: sqlite3.Connection, run: RunRecord, page: RunPage, *, cap: int, service_label: str | None = None
) -> str:
    """The explorer's brief for a claimed page: open obligations (lean: open acceptance criteria only), known
    bugs on the page, answered Decisions, cached intents and macro, the page's trace ids with log-query
    arguments (standard and deep), and how to record the result. Masked, capped at `cap` tokens and fenced;
    records a 'brief' token row inside the caller's write."""
    lean = run.budget is BudgetMode.LEAN
    kind = ObligationKind.ACCEPTANCE_CRITERION if lean else None
    obligations = [
        o
        for o in coverage.for_run(conn, run.run_id, status=ObligationStatus.OPEN, kind=kind)
        if o.page_id == page.page_id
    ]
    lines = [
        f"Explorer brief: run {run.run_id} ({run.mode.value}, {run.budget.value}), page {page.route}"
        f" (page {page.page_id}), lease {page.lease_id}, pre-pass {page.prepass.value if page.prepass else 'none'}",
        f"Record: argus run record-page --lease {page.lease_id} --done | --blocked, resolving obligations by id",
        f"Ticket {run.ticket_key or '-'}, persona {run.persona}, tenant {run.tenant or '-'}, build {run.build or '-'}",
        "Open acceptance criteria:" if lean else "Open obligations:",
        *(f"- #{o.obligation_id} {o.kind.value} {o.ref}: {o.text}" for o in obligations),
    ]
    known = bugs.for_pages(conn, [page.page_id], statuses=_KNOWN)
    if known:
        lines += [
            "Known bugs here (do not report again):",
            *(f"- {b.bug_id} {b.status.value}: {b.title}" for b in known),
        ]
    answered = decisions.answered_for(conn, ticket_key=run.ticket_key, page_id=page.page_id, tenant=run.tenant)
    if answered:
        lines += ["Decisions:", *(f"- {d.question} -> {d.answer}" for d in answered)]
    macro = navigation.macro_for_page(conn, page.page_id)
    if macro:
        lines.append(f"Macro to reach the page: {macro.name}")
    intents = [loc.intent for loc in navigation.locators_for_page(conn, page.page_id)]
    if intents:
        lines.append("Cached intents: " + "; ".join(intents))
    if not lean:
        traces = _trace_lines(conn, run, page, service_label)
        if traces:
            lines += ["Trace ids the pre-pass saw:", *traces]
    text = for_model("\n".join(lines), cap - _FENCE_TOKENS)
    events.record_tokens(conn, TokenKind.BRIEF, est_tokens(text), run_id=run.run_id, page_id=page.page_id)
    return text
