"""What the model sees of a page (spec section 8.3): the ai-mode aria snapshot with element refs, a change report
that compares two snapshots line by line with the refs stripped, and the rendering every browser output goes
through: notes first, then the body, cleaned, masked, capped at 250 to 600 tokens with a count of what was cut,
fenced as untrusted evidence, and booked in the token ledger as `browser_output`.

`snapshot` is the only place argus takes an aria snapshot. Any aria snapshot of a frame, in ai or default mode,
replaces the snapshot that frame's refs resolve against (measured on Playwright 1.65), so internal code finds
elements with selector queries and DOM evaluation only, and the model's refs stay valid.

The snapshot prints a textbox's value, a password's too: before it is returned, the value of every password input
(type=password, or an autocomplete naming a password) in every frame is read from the DOM and replaced by the mask,
as written and as JSON would quote it."""

import difflib
import json
import re
import sqlite3
from collections.abc import Sequence

from playwright.async_api import Error, Locator, Page

from argus.core.enums import TokenKind
from argus.core.sanitize import MASK, est_tokens, for_model
from argus.store.events import record_tokens

MIN_TOKENS, MAX_TOKENS = 250, 600
SNAPSHOT_TIMEOUT_MS = 10_000
NO_CHANGE = "(no change in the page structure)"
CUT = (  # a long page reads as if a frame's rows were missing: they were cut, and this is how to see them
    "[cut to fit: a snapshot with --scope <ref> shows that part whole (an iframe's ref: what is in the frame);"
    " --depth <n> shows fewer levels]"
)
_REF = re.compile(r" \[ref=(?:f\d+)?e\d+\]")
MASKED_INPUTS = "input[type=password i], input[autocomplete*=password i]"


async def snapshot(page: Page, scope: Locator | None = None, depth: int | None = None) -> str:
    """The ai-mode snapshot of the page, iframes included, or of one element's subtree. Refs that it does not
    show stop resolving in the frames it covers."""
    target = scope if scope is not None else page
    text = await target.aria_snapshot(mode="ai", depth=depth, timeout=SNAPSHOT_TIMEOUT_MS)
    return hide_passwords(text, await password_values(page))


async def password_values(page: Page) -> set[str]:
    """The values of the password inputs in every frame, open shadow roots included. A frame that detaches or
    navigates meanwhile is skipped."""
    values: set[str] = set()
    for frame in page.frames:
        try:
            values.update(await frame.locator(MASKED_INPUTS).evaluate_all("els => els.map(e => e.value)"))
        except Error:
            continue
    return values - {""}


def hide_passwords(text: str, values: set[str]) -> str:
    """Each value, as written and JSON-quoted (without its quotes), replaced by the mask; longest first."""
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(json.dumps(value, ensure_ascii=False)[1:-1], MASK).replace(value, MASK)
    return text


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
    cut_note: bool = False,
) -> str:
    """One browser output. Notes (monitor hits, refusals, offered intents) come first, so the cap trims the body
    and never them; the cap is kept within 250 to 600 tokens. With `cut_note` (a snapshot), a body over the cap
    is led by how to see the rest."""
    cap = min(max(max_tokens, MIN_TOKENS), MAX_TOKENS)
    how = [CUT] if cut_note and est_tokens("\n".join([*notes, body])) > cap else []
    out = for_model("\n".join([*notes, *how, body]), cap)
    record_tokens(conn, TokenKind.BROWSER_OUTPUT, est_tokens(out), run_id=run_id, page_id=page_id)
    return out
