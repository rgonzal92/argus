"""INBOX.md (`inbox`, spec 4.1): the tickets assigned in Jira, the open Runs with their next step, STAGED Drafts,
open blocking questions, and the bug status changes this read of Jira made. Read-only; Jira's text is fenced."""

import sqlite3
from collections.abc import Sequence

from argus.core.models import Bug, TicketSummary
from argus.core.sanitize import clean, fence, mask
from argus.engine import fsm
from argus.store import drafts, runs


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' * (n != 1)}"


def not_found(keys: Sequence[str], left: str = "") -> str:
    """The warning line for keys Jira does not have (deleted, moved, or hidden from this user), else ''."""
    return f"[WARN] not found in Jira: {', '.join(keys)}{f' ({left})' if left else ''}\n" if keys else ""


def warning(
    assigned: Sequence[TicketSummary] | str,
    fixed: Sequence[Bug] | str,
    unchecked: str = "",
    missing: Sequence[str] = (),
) -> str:
    """The banner lines over `inbox`'s output: a Jira read that failed, and FILED keys Jira does not have."""
    why = assigned if isinstance(assigned, str) else fixed if isinstance(fixed, str) else unchecked
    gone = not_found(missing, "their FILED bugs are left as they are")
    return (f"[WARN] Jira sync skipped: {why}\n" if why else "") + gone


def inbox(
    conn: sqlite3.Connection,
    assigned: Sequence[TicketSummary] | str,
    fixed: Sequence[Bug] | str,
    unchecked: str = "",
    missing: Sequence[str] = (),
    *,
    most: int = fsm.MAX_EXPLORERS,
) -> tuple[str, str]:
    """(INBOX.md, its one-line summary). `assigned` is the search's tickets, `fixed` the bugs that became FIXED;
    either is instead why Jira could not be read for it. `unchecked` says why some FILED bugs were not checked,
    `missing` lists FILED keys Jira does not have. The local work is listed either way."""
    open_runs, waiting = runs.open_runs(conn), drafts.staged(conn)
    asked = {d.decision_id: (d, r.run_id) for r in open_runs for d in fsm.open_ambiguities(conn, r)}
    lines = ["# Inbox", ""]
    if banner := warning(assigned, fixed, unchecked, missing):
        lines += [*banner.strip().splitlines(), ""]
    lines += ["## Assigned in Jira", ""]
    if isinstance(assigned, str):
        lines.append(f"Jira was not read: {assigned}")
    else:
        rows = [f"- {t.key}: {t.summary} [{t.status}]" for t in assigned]
        lines.append(fence("\n".join(rows)) if rows else "None.")
    lines += ["", "## Open Runs", ""]
    lines += [f"- {r.run_id} {r.status}: {fsm.next_step(conn, r.run_id, max_explorers=most)}" for r in open_runs] or [
        "None."
    ]
    lines += ["", "## Staged drafts", ""]
    lines += [
        f"- {d.draft_id} {d.action} on {d.target_key}: "
        + (
            f"check Jira before argus bug reconcile {d.draft_id}"
            if d.published_ms is not None
            else f"argus bug publish --preview {d.draft_id}"
        )
        for d in waiting
    ]
    lines += [] if waiting else ["None."]
    lines += ["", "## Open blocking questions", ""]
    rows = [f"- {d.question} -> argus run plan {r} --answer {i} <answer>" for i, (d, r) in asked.items()]
    lines += [fence("\n".join(rows))] if rows else ["None."]
    lines += ["", "## Bug status changes", ""]
    if isinstance(fixed, str):
        lines.append(f"Not checked: {fixed}")
    else:
        rows = [f"- {b.bug_id} FILED -> FIXED ({b.jira_key}): {b.title}" for b in fixed]
        lines += [fence("\n".join(rows))] if rows else ["None."]
        lines += [f"Not checked: {unchecked}"] if unchecked else []
        lines += [f"Not found in Jira (left FILED): {', '.join(missing)}"] if missing else []
    n = len(assigned) if not isinstance(assigned, str) else 0
    parts = [_plural(n, "assigned ticket"), _plural(len(open_runs), "open run"), _plural(len(waiting), "staged draft")]
    parts.append(_plural(len(asked), "open question"))
    if fixed and not isinstance(fixed, str):
        parts.append(f"{_plural(len(fixed), 'bug')} FIXED")
    return mask(clean("\n".join(lines))) + "\n", ", ".join(parts)
