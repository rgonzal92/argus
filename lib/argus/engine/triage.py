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

import json
import re
import sqlite3
from collections.abc import Sequence
from contextlib import nullcontext
from typing import NamedTuple

from argus.core import observability, sanitize
from argus.core.config import GrafanaConfig
from argus.core.enums import BugStatus, DraftAction, MacroOp, ObligationStatus, Severity
from argus.core.fingerprint import bug_fingerprint
from argus.core.models import (
    EXPECT_OP,
    Bug,
    BugObservation,
    Event,
    JsonValue,
    MacroStep,
    ReproPlan,
    RouteParams,
    RunRecord,
    sample_path,
)
from argus.engine import fsm, obligations, sweeps, unverified
from argus.engine.ports import BROWSER_STEP, NET_TRACE, CodeFacts
from argus.engine.ports import BUG_OBSERVED as BUG_OBSERVED
from argus.engine.ports import BUG_REVERIFIED as BUG_REVERIFIED
from argus.engine.ports import SWEEP_RECORDED as SWEEP_RECORDED
from argus.store import bugs, db, decisions, drafts, events, fixtures, grafana, pages, route_values, run_pages, runs

EXPLORER_ACTOR = "explorer:"
NEAR_MATCH = 0.8  # tier-3 score (half fused rank, half MinHash) a v1 bug needs to be taken as the same bug
NEAR_CANDIDATES = 5
SWEEP_ERROR_CLASS = "BackendLogError"
SYMPTOM_TOKENS = 400
SUMMARY_CHARS = 255
DESCRIPTION_TOKENS = 1_500
# A sweep record's exception class and top frame (Java, .NET, JS). shortcut: a Python or Go frame is not read, so
# such a bug is keyed by its class alone; read `File "...", in f` and goroutine frames when those backends are swept.
_EXCEPTION = re.compile(r"\b(?:[A-Za-z_$][\w$]*\.)*[A-Z][\w$]*(?:Exception|Error)\b")
_FRAME = re.compile(r"^\s+at\s+(.+?)(?:\s+in\s+\S+:line\s+\d+)?\s*$", re.M)
_RECORD = frozenset({"level", "msg", "message"})  # a structured log record's fields: never a reply envelope's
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
) -> tuple[bool | None, str | None]:
    """Whether the bug is the ticket's own change (the files the code map places it at meet the files the ticket's
    commits touched), and what placed it. (None, None) when the map cannot place it; (False, None) for an EXPLORE
    Run, which has no change of its own. The code map runs git, so this is asked before the caller's write opens,
    and both parts are passed to observe."""
    if conn.in_transaction:
        raise RuntimeError("own_change asks the code map: call it before the write opens")
    run = _run(conn, run_id)
    if run.ticket_key is None:
        return False, None
    placed = facts.place(page_id, obs)
    if placed is None:
        return None, None
    touched = facts.touched_files(run.ticket_key)
    return (None, None) if touched is None else (bool(placed[0] & touched), placed[1])


def observe(
    conn: sqlite3.Connection,
    run_id: str,
    obs: BugObservation,
    *,
    own_change: bool | None,
    page_id: int,
    via: str | None = None,
    trace_id: str | None = None,
    evidence_cas: str | None = None,
    actor: str,
) -> str:
    """Record one finding of the Run on `page_id`, inside the caller's write; returns its bug id. The bug is the
    page's: its fingerprint takes the page's route, not the one the finding names. Tier 1: the exact fingerprint.
    Tier 2: a near match on an imported 'v1:' bug on the page, which takes the fingerprint. Else a new SUSPECTED bug.
    A FIXED bug is REGRESSED. The sighting (strike = the bug's strikes) is the ticket's own when `own_change` (asked
    before the write) says so, and `via` (from own_change too) is what placed it. None, an unplaceable bug: with
    --review it asks a blocking run question that holds the close Gate; without, it adds an UNVERIFIED `anomaly`
    obligation naming the bug, so the Run ends BLOCKED, never PASSED and never FAILED on a guess."""
    _in_write(conn, "observe")
    run, route = _run(conn, run_id), pages.route(conn, page_id)
    if route is None:
        raise ValueError(f"no page {page_id}")
    fp = bug_fingerprint(route, obs.http_status, obs.top_frame, obs.error_class, title=obs.title, endpoint=obs.endpoint)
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
    if own_change is None and run.review:
        question = f"The code map cannot place bug {bug_id}: is it the ticket's own change?"
        decisions.ask(conn, question, page_id=page_id, blocking=True, run_id=run_id, gate="close", bug_id=bug_id)
    elif own_change is None:  # nobody is asked: the bug is not counted as the ticket's, and the Run cannot pass
        obligations.bug_unplaced(conn, run_id, bug_id, page_id)
    lease_id = actor.removeprefix(EXPLORER_ACTOR) if actor.startswith(EXPLORER_ACTOR) else None
    payload: dict[str, JsonValue] = {"bug_id": bug_id, "tier": tier, "lease_id": lease_id, "own_change": own_change}
    if evidence_cas:
        payload["cas"] = [evidence_cas]
    payload["via"] = via
    events.append(conn, run_id, actor, BUG_OBSERVED, payload, page_id=page_id, trace_id=trace_id)
    return bug_id


_STEP_OPS = frozenset(op.value for op in MacroOp)
SWEEP_ACTOR = "coordinator"  # who the backend sweep's sightings are recorded by: no explorer, and not the pre-pass


def latest_sighting(conn: sqlite3.Connection, bug_id: str, *, run_id: str | None = None) -> Event | None:
    """The latest `bug.observed` event for `bug_id` (across all Runs, or in `run_id`), or None."""
    seen = [e for e in events.of_type(conn, BUG_OBSERVED, run_id=run_id) if e.payload.get("bug_id") == bug_id]
    return seen[-1] if seen else None


def repro_plan(
    conn: sqlite3.Connection, bug_id: str, *, run_id: str | None = None, route_params: RouteParams | None = None
) -> ReproPlan | None:
    """Typed reproduction plan for `bug_id`'s latest Sighting: an Explorer's steps since its last goto, or for a
    pre-pass sighting the page's route with `route_params` filled in. No steps, and a `skip_reason`, when the
    explorer never went anywhere, when a ':name' part has no value, or when the backend sweep found the bug: its
    error is in the logs, and no page shows it. None when no Sighting, Run, or Bug exists."""
    ev = latest_sighting(conn, bug_id, run_id=run_id)
    if ev is None or (run := runs.get(conn, ev.run_id)) is None or (bug := bugs.get(conn, bug_id)) is None:
        return None
    if run.historical:
        raise ValueError("Historical sighting. Observe this Bug in a new Run before rechecking it.")
    steps, texts, why = list[MacroStep](), list[str](), ""
    if lease_id := ev.payload.get("lease_id"):
        raw = [
            e.payload
            for e in events.of_type(conn, BROWSER_STEP, run_id=ev.run_id)
            if e.seq < ev.seq and e.payload.get("lease_id") == lease_id
        ]
        gotos = [i for i, s in enumerate(raw) if s.get("op") == MacroOp.GOTO.value]
        for s in raw[gotos[-1] :] if gotos else ():
            op = str(s.get("op") or "")
            if op == EXPECT_OP:
                texts.append(str(s.get("value")))
            elif op in _STEP_OPS:
                steps.append(
                    MacroStep(op=MacroOp(op), target=str(s.get("target") or ""), value=str(s.get("value") or ""))
                )
        why = "" if steps else "its explorer recorded no goto, so there are no steps to replay"
    elif ev.actor == SWEEP_ACTOR:
        why = f"the backend sweep found it in the logs, which no page shows: read `argus bug show {bug_id}` and decide"
    elif ev.page_id is not None and (route := pages.route(conn, ev.page_id)):
        path, unset = sample_path(route, route_values.known(conn, route_params or {}))
        steps += [] if unset else [MacroStep(op=MacroOp.GOTO, target=path)]
        names = ", ".join(f":{n}" for n in unset)
        why = f"no value for {names} was learned and [app.route_params] sets none" if unset else ""
    keys = tuple(str(v) for v in (bug.http_status, bug.endpoint, bug.error_class) if v)
    return ReproPlan(ev.run_id, bug_id, run.build, bug.page_id, tuple(steps), tuple(texts), keys, why)


def record_reverify(
    conn: sqlite3.Connection,
    run_id: str,
    bug_id: str,
    reproduced: bool | None,
    *,
    evidence_cas: str | None = None,
    actor: str = "coordinator",
) -> BugStatus:
    """Record the second-strike attempt in its own write transaction and advance the Run's FSM. True confirms a
    SUSPECTED bug with a strike-2 sighting; False or None keeps it SUSPECTED ("to check"). Returns the bug's status."""
    with db.write(conn):
        run, bug = _run(conn, run_id), _bug(conn, bug_id)
        payload: dict[str, JsonValue] = {"bug_id": bug_id, "reproduced": reproduced}
        events.append(conn, run_id, actor, BUG_REVERIFIED, payload, page_id=bug.page_id)
        if reproduced is True:
            bugs.set_status(conn, bug_id, BugStatus.CONFIRMED, frm=(BugStatus.SUSPECTED,))
            own = any(s.own_change for s in bugs.run_sightings(conn, run_id) if s.bug_id == bug_id)
            _sight(conn, run, bug_id, 2, own, None, evidence_cas)
        status = _bug(conn, bug_id).status
        fsm.advance(conn, run_id)
        return status


class Finding(NamedTuple):
    """A bug the sweep found, with its own_change asked before the write that records it."""

    page_id: int
    obs: BugObservation
    own_change: bool | None
    via: str | None
    trace_id: str | None


def _log_lines(reply: JsonValue) -> list[str]:
    """Extract log lines from one Grafana MCP Loki reply: plain text (its lines), or JSON as an object or as text:
    a list, an MCP content item, the tool's {data: [entries]} (an empty or null `data` holds no lines), a line
    entry, pairs, or Loki streams. A dict with a log record's level, msg or message is that record, whatever other
    keys it has. JSON of any other shape is no reply: ValueError, never one "log line" a bug is filed from."""
    if isinstance(reply, str):
        try:
            doc = json.loads(reply)
        except ValueError:
            return [line for line in reply.splitlines() if line.strip()]
        return _log_lines(doc)
    if isinstance(reply, list):
        return [line for r in reply for line in _log_lines(r)]
    if not isinstance(reply, dict):
        return [] if reply is None else [str(reply)]
    if reply.get("isError") or reply.get("status") == "error":
        raise ValueError("log query failed")
    if reply.get("type") == "text" and not isinstance(reply.get("text"), str):
        raise ValueError("missing log text")
    if _RECORD & reply.keys():
        return [json.dumps(reply, separators=(",", ":"), ensure_ascii=False)]
    if isinstance(line := reply.get("line"), str):
        return [line]
    if isinstance(pairs := reply.get("values"), list):
        if any(not isinstance(v, list) or len(v) != 2 or not isinstance(v[1], str) for v in pairs):
            raise ValueError("invalid Loki entry")
        return [str(v[1]) for v in pairs]
    if "data" in reply and isinstance(data := reply["data"], list | None):  # Go writes an empty list as null
        return _log_lines(data)
    text = "text" if reply.get("type") == "text" else None  # an MCP content item
    if key := next((k for k in ("content", "result", "streams") if k in reply), text):
        return _log_lines(reply[key])
    if isinstance(data := reply.get("data"), dict) and "result" in data:
        return _log_lines(data["result"])
    keys = sorted(reply)[:8]
    raise ValueError(f"--results: not a Loki reply: an object with keys {keys}; give each call's reply as returned")


def parse_loki_results(data: bytes) -> list[list[str]] | None:
    """Decode `run close --sweep --results -`: null (no log source), or a JSON list of raw MCP replies."""
    raw = json.loads(data)
    if raw is not None and not isinstance(raw, list):
        raise ValueError("--results takes null or a JSON list, one reply per call")
    return None if raw is None else [_log_lines(r) for r in raw]


def _lines(results: Sequence[Sequence[str]] | None) -> list[str] | None:
    return None if results is None else [line for r in results for line in r if line.strip()]


def sweep_findings(
    conn: sqlite3.Connection, run_id: str, results: Sequence[Sequence[str]] | None, *, facts: CodeFacts
) -> list[Finding]:
    """The sweep's error lines as bugs, before the write opens: one per trace id the log records name (a stack
    trace stays with the line above it), on the page of the net.trace event carrying it; records naming none, or a
    trace the browser never saw, go to the Run's top page. The first exception class and stack frame in a trace's
    records key its bug (SWEEP_ERROR_CLASS without a class). Asks the code map (own_change)."""
    routes = {p.page_id: p.route for p in run_pages.for_run(conn, run_id)}
    traces: dict[str, int] = {}
    for e in events.of_type(conn, NET_TRACE, run_id=run_id):
        tid = e.trace_id or e.payload.get("trace_id")
        if isinstance(tid, str) and e.page_id in routes:
            traces.setdefault(tid, e.page_id)
    groups: dict[str | None, list[str]] = {}
    for reply in results or []:  # a reply's first line continues no record of the reply before it
        for named, text in observability.group_log_records([line for line in reply if line.strip()]):
            groups.setdefault(next((t for t in traces if t == named or t in text), named), []).append(text)
    found: list[Finding] = []
    for tid, group in groups.items():
        page_id = traces[tid] if tid in traces else next(iter(routes), None)
        if page_id is None:
            raise ValueError(f"run {run_id} has no page to file the backend errors on")
        route, text = routes[page_id], "\n".join(group)
        error, frame = _EXCEPTION.search(text), _FRAME.search(text)
        obs = BugObservation(
            route_pattern=route,
            title=f"Backend errors logged during the Run on {route}",
            symptom=sanitize.cap(sanitize.mask(sanitize.clean(text)), SYMPTOM_TOKENS),
            severity=Severity.HIGH,
            error_class=error[0] if error else SWEEP_ERROR_CLASS,
            top_frame=frame[1] if frame else None,
        )
        found.append(Finding(page_id, obs, *own_change(conn, run_id, page_id, obs, facts), tid))
    return found


def record_sweep(
    conn: sqlite3.Connection,
    run_id: str,
    results: Sequence[Sequence[str]] | None,
    *,
    facts: CodeFacts,
    config: GrafanaConfig,
    plan_id: str | None,
    no_source: bool = False,
) -> tuple[ObligationStatus, int]:
    """Resolve a printed Sweep exactly once. A null reply explicitly reports no log source."""
    if results is None:
        if plan_id is not None:
            raise ValueError("null takes no --plan-id")
        with db.write(conn):
            sweeps.open_run(conn, run_id)
            if grafana.source(conn, "loki"):
                raise ValueError("a Loki source is available; print the Sweep first")
            return _record_sweep(conn, run_id, None, no_source=no_source), 0
    if not plan_id:
        raise ValueError("print the Sweep first and supply --plan-id")
    findings = sweep_findings(conn, run_id, results, facts=facts)
    with db.write(conn):
        plan = sweeps.pending(conn, run_id, config, facts, submit=plan_id)
        outcome = _record_sweep(
            conn, run_id, results, findings=findings, planned=len(plan.calls), left_out=len(plan.left), plan_id=plan.id
        )
        return outcome, len(plan.left)


def _record_sweep(
    conn: sqlite3.Connection,
    run_id: str,
    results: Sequence[Sequence[str]] | None,
    *,
    facts: CodeFacts | None = None,
    findings: Sequence[Finding] | None = None,
    left_out: int = 0,
    no_source: bool = False,
    planned: int = 0,
    plan_id: str | None = None,
) -> ObligationStatus:
    """Compute findings from `facts` before opening the write (when `findings` is not supplied), store the sweep's
    answer in its own write transaction, and advance the Run's FSM. Returns the outcome. `left_out`: how many ids the
    call cap kept out of the sweep: clean replies then make it UNVERIFIED (PARTIAL), never VERIFIED; error lines
    still FAIL it. The payload holds how many ids were swept and left out. `no_source` (with no results): there is
    no single Loki datasource to ask, so the sweep is UNVERIFIED at once with that reason and nobody is asked.
    `planned`: how many calls the plan printed; a different reply count is refused, and
    a plan of none (nothing to query) is UNVERIFIED, never VERIFIED: no log was read."""
    if results is not None and len(results) != planned:
        raise ValueError(f"{len(results)} replies, but {planned} calls were planned: give one reply per call, in order")
    lines = _lines(results)
    if findings is None:
        if lines and facts is None:
            raise ValueError(f"{run_id}: error lines without their findings; pass facts= or findings=")
        findings = sweep_findings(conn, run_id, results, facts=facts) if facts is not None else ()
    if lines and not findings:
        raise ValueError(f"{run_id}: error lines without their findings; ask sweep_findings before the write")
    with nullcontext() if conn.in_transaction else db.write(conn):
        found: list[str] = []
        if lines is None:
            outcome = ObligationStatus.UNVERIFIED if no_source else ObligationStatus.OPEN
        elif not lines:
            outcome = ObligationStatus.UNVERIFIED if left_out or planned == 0 else ObligationStatus.VERIFIED
        else:
            outcome = ObligationStatus.FAILED
            for page_id, obs, own, via, tid in sorted(findings, key=lambda f: f.own_change is not True):  # own 1st
                found.append(
                    observe(
                        conn, run_id, obs, own_change=own, via=via, page_id=page_id, trace_id=tid, actor=SWEEP_ACTOR
                    )
                )
            found = list(dict.fromkeys(found))
        swept = len({i for i, _, _ in events.trace_spans(conn, run_id) + fixtures.remote_spans(conn, run_id) if i})
        if outcome is not ObligationStatus.OPEN:  # an own-change bug, when the sweep found one
            bug_id = found[0] if found else None
            why = (
                unverified.NO_LOG_SOURCE
                if no_source
                else unverified.partial(swept - left_out, left_out)
                if left_out and not lines
                else unverified.NOTHING_TO_QUERY
                if planned == 0 and not lines
                else None
            )
            obligations.swept(conn, run_id, outcome, why=why, bug_id=bug_id)
        payload: dict[str, JsonValue] = {
            "outcome": outcome.value,
            "queries": len(results or ()),
            "lines": len(lines or ()),
            "left_out": left_out,
            "swept": swept - left_out,
        }
        if plan_id:
            payload["plan_id"] = plan_id
        events.append(conn, run_id, "coordinator", SWEEP_RECORDED, payload | {"bug_ids": list(found)})
        fsm.advance(conn, run_id)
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


def stage(conn: sqlite3.Connection, bug_id: str, *, project_key: str, checked: bool = False) -> str:
    """Stage a create_bug Draft for a CONFIRMED or REGRESSED bug and return its id; call inside a write. The text
    is cleaned, masked and capped. Publishing needs the human's approval token (jira.publish); nothing calls acli."""
    bug = _bug(conn, bug_id)
    if bug.status not in (BugStatus.CONFIRMED, BugStatus.REGRESSED):
        raise ValueError(f"only a CONFIRMED or REGRESSED bug is staged for Jira; {bug_id} is {bug.status}")
    if draft := drafts.for_bug(conn, bug_id, checked):
        if draft.target_key != project_key:
            raise ValueError("bug already staged for a different project")
        return draft.draft_id
    found = {f: getattr(bug, f) for f in _FIELDS}
    body = "\n".join([bug.symptom, "", *(f"{k}: {v}" for k, v in found.items() if v not in (None, ""))])
    payload: dict[str, JsonValue] = {
        "projectKey": project_key,
        "type": "Bug",
        "summary": " ".join(sanitize.mask(sanitize.clean(bug.title)).split())[:SUMMARY_CHARS],
        "description": sanitize.cap(sanitize.mask(sanitize.clean(body)), DESCRIPTION_TOKENS),
    }
    return drafts.stage(conn, DraftAction.CREATE_BUG, project_key, payload, bug_id=bug_id).draft_id
