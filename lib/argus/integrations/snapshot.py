"""What the model sees of a page (spec section 8.3): the ai-mode aria snapshot with element refs, a change report
that compares two snapshots line by line with the refs stripped, and the rendering every browser output goes
through: notes first, then the body, cleaned, masked, capped at 250 to 600 tokens (a snapshot: 1,200, its
navigation and repeated rows folded first) with a count of what was cut, fenced as untrusted evidence, and booked in
the token ledger as `browser_output`.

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

MIN_TOKENS, MAX_TOKENS, SNAPSHOT_TOKENS = 250, 600, 1_200
SNAPSHOT_TIMEOUT_MS = 10_000
NO_CHANGE = "(no change in the page structure)"
CUT = (  # a long page reads as if a frame's rows were missing: they were cut, and this is how to see them
    "[cut to fit: a snapshot with --scope <ref> shows that part whole (an iframe's ref: what is in the frame);"
    " --depth <n> shows fewer levels]"
)
_REF = re.compile(r" \[ref=(?:f\d+)?e\d+\]")
_LINE = re.compile(r"( *)- (\w+)(?:[^\[]*\[ref=((?:f\d+)?e\d+)\])?")  # indent, role, ref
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
    normalized = [strip_refs(line) for line in old]
    if normalized == new:
        return NO_CHANGE
    added: list[str] = []
    removed: list[str] = []
    matcher = difflib.SequenceMatcher(None, normalized, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":  # a delete has no new lines, an insert no old ones
            removed += [f"- {strip_refs(line)}" for line in old[i1:i2]]
            added += [f"+ {line}" for line in new_raw[j1:j2]]
    return "\n".join(added + removed) or NO_CHANGE


def fold(body: str) -> str:
    """A snapshot's navigation landmarks and the repeats of a run of sibling rows, each left as one line naming the
    ref whose --scope shows it whole: a page's chrome and long tables no longer fill the cap before its content."""
    lines, out, parents, i = body.splitlines(), [], [""], 0
    while i < len(lines):
        m = _LINE.match(lines[i])
        ind, role, ref = (len(m[1]), m[2], m[3] or "") if m else (0, "", "")
        end = next((j for j in range(i + 1, len(lines)) if len(lines[j]) - len(lines[j].lstrip()) <= ind), len(lines))
        del parents[ind // 2 + 1 :]
        if role == "navigation":
            links = sum(line.lstrip().startswith("- link ") for line in lines[i:end])
            out.append(f"{lines[i].rstrip(':')}: {links} links folded (--scope {ref} shows them)")
        elif role == "row":
            out += lines[i:end]
            rows, nxt = 0, end
            while (n := _LINE.match(lines[nxt]) if nxt < len(lines) else None) and (len(n[1]), n[2]) == (ind, "row"):
                rows += 1
                nxt = next(
                    (j for j in range(nxt + 1, len(lines)) if not lines[j].startswith(" " * (ind + 1))), len(lines)
                )
            out += [f"{' ' * ind}- {rows} more rows folded (--scope {parents[-1] or '<its table>'} shows them)"] * bool(
                rows
            )
            end = nxt
        else:
            out.append(lines[i])
            parents += [""] * (ind // 2 + 1 - len(parents)) + [ref]
            end = i + 1
        i = end
    return "\n".join(out)


def render(
    conn: sqlite3.Connection,
    body: str,
    *,
    notes: Sequence[str] = (),
    max_tokens: int | None = None,
    run_id: str | None = None,
    page_id: int | None = None,
    cut_note: bool = False,
) -> str:
    """One browser output. Notes (monitor hits, refusals, offered intents) come first, so the cap trims the body
    and never them; the cap is kept within 250 to 600 tokens. With `cut_note` (a snapshot) it is 250 to 1,200, and
    a body over the cap is folded (`fold`), then led by how to see the rest if it still is."""
    top = SNAPSHOT_TOKENS if cut_note else MAX_TOKENS
    cap = min(max(max_tokens or top, MIN_TOKENS), top)
    body = fold(body) if cut_note and est_tokens("\n".join([*notes, body])) > cap else body
    how = [CUT] if cut_note and est_tokens("\n".join([*notes, body])) > cap else []
    out = for_model("\n".join([*notes, *how, body]), cap)
    record_tokens(conn, TokenKind.BROWSER_OUTPUT, est_tokens(out), run_id=run_id, page_id=page_id)
    return out
