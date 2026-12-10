"""INBOX.md (`inbox`, spec 4.1): the tickets assigned in Jira, the open Runs with their next step, STAGED Drafts,
open blocking questions, and the bug status changes this read of Jira made. Read-only; Jira's text is fenced."""

import sqlite3
from collections.abc import Sequence
from typing import Any, NamedTuple

from argus.core.enums import DraftStatus
from argus.core.models import Bug, Draft, JsonValue
from argus.core.sanitize import clean, fence, mask
from argus.engine import fsm
from argus.store import decisions, drafts, events, runs


class Ticket(NamedTuple):
    key: str
    summary: str
    status: str
    done: bool  # its status category is Done


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def tickets(found: JsonValue) -> list[Ticket]:
    """The issues `acli jira workitem search --json` printed: a list, or an object holding one under 'issues'."""
    items = _obj(found).get("issues", []) if isinstance(found, dict) else found
    out = []
    for item in items if isinstance(items, list) else []:
        fields, key = _obj(_obj(item).get("fields")), _obj(item).get("key")
        state = _obj(fields.get("status"))
        if isinstance(key, str):
            done = _obj(state.get("statusCategory")).get("key") == "done"
            out.append(Ticket(key, str(fields.get("summary") or ""), str(state.get("name") or "-"), done))
    return out


def staged(conn: sqlite3.Connection) -> list[Draft]:
    """STAGED Drafts a `run report` staged (its run.transition event names the Draft)."""
    named = events.of_type(conn, fsm.TRANSITION_EVENT)
    ids = dict.fromkeys(str(e.payload["draft_id"]) for e in named if e.payload.get("draft_id"))
    return [d for d in (drafts.get(conn, i) for i in ids) if d and d.status is DraftStatus.STAGED]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' * (n != 1)}"


def inbox(conn: sqlite3.Connection, assigned: Sequence[Ticket] | str, fixed: Sequence[Bug]) -> tuple[str, str]:
    """(INBOX.md, its one-line summary). `assigned` is the search's tickets, or why Jira could not be read."""
    open_runs, waiting = runs.open_runs(conn), staged(conn)
    asked = {
        d.decision_id: (d, r.run_id) for r in open_runs for d in decisions.open_blocking(conn, r.ticket_key, r.run_id)
    }
    lines = ["# Inbox", "", "## Assigned in Jira", ""]
    if isinstance(assigned, str):
        lines.append(f"Jira was not read: {assigned}")
    else:
        rows = [f"- {t.key}: {t.summary} [{t.status}]" for t in assigned]
        lines.append(fence("\n".join(rows)) if rows else "None.")
    lines += ["", "## Open Runs", ""]
    lines += [f"- {r.run_id} {r.status}: {fsm.next_step(conn, r.run_id)}" for r in open_runs] or ["None."]
    lines += ["", "## Staged drafts", ""]
    lines += [f"- {d.draft_id} {d.action} on {d.target_key}: argus bug publish --preview {d.draft_id}" for d in waiting]
    lines += [] if waiting else ["None."]
    lines += ["", "## Open blocking questions", ""]
    rows = [f"- {d.question} -> argus run plan {r} --answer {i} <answer>" for i, (d, r) in asked.items()]
    lines += [fence("\n".join(rows))] if rows else ["None."]
    lines += ["", "## Bug status changes", ""]
    lines += [f"- {b.bug_id} FILED -> FIXED ({b.jira_key}): {b.title}" for b in fixed] or ["None."]
    n = len(assigned) if not isinstance(assigned, str) else 0
    parts = [_plural(n, "assigned ticket"), _plural(len(open_runs), "open run"), _plural(len(waiting), "staged draft")]
    parts += [_plural(len(asked), "open question")] + [_plural(len(fixed), "bug") + " FIXED"] * bool(fixed)
    return mask(clean("\n".join(lines))) + "\n", ", ".join(parts)
