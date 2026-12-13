"""Explorer leases on the run-page queue (spec 6.6). Each command is one BEGIN IMMEDIATE: a claim first
re-queues expired leases in every Run, then honours max_explorers (global) and lean's one explorer per Run,
takes T8 on the Run's first claim, and claims the highest-priority QUEUED page. A page claimed twice without a
result is BLOCKED; its obligations stay OPEN for the close Gate. A VERIFIED that does not stand, with tries left,
sends the step back to QUEUED with its obligations OPEN."""

import re
import sqlite3
import statistics
from collections.abc import Collection, Iterable, Mapping
from typing import Literal
from urllib.parse import urlsplit

import msgspec

from argus.core.config import GrafanaConfig, GrafanaTools
from argus.core.enums import (
    BudgetMode,
    BugStatus,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PrepassResult,
    RunStatus,
    TokenKind,
)
from argus.core.models import (
    BugObservation,
    Event,
    JsonValue,
    Obligation,
    RouteParams,
    RunPage,
    RunRecord,
    Struct,
    encode_json,
    matches_assertion,
    missing_settings,
    ticket_result,
)
from argus.core.observability import bind_loki, logs_for_trace, rfc3339
from argus.core.sanitize import MASK, est_tokens, fence, for_model, mask
from argus.engine import decisions, fsm, hydrator, obligations, triage
from argus.engine.ports import (
    BROWSER_EVIDENCE,
    BROWSER_STEP,
    EXPECT_OP,
    NET_TRACE,
    PAGE_RECORDED,
    PREPASS_PAGE,
    CodeFacts,
    ac_macro_name,
)
from argus.store import bugs, db, events, navigation, observed, pages, research, route_values, run_pages, runs
from argus.store import grafana as store_grafana
from argus.store.db import now_ms

C = PageQueueStatus.CLEARED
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
    open_check: bool  # the Page step still owes a check
    navigation: bool  # the page has cached locators or a macro


def decide(budget: BudgetMode, rows: Iterable[PageRow]) -> dict[int, PageQueueStatus]:
    """Every budget explores open checks. Standard adds suspect or unfamiliar pages, deep adds every page."""
    return {
        r.page_id: Q
        if r.open_check
        or budget is BudgetMode.DEEP
        or (budget is BudgetMode.STANDARD and (not r.navigation or r.prepass is not PrepassResult.CLEAN))
        else C
        for r in rows
    }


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
    queued = run_pages.for_run(conn, run_id, status=Q)
    opened = obligations.by_step(conn, run_id, status=ObligationStatus.OPEN)
    rows = [
        PageRow(
            page_id=p.page_id,
            prepass=p.prepass,
            open_check=(p.page_id, "") in opened,
            navigation=navigation.has_navigation(conn, p.page_id),
        )
        for p in queued
        if not p.step
    ]
    decided = decide(run.budget, rows)
    run_pages.set_status_many(conn, run_id, decided)
    for p in (p for p in queued if p.step):  # every budget explores an open criterion's step, and only that
        run_pages.set_status_many(conn, run_id, {p.page_id: Q if (p.page_id, p.step) in opened else C}, step=p.step)
    cleared = [page_id for page_id, s in decided.items() if s is C]
    if cleared:
        value = _saved_value(conn)
        for page_id in cleared:
            events.record_tokens(conn, TokenKind.PREPASS_SAVED, value, run_id=run_id, page_id=page_id)
    return decided


def _criterion(conn: sqlite3.Connection, page: RunPage) -> list[str]:
    """A criterion step's goal, its preconditions and its target, and how to work towards them."""
    ob = next(iter(obligations.by_step(conn, page.run_id).get((page.page_id, page.step), [])), None)
    goal, why = (ob.text, ob.hint) if ob else (page.step or "", None)
    key = research.key(conn, page.run_id, page.step, goal)
    stated = "; ".join(hydrator.preconditions(goal))
    pre = stated or "none stated: read them from the goal"
    seen = "; ".join(observed.candidates(conn, stated or goal, run_id=page.run_id))[:CANDIDATES_CAP]
    return [
        f"Target: {page.route}",
        *(f"Required {k}={v}" for k, v in research.binding(conn, page.run_id, page.step).items()),
        f'Finish with a scoped wait and --assert-text {page.step}="<exact visible result>".',
        f"Goal: {goal[:350]}",
        "Try ticket examples first. Follow source filters, related records, pagination and virtual rows."
        " Wait within the matching record.",
        *(f"Setting: {k}" for k in sorted(research.settings(conn, key, route=page.route))),
        *(
            [
                'Wait for each scoped setting first. Give --rule "name=value | name=value" '
                "and --expected with the exact result, or --missing <piece>."
            ]
            if research.needs_live(conn, key)
            else []
        ),
        f"Preconditions (as read from the text): {pre[:220]}",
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
        "You may take several steps to set up the preconditions (find the data the goal needs through the app's lists"
        " and filters); finish on the target page; record what you used: --data"
        f' {page.step}=<item id or path> --found-by {page.step}="/list | value", or --no-preconditions'
        f" {page.step} only with source proof it needs no record, or --no-match {page.step} when nothing matched.",
    ]


def step_results(conn: sqlite3.Connection, run_id: str, page_id: int | None = None) -> dict[tuple[int, str], Event]:
    """Last attempt per step. Legacy recordings predate criterion steps."""
    latest: dict[tuple[int, str], Event] = {}
    for kind in (PAGE_RECORDED, EXPIRED, RELEASED):
        for e in events.of_type(conn, kind, run_id=run_id, page_id=page_id):
            if e.page_id is None or (kind != PAGE_RECORDED and "step" not in e.payload):
                continue
            key = e.page_id, str(e.payload.get("step", ""))
            if key not in latest or latest[key].seq < e.seq:
                latest[key] = e
    return latest


def blocked_reason(event: Event | None) -> str:
    if event and event.payload.get("to") == "BLOCKED":
        return "Lease expired on last attempt" if event.event_type == EXPIRED else "Lease released on last attempt"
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
    ':name' parts that have no value), open obligations, known bugs, answered Decisions, cached intents and macro, the
    page's trace ids with log-query arguments (standard and deep), and how to record the result. Masked, capped at
    `cap` tokens and fenced; records a 'brief' token row inside the caller's write."""
    lean = run.budget is BudgetMode.LEAN
    owed_rows = obligations.by_step(conn, page.run_id, status=ObligationStatus.OPEN).get((page.page_id, page.step), [])
    path, unset = route_values.resolve(
        conn, page.route, route_params or {}, run.run_id, research.binding(conn, page.run_id, page.step)
    )
    target = page.step.startswith("target:")
    if target:
        path, unset = page.step[7:].partition("#")[0], ()
    if not unset and not route_values.direct(conn, path, run.run_id, route_params):
        unset = ("current route declaration or confirmed parameters",)
    names, up = ", ".join(f":{n}" for n in unset), route_values.above(conn, page.route) or "/"
    start = f"reach it through the app's links and test it there, from: argus browser goto {up} --lease {page.lease_id}"
    if (serving := research.serving(conn, page.route)) and serving.mode in ("popup", "overlay", "frame"):
        start = f"Open the {serving.mode} through {serving.entry}. Never open the target directly."
    if "browser goto" in start:
        start += " --lookup" * bool(page.step)
    seen = events.of_type(conn, PREPASS_PAGE, run_id=run.run_id, page_id=page.page_id)
    last = seen[-1].payload if seen else {}
    found = [f"- {f}" for f in hits] if isinstance(hits := last.get("found"), list) else []
    label = f", {page.step}" if target else f", criterion step {page.step}" * bool(page.step)
    lines = [
        f"Explorer brief: run {run.run_id} ({run.mode.value}, {run.budget.value}), page {page.route}"
        f" (page {page.page_id}){label}, lease {page.lease_id},"
        f" pre-pass {page.prepass.value if page.prepass else 'none'}",
        *(f"Required #{o.obligation_id} {o.ref}" for o in owed_rows if page.step),
        *_last_try(conn, page),
        f"No path to open: no value for {names} was learned (a visited URL, a link, the ticket); {start}"
        if unset
        else f"Open it: argus browser goto {path} --lease {page.lease_id}" + " --lookup" * bool(page.step),
        *([] if unset else [f"If the goto fails or the page reads as not found, {start}"]),
        "Record --blocked only when that fails too, with --reason naming the step that failed.",
        f"Record: argus run record-page --lease {page.lease_id} --done | --blocked, resolving obligations by id;"
        ' use browser wait "<text>" --scope <ref>, then --verified <ids> --checked "<check>" --expected "<text>"'
        + '; a criterion also takes --data <AC>=<item> --found-by <AC>="<how>", or --no-preconditions <AC>'
        * (not page.step and any(o.kind is ObligationKind.ACCEPTANCE_CRITERION for o in owed_rows)),
        *(_criterion(conn, page) if page.step and not target else []),
        f"Ticket {run.ticket_key or '-'}, requested tenant {run.tenant or '-'}, build {run.build or '-'}",
        *([f"Pre-pass error: {last['error']}"] if last.get("error") else []),
        *([f"Pre-pass found ({last.get('hits')}):", *found] if found else []),
        "Open obligations:",
        *(f"- #{o.obligation_id} {o.kind.value} {o.ref}: {o.text}" for o in owed_rows),
    ]
    known = bugs.for_pages(conn, [page.page_id], statuses=_KNOWN)
    answered = decisions.answered_for(conn, ticket_key=run.ticket_key, page_id=page.page_id, tenant=run.tenant)
    answers: dict[str, set[str | None]] = {}
    for d in answered:
        answers.setdefault(d.question, set()).add(d.answer)
    if any(len(values) > 1 for values in answers.values()):
        lines.append("Decisions conflict. Ask a human to interpret them.")
    macro = navigation.macro_for_page(conn, page.page_id, run_id=page.run_id)
    intents = [loc.intent for loc in navigation.locators_for_page(conn, page.page_id, page.run_id)]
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
        (
            "research",
            research.notes(conn, research.key(conn, page.run_id, page.step, owed_rows[0].text))
            if page.step and not target and owed_rows
            else [],
        ),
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


def check_evidence(conn: sqlite3.Connection, run_id: str, *, rows: tuple[Obligation, ...]) -> dict[int, str]:
    """Use the recorded observation, never the Explorer's description as the observed result."""
    acs = {o.ref: o.obligation_id for o in rows if o.kind is ObligationKind.ACCEPTANCE_CRITERION}
    automatic = {o.obligation_id for o in rows if o.resolved_by == "prepass"}
    said = {
        int(i): [f"expected: {text}", f"observed: {text}", f"Pre-pass replay {e.seq}"]
        for e in events.of_type(conn, PREPASS_PAGE, run_id=run_id)
        for i, text in _notes(e.payload, "checks")
        if int(i) in automatic
    }
    for p in (e.payload for e in events.of_type(conn, RECORDED, run_id=run_id)):
        resolved = {int(i) for i, _ in _notes(p, "resolved")} - automatic
        new = [(int(i), f"checked: {c}") for i, c in _notes(p, "checked")]
        new += [
            (acs[r], f"data: {d.get('item')}, found by {d.get('found_by')}")
            for r, d in _notes(p, "data")
            if r in acs and isinstance(d, dict)
        ]
        for field in ("assertions", "filters", "searches"):
            new.extend((acs[r], f"{field}: {value}") for r, value in _notes(p, field) if r in acs and value)
        new += [
            (i, f"{field.replace('_', ' ')}: {p[field]}")
            for field in ("rule", "expected", "observed", "browser_step", "result_cas")
            if p.get(field)
            for i in resolved
        ]
        new += [(acs[r], "no record requested") for r, _ in _notes(p, "no_preconditions") if r in acs]
        said |= {
            i: [n for j, n in new if j == i]
            for i, _ in new
            if i in resolved or ("resolved" not in p and i not in automatic)
        }
    return {i: mask("; ".join(n)) for i, n in said.items()}


def _notes(payload: Mapping[str, JsonValue], key: str = "unverified") -> list[tuple[str, JsonValue]]:
    """A payload's dict as (key, value) pairs, or its list as (item, None) pairs."""
    notes = payload.get(key)
    listed = notes if isinstance(notes, list) else []
    return list(notes.items()) if isinstance(notes, dict) else [(str(n), None) for n in listed]


LEASE_TTL_MS = run_pages.LEASE_TTL_MS
MAX_EXPLORERS = fsm.MAX_EXPLORERS
MAX_ATTEMPTS = 2  # claims without a result before a page is BLOCKED
CLAIMED, EXPIRED, RECORDED, RELEASED = "lease.claimed", "lease.expired", PAGE_RECORDED, fsm.RELEASED_EVENT
_CLAIMABLE = (RunStatus.DISPATCHED, RunStatus.EXPLORING)

Q, BLOCKED = PageQueueStatus.QUEUED, PageQueueStatus.BLOCKED
EVIDENCE_CHARS = 300
# where the lease's browser session is: (the stored page or None off the map, its URL path)
Reached = tuple[int | None, str]
Resolutions = obligations.Said  # obligation id -> (VERIFIED | FAILED, bug id, evidence CAS hash)


class Claim(Struct, frozen=True):
    lease_id: str
    page_id: int
    route: str
    expires_ms: int
    brief: str


class Finding(Struct, frozen=True):
    """A failed check an explorer records with its page. Pass `facts=` to record_page to compute own_change from the
    Code map before the write, or set own_change directly in tests; expect_text is what bug reverify waits for;
    trace_id is the failed call's trace, which the pre-close sweep then looks up in the backend logs."""

    obs: BugObservation
    own_change: bool | None = None
    expect_text: str = ""
    trace_id: str | None = None


class Recorded(Struct, frozen=True):
    page: RunPage
    bug_id: str | None  # the finding's bug, which each FAILED resolution without a bug of its own takes
    ac_macros: dict[str, str | None]  # Macro name to optional final assertion
    own_change: bool | None = None  # whether the finding's bug was placed on the ticket's own change
    # obligation id -> why it was recorded UNVERIFIED: a VERIFIED that did not stand, or a criterion with no match
    downgraded: dict[int, str] = msgspec.field(default_factory=dict)
    # obligation id -> why a VERIFIED did not stand while the step had tries left: left OPEN, the step QUEUED again
    retried: dict[int, str] = msgspec.field(default_factory=dict)


class StaleLease(Exception):
    """The lease expired, was released or finished, or never existed: its holder may not record a result."""


def _explorer(lease_id: str) -> str:
    return f"explorer:{lease_id}"


def _block(conn: sqlite3.Connection, p: RunPage, now: int) -> None:
    """A step out of attempts is BLOCKED; a page step's clean pre-pass load no longer stands for the page."""
    run_pages.set_status_many(conn, p.run_id, {p.page_id: BLOCKED}, step=p.step)
    obligations.step_blocked(conn, p, now=now)


def _expire(conn: sqlite3.Connection, now: int) -> None:
    """Re-queue every expired lease; a page out of attempts is BLOCKED instead (and the obligation its pre-pass
    verified is owed again, as wherever a page ends BLOCKED). Logs lease.expired for each, then
    advances each Run that lost a lease: a BLOCKED last page may end its exploring (T10)."""
    expired = run_pages.expire(conn, now)
    for p in expired:
        to = BLOCKED if p.attempts >= MAX_ATTEMPTS else Q
        if to is BLOCKED:
            _block(conn, p, now)
        payload: dict[str, JsonValue] = {"step": p.step, "lease_id": p.lease_id, "attempts": p.attempts, "to": to.value}
        events.append(conn, p.run_id, "daemon", EXPIRED, payload, page_id=p.page_id, ts_ms=now)
    for run_id in dict.fromkeys(p.run_id for p in expired):
        fsm.advance(conn, run_id)


def claim(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    max_explorers: int = MAX_EXPLORERS,
    now: int | None = None,
    ttl_ms: int = LEASE_TTL_MS,
    service_label: str | None = None,
    grafana: GrafanaConfig | None = None,
    route_params: RouteParams | None = None,
) -> Claim | None:
    """Claim the Run's highest-priority QUEUED page and return the lease with its brief. None when the Run is
    not dispatched, nothing is QUEUED, max_explorers leases are live across all Runs, or a lean Run already
    holds one. Raises LookupError for an unknown Run."""
    with db.write(conn):
        now = now or now_ms()
        _expire(conn, now)
        run = runs.get(conn, run_id)
        if run is None:
            raise LookupError(f"no run {run_id}")
        if research.issue(conn, run_id) or run.status not in _CLAIMABLE:
            return None
        if run_pages.limiting_lease(conn, run.run_id, now, max_explorers, one_per_run=run.budget is BudgetMode.LEAN):
            return None
        if run.status is RunStatus.DISPATCHED:
            if not run_pages.for_run(conn, run_id, status=Q):
                return None
            run = fsm.transition(conn, run_id, RunStatus.EXPLORING, actor="coordinator", ts_ms=now)
        page = run_pages.claim_next(conn, run_id, now=now, ttl_ms=ttl_ms)
        if page is None or page.lease_id is None or page.lease_expires_ms is None:
            return None
        if (
            page.step
            or conn.execute(
                "SELECT 1 FROM lookup_pages WHERE run_id=? AND page_id=? AND step=?", (run_id, page.page_id, page.step)
            ).fetchone()
        ):
            conn.execute("INSERT INTO lookup_leases(lease_id) VALUES(?)", (page.lease_id,))
        payload: dict[str, JsonValue] = {
            "lease_id": page.lease_id,
            "attempts": page.attempts,
            "expires_ms": page.lease_expires_ms,
        }
        events.append(conn, run_id, "coordinator", CLAIMED, payload, page_id=page.page_id, ts_ms=now)
        text = brief(
            conn,
            run,
            page,
            cap=BRIEF_CAP[run.budget],
            service_label=service_label,
            grafana=grafana,
            route_params=route_params,
        )
        return Claim(
            lease_id=page.lease_id, page_id=page.page_id, route=page.route, expires_ms=page.lease_expires_ms, brief=text
        )


def brief_again(
    conn: sqlite3.Connection,
    lease_id: str,
    *,
    service_label: str | None = None,
    grafana: GrafanaConfig | None = None,
    route_params: RouteParams | None = None,
    now: int | None = None,
) -> str:
    """A live lease's brief, built again from the store as it is now (so it shows route values set since the
    claim): nobody has to release a lease, and spend a try, to read its brief twice. StaleLease when not live."""
    with db.write(conn):  # the brief books its tokens
        page = run_pages.live_lease(conn, lease_id, now or now_ms())
        run = runs.get(conn, page.run_id) if page else None
        if page is None or run is None:
            raise StaleLease(f"lease {lease_id} is not live")
        cap = BRIEF_CAP[run.budget]
        return brief(conn, run, page, cap=cap, service_label=service_label, grafana=grafana, route_params=route_params)


def release(conn: sqlite3.Connection, lease_id: str, *, reason: str, now: int | None = None) -> RunPage | None:
    """Give a lease back without a result (the SubagentStop hook): the page returns to QUEUED, or is BLOCKED when
    it has been claimed MAX_ATTEMPTS times, then the Run advances (T10 when that was its last page). Returns the
    updated page; None when the lease is not held."""
    with db.write(conn):
        now = now or now_ms()
        page = run_pages.release(conn, lease_id)
        if page is None:
            return None
        to = BLOCKED if page.attempts >= MAX_ATTEMPTS else Q
        if to is BLOCKED:
            _block(conn, page, now)
        payload: dict[str, JsonValue] = {
            "lease_id": lease_id,
            "step": page.step,
            "attempts": page.attempts,
            "to": to.value,
            "reason": reason,
        }
        events.append(conn, page.run_id, _explorer(lease_id), RELEASED, payload, page_id=page.page_id, ts_ms=now)
        fsm.advance(conn, page.run_id)
        return msgspec.structs.replace(page, status=to)


def _doubt(conn: sqlite3.Connection, page: RunPage, steps: list[Event], reached: Reached | None, checked: str) -> str:
    """Why a VERIFIED from this lease does not stand ('' when it does): the browser did not end on the leased page
    (`reached`; with no session, the page of the lease's last step), it took no step that checks anything, or the
    explorer did not say what it checked."""
    pid, path = reached or (steps[-1].page_id if steps else None, "")
    if pid != page.page_id:
        where = (pages.route(conn, pid) if pid else None) or (f"{path} (not a mapped page)" if path else "no page")
        return f"reached {where}, leased {page.route}"
    if (
        page.step.startswith("target:")
        and ((steps and steps[-1].payload.get("frame")) or path) != page.step[7:].partition("#")[0]
    ):
        return "wrong requested record or path"
    if not checked.strip():
        return "no check recorded (--checked)"
    if not steps or steps[-1].page_id != pid or steps[-1].payload.get("op") != "wait":
        return "missing final browser text wait on the leased page"
    if steps[-1].payload.get("session") and not (reached and steps[-1].payload.get("asserted")):
        return "browser session did not confirm the final text"
    return ""


def _qualified(steps: list[Event], claim: str, goal: str, item: str) -> bool:
    source, _, value = map(str.strip, claim.partition("|"))
    pre = hydrator.preconditions(goal)
    if not value or not source or MASK in claim or mask(claim) != claim or len(pre) > 1:
        return False
    if pre and not re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", pre[0], re.I):
        return False
    record = research.scope(item)
    traits = steps[-1].payload.get("traits") if steps else None
    matched = value == item.split("/")[-1] or (
        isinstance(traits, list) and research.scope(source.rstrip("/").split("/")[-1] + "=" + value) in traits
    )
    for step in reversed(steps[:-1]):
        p = step.payload
        if not p.get("target"):
            continue
        if p.get("op") == "wait" and p.get("records") == [record] and p.get("frame") == source:
            matched |= str(p.get("value")).split(": ")[-1] == value
        if p.get("op") in ("select", "fill") and p.get("frame") == source:
            return p.get("value") == value and matched
    return False


def _empty_search(steps: list[Event], search: str, goal: str) -> bool:
    """Require a filter on the named list and an explicit empty result after it."""
    source, _, value = map(str.strip, search.partition("|"))
    final = steps[-1].payload
    if not (
        source
        and value
        and (
            not (pre := hydrator.preconditions(goal))
            or re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", " ".join(pre), re.I)
        )
        and final.get("target")
        and final.get("op") == "wait"
        and final.get("frame") == source
        and steps[-1].page_id
        and re.fullmatch(
            r"(?i)(?:no (?:matching )?(?:results|items|records|matches)(?: found)?|"
            r"0 (?:results|items|records|of 0))\.?",
            str(final.get("value")),
        )
    ):
        return False
    for step in reversed(steps[:-1]):
        p = step.payload
        if (
            p.get("frame") != source
            or step.page_id != steps[-1].page_id
            or p.get("op") == "goto"
            or re.search(r"(?i)\b(?:\d+ of [1-9]\d*|next page|load more|page \d+)\b", str(p.get("value")))
        ):
            return False
        if p.get("op") != "wait":
            return (
                p.get("op") in ("fill", "select")
                and bool(p.get("target"))
                and p.get("value") == value
                and MASK not in value
                and mask(value) == value
            )
    return False


def _acs(owed: Iterable[Obligation], refs: Iterable[str]) -> None:
    """ValueError for an AC id that is not a criterion of the step."""
    acs = [o.ref for o in owed if o.kind is ObligationKind.ACCEPTANCE_CRITERION]
    if bad := sorted(set(refs) - set(acs)):
        raise ValueError(f"{bad[0]} is not a criterion of this step; it owes {', '.join(acs) or 'none'}")


def corrected(lease: str, ref: str, oid: str) -> str:
    return (
        f'\nargus run record-page --lease {lease} --done --verified {oid} --checked "<what you asserted>"'
        f' --data {ref}="<item id or path>" --found-by {ref}="<source | filter>"'
        f' --rule "<name>=<value>" --expected "<result>" --assert-text {ref}="<result>"'
        f'\nOr argus run record-page --lease {lease} --done --missing "<exact piece>"'
    )


def _need_data(
    lease: str,
    mine: Mapping[int, Obligation],
    res: Resolutions,
    data: Mapping[str, tuple[str, str]],
    bare: Collection[str],
) -> None:
    """Require a data choice. Source and browser evidence are checked separately."""
    for o in (o for o in mine.values() if o.kind is ObligationKind.ACCEPTANCE_CRITERION):
        pre, verified = "; ".join(hydrator.preconditions(o.text)), res.get(o.obligation_id, (None,))[0]
        if pre and o.ref in bare:
            raise ValueError(
                f"{o.ref} has preconditions ({pre}): not --no-preconditions; give --data {o.ref}=<item>"
                + corrected(lease, o.ref, str(o.obligation_id))
            )
        if verified is ObligationStatus.VERIFIED and o.ref not in bare and not all(data.get(o.ref, ("", ""))):
            raise ValueError(
                f"{o.ref}{f' has preconditions ({pre})' if pre else ''}: give --data {o.ref}=<item id or path> and"
                f' --found-by {o.ref}="/list | value"'
                + f", or --no-preconditions {o.ref} when it needs no particular data" * (not pre)
                + f", or --no-match {o.ref} when nothing matched"
                + corrected(lease, o.ref, str(o.obligation_id))
            )


def _last_evidence(conn: sqlite3.Connection, run_id: str, lease_id: str) -> str | None:
    """The lease's most recent Evidence (a screenshot, a Monitor hit's flush): the one hash its Sighting holds."""
    for e in reversed(events.of_type(conn, BROWSER_EVIDENCE, run_id=run_id)):
        if e.payload.get("lease_id") == lease_id and isinstance(kept := e.payload.get("cas"), list) and kept:
            return str(kept[-1])
    return None


def record_page(
    conn: sqlite3.Connection,
    lease_id: str,
    *,
    outcome: Literal["done", "blocked"],
    resolutions: Resolutions,
    finding: Finding | None = None,
    facts: CodeFacts | None = None,
    result_cas: str | None = None,
    reason: str = "",
    checked: str = "",
    reached: Reached | None = None,
    data: Mapping[str, tuple[str, str]] | None = None,
    no_match: Collection[str] = (),
    rule: str = "",
    expected: str = "",
    gap: str = "",
    searches: Mapping[str, str] | None = None,
    no_preconditions: Collection[str] = (),
    assertions: Mapping[str, str] | None = None,
    now: int | None = None,
) -> Recorded:
    """An explorer's result, in one write: when `facts` is given, computes the finding's own_change from the Code map
    before opening the write; then files the finding, resolves the leased page's obligations, finishes the page DONE
    or BLOCKED, logs page.recorded, and advances the FSM. A VERIFIED stands only when the browser ended on the leased
    page with a successful text assertion and a description. Missing evidence ends UNVERIFIED or,
    on a done step with tries left, left OPEN while the step goes back to QUEUED and its next brief gives the why.
    A criterion is verified only with the `data` used ({AC id: (item, how it was found)}), which is stored and its
    path learned as a `discovered` route value, or when the source and observed inputs establish that the
    result needs no record. A `no_match` criterion is UNVERIFIED."""
    own, via = (finding.own_change if finding is not None else None), None
    if finding is not None:
        live = run_pages.live_lease(conn, lease_id, now or now_ms())
        if live is None:
            raise StaleLease(f"lease {lease_id} is not live")
        if not finding.obs.route_pattern:
            finding = msgspec.structs.replace(
                finding, obs=msgspec.structs.replace(finding.obs, route_pattern=live.route)
            )
        if facts is not None:
            own, via = triage.own_change(conn, live.run_id, live.page_id, finding.obs, facts)
    with db.write(conn):
        now = now or now_ms()
        page = run_pages.live_lease(conn, lease_id, now)
        if page is None:
            raise StaleLease(f"lease {lease_id} is not live")
        mine = {o.obligation_id: o for o in obligations.by_step(conn, page.run_id).get((page.page_id, page.step), [])}
        if bad := sorted(set(resolutions) - set(mine)):
            raise ValueError(f"{bad[0]} is not an obligation of {page.run_id} on page {page.route}")
        found, actor = None, _explorer(lease_id)
        steps = [
            e for e in events.of_type(conn, BROWSER_STEP, run_id=page.run_id) if e.payload.get("lease_id") == lease_id
        ]
        if steps and (session := steps[-1].payload.get("session")):
            steps = [e for e in steps if e.payload.get("session") == session]
        doubt, data = _doubt(conn, page, steps, reached, checked), data or {}
        missing = {
            i: mask(gap.strip()[:EVIDENCE_CHARS]) or "no result recorded for this check"
            for i, o in mine.items()
            if outcome == "done"
            and i not in resolutions
            and o.ref not in no_match
            and o.status is ObligationStatus.OPEN
            and not o.hint
            and o.kind in (ObligationKind.IMPACTED_PAGE, ObligationKind.ACCEPTANCE_CRITERION)
        }
        lookup = conn.execute("SELECT failure,scope FROM lookup_leases WHERE lease_id=?", (lease_id,)).fetchone()
        if (no_match or resolutions) and (
            research.issue(conn, page.run_id)
            or (
                lookup and (lookup[0] or (lookup[1] and (not reached or lookup[1] != research.live(conn, page.run_id))))
            )
        ):
            raise ValueError(
                f"Incomplete lookup ({(lookup and lookup[0]) or 'agency or Build changed'}). "
                f'argus run record-page --lease {lease_id} --done --missing "<exact piece>"'
            )
        final = steps[-1] if steps else None
        last = final.payload if final else {}
        _acs(mine.values(), [*no_match, *data, *no_preconditions])
        for i, o in mine.items():
            if o.kind is not ObligationKind.ACCEPTANCE_CRITERION:
                if (
                    resolutions.get(i, (None,))[0] is ObligationStatus.VERIFIED
                    and not doubt
                    and not (
                        last.get("target")
                        and matches_assertion(expected, last.get("op"), last.get("value"))
                        and route_values.on_screen(
                            conn,
                            page.route,
                            page.run_id,
                            o.ref,
                            page.route if last.get("redirect") else str(last.get("frame") or ""),
                            str(last.get("mode") or "shell"),
                        )
                    )
                ):
                    missing[i] = "missing scoped browser wait matching --expected on the leased page"
                continue
            key = research.key(conn, page.run_id, o.ref, o.text)
            if (
                (o.ref in no_match or i in resolutions)
                and not (
                    final
                    and isinstance(active := final.payload.get("live"), list)
                    and o.ref in data
                    and research.scope(data[o.ref][0]) in active
                )
                and research.requires_updates(conn, key)
            ):
                raise ValueError(
                    f'No live update observed. argus run record-page --lease {lease_id} --done --missing "live updates"'
                )
            if o.ref in no_match and not (steps and _empty_search(steps, (searches or {}).get(o.ref, ""), o.text)):
                raise ValueError(
                    f"No search recorded with a matching filter and scoped empty result. "
                    f'argus run record-page --lease {lease_id} --done --missing "complete search"'
                )
            if o.ref in no_match or i not in resolutions or o.hint:
                continue
            why = ""
            if o.ref in no_preconditions and any(k == "data" for k, _, _ in research.facts(conn, key)):
                why = "missing qualifying record and filter"
            assertion = (assertions or {}).get(o.ref)
            if research.facts(conn, key, stale=True):
                why = why or "source changed, trace rule again"
            elif research.needs_live(conn, key):
                if not expected.strip() or (not rule.strip() and research.settings(conn, key, route=page.route)):
                    why = why or (
                        "missing expected result" if rule.strip() else "missing live setting and applicable rule"
                    )
                elif not doubt:
                    _need_data(lease_id, {i: o}, resolutions, data, no_preconditions)
                    why = why or research.prediction(conn, key, page.route, rule, expected, last.get("fields"))
                    why = why or missing_settings(
                        research.settings(conn, key, route=page.route),
                        rule,
                        steps[:-1],
                        research.scope(data[o.ref][0]) if o.ref in data else "",
                        research.settings(conn, key, per_record=True, route=page.route),
                    )
            elif (
                not doubt
                and o.ref in no_preconditions
                and research.needs_live(conn, key, expected or assertion, route=page.route)
            ):
                why = why or "no source proof that a qualifying record is unnecessary"
            elif (
                resolutions.get(i, (None,))[0] is ObligationStatus.VERIFIED
                and assertion
                and final
                and final.payload.get("value") == assertion
                and (not ticket_result(o.text, assertion) or research.needs_live(conn, key, assertion))
            ):
                why = why or "assertion lacks an exact ticket or source result"
            if resolutions[i][0] is ObligationStatus.FAILED and not (
                assertion
                and expected
                and expected != assertion
                and not doubt
                and (o.ref in data or o.ref in no_preconditions)
                and (research.needs_live(conn, key) or ticket_result(o.text, expected))
            ):
                why = why or "missing evidence of a different observed result"
            if why:
                missing[i] = mask(why[:EVIDENCE_CHARS])
        if missing:
            resolutions = {i: v for i, v in resolutions.items() if i not in missing}
            assertions = {r: t for r, t in (assertions or {}).items() if r not in {mine[i].ref for i in missing}}
        _need_data(lease_id, mine, resolutions, data, no_preconditions)
        for i, o in mine.items():
            if (
                o.kind is ObligationKind.ACCEPTANCE_CRITERION
                and resolutions.get(i, (None,))[0] is ObligationStatus.VERIFIED
                and not doubt
                and not o.hint
                and not (assertions or {}).get(o.ref)
            ):
                doubt = "missing final text assertion (--assert-text)"
        confirmed: dict[str, str] = {}
        if assertions and not doubt:
            eligible = {
                o.ref: resolutions[i][0]
                for i, o in mine.items()
                if o.kind is ObligationKind.ACCEPTANCE_CRITERION and i in resolutions
            }
            for ref, text in assertions.items():
                if (
                    ref not in eligible
                    or not final
                    or final.page_id != page.page_id
                    or not matches_assertion(
                        text,
                        final.payload.get("op"),
                        final.payload.get("value"),
                        expected if eligible[ref] is ObligationStatus.VERIFIED else "",
                    )
                ):
                    raise ValueError(
                        f"--assert-text {ref} needs a matching final browser wait and --expected on the leased page. "
                        f'argus browser wait "<expected text>" --scope <ref> --lease {lease_id}'
                    )
                if not route_values.on_screen(
                    conn,
                    page.route,
                    page.run_id,
                    ref,
                    page.route if final.payload.get("redirect") else str(final.payload.get("frame") or ""),
                    str(final.payload.get("mode") or "shell"),
                ):
                    doubt = "assertion is on the wrong screen or has unconfirmed parameters"
                if ref in data:
                    item = data[ref][0]
                    frame = urlsplit(str(final.payload.get("frame") or "")).path
                    records = final.payload.get("records")
                    path = urlsplit(item).path
                    if not (
                        final.payload.get("target") and isinstance(records, list) and research.scope(path) in records
                    ):
                        doubt = "scoped assertion does not identify the qualifying record"
                    elif len(set(map(str, records))) != 1:
                        doubt = "conflicting qualifying record identities"
                    elif not _qualified(
                        steps,
                        data[ref][1],
                        next(o.text for o in mine.values() if o.ref == ref),
                        path,
                    ):
                        doubt = (
                            "qualifying record filter does not establish all prerequisites (--found-by /list | value)"
                        )
                    elif not route_values.matches_record(conn, page.route, frame, path):
                        doubt = "wrong qualifying record on detail page"
                    else:
                        confirmed[ref] = path if path.startswith("/") else frame
        if doubt:
            missing.update(
                {
                    i: doubt
                    for i, v in resolutions.items()
                    if v[0] is ObligationStatus.FAILED
                    and mine[i].kind is ObligationKind.ACCEPTANCE_CRITERION
                    and not mine[i].hint
                }
            )
        if not doubt and not missing:
            for ref, path in confirmed.items():
                route_values.learn(
                    conn, [path], "discovered", detail=f"{ref}: {data[ref][1]}", now=now, run_id=page.run_id
                )
        evidence = _last_evidence(conn, page.run_id, lease_id)
        if finding is not None:
            if finding.expect_text:  # bug reverify replays the lease's steps; the last one waits for this text
                step: dict[str, JsonValue] = {"lease_id": lease_id, "op": EXPECT_OP, "target": ""}
                step["value"] = mask(finding.expect_text)
                events.append(conn, page.run_id, actor, BROWSER_STEP, step, page_id=page.page_id, ts_ms=now)
            found = triage.observe(
                conn,
                page.run_id,
                finding.obs,
                own_change=own,
                via=via,
                page_id=page.page_id,
                trace_id=finding.trace_id,
                evidence_cas=evidence,
                actor=actor,
            )
        tries_left = outcome == "done" and page.attempts < MAX_ATTEMPTS  # a doubted VERIFIED: the step queued again
        said = obligations.explored(
            conn,
            mine.values(),
            resolutions,
            unsound=doubt,
            tries_left=tries_left,
            no_match=no_match,
            missing=missing,
            bug_id=found,
            now=now,
        )
        if said.verified and page.step:
            obligations.satisfy_alternatives(conn, page.run_id)
        done = (
            run_pages.release(conn, lease_id)
            if said.retry
            else run_pages.finish(
                conn, lease_id, BLOCKED if outcome == "blocked" else PageQueueStatus.DONE, result_cas=result_cas
            )
        )
        if done is None:
            raise StaleLease(f"lease {lease_id} is not held")
        if outcome == "blocked":
            obligations.step_blocked(conn, page, now=now)
        provenance = {**{r: h for r, (_, h) in data.items()}, **(searches or {})}
        observed = (
            last.get("value")
            if last.get("op") == "wait"
            and last.get("value") != "idle"
            and (not last.get("session") or (reached and last.get("asserted")))
            else None
        )
        payload: dict[str, JsonValue] = {
            "lease_id": lease_id,
            "step": page.step,
            "outcome": outcome,
            "sources": {r: mask(h.partition("|")[0].strip())[:EVIDENCE_CHARS] for r, h in provenance.items()},
            "filters": {r: mask(h.partition("|")[2].strip())[:EVIDENCE_CHARS] for r, h in provenance.items()},
            "resolved": list(said.resolved),
            "assertions": {r: mask(v[:EVIDENCE_CHARS]) for r, v in (assertions or {}).items()},
            "expected": mask((expected or next(iter((assertions or {}).values()), "unspecified"))[:EVIDENCE_CHARS]),
            "observed": mask(str(observed or "unconfirmed")[:EVIDENCE_CHARS]),
            "browser_step": final.seq if final and observed else None,
            "result_cas": result_cas or evidence,
            "reason": mask(reason[:EVIDENCE_CHARS]),  # for --blocked: the step that failed
            "unverified": {str(i): why for i, why in said.unverified.items()},
            "retry": {str(i): why for i, why in said.retry.items()},
            "data": {
                r: {"item": mask(i[:EVIDENCE_CHARS]), "found_by": mask(h[:EVIDENCE_CHARS])}
                for r, (i, h) in data.items()
            },
            "rule": mask(rule[:EVIDENCE_CHARS]),
            "searches": {r: mask(h[:EVIDENCE_CHARS]) for r, h in (searches or {}).items()},
            "no_preconditions": sorted(no_preconditions),
            "checked": {
                str(i): mask(checked[:EVIDENCE_CHARS])[:EVIDENCE_CHARS]
                for i in said.resolved
                if i in resolutions and i not in said.unverified
            },
        }
        events.append(conn, page.run_id, actor, RECORDED, payload, page_id=page.page_id, ts_ms=now)
        fsm.advance(conn, page.run_id)
        run, ac = runs.get(conn, page.run_id), ObligationKind.ACCEPTANCE_CRITERION
        ticket_key = run.ticket_key if run else None
        verified = [mine[i] for i in said.verified if mine[i].kind is ac]
        macros = {
            ac_macro_name(ticket_key, o.ref, o.text): None if o.ref in data else (assertions or {}).get(o.ref)
            for o in verified
            if ticket_key
        }
        return Recorded(done, found, macros, own_change=own, downgraded=said.unverified, retried=said.retry)
