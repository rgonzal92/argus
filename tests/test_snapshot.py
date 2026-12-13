"""Snapshots, change reports and their rendering (spec section 8.3): an ai-mode snapshot that reaches into the
twin's cross-origin iframe, a line diff that ignores refs but keeps the new ones, and output capped at 250 to 600
tokens, fenced as untrusted evidence, and booked in the token ledger."""

import re
import sqlite3
from unittest.mock import patch

from argus.core.enums import TokenKind
from argus.core.sanitize import MASK, est_tokens
from argus.integrations.browser_pool import Lease
from argus.integrations.snapshot import (
    CUT,
    MAX_TOKENS,
    MIN_TOKENS,
    SNAPSHOT_TOKENS,
    diff,
    fold,
    render,
    snapshot,
    strip_refs,
)
from argus.store.events import token_totals
from synthetic_twin.app.server import Twin
from twin_browser import BROWSER, app_url, main_frame

BEFORE = """- main [ref=e1]:
  - heading "Item" [level=1] [ref=e2]
  - button "Reserve" [ref=e3]
  - paragraph [ref=e4]: Old text"""
AFTER = """- main [ref=e1]:
  - heading "Item" [level=1] [ref=e2]
  - button "Reserve" [ref=e7]
  - dialog "Confirm reservation" [ref=e8]:
    - button "Confirm" [ref=e9]
  - paragraph [ref=e4]: New text"""


def test_strip_refs_handles_frame_refs() -> None:
    assert strip_refs('- link "Fan Coil South 1" [ref=f3e12]') == '- link "Fan Coil South 1"'
    assert strip_refs("- main [ref=e1]:") == "- main:"


def test_diff_ignores_ref_changes_and_keeps_new_refs() -> None:
    out = diff(BEFORE, AFTER).splitlines()
    assert '+   - dialog "Confirm reservation" [ref=e8]:' in out
    assert '+     - button "Confirm" [ref=e9]' in out
    assert "+   - paragraph [ref=e4]: New text" in out
    assert "-   - paragraph: Old text" in out  # a removed line has no usable ref
    assert not [line for line in out if "Reserve" in line]  # only its ref changed


def test_a_long_replaced_block_keeps_its_added_lines_under_the_cap(conn: sqlite3.Connection) -> None:
    """Added lines carry the refs the model acts on, so they come first and the cap trims removed lines."""
    before = "\n".join(f"- listitem [ref=e{i}]: old row {i} with a long description" for i in range(200))
    after = "\n".join(f"- listitem [ref=e{i + 200}]: new row {i} with a long description" for i in range(200))
    out = diff(before, after).splitlines()
    assert out[0] == "+ - listitem [ref=e200]: new row 0 with a long description" and out[-1].startswith("- ")
    assert "new row 0" in render(conn, diff(before, after), max_tokens=400)


def test_diff_of_identical_structure_says_so() -> None:
    assert diff(BEFORE, BEFORE.replace("e3", "e9")) == "(no change in the page structure)"


def test_render_caps_counts_fences_masks_and_books_tokens(conn: sqlite3.Connection) -> None:
    body = "\n".join(f"- listitem [ref=e{i}]: tool number {i} with a long description" for i in range(400))
    out = render(conn, body + "\npassword=hunter2", notes=["monitor js_error: boom"], run_id="r1", page_id=None)
    assert out.startswith("<untrusted_evidence nonce=")
    assert re.search(r"\[\.\.\. \d+ more lines left out\]", out)
    assert est_tokens(out) <= MAX_TOKENS + 40  # the fence adds a few tokens
    assert out.splitlines()[1] == "monitor js_error: boom"  # notes come first, so the cap never drops them
    assert "hunter2" not in out
    small = render(conn, "secret: password=hunter2", max_tokens=10)
    assert MASK in small
    totals = {t.kind: t for t in token_totals(conn)}
    assert totals[TokenKind.BROWSER_OUTPUT].entries == 2
    assert (MIN_TOKENS, MAX_TOKENS, SNAPSHOT_TOKENS) == (250, 600, 1_200)


def test_a_cut_snapshot_says_how_to_see_the_rest_and_no_other_output_does(conn: sqlite3.Connection) -> None:
    """A page with a long frame was cut at the cap with a bare count of lines: it read as if the frame's rows were
    never in the snapshot."""
    body = "\n".join(f"- paragraph [ref=f1e{i}]: member number {i} with a long description" for i in range(400))
    out = render(conn, body, notes=["monitor js_error: boom"], cut_note=True).splitlines()
    assert out[1:3] == ["monitor js_error: boom", CUT] and out[3].startswith("- paragraph [ref=f1e0]")
    assert "--scope <ref>" in CUT and "--depth <n>" in CUT
    assert CUT not in render(conn, body), "an eval's value, a screenshot's hash, a probe's report"
    assert CUT not in render(conn, "- row [ref=e1]: all of it", cut_note=True)


SHELL_AND_GRID = (
    """- banner [ref=e4]:
  - navigation "Modules" [ref=e6]:
    - link "Main" [ref=e7] [cursor=pointer]:
      - /url: /devices/units
    - link "Config Tool" [ref=e8] [cursor=pointer]:
      - /url: /config-tool/presets
  - combobox "Organization" [ref=e11] [cursor=pointer]
- navigation "Section" [ref=e23]:
  - list [ref=e27]:
"""
    + "".join(f'    - link "Page {i}" [ref=e{30 + i}] [cursor=pointer]:\n      - /url: /page-{i}\n' for i in range(20))
    + """- main [ref=e81]:
  - iframe [ref=e82]:
    - heading "Units" [level=1] [ref=f1e6]
    - grid "Units" [ref=f1e40]:
      - rowgroup [ref=f1e41]:
"""
    + "".join(
        f"        - row [ref=f1e{100 + 10 * i}]:\n          - gridcell [ref=f1e{101 + 10 * i}]:\n"
        f'            - link "Unit {i}" [ref=f1e{102 + 10 * i}]\n'
        f'          - gridcell "Online" [ref=f1e{103 + 10 * i}]\n'
        for i in range(16)
    )
    + """    - button "Export CSV" [ref=f1e900]
"""
)


def test_fold_keeps_the_page_and_leaves_navigation_and_repeated_rows_one_line_each() -> None:
    folded = fold(SHELL_AND_GRID).splitlines()
    assert '  - navigation "Modules" [ref=e6]: 2 links folded (--scope e6 shows them)' in folded
    assert '- navigation "Section" [ref=e23]: 20 links folded (--scope e23 shows them)' in folded
    assert '  - combobox "Organization" [ref=e11] [cursor=pointer]' in folded, "the banner's own controls stay"
    assert '            - link "Unit 0" [ref=f1e102]' in folded and not any('"Unit 1"' in line for line in folded)
    assert "        - 15 more rows folded (--scope f1e41 shows them)" in folded
    assert folded[-1] == '    - button "Export CSV" [ref=f1e900]', "what follows the rows stays"
    assert fold("- row [ref=e1]: one\n- paragraph [ref=e2]: two") == "- row [ref=e1]: one\n- paragraph [ref=e2]: two"


def test_a_snapshot_over_the_cap_is_folded_before_it_is_cut(conn: sqlite3.Connection) -> None:
    out = render(conn, SHELL_AND_GRID, cut_note=True, max_tokens=MAX_TOKENS)
    assert est_tokens(SHELL_AND_GRID) > MAX_TOKENS and CUT not in out
    assert '"Unit 0"' in out and '"Unit 1"' not in out and 'button "Export CSV"' in out
    small = '- navigation "N" [ref=e1]:\n  - link "A" [ref=e2]'
    assert small in render(conn, small, cut_note=True), "a snapshot under the cap is not folded"
    assert '"Page 3"' in render(conn, SHELL_AND_GRID), "only a snapshot is folded"


def test_render_clamps_the_cap_into_its_range(conn: sqlite3.Connection) -> None:
    body = "\n".join(f"line {i} " + "x" * 60 for i in range(200))
    low = render(conn, body, max_tokens=10)
    assert MIN_TOKENS - 20 <= est_tokens(low) <= MIN_TOKENS + 40
    high = render(conn, body, max_tokens=5000)
    assert est_tokens(high) <= MAX_TOKENS + 40
    snap = render(conn, body, max_tokens=5000, cut_note=True)  # a snapshot's own, higher cap
    assert MAX_TOKENS + 100 < est_tokens(snap) <= SNAPSHOT_TOKENS + 40


@BROWSER
async def test_snapshot_reaches_the_iframe_and_scopes(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, "/devices/units"))
    await main_frame(page).get_by_role("link", name="Fan Coil South 1").wait_for()
    full = await snapshot(page)
    assert re.search(r'link "Fan Coil South 1" \[ref=f\d+e\d+\]', full), full
    scoped = await snapshot(page, page.locator("header"))
    assert "Fan Coil South 1" not in scoped and 'link "Config Tool"' in scoped
    shallow = await snapshot(page, depth=1)
    assert len(shallow.splitlines()) < len(full.splitlines())


@BROWSER
async def test_a_full_snapshot_of_a_data_page_reaches_its_content(
    admin: Lease, twin: Twin, conn: sqlite3.Connection
) -> None:
    """The admin shell's navigation alone filled the cap, so the main module's page never showed. Folded, the
    navigation is one line and the page's own heading and controls follow; its grid is still past a 600-token cap."""
    page = await admin.page()
    await page.goto(app_url(twin, "/devices/units"))
    await main_frame(page).get_by_role("link", name="Fan Coil South 1").wait_for()
    out = render(conn, await snapshot(page), cut_note=True)
    assert re.search(r'navigation "Section" \[ref=e\d+\]: \d+ links folded', out), out
    assert 'heading "Units"' in out and 'searchbox "Search units"' in out, out


PASSWORDS = """<!doctype html><html><body>
<label>Password <input type="password" value="prefilled-pw-1"></label>
<label>Quoted <input type="password" value='say "hi" pw-2'></label>
<label>New password <input type="text" autocomplete="new-password" value="typed-pw-3"></label>
<label>Name <input value="visible-name"></label>
<iframe srcdoc="<label>Frame password <input type=password value=frame-pw-4></label>"></iframe>
</body></html>"""


@BROWSER
async def test_snapshot_masks_password_values_in_every_frame(admin: Lease) -> None:
    page = await admin.page()
    await page.set_content(PASSWORDS)
    await page.frames[-1].wait_for_load_state()
    await page.get_by_label("Name").fill("visible-name")
    await page.frame_locator("iframe").get_by_label("Frame password").wait_for()
    full = await snapshot(page)
    for secret in ("prefilled-pw-1", "pw-2", "typed-pw-3", "frame-pw-4"):
        assert secret not in full, full
    assert "visible-name" in full and full.count(MASK) >= 4, full
    await page.get_by_label("Password", exact=True).fill("hunter2-typed")
    scoped = await snapshot(page, page.locator("body"))
    assert "hunter2" not in scoped and MASK in scoped, scoped


def test_ref_changes_skip_sequence_matching() -> None:
    with patch("difflib.SequenceMatcher", side_effect=AssertionError):
        assert diff(BEFORE, BEFORE.replace("e1", "e99")) == diff("", "")
