"""Triage: bug identity and ownership (spec 5.3, 6.5), the two strikes (6.6), the pre-close backend sweep (10) and
the create_bug Draft (7). Nothing here runs acli: publishing is jira.publish, after a human's approval.

Ledger contracts defined here:
- "bug.observed" {bug_id, tier: 0 new | 1 fingerprint | 2 v1 near match, lease_id: str | null,
  own_change: true | false | null (cannot be placed)}. lease_id is taken from an actor 'explorer:<lease_id>'.
- "browser.step" (written by the browser command family) carries {lease_id, op, target, value}: op is a MacroOp
  value ('goto', 'click', ...), target an intent or a route, value never a secret. steps_for reads these.
- "bug.reverified" {bug_id, reproduced: true | false | null}; "sweep.recorded" {outcome, queries, lines, bug_ids}.
- "net.trace" (the pre-pass) carries the trace id in its trace_id column or payload.trace_id, on its page.
"""

import sqlite3
from collections.abc import Sequence
from typing import NamedTuple

from argus.core import observability, sanitize
from argus.core.enums import BugStatus, DraftAction, MacroOp, ObligationKind, ObligationStatus, ResolvedBy, Severity
from argus.core.fingerprint import bug_fingerprint
from argus.core.models import Bug, BugObservation, JsonValue, RunRecord
from argus.core.observability import LogQuery
from argus.engine.ports import BROWSER_STEP, NET_TRACE, CodeFacts
from argus.store import bugs, coverage, decisions, drafts, events, fixtures, pages, run_pages, runs
from argus.store.db import now_ms

BUG_OBSERVED = "bug.observed"
BUG_REVERIFIED = "bug.reverified"
SWEEP_RECORDED = "sweep.recorded"
EXPLORER_ACTOR = "explorer:"
NEAR_MATCH = 0.8  # tier-3 score (half fused rank, half MinHash) a v1 bug needs to be taken as the same bug
NEAR_CANDIDATES = 5
SWEEP_ERROR_CLASS = "BackendLogError"
SYMPTOM_TOKENS = 400
SUMMARY_CHARS = 255
DESCRIPTION_TOKENS = 1_500
_FIELDS = ("severity", "endpoint", "http_status", "error_class", "top_frame", "first_build", "last_build", "bug_id")


def _in_write(conn: sqlite3.Connection, what: str) -> None:
    if not conn.in_transaction:
        raise RuntimeError(f"{what} runs inside the caller's write transaction")


def _run(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    run = runs.get(conn, run_id)
    if run is None:
        raise ValueError(f"no run {run_id}")
    return run


def _bug(conn: sqlite3.Connection, bug_id: str) -> Bug:
    bug = bugs.get(conn, bug_id)
    if bug is None:
        raise ValueError(f"no bug {bug_id}")
    return bug


def unplaced_question(run_id: str, bug_id: str) -> str:
    """The close-Gate question for a bug the code map cannot place. Answering it is a human's call; whoever applies
    the answer sets the sightings' own_change with bugs.set_own_change."""
    return decisions.run_question(run_id, f"The code map cannot place bug {bug_id}: is it the ticket's own change?")


def _sight(
    conn: sqlite3.Connection, run: RunRecord, bug_id: str, strike: int, own: bool, trace: str | None, cas: str | None
) -> None:
    bugs.add_sighting(
        conn,
        bug_id,
        run.run_id,
        strike=strike,
        own_change=own,
        build=run.build,
        tenant=run.tenant,
        trace_id=trace,
        evidence_cas=cas,
    )


def _near_v1(conn: sqlite3.Connection, obs: BugObservation, page_id: int) -> str | None:
    for hit in bugs.search(conn, f"{obs.title}\n{obs.symptom}", limit=NEAR_CANDIDATES):
        if hit.tier < 3 or hit.score < NEAR_MATCH:
            continue
        bug = _bug(conn, hit.bug_id)
        if bug.fingerprint.startswith("v1:") and bug.page_id == page_id:
            return bug.bug_id
    return None


def own_change(
    conn: sqlite3.Connection, run_id: str, page_id: int, obs: BugObservation, facts: CodeFacts
) -> bool | None:
    """Whether the bug is the ticket's own change: the files the code map places it at meet the files the ticket's
    commits touched. None when the map cannot place it; False for an EXPLORE Run, which has no change of its own.
    The code map runs git, so this is asked before the caller's write opens, and its answer passed to observe."""
    if conn.in_transaction:
        raise RuntimeError("own_change asks the code map: call it before the write opens")
    run = _run(conn, run_id)
    if run.ticket_key is None:
        return False
    placed = facts.place(page_id, obs)
    if placed is None:
        return None
    return bool(placed & facts.touched_files(run.ticket_key))


def observe(
    conn: sqlite3.Connection,
    run_id: str,
    obs: BugObservation,
    *,
    own_change: bool | None,
    page_id: int,
    trace_id: str | None = None,
    evidence_cas: str | None = None,
    actor: str,
) -> str:
    """Record one finding of the Run on `page_id`, inside the caller's write; returns its bug id. The bug is the
    page's: its fingerprint takes the page's route, not the one the finding names. Tier 1: the exact fingerprint.
    Tier 2: a near match on an imported 'v1:' bug on the page, which takes the fingerprint. Else a new SUSPECTED bug.
    A FIXED bug is REGRESSED. The sighting (strike = the bug's strikes) is the ticket's own when `own_change` (asked
    before the write) says so; None, an unplaceable bug, asks a blocking run question that holds the close Gate."""
    _in_write(conn, "observe")
    run, route = _run(conn, run_id), pages.route(conn, page_id)
    if route is None:
        raise ValueError(f"no page {page_id}")
    fp = bug_fingerprint(route, obs.http_status, obs.top_frame, obs.error_class)  # the page's, not the finding's
    tier, bug_id = 1, bugs.find_by_fingerprint(conn, fp)
    if bug_id is None:
        tier, bug_id = 2, _near_v1(conn, obs, page_id)
        if bug_id is not None:
            bugs.rebind_fingerprint(conn, bug_id, fp)
    if bug_id is None:
        tier, bug_id = 0, bugs.insert_bug(conn, obs, build=run.build, fingerprint=fp, page_id=page_id)
    else:
        bugs.mark_regressed(conn, bug_id, build=run.build)  # changes nothing unless the bug is FIXED
    _sight(conn, run, bug_id, _bug(conn, bug_id).strikes, bool(own_change), trace_id, evidence_cas)
    if own_change is None:
        decisions.ask(conn, unplaced_question(run_id, bug_id), page_id=page_id, blocking=True)
    lease_id = actor.removeprefix(EXPLORER_ACTOR) if actor.startswith(EXPLORER_ACTOR) else None
    payload: dict[str, JsonValue] = {"bug_id": bug_id, "tier": tier, "lease_id": lease_id, "own_change": own_change}
    events.append(conn, run_id, actor, BUG_OBSERVED, payload, page_id=page_id, trace_id=trace_id)
    return bug_id


def steps_for(conn: sqlite3.Connection, run_id: str, bug_id: str) -> list[dict[str, JsonValue]]:
    """The browser.step payloads a reverify replays: those of the lease of the bug's latest explorer sighting in
    this Run, from that lease's last goto before the sighting up to the sighting. Empty when no explorer saw it or
    the lease never went to a route, so the steps cannot be replayed (the bug stays "to check")."""
    seen = [e for e in events.of_type(conn, BUG_OBSERVED, run_id=run_id) if e.payload.get("bug_id") == bug_id]
    seen = [e for e in seen if e.payload.get("lease_id")]
    if not seen:
        return []
    lease_id, until = seen[-1].payload["lease_id"], seen[-1].seq
    steps = [e.payload for e in events.of_type(conn, BROWSER_STEP, run_id=run_id) if e.seq < until]
    steps = [s for s in steps if s.get("lease_id") == lease_id]
    gotos = [i for i, s in enumerate(steps) if s.get("op") == MacroOp.GOTO.value]
    return steps[gotos[-1] :] if gotos else []


def record_reverify(
    conn: sqlite3.Connection,
    run_id: str,
    bug_id: str,
    reproduced: bool | None,
    *,
    evidence_cas: str | None = None,
    actor: str = "coordinator",
) -> BugStatus:
    """The second-strike attempt, inside the caller's write. True: a SUSPECTED bug becomes CONFIRMED and the Run
    gets a strike-2 sighting with the same own_change. False (it did not fail the same way) or None (the steps
    could not be replayed): it stays as it is, SUSPECTED and reported "to check". Returns the bug's status."""
    _in_write(conn, "record_reverify")
    run, bug = _run(conn, run_id), _bug(conn, bug_id)
    payload: dict[str, JsonValue] = {"bug_id": bug_id, "reproduced": reproduced}
    events.append(conn, run_id, actor, BUG_REVERIFIED, payload, page_id=bug.page_id)
    if reproduced is True:
        bugs.set_status(conn, bug_id, BugStatus.CONFIRMED, frm=(BugStatus.SUSPECTED,))
        own = any(s.own_change for s in bugs.run_sightings(conn, run_id) if s.bug_id == bug_id)
        _sight(conn, run, bug_id, 2, own, None, evidence_cas)
    return _bug(conn, bug_id).status


def sweep_plan(
    conn: sqlite3.Connection, run_id: str, services: list[str], service_label: str, *, now: int | None = None
) -> list[LogQuery]:
    """The pre-close sweep's Loki queries: error lines of the services that name the Run's trace or fixture ids,
    from the pre-pass start (or the Run's creation) to now. Empty when the Run has no ids."""
    run = _run(conn, run_id)
    start = run.prepass_started_ms or run.created_ms
    ids = events.trace_ids(conn, run_id) + fixtures.remote_ids(conn, run_id)  # a torn-down record's id still logs
    return observability.sweep(service_label, services, ids, start, now or now_ms())


class Finding(NamedTuple):
    """A bug the sweep found, with its own_change asked before the write that records it."""

    page_id: int
    obs: BugObservation
    own_change: bool | None
    trace_id: str | None


def _lines(results: Sequence[Sequence[str]] | None) -> list[str] | None:
    return None if results is None else [line for r in results for line in r if line.strip()]


def sweep_findings(
    conn: sqlite3.Connection, run_id: str, results: Sequence[Sequence[str]] | None, *, facts: CodeFacts
) -> list[Finding]:
    """The sweep's error lines as bugs, before the write opens: one per trace id the lines name, on the page of the
    net.trace event carrying it; lines naming none go to the Run's top page. Asks the code map (own_change)."""
    routes = {p.page_id: p.route for p in run_pages.for_run(conn, run_id)}
    traces: dict[str, int] = {}
    for e in events.of_type(conn, NET_TRACE, run_id=run_id):
        tid = e.trace_id or e.payload.get("trace_id")
        if isinstance(tid, str) and e.page_id in routes:
            traces.setdefault(tid, e.page_id)
    groups: dict[str | None, list[str]] = {}
    for line in _lines(results) or []:
        groups.setdefault(next((t for t in traces if t in line), None), []).append(line)
    found: list[Finding] = []
    for tid, group in groups.items():
        page_id = traces[tid] if tid else next(iter(routes), None)
        if page_id is None:
            raise ValueError(f"run {run_id} has no page to file the backend errors on")
        route = routes[page_id]
        obs = BugObservation(
            route_pattern=route,
            title=f"Backend errors logged during the Run on {route}",
            symptom=sanitize.cap(sanitize.mask(sanitize.clean("\n".join(group))), SYMPTOM_TOKENS),
            severity=Severity.HIGH,
            error_class=SWEEP_ERROR_CLASS,
        )
        found.append(Finding(page_id, obs, own_change(conn, run_id, page_id, obs, facts), tid))
    return found


def record_sweep(
    conn: sqlite3.Connection, run_id: str, results: Sequence[Sequence[str]] | None, *, findings: Sequence[Finding]
) -> ObligationStatus:
    """Store the sweep's answer inside the caller's write. `results` holds the lines each sweep_plan query
    returned (an empty list when there were no queries), or None when no Grafana source is configured;
    `findings` is sweep_findings of the same results. No lines: backend_sweep VERIFIED. Any line: FAILED, with
    each finding observed. None: it stays OPEN for the close Gate. Returns the outcome."""
    _in_write(conn, "record_sweep")
    lines = _lines(results)
    if lines and not findings:
        raise ValueError(f"{run_id}: error lines without their findings; ask sweep_findings before the write")
    found: list[str] = []
    if lines is None:
        outcome = ObligationStatus.OPEN
    elif not lines:
        outcome = ObligationStatus.VERIFIED
    else:
        outcome = ObligationStatus.FAILED
        for page_id, obs, own, tid in findings:
            found.append(observe(conn, run_id, obs, own_change=own, page_id=page_id, trace_id=tid, actor="coordinator"))
        found = list(dict.fromkeys(found))
    if outcome is not ObligationStatus.OPEN:
        bug_id = found[0] if found else None
        for ob in coverage.for_run(conn, run_id, status=ObligationStatus.OPEN, kind=ObligationKind.BACKEND_SWEEP):
            coverage.resolve(conn, ob.obligation_id, outcome, ResolvedBy.COORDINATOR, bug_id=bug_id)
    payload: dict[str, JsonValue] = {"outcome": outcome.value, "queries": len(results or ()), "lines": len(lines or ())}
    events.append(conn, run_id, "coordinator", SWEEP_RECORDED, payload | {"bug_ids": list(found)})
    return outcome


def filed(conn: sqlite3.Connection) -> dict[str, Bug]:
    """The FILED bugs, by their Jira key: those `inbox` asks Jira about."""
    found = bugs.for_pages(conn, [p[0] for p in pages.listing(conn)], statuses=[BugStatus.FILED])
    return {b.jira_key: b for b in found if b.jira_key}


def fixed_in_jira(conn: sqlite3.Connection, done_keys: Sequence[str]) -> list[Bug]:
    """v1's rule, inside the caller's write: a FILED bug whose ticket is in Jira's Done status category is FIXED.
    Returns those that changed."""
    _in_write(conn, "fixed_in_jira")
    found = [b for k, b in filed(conn).items() if k in done_keys]
    return [b for b in found if bugs.set_status(conn, b.bug_id, BugStatus.FIXED, frm=[BugStatus.FILED])]


def stage(conn: sqlite3.Connection, bug_id: str, *, project_key: str) -> str:
    """Stage a create_bug Draft for a CONFIRMED or REGRESSED bug and return its id; call inside a write. The text
    is cleaned, masked and capped. Publishing needs the human's approval token (jira.publish); nothing calls acli."""
    bug = _bug(conn, bug_id)
    if bug.status not in (BugStatus.CONFIRMED, BugStatus.REGRESSED):
        raise ValueError(f"only a CONFIRMED or REGRESSED bug is staged for Jira; {bug_id} is {bug.status}")
    found = {f: getattr(bug, f) for f in _FIELDS}
    body = "\n".join([bug.symptom, "", *(f"{k}: {v}" for k, v in found.items() if v not in (None, ""))])
    payload: dict[str, JsonValue] = {
        "projectKey": project_key,
        "type": "Bug",
        "summary": " ".join(sanitize.mask(sanitize.clean(bug.title)).split())[:SUMMARY_CHARS],
        "description": sanitize.cap(sanitize.mask(sanitize.clean(body)), DESCRIPTION_TOKENS),
    }
    return drafts.stage(conn, DraftAction.CREATE_BUG, project_key, payload, bug_id=bug_id).draft_id
