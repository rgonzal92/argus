"""What the run ops print, and the REPORT file (spec 6.7, 7, 10.3). Read-only: these read the store and the FSM
and write nothing. Every run op's text ends with `next: <fsm.next_step>`; text that came from outside argus (the
ticket, page text an explorer quoted) is masked, and fenced as evidence where a model reads it."""

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path

from argus.codemap.impact import MapFacts
from argus.core.config import GrafanaConfig
from argus.core.enums import RunStatus
from argus.core.models import Bug, Draft, JsonValue, RunPage, RunRecord, encode_json
from argus.core.observability import LogQuery
from argus.core.sanitize import clean, fence, mask
from argus.engine import fsm, triage
from argus.engine.leases import Claim
from argus.engine.ports import ENV_WARNING, EnvReport
from argus.store import bugs, coverage, events, grafana, run_pages, runs, signals
from argus.store.grafana import GrafanaSource

ROWS = 40  # lines per listing before the rest is counted instead
EVENTS = 30  # the last events `run status --events` shows


def ended(text: str, step: str) -> str:
    return f"{text.rstrip()}\nnext: {step}\n"


def _rows(lines: Sequence[str]) -> list[str]:
    return [*lines[:ROWS], *([f"... {len(lines) - ROWS} more"] if len(lines) > ROWS else [])]


def run_of(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    """The Run; LookupError when there is none."""
    if (run := runs.get(conn, run_id)) is None:
        raise LookupError(f"no run {run_id}")
    return run


def gate(conn: sqlite3.Connection, run: RunRecord) -> list[str]:
    """What the Gate the Run waits at is waiting on; empty when it waits at none."""
    if run.status is RunStatus.AWAITING_PLAN_APPROVAL:
        return fsm.plan_gate(conn, run)
    return fsm.close_gate(conn, run) if run.status is RunStatus.AWAITING_CLOSE_DECISION else []


def status(
    conn: sqlite3.Connection, run_id: str, *, head: str = "", with_events: bool = False, most: int = fsm.MAX_EXPLORERS
) -> str:
    """`run status`, and the tail of every op that moves a Run: state, Gate, pages, obligations, next step (`most`
    is browser.max_explorers)."""
    run, pages, owed = run_of(conn, run_id), run_pages.for_run(conn, run_id), coverage.for_run(conn, run_id)
    what = f"{run.mode} {run.ticket_key or 'explore'}, {run.budget}, persona {run.persona}, build {run.build or '-'}"
    lines = [*([head] if head else []), f"run {run_id} {run.status} ({what})"]
    lines += [f"QA Status: {run.qa_status}"] if run.qa_status else []
    lines += [f"env warning: {w}"] if (w := env_warning(conn, run_id)) else []
    lines += ["the Gate waits on:", fence("\n".join(f"- {w}" for w in waits))] if (waits := gate(conn, run)) else []
    lines.append(f"pages ({len(pages)}):")
    lines += _rows([f"- {p.route} {p.status} prepass {p.prepass or '-'} tries {p.attempts}" for p in pages])
    lines.append(f"obligations ({sum(o.status == 'OPEN' for o in owed)} open of {len(owed)}):")
    lines += _rows(
        [f"- #{o.obligation_id} {o.status} {o.kind} {o.ref}" + f" bug {o.bug_id}" * bool(o.bug_id) for o in owed]
    )
    if with_events:
        shown = events.for_run(conn, run_id)[-EVENTS:]
        lines += ["events:", *(f"- {e.seq} {e.event_type} {e.actor} {encode_json(e.payload).decode()}" for e in shown)]
    return ended(mask(clean("\n".join(lines))), fsm.next_step(conn, run_id, max_explorers=most))


def env_warning(conn: sqlite3.Connection, run_id: str) -> str:
    """The last env check warning the Run's pre-pass went on despite (an unknown Build: build tracking is off)."""
    said = events.of_type(conn, ENV_WARNING, run_id=run_id)
    return str(said[-1].payload.get("warning") or "") if said else ""


def env(report: EnvReport) -> str:
    state, detail = "healthy" if report.healthy else "unhealthy", mask(clean(report.detail))
    said = f"warning: {mask(clean(report.warning))}\n" * bool(report.warning)
    return f"env: build {report.build or 'unknown'}, {state}\n" + said + f"{detail}\n" * bool(detail)


def reverified(conn: sqlite3.Connection, run_id: str, bug_id: str, state: str, again: bool | None) -> str:
    """`bug reverify`: the bug's status after the replay, whether it failed the same way, and the Run's status."""
    return status(conn, run_id, head=f"bug {bug_id}: {state} (reproduced: {'to check' if again is None else again})")


def paused(run_id: str, max_s: int, left: int) -> str:
    return ended(f"run {run_id}: pre-pass paused after {max_s} s, {left} pages left", f"argus run prepass {run_id}")


def drift(run: RunRecord) -> str:
    return f"drift: {run.ticket_key} changed since the Run was planned; it waits at its next Gate"


def recorded(lease: str, page: RunPage, bug: Bug | None, own: bool | None) -> str:
    """The head of `run record-page`: the page's new state, and the bug it filed."""
    mine = "unknown: the code map cannot place it" if own is None else "yes" if own else "no"
    found = f"\nbug {bug.bug_id} {bug.status}: {bug.title} (the ticket's own change: {mine})" if bug else ""
    return f"lease {lease}: page {page.route} {page.status}{found}"


def claimed(conn: sqlite3.Connection, run_id: str, claim: Claim | None, note: str, most: int) -> str:
    head = [note] if note else []
    if claim is None:
        return status(conn, run_id, head="\n".join([*head, "no page claimed"]), most=most)
    head.append(f"claimed lease {claim.lease_id}: page {claim.route} (page {claim.page_id})")
    return ended("\n".join([*head, claim.brief]), fsm.next_step(conn, run_id, max_explorers=most))


def sweep(conn: sqlite3.Connection, run_id: str, binding: GrafanaConfig) -> str:
    """`run close --sweep`: the Run's sweep plan (spec 10.2), over the services its pages reach, as MCP calls."""
    facts = MapFacts(conn)
    services = sorted({s for p in run_pages.for_run(conn, run_id) for s in facts.services(p.page_id)})
    plan = triage.sweep_plan(conn, run_id, services, binding.service_label) if services else []
    return sweep_calls(run_id, plan, grafana.source(conn, "loki"), binding)


def sweep_calls(run_id: str, queries: Sequence[LogQuery], source: GrafanaSource | None, binding: GrafanaConfig) -> str:
    """The pre-close sweep as Grafana MCP calls, one per query, with the arguments bound to the configured tool
    names (spec 10.3), and how to hand their results back."""
    back = f"argus run close --sweep {run_id} --results -"
    if source is None:
        return ended(
            f"no Loki datasource is stored for the backend sweep of {run_id}.\n"
            "Store one with `argus admin setup --grafana -`, or record the sweep as not run (it stays OPEN for the "
            f"close Gate): echo null | {back}",
            "argus admin setup --grafana -",
        )
    if not queries:
        return ended(
            f"the backend sweep of {run_id} has nothing to query (no trace or fixture ids)", f"echo '[]' | {back}"
        )
    t, name = binding.tools, binding.mcp_name(binding.tools.query_loki)
    lines = [f"backend sweep of {run_id}: make these {len(queries)} call(s), in order:"]
    for q in queries:
        args: dict[str, JsonValue] = {t.datasource: source.datasource_uid, t.logql: q.logql}
        args |= {t.start: q.start_rfc3339, t.end: q.end_rfc3339, t.limit: q.limit, t.direction: q.direction}
        lines.append(f"{name} {encode_json(args).decode()}")
    lines.append("Then pipe a JSON list of the calls' raw replies, in this order, to:")
    return ended("\n".join(lines), back)


def _log_lines(reply: JsonValue) -> list[str]:
    """The log lines in one call's reply: text (JSON text is read as JSON), a list, an MCP result's content, a text
    block, a {"line": ...} entry, or Loki's [time, line] pairs. ValueError for any other object."""
    if isinstance(reply, str):
        try:
            return _log_lines(json.loads(reply))
        except ValueError:
            return [line for line in reply.splitlines() if line.strip()]
    if isinstance(reply, list):
        return [line for r in reply for line in _log_lines(r)]
    if not isinstance(reply, dict):
        return [] if reply is None else [str(reply)]
    if "line" in reply:
        return [str(reply["line"])]
    if isinstance(pairs := reply.get("values"), list):
        return [str(v[1]) for v in pairs if isinstance(v, list) and len(v) == 2]
    if key := next((k for k in ("content", "text", "result") if k in reply), None):
        return _log_lines(reply[key])
    if isinstance(data := reply.get("data"), dict) and "result" in data:  # Loki's own query reply
        return _log_lines(data["result"])
    raise ValueError(f"--results: no log lines in a reply with keys {sorted(reply)[:8]}")


def sweep_results(data: bytes) -> list[list[str]] | None:
    """`run close --sweep --results -`: null (no log source), or a JSON list with each call's raw reply, in the
    printed order. ValueError otherwise."""
    raw = json.loads(data)
    if raw is not None and not isinstance(raw, list):
        raise ValueError("--results takes null or a JSON list, one reply per call")
    return None if raw is None else [_log_lines(r) for r in raw]


def report_md(conn: sqlite3.Connection, run: RunRecord, draft: Draft | None) -> str:
    """REPORT-<run>.md: QA Status, coverage, the bugs the Run saw, the page signals, and what is left by hand."""
    sightings = bugs.run_sightings(conn, run.run_id)
    lines = [f"# Run report: {run.run_id}", ""]
    lines.append(f"- {run.mode} {run.ticket_key or '(explore)'}, budget {run.budget}, persona {run.persona}")
    lines.append(f"- Build: {run.build or 'unknown'}; QA Status: {run.qa_status or 'none (explore)'}")
    lines += [f"- Env warning: {w}"] if (w := env_warning(conn, run.run_id)) else []
    if draft:
        lines.append(f"- Draft {draft.draft_id}: {draft.action} on {draft.target_key} (STAGED, not published)")
    lines += ["", "## Coverage", ""]
    for o in coverage.for_run(conn, run.run_id):
        note = f" (waived: {o.waiver_reason})" if o.waiver_reason else f" (bug {o.bug_id})" if o.bug_id else ""
        lines.append(f"- #{o.obligation_id} {o.status} {o.kind} {o.ref}: {o.text}{note}")
    lines += ["", "## Bugs seen", ""] + ([] if sightings else ["None."])
    for bug in filter(None, (bugs.get(conn, b) for b in dict.fromkeys(s.bug_id for s in sightings))):
        own = any(s.own_change for s in sightings if s.bug_id == bug.bug_id)
        note = " (to check)" * (bug.status == "SUSPECTED") + " [this change]" * own
        lines.append(f"- {bug.jira_key or bug.bug_id} {bug.status} {bug.severity}: {bug.title}{note}")
    found = [s for p in run_pages.for_run(conn, run.run_id) for s in signals.active(conn, p.page_id, limit=10)]
    lines += ["", "## Signals", "", *(_rows([f"- {s.route} {s.kind}: {s.sig_key}" for s in found]) or ["None."])]
    lines += ["", "## By hand", "", "Attachments and ticket status changes are not automated: attach the evidence"]
    lines.append("and move the ticket in Jira by hand once the comment is published.")
    return mask(clean("\n".join(lines))) + "\n"


def reported(path: Path, draft: Draft | None, conn: sqlite3.Connection, run_id: str) -> str:
    lines = [f"report: {path}"]
    if draft:
        lines.append(f"draft {draft.draft_id} ({draft.action} on {draft.target_key}) is STAGED")
        lines.append(f"show it to the human: argus bug publish --preview {draft.draft_id}")
    return ended("\n".join(lines), fsm.next_step(conn, run_id))


def written(paths: Sequence[Path], step: str) -> str:
    return ended("\n".join(f"wrote {p}" for p in paths), step)
