"""What the run ops print, and the REPORT file (spec 6.7, 7, 10.3). Read-only: these read the store and the FSM
and write nothing. Every run op's text ends with `next: <fsm.next_step>`; text that came from outside argus (the
ticket, page text an explorer quoted) is masked, and fenced as evidence where a model reads it."""

import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

from argus.core.config import GrafanaConfig
from argus.core.enums import ObligationKind, ObligationStatus, RunStatus
from argus.core.models import Bug, Draft, JsonValue, RunPage, RunRecord, encode_json
from argus.core.observability import MAX_SWEEP_CALLS
from argus.core.sanitize import clean, fence, mask
from argus.engine import dispatcher, fsm, unverified
from argus.engine.leases import RECORDED, Claim
from argus.engine.ports import ENV_WARNING, PREPASS_PAGE, SWEEP_RECORDED, EnvReport
from argus.engine.unverified import NO_LOG_CHECK
from argus.store import bugs, coverage, events, route_values, run_pages, runs, signals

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
    what = f"{run.mode} {run.ticket_key or 'explore'}, {run.budget}, build {run.build or '-'}"
    lines = [*([head] if head else []), f"run {run_id} {run.status} ({what})"]
    lines += [f"QA Status: {run.qa_status}"] if run.qa_status else []
    lines += fsm.unlinked_reason(conn, run)
    lines += [f"env warning: {fence(w)}"] if (w := env_warning(conn, run_id)) else []
    lines += ["the Gate waits on:", fence("\n".join(f"- {w}" for w in waits))] if (waits := gate(conn, run)) else []
    k = sum(bool(p.step) for p in pages)
    lines.append(f"pages ({len(pages) - k}" + f", and {k} criterion steps [AC id]" * bool(k) + "):")
    lines += _rows(
        [
            f"- {p.route}{f' [{p.step}]' * bool(p.step)} {p.status} prepass {p.prepass or '-'} tries {p.attempts}"
            for p in pages
        ]
    )
    why = {e.page_id: str(e.payload.get("error") or "") for e in events.of_type(conn, PREPASS_PAGE, run_id=run_id)}
    failed = [f"- {p.route}: {why[p.page_id]}" for p in pages if p.prepass == "error" and why.get(p.page_id)]
    lines += ["pre-pass errors:", fence("\n".join(failed))] if failed else []
    blocked = [p for p in pages if p.status == "BLOCKED"]
    results = dispatcher.step_results(conn, run_id) if blocked else {}
    stuck = [
        f"- {p.route}{f' [{p.step}]' if p.step else ''}: {dispatcher.blocked_reason(results.get((p.page_id, p.step)))}"
        for p in blocked
    ]
    lines += ["blocked pages (the step that failed):", fence("\n".join(stuck))] if stuck else []
    got = route_values.learned(conn, [p.route for p in pages if ":" in p.route])
    said = [f"- {r}: {path} ({src}: {how})" for r, (path, src, how) in got.items()]
    lines += ["route values learned:", fence("\n".join(said))] if said else []
    lines.append(f"obligations ({sum(o.status == 'OPEN' for o in owed)} open of {len(owed)}):")
    unsure = doubts(conn, run_id)
    lines += _rows(
        [
            f"- #{o.obligation_id} {o.status} {o.kind} {o.ref}"
            + f" bug {o.bug_id}" * bool(o.bug_id)
            + f": {unsure.get(o.obligation_id)}" * (o.status == "UNVERIFIED" and o.obligation_id in unsure)
            for o in owed
        ]
    )
    if with_events:
        shown = events.recent(conn, run_id, EVENTS)
        said = [f"- {e.seq} {e.event_type} {e.actor} {encode_json(e.payload).decode()}" for e in shown]
        lines += ["events:", fence("\n".join(said))] if said else []
    return ended(mask(clean("\n".join(lines))), fsm.next_step(conn, run_id, max_explorers=most))


def env_warning(conn: sqlite3.Connection, run_id: str) -> str:
    """The last env check warning the Run's pre-pass went on despite (an unknown Build: build tracking is off)."""
    said = events.of_type(conn, ENV_WARNING, run_id=run_id)
    return str(said[-1].payload.get("warning") or "") if said else ""


def env(report: EnvReport) -> str:
    bad = "no reply from the app" if report.no_reply else "the app answered unhealthy"
    state, detail = "healthy" if report.healthy else bad, mask(fence(report.detail))
    said = f"warning: {mask(fence(report.warning))}\n" * bool(report.warning)
    return f"env: build {report.build or 'unknown'}, {state}\n" + said + f"{detail}\n" * bool(report.detail)


def reverified(
    conn: sqlite3.Connection, run_id: str, bug_id: str, state: str, again: bool | None, why: str, *, most: int
) -> str:
    """`bug reverify`: the bug's status after the replay, the verdict (with no verdict, why), and the Run's status."""
    none = f"could not be checked: {mask(why) or 'there are no steps to replay'}"
    verdict = none if again is None else "reproduced" if again else "not reproduced"
    return status(conn, run_id, most=most, head=f"bug {bug_id}: {state}, {verdict}")


def paused(run_id: str, max_s: int, left: int) -> str:
    return ended(f"run {run_id}: pre-pass paused after {max_s} s, {left} pages left", f"argus run prepass {run_id}")


def drift(run: RunRecord, what: str) -> str:
    """The drift line for check_drift's answer: '' (none), 'text' (a note) or 'criteria' (the Run waits)."""
    if what == "text":
        return f"drift: {run.ticket_key} changed since the Run was planned, not its acceptance criteria: a note only"
    head = f"drift: {run.ticket_key}'s acceptance criteria changed since the Run was planned"
    return f"{head}; it waits at its next Gate" if what else ""


def recorded(
    lease: str,
    page: RunPage,
    bug: Bug | None,
    own: bool | None,
    doubts: Mapping[int, str] = {},
    retried: Mapping[int, str] = {},
) -> str:
    """The head of `run record-page`: the page's new state, the bug it filed, and each VERIFIED that was recorded
    UNVERIFIED, or left OPEN for another try, with why."""
    mine = "unknown: the code map cannot place it" if own is None else "yes" if own else "no"
    found = f"\nbug {bug.bug_id} {bug.status} (the ticket's own change: {mine}):\n{fence(bug.title)}" if bug else ""
    said = "".join(f"\n#{i} recorded UNVERIFIED, not VERIFIED: {why}" for i, why in doubts.items()) + "".join(
        f"\n#{i} not VERIFIED yet, another try is queued: {why}" for i, why in retried.items()
    )
    return f"lease {lease}: page {page.route} {page.status}{found}{said}"


def claimed(conn: sqlite3.Connection, run_id: str, claim: Claim | None, note: str, most: int) -> str:
    head = [note] if note else []
    if claim is None:
        return status(conn, run_id, head="\n".join([*head, "no page claimed"]), most=most)
    head.append(f"claimed lease {claim.lease_id}: page {claim.route} (page {claim.page_id})")
    return ended("\n".join([*head, claim.brief]), fsm.next_step(conn, run_id, max_explorers=most))


def doubts(conn: sqlite3.Connection, run_id: str) -> dict[int, str]:
    """The Unverified reason of each UNVERIFIED obligation, as stored with it (engine.unverified)."""
    obligations = coverage.for_run(conn, run_id, status=ObligationStatus.UNVERIFIED)
    return {o.obligation_id: o.waiver_reason for o in obligations if o.waiver_reason}


def evidence(conn: sqlite3.Connection, run_id: str) -> dict[int, str]:
    """What each obligation's record-page said it checked, and for a criterion the item used and how it was found,
    or the explorer's word that it needs none; the last record wins."""
    acs = {o.ref: o.obligation_id for o in coverage.for_run(conn, run_id, kind=ObligationKind.ACCEPTANCE_CRITERION)}
    said: dict[int, list[str]] = {}
    for p in (e.payload for e in events.of_type(conn, RECORDED, run_id=run_id)):
        new = [(int(i), f"checked: {c}") for i, c in _notes(p, "checked")]
        new += [
            (acs[r], f"data: {d.get('item')}, found by {d.get('found_by')}")
            for r, d in _notes(p, "data")
            if r in acs and isinstance(d, dict)
        ]
        new += [(acs[r], "no preconditions, the explorer's word") for r, _ in _notes(p, "no_preconditions") if r in acs]
        said |= {i: [n for j, n in new if j == i] for i, _ in new}
    return {i: "; ".join(n) for i, n in said.items()}


def _notes(payload: Mapping[str, JsonValue], key: str = "unverified") -> list[tuple[str, JsonValue]]:
    """A payload's dict as (key, value) pairs, or its list as (item, None) pairs."""
    notes = payload.get(key)
    listed = notes if isinstance(notes, list) else []
    return list(notes.items()) if isinstance(notes, dict) else [(str(n), None) for n in listed]


def partial(conn: sqlite3.Connection, run_id: str) -> str:
    """The last sweep's PARTIAL line when the call cap cut it short and nothing failed; else ''."""
    swept = events.of_type(conn, SWEEP_RECORDED, run_id=run_id)
    p = swept[-1].payload if swept else {}
    left, done = p.get("left_out"), p.get("swept")
    if p.get("outcome") != "UNVERIFIED" or not isinstance(left, int) or not isinstance(done, int) or not left:
        return ""
    return unverified.partial(done, left)


def left_out(n: int) -> str:
    """What the sweep's call cap kept out, said wherever the sweep is: never dropped silently."""
    return f"; {n} id(s) left out past the {MAX_SWEEP_CALLS}-call cap were not swept" if n else ""


def sweep_calls(
    run_id: str,
    commands: Sequence[str] | None,
    left: Sequence[str],
    binding: GrafanaConfig,
    *,
    plan_id: str,
) -> str:
    """The pre-close sweep as Grafana MCP calls, one per query, with the arguments bound to the configured tool
    names (spec 10.3), and how to hand their results back."""
    if commands is None:
        return ended(
            f"no Loki datasource is stored for the backend sweep of {run_id}.\n"
            f"Call {binding.mcp_name(binding.tools.list_datasources)}, save its reply to a file and give it: argus"
            " stores the one Loki datasource it lists, or records the sweep UNVERIFIED when there is none or more"
            " than one.",
            f"argus run close --sweep {run_id} --grafana @<file>",
        )
    if not commands:
        return ended(
            f"the backend sweep of {run_id} has nothing to query (no backend service or no trace or fixture id):"
            " give it no replies, and it is recorded UNVERIFIED, since no log was read",
            f"argus run close --sweep {run_id} --plan-id {plan_id} --results '[]'",
        )
    lines = [
        f"backend sweep of {run_id}: make these {len(commands)} call(s), in order{left_out(len(left))}:",
        *commands,
        "Then save one JSON list to a file, one item per call in this order, each the call's reply exactly as"
        " returned (the JSON object or the same JSON as a string; a reply with no lines too), and give it:",
    ]
    return ended("\n".join(lines), f"argus run close --sweep {run_id} --plan-id {plan_id} --results @<file>")


def report_md(conn: sqlite3.Connection, run: RunRecord, draft: Draft | None) -> str:
    """REPORT-<run>.md: QA Status, coverage, the bugs the Run saw, the page signals, and what is left by hand."""
    sightings = bugs.run_sightings(conn, run.run_id)
    lines = [f"# Run report: {run.run_id}", ""]
    lines.append(f"- {run.mode} {run.ticket_key or '(explore)'}, budget {run.budget}")
    lines.append(f"- Build: {run.build or 'unknown'}; QA Status: {run.qa_status or 'none (explore)'}")
    if not run.historical:
        lines.append("- Tested with one signed-in account. Permissions for other accounts were not checked.")
    lines += fsm.unlinked_reason(conn, run)
    lines += [f"- Env warning: {fence(w)}"] if (w := env_warning(conn, run.run_id)) else []
    swept = events.of_type(conn, SWEEP_RECORDED, run_id=run.run_id)
    left = swept[-1].payload.get("left_out") if swept else 0
    said = partial(conn, run.run_id) or (f"Backend sweep{left_out(left)}" if isinstance(left, int) and left else "")
    lines += [f"- {said}"] if said else []
    lines += [f"- {NO_LOG_CHECK}"] * (not coverage.for_run(conn, run.run_id, kind=ObligationKind.BACKEND_SWEEP))
    if draft:
        lines.append(f"- Draft {draft.draft_id}: {draft.action} on {draft.target_key} ({draft.status})")
    rows, why, saw = [], doubts(conn, run.run_id), evidence(conn, run.run_id)
    for o in coverage.for_run(conn, run.run_id):
        waived = o.status == "WAIVED" and o.waiver_reason
        note = f" (waived: {o.waiver_reason})" if waived else f" (bug {o.bug_id})" if o.bug_id else ""
        note += (
            f" ({saw[o.obligation_id]})"
            if o.status == "VERIFIED" and o.resolved_by == "explorer" and o.obligation_id in saw
            else ""
        )
        note += f" (unverified: {why[o.obligation_id]})" if o.status == "UNVERIFIED" and o.obligation_id in why else ""
        rows.append(f"- #{o.obligation_id} {o.status} {o.kind} {o.ref}: {o.text}{note}")
    lines += ["", "## Coverage", "", *([fence("\n".join(rows))] if rows else [])]
    rows = []
    via = fsm.placed(conn, run.run_id)
    for bug in filter(None, (bugs.get(conn, b) for b in dict.fromkeys(s.bug_id for s in sightings))):
        own = any(s.own_change for s in sightings if s.bug_id == bug.bug_id)
        note = " (to check)" * (bug.status == "SUSPECTED") + " [this change]" * own
        note += via.get(bug.bug_id, "")
        rows.append(f"- {bug.jira_key or bug.bug_id} {bug.status} {bug.severity}: {bug.title}{note}")
    lines += ["", "## Bugs seen", "", fence("\n".join(rows)) if rows else "None."]
    found = [
        s
        for pid in dict.fromkeys(p.page_id for p in run_pages.for_run(conn, run.run_id))
        for s in signals.active(conn, pid, limit=10)
    ]
    rows = _rows([f"- {s.route} {s.kind}: {s.sig_key}" for s in found])
    lines += ["", "## Signals", "", fence("\n".join(rows)) if rows else "None."]
    lines += ["", "## By hand", "", "Attachments and ticket status changes are not automated: attach the evidence"]
    lines.append("and move the ticket in Jira by hand once the comment is published.")
    return mask(clean("\n".join(lines))) + "\n"


def reported(path: Path, draft: Draft | None, conn: sqlite3.Connection, run_id: str) -> str:
    lines = [f"report: {path}"]
    if draft:
        lines.append(f"draft {draft.draft_id} ({draft.action} on {draft.target_key}) is {draft.status}")
        if draft.status == "STAGED":
            lines.append(f"show it to the human: argus bug publish --preview {draft.draft_id}")
    return ended("\n".join(lines), fsm.next_step(conn, run_id))


def written(paths: Sequence[Path], step: str) -> str:
    return ended("\n".join(f"wrote {p}" for p in paths), step)
