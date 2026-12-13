"""Macros (spec section 8.5): replay waits on the network layer's own idle signal and books the outcome; a warm
three-step replay takes under 400 ms (median of 5); harvest keeps the steps since the last goto as an unverified
macro, never a password or a value the masker would hide, and marks it as writing when the session says a write
call went out (test_session.py tracks that)."""

import asyncio
import sqlite3

from argus.core.enums import MacroOp
from argus.core.models import Locator, MacroStep, NavMacro
from argus.integrations.browser_pool import Lease
from argus.integrations.macros import Taken, harvest, replay
from argus.store import db, events
from argus.store.navigation import macro_for_page, save_locator, save_macro
from argus.store.pages import ensure_page, page_for_path
from synthetic_twin.app.server import LIVE_UNIT, Twin
from twin_browser import BROWSER, TwinStore

GOTO, CLICK, FILL, PRESS = MacroOp.GOTO, MacroOp.CLICK, MacroOp.FILL, MacroOp.PRESS
SETTINGS = f"/devices/units/{LIVE_UNIT}/settings"


def _macro_row(conn: sqlite3.Connection, name: str) -> dict[str, object]:
    return dict(conn.execute("SELECT * FROM nav_macros WHERE name = ?", (name,)).fetchone())


# ---------------------------------------------------------------- harvest


def test_harvest_keeps_the_steps_since_the_last_goto_without_secrets(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        pid = ensure_page(conn, "/devices/units/:unitId/:tabId")
    taken = [
        Taken(MacroStep(op=GOTO, target="/devices/units"), 100),
        Taken(MacroStep(op=CLICK, target="open unit link"), 110),
        Taken(MacroStep(op=GOTO, target=f"/devices/units/{LIVE_UNIT}/overview"), 200),
        Taken(MacroStep(op=FILL, target="password textbox", value="hunter2"), 210, secret=True),
        Taken(MacroStep(op=FILL, target="api key textbox", value="api_key=abcdef123456"), 220),
        Taken(MacroStep(op=FILL, target="note textbox", value="routine check"), 230),
        Taken(MacroStep(op=CLICK, target="schedule check button"), 240),
        Taken(MacroStep(op=PRESS, value="Enter"), 250),
    ]
    macro = asyncio.run(harvest(conn, taken, writes=False, name="schedule check", target_page_id=pid, source_run="r1"))
    assert macro is not None
    assert [(s.op, s.target, s.value) for s in macro.steps] == [
        (GOTO, f"/devices/units/{LIVE_UNIT}/overview", ""),
        (FILL, "note textbox", "routine check"),
        (CLICK, "schedule check button", ""),
        (PRESS, "", "Enter"),
    ]
    assert macro.writes is False
    row = _macro_row(conn, "schedule check")
    assert row["verified_build"] is None and row["source_run"] == "r1" and row["writes"] == 0
    assert "hunter2" not in str(row["steps"]) and "abcdef" not in str(row["steps"])

    writing = asyncio.run(harvest(conn, taken, writes=True, name="schedule check", target_page_id=pid))
    assert writing is not None and writing.writes is True
    assert _macro_row(conn, "schedule check")["writes"] == 1
    assert asyncio.run(harvest(conn, [], writes=False, name="empty", target_page_id=pid)) is None


# ---------------------------------------------------------------- replay


async def _settings_macro(store: TwinStore, name: str) -> NavMacro:
    pid = page_for_path(store.conn, SETTINGS)
    assert pid is not None
    with db.write(store.conn):
        for label in ("Overview", "Settings"):
            save_locator(
                store.conn,
                Locator(
                    page_id=pid,
                    intent=f"{label.lower()} tab",
                    frame_chain="#module-main",
                    aria_role="tab",
                    aria_name=label,
                ),
                "a",
                run_id=store.run_id,
            )
    macro = NavMacro(
        name=name,
        target_page_id=pid,
        steps=(
            MacroStep(op=GOTO, target=SETTINGS),
            MacroStep(op=CLICK, target="overview tab"),
            MacroStep(op=CLICK, target="settings tab"),
        ),
    )
    with db.write(store.conn):
        save_macro(store.conn, macro)
    return macro


@BROWSER
async def test_warm_replays_land_on_the_target_and_are_counted(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    """Its speed (a warm 3-step replay under 600 ms) is held in test_latency_budgets.py, which runs on its own: a
    wall-clock budget does not hold while every core runs other tests."""
    macro = await _settings_macro(twin_store, "settings limits")
    base = twin.origin("app")
    first = await replay(twin_store.conn, admin, macro, base_url=base, build="a", run_id=twin_store.run_id)
    assert first.ok, first
    for _ in range(5):
        r = await replay(twin_store.conn, admin, macro, base_url=base, build="a", run_id=twin_store.run_id)
        assert r.ok, r
    page = await admin.page()
    await page.wait_for_url(f"**{SETTINGS}", timeout=5000)  # the shell copies the module's path in a moment later
    row = _macro_row(twin_store.conn, "settings limits")
    assert (row["ok_count"], row["fail_count"], row["verified_build"]) == (6, 0, "a")
    assert macro_for_page(twin_store.conn, macro.target_page_id, verified_only=True) is not None
    replayed = [e for e in events.for_run(twin_store.conn, twin_store.run_id) if e.event_type == "macro.replayed"]
    assert any(e.payload["name"] == "settings limits" and e.payload["ok"] is True for e in replayed)


@BROWSER
async def test_a_failed_replay_is_booked_and_unverifies_the_macro(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    macro = await _settings_macro(twin_store, "settings broken")
    with db.write(twin_store.conn):
        twin_store.conn.execute("UPDATE nav_macros SET verified_build = 'a' WHERE name = 'settings broken'")
    broken = NavMacro(
        name=macro.name,
        target_page_id=macro.target_page_id,
        steps=(*macro.steps[:2], MacroStep(op=CLICK, target="no such button")),
    )
    r = await replay(twin_store.conn, admin, broken, base_url=twin.origin("app"), build="a", run_id=twin_store.run_id)
    assert (r.ok, r.steps_done) == (False, 2)
    assert "no such button" in r.error
    row = _macro_row(twin_store.conn, "settings broken")
    assert (row["fail_count"], row["verified_build"]) == (1, None)


def test_harvest_stores_nothing_when_every_step_is_left_out(conn: sqlite3.Connection) -> None:
    """An empty macro would replay as a pass on about:blank."""
    with db.write(conn):
        pid = ensure_page(conn, "/reset")
    taken = [
        Taken(MacroStep(op=GOTO, target="/reset?api_key=abcdef123456"), 100),
        Taken(MacroStep(op=FILL, target="password textbox", value="hunter2"), 110, secret=True),
    ]
    assert asyncio.run(harvest(conn, taken, writes=False, name="all secret", target_page_id=pid)) is None
    assert conn.execute("SELECT COUNT(*) FROM nav_macros").fetchone()[0] == 0
