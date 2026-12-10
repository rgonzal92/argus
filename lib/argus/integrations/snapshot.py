"""What the model sees of a page (spec section 8.3): the ai-mode aria snapshot with element refs, a change report
that compares two snapshots line by line with the refs stripped, and the rendering every browser output goes
through: notes first, then the body, cleaned, masked, capped at 250 to 600 tokens with a count of what was cut,
fenced as untrusted evidence, and booked in the token ledger as `browser_output`.

`snapshot` is the only place argus takes an aria snapshot. Any aria snapshot of a frame, in ai or default mode,
replaces the snapshot that frame's refs resolve against (measured on Playwright 1.65), so internal code finds
elements with selector queries and DOM evaluation only, and the model's refs stay valid."""

import difflib
import re
import sqlite3
from collections.abc import Sequence

from playwright.async_api import Locator, Page

from argus.core.enums import TokenKind
from argus.core.sanitize import est_tokens, for_model
from argus.store.events import record_tokens

MIN_TOKENS, MAX_TOKENS = 250, 600
SNAPSHOT_TIMEOUT_MS = 10_000
NO_CHANGE = "(no change in the page structure)"
_REF = re.compile(r" \[ref=(?:f\d+)?e\d+\]")


async def snapshot(page: Page, scope: Locator | None = None, depth: int | None = None) -> str:
    """The ai-mode snapshot of the page, iframes included, or of one element's subtree. Refs that it does not
    show stop resolving in the frames it covers."""
    target = scope if scope is not None else page
    return await target.aria_snapshot(mode="ai", depth=depth, timeout=SNAPSHOT_TIMEOUT_MS)


def strip_refs(text: str) -> str:
    return _REF.sub("", text)


def diff(before: str, after: str) -> str:
    """The lines that changed, compared without refs: every added line first, keeping its new ref so the model
    can act on it, then the removed lines without one, since their elements are gone. A cap trims removals."""
    old, new_raw = before.splitlines(), after.splitlines()
    new = [strip_refs(line) for line in new_raw]
    added: list[str] = []
    removed: list[str] = []
    matcher = difflib.SequenceMatcher(None, [strip_refs(line) for line in old], new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":  # a delete has no new lines, an insert no old ones
            removed += [f"- {strip_refs(line)}" for line in old[i1:i2]]
            added += [f"+ {line}" for line in new_raw[j1:j2]]
    return "\n".join(added + removed) or NO_CHANGE


def render(
    conn: sqlite3.Connection,
    body: str,
    *,
    notes: Sequence[str] = (),
    max_tokens: int = MAX_TOKENS,
    run_id: str | None = None,
    page_id: int | None = None,
) -> str:
    """One browser output. Notes (monitor hits, refusals, offered intents) come first, so the cap trims the body
    and never them; the cap is kept within 250 to 600 tokens."""
    cap = min(max(max_tokens, MIN_TOKENS), MAX_TOKENS)
    out = for_model("\n".join([*notes, body]), cap)
    record_tokens(conn, TokenKind.BROWSER_OUTPUT, est_tokens(out), run_id=run_id, page_id=page_id)
    return out
