"""Render Run summaries. Mask and fence outside text before a model reads it."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from argus.core.config import GrafanaConfig
from argus.core.models import Bug, Draft, EnvReport, RunPage, RunRecord, encode_json
from argus.core.observability import MAX_SWEEP_CALLS
from argus.core.sanitize import clean, fence, mask
from argus.engine.unverified import NO_LOG_CHECK

if TYPE_CHECKING:
    from argus.engine.summary import Claim, ReportSummary, StatusSummary

ROWS = 40  # lines per listing before the rest is counted instead


def ended(text: str, step: str) -> str:
    return f"{text.rstrip()}\nnext: {step}\n"


def _rows(lines: Sequence[str]) -> list[str]:
    return [*lines[:ROWS], *([f"... {len(lines) - ROWS} more"] if len(lines) > ROWS else [])]


def _information(counts: dict[str, int]) -> list[str]:
    names = {"telemetry": "blocked telemetry requests", "unload": "unload policy warnings"}
    return [f"Information only · {n} {names[k]}" for k, n in counts.items()]


def status(data: StatusSummary, *, head: str = "") -> str:
    run, pages, owed = data.verdict.run, data.pages, data.verdict.obligations
    run_id = run.run_id
    what = f"{run.mode} {run.ticket_key or 'explore'}, {run.budget}, build {run.build or '-'}"
    lines = [*([head] if head else []), f"run {run_id} {run.status} ({what})"]
    if data.tenant_confirmed is not None:
        lines.append(
            "QA tenant configured. " + ("Confirmed on this Run." if data.tenant_confirmed else "Confirmation required.")
        )
    lines += [f"QA Status: {run.qa_status}"] if run.qa_status else []
    lines += _information(data.verdict.information)
    lines += data.verdict.unlinked
    lines += [f"env warning: {fence(w)}"] if (w := data.env_warning) else []
    lines += ["the Gate waits on:", fence("\n".join(f"- {w}" for w in waits))] if (waits := data.gate_waits) else []
    targets = sum(p.step.startswith("target:") for p in pages)
    k = sum(bool(p.step) for p in pages) - targets
    lines.append(
        f"pages ({len(pages) - k - targets}"
        + f", {targets} requested paths" * bool(targets)
        + f", and {k} criterion steps [AC id]" * bool(k)
        + "):"
    )
    lines += _rows(
        [
            f"- {p.route}{f' [{p.step}]' * bool(p.step)} {p.status} prepass {p.prepass or '-'} tries {p.attempts}"
            + f" abandoned {p.abandonments}" * bool(p.abandonments)
            for p in pages
        ]
    )
    why = data.prepass_errors
    failed = [f"- {p.route}: {why[p.page_id]}" for p in pages if p.prepass == "error" and why.get(p.page_id)]
    lines += ["pre-pass errors:", fence("\n".join(failed))] if failed else []
    blocked = [p for p in pages if p.status == "BLOCKED"]
    stuck = [
        f"- {p.route}{f' [{p.step}]' if p.step else ''}: {data.blocked_reasons[p.page_id, p.step]}" for p in blocked
    ]
    lines += ["blocked pages (the step that failed):", fence("\n".join(stuck))] if stuck else []
    got = data.learned_routes
    said = [f"- {r}: {path} ({src}: {how})" for r, (path, src, how) in got.items()]
    lines += ["route values learned:", fence("\n".join(said))] if said else []
    lines.append(f"obligations ({sum(o.status == 'OPEN' for o in owed)} open of {len(owed)}):")
    unsure = data.verdict.doubts
    lines += _rows(
        [
            f"- #{o.obligation_id} {o.status} {o.kind} {o.ref}"
            + f": {o.waiver_reason}" * (o.status == "N/A")
            + f": {o.sweep_reason}" * (o.status == "OPEN" and bool(o.sweep_reason))
            + f" bug {o.bug_id}" * bool(o.bug_id)
            + f": {unsure.get(o.obligation_id)}" * (o.status == "UNVERIFIED" and o.obligation_id in unsure)
            for o in owed
        ]
    )
    if shown := data.events:
        said = [f"- {e.seq} {e.event_type} {e.actor} {encode_json(e.payload).decode()}" for e in shown]
        lines += ["events:", fence("\n".join(said))] if said else []
    return ended(mask(clean("\n".join(lines))), data.next_step)


def env(report: EnvReport) -> str:
    bad = "no reply from the app" if report.no_reply else "the app answered unhealthy"
    state, detail = "healthy" if report.healthy else bad, mask(fence(report.detail))
    said = f"warning: {mask(fence(report.warning))}\n" * bool(report.warning)
    return f"env: build {report.build or 'unknown'}, {state}\n" + said + f"{detail}\n" * bool(report.detail)


def reverified(bug_id: str, state: str, again: bool | None, why: str, data: StatusSummary) -> str:
    """`bug reverify`: the bug's status after the replay, the verdict (with no verdict, why), and the Run's status."""
    none = f"could not be checked: {mask(why) or 'there are no steps to replay'}"
    verdict = none if again is None else "reproduced" if again else "not reproduced"
    return status(data, head=f"bug {bug_id}: {state}, {verdict}")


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


def claimed(claim: Claim | None, note: str, data: StatusSummary, agent: str = "argus:argus-explorer") -> str:
    head = [note] if note else []
    if claim is None:
        return status(data, head="\n".join([*head, "no page claimed"]))
    head.insert(0, f"subagent: {agent}")
    head.append(f"claimed lease {claim.lease_id}: page {claim.route} (page {claim.page_id})")
    return ended("\n".join([*head, claim.brief]), data.next_step)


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


def report_md(data: ReportSummary) -> str:
    v = data.verdict
    run, draft = v.run, data.draft
    lines = [f"# Run report: {run.run_id}", ""]
    lines.append(f"- {run.mode} {run.ticket_key or '(explore)'}, budget {run.budget}")
    lines.append(f"- Build: {run.build or 'unknown'}; QA Status: {run.qa_status or 'none (explore)'}")
    if not run.historical:
        lines.append("- Tested with one signed-in account. Permissions for other accounts were not checked.")
    lines += data.verdict.unlinked
    lines += [f"- Env warning: {fence(w)}"] if (w := data.env_warning) else []
    left = v.sweep_left_out
    said = v.sweep_partial or (f"Backend sweep{left_out(left)}" if left else "")
    lines += [f"- {said}"] if said else []
    lines += [f"- {NO_LOG_CHECK}"] * (not v.has_sweep_obligation)
    if draft:
        lines.append(f"- Draft {draft.draft_id}: {draft.action} on {draft.target_key} ({draft.status})")
    lines.extend(v.screens)
    lines.extend(_information(v.information))
    groups: dict[str, list[str]] = {}
    why, saw = v.doubts, data.check_evidence
    for o in v.obligations:
        waived = o.status == "WAIVED" and o.waiver_reason
        note = f" (waived: {o.waiver_reason})" if waived else f" (bug {o.bug_id})" if o.bug_id else ""
        note += f" (unverified: {why[o.obligation_id]})" if o.status == "UNVERIFIED" and o.obligation_id in why else ""
        if o.resolved_by in ("explorer", "prepass") and o.obligation_id in saw:
            note += f" ({saw[o.obligation_id]})"
        if o.evidence_cas:
            note += f" (evidence {o.evidence_cas})"
        group = "SKIPPED" if o.status == "WAIVED" or o.waiver_reason == "alternative verified" else o.status.value
        text = o.waiver_reason if o.status == "N/A" else o.text
        groups.setdefault(group, []).append(f"- #{o.obligation_id} {o.status} {o.kind} {o.ref}: {text}{note}")
    lines += ["", "## Coverage", ""]
    for group, checks in groups.items():
        lines += [f"### {group}", "", fence("\n".join(checks)), ""]
    rows = []
    for item in v.bugs:
        bug, own = item.bug, item.own_change
        note = " (to check)" * (bug.status == "SUSPECTED") + " [this change]" * own
        note += item.placement
        rows.append(f"- {bug.jira_key or bug.bug_id} {bug.status} {bug.severity}: {bug.title}{note}")
    lines += ["", "## Bugs seen", "", fence("\n".join(rows)) if rows else "None."]
    found = data.signals
    rows = _rows([f"- {s.route} {s.kind}: {s.sig_key}" for s in found])
    lines += ["", "## Signals", "", fence("\n".join(rows)) if rows else "None."]
    lines += ["", "## By hand", "", "Attachments and ticket status changes are not automated: attach the evidence"]
    lines.append("and move the ticket in Jira by hand once the comment is published.")
    return mask(clean("\n".join(lines))) + "\n"


def reported(path: Path, draft: Draft | None, next_step: str) -> str:
    lines = [f"report: {path}"]
    if draft:
        lines.append(f"draft {draft.draft_id} ({draft.action} on {draft.target_key}) is {draft.status}")
        if draft.status == "STAGED":
            lines.append(f"show it to the human: argus bug publish --preview {draft.draft_id}")
    return ended("\n".join(lines), next_step)


def written(paths: Sequence[Path], step: str) -> str:
    return ended("\n".join(f"wrote {p}" for p in paths), step)
