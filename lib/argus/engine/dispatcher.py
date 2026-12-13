"""The dispatch policy (spec 6.3, decision 21): the budget decides only which pages get an explorer. decide() is
the table as a pure function; apply() writes it at the end of the pre-pass; brief() is what an explorer is
handed for one page, capped by the budget and fenced as evidence."""

import sqlite3
import statistics
from collections.abc import Iterable

from argus.core.config import GrafanaConfig, GrafanaTools
from argus.core.enums import (
    BudgetMode,
    BugStatus,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PrepassResult,
    TokenKind,
)
from argus.core.models import Event, Obligation, RouteParams, RunPage, RunRecord, Struct, encode_json, sample_path
from argus.core.observability import bind_loki, logs_for_trace, rfc3339
from argus.core.sanitize import est_tokens, fence, for_model
from argus.engine import hydrator
from argus.engine.ports import NET_TRACE, PAGE_RECORDED, PREPASS_PAGE
from argus.store import bugs, coverage, decisions, events, navigation, observed, route_values, run_pages, runs
from argus.store import grafana as store_grafana

Q, C = PageQueueStatus.QUEUED, PageQueueStatus.CLEARED
CANDIDATES_CAP = 160  # characters of observed records one criterion's Brief may carry
BRIEF_CAP = {BudgetMode.LEAN: 600, BudgetMode.STANDARD: 1200, BudgetMode.DEEP: 1200}
HISTORY_RUNS = 20
# Bugs an explorer should know about and leave alone; FIXED and INVALID ones are history.
_KNOWN = (BugStatus.SUSPECTED, BugStatus.CONFIRMED, BugStatus.FILED, BugStatus.REGRESSED)
# The fence wraps the capped text, so the text is capped that much lower to keep the whole brief under the cap.
_FENCE_TOKENS = est_tokens(fence("", "0" * 12)) + 1
_NOTE_TOKENS = 40  # room for the line that names the sections a brief over its cap left out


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
    queued, stepped = run_pages.for_run(conn, run_id, status=Q), {p.step for p in run_pages.for_run(conn, run_id)}
    open_acs = coverage.for_run(conn, run_id, status=ObligationStatus.OPEN, kind=ObligationKind.ACCEPTANCE_CRITERION)
    open_ac = {o.page_id for o in open_acs if o.ref not in stepped}  # a criterion with a step of its own has it
    open_refs = {o.ref for o in open_acs}
    rows = [
        PageRow(
            page_id=p.page_id,
            prepass=p.prepass,
            open_ac=p.page_id in open_ac,
            navigation=navigation.has_navigation(conn, p.page_id),
        )
        for p in queued
        if not p.step
    ]
    decided = decide(run.budget, rows)
    run_pages.set_status_many(conn, run_id, decided)
    for p in (p for p in queued if p.step):  # every budget explores an open criterion's step, and only that
        run_pages.set_status_many(conn, run_id, {p.page_id: Q if p.step in open_refs else C}, step=p.step)
    cleared = [page_id for page_id, s in decided.items() if s is C]
    if cleared:
        value = _saved_value(conn)
        for page_id in cleared:
            events.record_tokens(conn, TokenKind.PREPASS_SAVED, value, run_id=run_id, page_id=page_id)
    return decided


def owed(conn: sqlite3.Connection, page: RunPage, *, status: ObligationStatus | None = None) -> list[Obligation]:
    """The obligations a step checks: a criterion step's criterion; a page step's page's, but no criterion that has a
    step of its own."""
    found = coverage.for_run(conn, page.run_id, status=status)
    if page.step:
        return [o for o in found if o.kind is ObligationKind.ACCEPTANCE_CRITERION and o.ref == page.step]
    stepped = {p.step for p in run_pages.for_run(conn, page.run_id) if p.step}
    ac = ObligationKind.ACCEPTANCE_CRITERION
    return [o for o in found if o.page_id == page.page_id and not (o.kind is ac and o.ref in stepped)]


def _criterion(conn: sqlite3.Connection, page: RunPage) -> list[str]:
    """A criterion step's goal, its preconditions and its target, and how to work towards them."""
    ob = next(iter(owed(conn, page)), None)
    goal, why = (ob.text, ob.hint) if ob else (page.step or "", None)
    stated = "; ".join(hydrator.preconditions(goal))
    pre = stated or "none stated: read them from the goal"
    seen = "; ".join(observed.candidates(conn, stated or goal))[:CANDIDATES_CAP]
    return [
        f"Goal: {goal}",
        f"Preconditions (as read from the text): {pre}",
        *(
            [f"Records the app's own replies listed that may fit (check one before you rely on it): {seen}"]
            * bool(seen)
        ),
        *(
            [
                f"Unsettled: {why}. Check what the app does against that hint and record it: argus reports"
                f" {page.step} UNVERIFIED whatever you record, with what you found."
            ]
            * bool(why)
        ),
        f"Target: {page.route}",
        "You may take several steps to set up the preconditions (find the data the goal needs through the app's lists"
        " and filters); finish on the target page; record what you used: --data"
        f' {page.step}=<item id or path> --found-by {page.step}="<list or filter used>", or --no-preconditions'
        f" {page.step} when it needs no particular data, or --no-match {page.step} when nothing matched.",
    ]


def step_results(conn: sqlite3.Connection, run_id: str, page_id: int | None = None) -> dict[tuple[int, str], Event]:
    """Last attempt per step. Legacy recordings predate criterion steps."""
    latest: dict[tuple[int, str], Event] = {}
    for kind in (PAGE_RECORDED, "lease.expired", "lease.released"):
        for e in events.of_type(conn, kind, run_id=run_id, page_id=page_id):
            if e.page_id is None or (kind != PAGE_RECORDED and "step" not in e.payload):
                continue
            key = e.page_id, str(e.payload.get("step", ""))
            if key not in latest or latest[key].seq < e.seq:
                latest[key] = e
    return latest


def blocked_reason(event: Event | None) -> str:
    if event and event.payload.get("to") == "BLOCKED":
        return (
            "Lease expired on last attempt" if event.event_type == "lease.expired" else "Lease released on last attempt"
        )
    if event and event.payload.get("outcome") == "blocked" and event.payload.get("reason"):
        return str(event.payload["reason"])
    return "No reason recorded"


def _last_try(conn: sqlite3.Connection, page: RunPage) -> list[str]:
    if page.attempts < 2:
        return []
    last = step_results(conn, page.run_id, page.page_id).get((page.page_id, page.step))
    retry = last.payload.get("retry") if last else None
    return [f"last try: {why}" for why in dict.fromkeys(retry.values())] if isinstance(retry, dict) else []


def _trace_lines(
    conn: sqlite3.Connection,
    run: RunRecord,
    page: RunPage,
    service_label: str | None,
    grafana: GrafanaConfig | None,
) -> list[str]:
    """Each call that failed in the page's pre-pass: its trace id and what failed, with the configured Grafana Loki
    query arguments when a Loki datasource (or explicit service_label) and service name are available. A call that
    went through is left out: the backend sweep reads its trace id, an explorer has no use for it."""
    loki = store_grafana.source(conn, "loki")
    label = (loki.service_label if loki else None) or service_label or (grafana.service_label if grafana else None)
    t = grafana.tools if grafana else GrafanaTools()
    tool = grafana.mcp_name(t.query_loki) if grafana else t.query_loki
    emit_query = loki is not None or (grafana is None and bool(service_label))
    lines: list[str] = []
    seen: set[str] = set()
    for e in events.of_type(conn, NET_TRACE, run_id=run.run_id, page_id=page.page_id):
        trace, failed = e.trace_id or str(e.payload.get("trace_id") or ""), e.payload.get("failed")
        if not trace or trace in seen or not failed:
            continue
        seen.add(trace)
        service = e.payload.get("service")
        if emit_query and label and isinstance(service, str):
            try:
                q = logs_for_trace(label, service, trace, e.ts_ms)
            except ValueError:
                pass
            else:
                args = bind_loki(q, t, loki.datasource_uid if loki else None)
                lines.append(f"- {trace} {failed}: {tool} {encode_json(args).decode()}")
                continue
        lines.append(f"- {trace} {failed} at {rfc3339(e.ts_ms)}")
    return ["Failed calls the pre-pass saw:", *lines] if lines else []


def brief(
    conn: sqlite3.Connection,
    run: RunRecord,
    page: RunPage,
    *,
    cap: int,
    service_label: str | None = None,
    grafana: GrafanaConfig | None = None,
    route_params: RouteParams | None = None,
) -> str:
    """The explorer's brief for a claimed page: the path to open (the route with `route_params` filled in, or the
    ':name' parts that have no value), open obligations (lean: open acceptance criteria when any exist on
    the page, else all open obligations), known bugs on the page, answered Decisions, cached intents and macro, the
    page's trace ids with log-query arguments (standard and deep), and how to record the result. Masked, capped at
    `cap` tokens and fenced; records a 'brief' token row inside the caller's write."""
    lean = run.budget is BudgetMode.LEAN
    obligations = owed(conn, page, status=ObligationStatus.OPEN)
    ac_only = lean and any(o.kind is ObligationKind.ACCEPTANCE_CRITERION for o in obligations)
    if ac_only:
        obligations = [o for o in obligations if o.kind is ObligationKind.ACCEPTANCE_CRITERION]
    path, unset = sample_path(page.route, route_values.known(conn, route_params or {}))
    names, up = ", ".join(f":{n}" for n in unset), route_values.above(conn, page.route) or "/"
    start = f"reach it through the app's links and test it there, from: argus browser goto {up} --lease {page.lease_id}"
    seen = events.of_type(conn, PREPASS_PAGE, run_id=run.run_id, page_id=page.page_id)
    last = seen[-1].payload if seen else {}
    found = [f"- {f}" for f in hits] if isinstance(hits := last.get("found"), list) else []
    lines = [
        f"Explorer brief: run {run.run_id} ({run.mode.value}, {run.budget.value}), page {page.route}"
        f" (page {page.page_id}){f', criterion step {page.step}' * bool(page.step)}, lease {page.lease_id},"
        f" pre-pass {page.prepass.value if page.prepass else 'none'}",
        *(_criterion(conn, page) if page.step else []),
        *_last_try(conn, page),
        f"No path to open: no value for {names} was learned (a visited URL, a link, the ticket); {start}"
        if unset
        else f"Open it: argus browser goto {path} --lease {page.lease_id}",
        *([] if unset else [f"If the goto fails or the page reads as not found, {start}"]),
        "Record --blocked only when that fails too, with --reason naming the step that failed.",
        f"Record: argus run record-page --lease {page.lease_id} --done | --blocked, resolving obligations by id;"
        ' --verified <ids> takes --checked "<what you asserted, naming the content or interaction>"'
        + '; a criterion also takes --data <AC>=<item> --found-by <AC>="<how>", or --no-preconditions <AC>'
        * (not page.step and any(o.kind is ObligationKind.ACCEPTANCE_CRITERION for o in obligations)),
        f"Ticket {run.ticket_key or '-'}, persona {run.persona}, tenant {run.tenant or '-'}, build {run.build or '-'}",
        *([f"Pre-pass error: {last['error']}"] if last.get("error") else []),
        *([f"Pre-pass found ({last.get('hits')}):", *found] if found else []),
        "Open acceptance criteria:" if ac_only else "Open obligations:",
        *(f"- #{o.obligation_id} {o.kind.value} {o.ref}: {o.text}" for o in obligations),
    ]
    known = bugs.for_pages(conn, [page.page_id], statuses=_KNOWN)
    answered = decisions.answered_for(conn, ticket_key=run.ticket_key, page_id=page.page_id, tenant=run.tenant)
    answers: dict[str, set[str | None]] = {}
    for d in answered:
        answers.setdefault(d.question, set()).add(d.answer)
    if any(len(values) > 1 for values in answers.values()):
        lines.append("Decisions conflict. Ask a human to interpret them.")
    macro = navigation.macro_for_page(conn, page.page_id)
    intents = [loc.intent for loc in navigation.locators_for_page(conn, page.page_id)]
    more = [  # what a brief over its cap leaves out, last first; nothing above is left out as a section
        (
            "known bugs",
            ["Known bugs here (do not report again):", *(f"- {b.bug_id} {b.status.value}: {b.title}" for b in known)]
            if known
            else [],
        ),
        (
            "decisions",
            [
                "Decisions:",
                *(
                    f"- [ticket={d.ticket_key or '-'} page={d.page_id or '-'} tenant={d.tenant or '-'}] "
                    f"{d.question} -> {d.answer}"
                    for d in answered
                ),
            ]
            if answered
            else [],
        ),
        ("the macro", [f"Macro to reach the page: {macro.name}"] if macro else []),
        ("failed calls", [] if lean else _trace_lines(conn, run, page, service_label, grafana)),
        ("cached intents", ["Cached intents: " + "; ".join(intents)] if intents else []),
    ]
    parts = [(name, body) for name, body in more if body]
    room = cap - _FENCE_TOKENS - _NOTE_TOKENS
    left: list[str] = []
    while parts and est_tokens("\n".join([*lines, *(x for _, body in parts for x in body)])) > room:
        left.insert(0, parts.pop()[0])
    if est_tokens("\n".join(lines)) > room:
        left.append(f"some open obligations (`argus run status {run.run_id}` lists them all)")
    lines[1:1] = [f"[left out to fit the brief: {', '.join(left)}]"] if left else []
    text = for_model("\n".join([*lines, *(x for _, body in parts for x in body)]), cap - _FENCE_TOKENS)
    events.record_tokens(conn, TokenKind.BRIEF, est_tokens(text), run_id=run.run_id, page_id=page.page_id)
    return text
