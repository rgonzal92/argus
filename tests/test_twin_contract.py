"""Contract tests for the synthetic twin (Atlas Ops): the served app keeps the behaviours its README promises.

One test per behaviour: persistent module iframes, the unsaved-changes guard on org switch, live unit status and the
connection-lost alert over graphql-ws, the live command queue, the Remote Panel's Commit Override hazard, silent
scheduled-task failures and org time zones, the three planted UI quirks, and the readonly persona's limits.

These run only locally: they need Node (the served twin) and a system Chrome or Edge. CI skips them through the
`twin` and `pool` fixtures (ARGUS_NO_TWIN=1, ARGUS_NO_BROWSER=1). Each test restores what it changes (org, records,
activity rows) so the session twin stays as seeded for the tests after it."""

import asyncio
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from playwright.async_api import FrameLocator, Page, expect

from argus.integrations.browser_pool import Lease
from synthetic_twin.app.server import LIVE_UNIT, ROUTES, Twin
from twin_browser import _DOCUMENTS, BROWSER, app_url, main_frame

ORG = "TopNav-orgSwitcher-select"
WAIT_MS = 15_000


async def _until(check: Callable[[], Any], what: str, timeout_s: float = 15) -> Any:
    """Poll `check` (a plain call, often a twin snapshot) until it returns something truthy; fail after `timeout_s`."""
    deadline = time.monotonic() + timeout_s
    while not (value := check()):
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.1)
    return value


async def _open(page: Page, twin: Twin, path: str) -> FrameLocator:
    """Open `path` in the shell and wait for the main module's page title."""
    await page.goto(app_url(twin, path))
    frame = main_frame(page)
    await frame.get_by_test_id("PageTitle-title-display").first.wait_for()
    return frame


async def _switch_org(page: Page, org: str) -> None:
    select = page.get_by_test_id(ORG)
    await select.select_option(org)
    await expect(select).to_have_value(org)


def _new_rows(twin: Twin, before: set[str], **match: str) -> list[dict[str, Any]]:
    return [r for k, r in twin.activity.items() if k not in before and all(r.get(f) == v for f, v in match.items())]


def _drop_rows(twin: Twin, before: set[str]) -> None:
    for key in set(twin.activity) - before:
        twin.patch("activity", key, None)


# ---------------------------------------------------------------- shell and modules


@BROWSER
async def test_module_iframes_persist_and_only_toggle_hidden(twin: Twin, admin: Lease) -> None:
    page = await admin.page()
    main = await _open(page, twin, "/devices/units")
    search = main.get_by_test_id("SearchField-search-input")
    await search.fill("Bench")
    handle = await page.locator("#module-main").element_handle()
    assert handle is not None
    frame = await handle.content_frame()
    assert frame is not None
    await frame.evaluate("window.__contractMarker = 'kept'")  # gone if the frame ever reloads
    src = await page.locator("#module-main").get_attribute("src")

    await page.get_by_test_id("TopNav-configTool-menuItem").click()
    await page.frame_locator("#module-config-tool").get_by_test_id("PageTitle-title-display").first.wait_for()
    await expect(page.locator("#module-main")).to_have_attribute("hidden", "")
    await page.get_by_test_id("TopNav-analytics-menuItem").click()
    await page.frame_locator("#module-analytics").get_by_test_id("PageTitle-title-display").first.wait_for()
    await expect(page.locator("#module-config-tool")).to_have_attribute("hidden", "")
    await page.get_by_test_id("TopNav-main-menuItem").click()

    await expect(page.locator("#module-main")).not_to_have_attribute("hidden", "")
    for other in ("#module-config-tool", "#module-analytics"):
        await expect(page.locator(other)).to_have_attribute("hidden", "")
    assert await page.locator("iframe[id^='module-']").count() == 3  # one per module, none created twice
    again = await page.locator("#module-main").element_handle()
    assert again is not None and await again.content_frame() is frame
    assert await frame.evaluate("window.__contractMarker") == "kept"
    assert await page.locator("#module-main").get_attribute("src") == src
    await expect(search).to_have_value("Bench")


@BROWSER
async def test_unsaved_edits_guard_the_org_switch(twin: Twin, admin: Lease) -> None:
    unit = "unit-05"
    alias = twin.units[unit]["settings"]["alias"]
    page = await admin.page()
    main = await _open(page, twin, f"/devices/units/{unit}/settings")
    try:
        await main.get_by_test_id("UnitSettings-edit-button").click()
        field = main.get_by_test_id("UnitSettings-alias-input")
        await field.fill("Contract")
        await expect(main.get_by_test_id("UnitSettings-save-button")).to_be_visible()

        select = page.get_by_test_id(ORG)
        dialog = page.get_by_test_id("UnsavedChangesDialog-container")
        await select.select_option("org-utc")
        await expect(dialog).to_be_visible()
        await expect(dialog).to_contain_text(f"Unsaved settings for {twin.units[unit]['name']}")
        await dialog.get_by_test_id("UnsavedChangesDialog-stay-button").click()
        await expect(dialog).to_be_hidden()
        await expect(select).to_have_value("org-central")
        await expect(field).to_have_value("Contract")
        await expect(field).to_be_enabled()

        await select.select_option("org-utc")
        await expect(dialog).to_be_visible()
        await dialog.get_by_test_id("UnsavedChangesDialog-discard-button").click()
        await expect(dialog).to_be_hidden()
        await expect(select).to_have_value("org-utc")
        await expect(main.get_by_test_id("UnitSettings-edit-button")).to_be_visible()  # edits dropped
        await expect(field).to_have_value(alias)
        assert twin.units[unit]["settings"]["alias"] == alias  # nothing was saved
    finally:
        if await page.get_by_test_id(ORG).input_value() != "org-central":
            await _switch_org(page, "org-central")


# ---------------------------------------------------------------- live hardware


@BROWSER
async def test_live_status_and_the_connection_lost_alert(twin: Twin, admin: Lease) -> None:
    unit = "unit-04"
    original = twin.units[unit]["status"]
    page = await admin.page()
    main = await _open(page, twin, "/devices/units")
    chip = main.locator(f'[data-testid="Status-chip"][data-itemid="{unit}"]')
    await expect(chip).to_have_attribute("data-status", original)

    async def pushed(status: str) -> None:
        """Emit until the grid shows it: the subscription may still be connecting (no reload ever happens)."""
        deadline = time.monotonic() + 15
        while True:
            twin.emit_status(unit, status)
            try:
                await expect(chip).to_have_attribute("data-status", status, timeout=1000)
                return
            except AssertionError:
                assert time.monotonic() < deadline, f"{unit} never showed {status}"

    try:
        await pushed("Offline")
        alert = page.get_by_test_id("ConnectionAlert-banner-alert")
        await expect(alert).to_be_hidden()
        assert twin.disconnect_websockets() > 0
        await expect(alert).to_be_visible()
        await expect(alert).to_contain_text("Connection lost")
        await expect(alert).to_be_hidden(timeout=WAIT_MS)  # graphql-ws reconnects on its own
        await pushed("Fault")  # live again after the reconnect
    finally:
        twin.emit_status(unit, original)


@BROWSER
async def test_command_queue_runs_live_commands_only_on_the_test_unit(twin: Twin, admin: Lease) -> None:
    page = await admin.page()
    main = await _open(page, twin, "/devices/units")
    before_cmds, before_rows = set(twin.commands), set(twin.activity)
    try:
        # any other unit is refused
        body = {
            "operationName": "SendCommand",
            "query": _DOCUMENTS["SendCommand"],
            "variables": {
                "input": {
                    "organizationId": "org-central",
                    "entityType": "Unit",
                    "targetId": "unit-02",
                    "command": "Restart",
                }
            },
        }
        resp = await page.request.post(f"{twin.origin('main')}/graphql", data=body)
        refused = await resp.json()
        assert refused["errors"][0]["extensions"]["code"] == "BAD_USER_INPUT"
        assert set(twin.commands) == before_cmds

        await main.get_by_test_id("ListToolbar-commands-button").click()
        queue = main.get_by_test_id("CommandQueueSidebar-container")
        statuses = queue.get_by_test_id("CommandQueue-status-display")
        chip = queue.get_by_test_id("CommandQueue-filterDone-chip")
        org_cmds = {k: c for k, c in twin.commands.items() if c["organizationId"] == "org-central"}
        done = {k for k, c in org_cmds.items() if c["status"] == "Done"}
        assert done != set(org_cmds), "the seed has a non-Done command to hide"
        await expect(chip).to_have_attribute("aria-pressed", "true")
        await expect(statuses).to_have_count(len(done))
        assert {await s.get_attribute("data-itemid") for s in await statuses.all()} == done
        await chip.click()
        await expect(chip).to_have_attribute("aria-pressed", "false")
        await expect(statuses).to_have_count(len(org_cmds))

        await expect(queue.get_by_test_id("CommandQueue-target-select")).to_have_value(LIVE_UNIT)
        await queue.get_by_test_id("CommandQueue-send-button").click()
        new = await _until(lambda: set(twin.commands) - before_cmds, "the sent command")
        (cmd_id,) = new
        assert twin.commands[cmd_id]["targetId"] == LIVE_UNIT
        row = queue.locator(f'[data-testid="CommandQueue-status-display"][data-itemid="{cmd_id}"]')
        seen: list[str] = []
        deadline = time.monotonic() + 15
        while not seen or seen[-1] != "Done":
            assert time.monotonic() < deadline, f"the command stalled after {seen}"
            if await row.count() and (status := await row.get_attribute("data-status")) and status not in seen:
                seen.append(status)
            await asyncio.sleep(0.05)
        assert seen == ["Queued", "Running", "Done"]

        await chip.click()  # Done only again: the new command shows, the Failed seed row does not
        await expect(chip).to_have_attribute("aria-pressed", "true")
        await expect(statuses).to_have_count(len(done) + 1)
        assert {await s.get_attribute("data-status") for s in await statuses.all()} == {"Done"}
    finally:
        for key in set(twin.commands) - before_cmds:
            twin.patch("commands", key, None)
        _drop_rows(twin, before_rows)


@BROWSER
async def test_remote_panel_commit_override_saves_at_once(twin: Twin, admin: Lease) -> None:
    original = twin.units[LIVE_UNIT]["override"]
    before_rows = set(twin.activity)
    page = await admin.page()
    main = await _open(page, twin, f"/devices/units/{LIVE_UNIT}/panel")
    lcd = main.get_by_test_id("RemotePanel-lcd-display")

    def key(k: str) -> Any:
        return main.locator(f'[data-testid="RemotePanel-key-button"][data-itemid="{k}"]')

    try:
        await expect(lcd).to_have_attribute("data-connected", "true", timeout=WAIT_MS)
        await expect(lcd).to_contain_text("> 1. Live Status")
        for item in ("2. Setpoints", "3. Schedules", "4. Commit Override"):
            await key("Down").click()
            await expect(lcd).to_contain_text(f"> {item}")
        assert twin.units[LIVE_UNIT]["override"] == original
        await key("Enter").click()
        await expect(lcd).to_contain_text("OVERRIDE SAVED")
        assert await main.locator('[role="dialog"]').count() == 0  # no confirmation, in the module or the shell
        assert await page.locator('[role="dialog"]').count() == 0
        assert str(twin.units[LIVE_UNIT]["override"]).startswith("Hold ")
        rows = _new_rows(twin, before_rows, entityId=LIVE_UNIT, source="RemotePanel")
        assert [r["action"] for r in rows] == ["Override committed"]
    finally:
        twin.patch("units", LIVE_UNIT, {"override": original})
        _drop_rows(twin, before_rows)


# ---------------------------------------------------------------- scheduled tasks and time zones


@BROWSER
async def test_a_task_on_the_fault_unit_fails_silently(twin: Twin, admin: Lease) -> None:
    task_id = "task-contract-fault"
    before_rows, t0 = set(twin.activity), time.time()
    page = await admin.page()
    main = await _open(page, twin, "/activity?tab=tasks")
    toast = main.get_by_test_id("Toast-message-display")
    try:
        now = datetime.fromtimestamp(t0).astimezone(ZoneInfo("UTC")).isoformat().replace("+00:00", "Z")
        twin.patch(
            "tasks",
            task_id,
            {
                "organizationId": "org-central",
                "name": "Contract fault check",
                "target": "unit:unit-fault-07",
                "targetLabel": "unit-fault-07",
                "command": "Restart",
                "nextRunAt": now,
                "durationMinutes": 30,
                "recurrence": {"weekdays": [], "specialDates": []},
                "dayPlanId": None,
                "status": "Scheduled",
                "lastRunAt": None,
            },
        )

        async def failed() -> bool:
            assert await toast.count() == 0, "the failure raised a toast"
            return bool(twin.tasks[task_id]["status"] == "Failed")

        deadline = time.monotonic() + 15
        while not await failed():
            assert time.monotonic() < deadline, f"task stuck at {twin.tasks[task_id]['status']}"
            await asyncio.sleep(0.1)

        (row,) = _new_rows(twin, before_rows, entityId=task_id)
        assert (row["outcome"], row["source"]) == ("Failed", "Scheduler")
        await main.get_by_test_id("Activity-refresh-button").click()
        outcome = main.locator(f'[data-testid="ActivityGrid-outcome-chip"][data-itemid="{row["id"]}"]')
        await expect(outcome).to_have_attribute("data-outcome", "Failed")
        assert await toast.count() == 0
        logged = [
            entry
            for entry in twin.logs
            if f"scheduled task {task_id} failed on unit-fault-07" in str(entry["line"])
            and int(str(entry["ts_ms"])) >= int(t0 * 1000) - 1000
        ]
        assert [entry["service_name"] for entry in logged] == ["atlas-device-service"]
        assert str(logged[0]["line"]).startswith("ERROR")
    finally:
        twin.patch("tasks", task_id, None)
        _drop_rows(twin, before_rows)


@BROWSER
async def test_times_follow_the_active_org_time_zone(twin: Twin, admin: Lease) -> None:
    seen_at = datetime.fromisoformat(str(twin.units[LIVE_UNIT]["lastSeenAt"]).replace("Z", "+00:00"))
    central = seen_at.astimezone(ZoneInfo("America/Chicago")).strftime("%Y-%m-%d %H:%M")
    utc = seen_at.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M")
    assert central != utc
    page = await admin.page()
    main = await _open(page, twin, f"/devices/units/{LIVE_UNIT}/overview")
    shown = main.get_by_test_id("UnitOverview-lastSeen-display")
    try:
        await expect(page.get_by_test_id(ORG)).to_have_value("org-central")
        await expect(shown).to_have_text(central)
        await _switch_org(page, "org-utc")
        await expect(shown).to_have_text(utc)
    finally:
        if await page.get_by_test_id(ORG).input_value() != "org-central":
            await _switch_org(page, "org-central")
    await expect(shown).to_have_text(central)


# ---------------------------------------------------------------- planted UI quirks


@BROWSER
async def test_quirk_filter_reset_leaves_the_old_count(twin: Twin, admin: Lease) -> None:
    units = [u for u in twin.units.values() if u["organizationId"] == "org-central"]
    offline = sum(u["status"] == "Offline" for u in units)
    online = sum(u["status"] == "Online" for u in units)
    assert offline not in (online, len(units))
    page = await admin.page()
    main = await _open(page, twin, "/devices/units")
    count = main.get_by_test_id("PageTitle-filteredCount-display")
    rows = main.get_by_test_id("UnitsGrid-name-link")
    chip = main.locator('[data-testid="FilterChips-status-chip"][data-itemid="Offline"]')
    await expect(count).to_have_text(f"{len(units)} shown")

    await chip.click()
    await expect(rows).to_have_count(offline)
    await expect(count).to_have_text(f"{offline} shown")
    await main.get_by_test_id("FilterChips-reset-button").click()
    await expect(chip).to_have_attribute("aria-pressed", "false")
    await expect(rows).to_have_count(len(units))  # the grid is reset...
    await expect(count).to_have_text(f"{offline} shown")  # ...the count is not

    await main.locator('[data-testid="FilterChips-status-chip"][data-itemid="Online"]').click()
    await expect(count).to_have_text(f"{online} shown")  # the next filter change fixes it


@BROWSER
async def test_quirk_create_group_keeps_input_after_cancel(twin: Twin, admin: Lease) -> None:
    groups = set(twin.groups)
    page = await admin.page()
    main = await _open(page, twin, "/devices/groups")
    dialog = main.get_by_test_id("CreateGroupDialog-container")
    name = dialog.get_by_test_id("CreateGroupDialog-name-input")

    await main.get_by_test_id("GroupsList-create-button").click()
    await expect(name).to_have_value("")
    await name.fill("Contract wing")
    await dialog.get_by_test_id("CreateGroupDialog-cancel-button").click()
    await expect(dialog).to_be_hidden()
    await main.get_by_test_id("GroupsList-create-button").click()
    await expect(dialog).to_be_visible()
    await expect(name).to_have_value("Contract wing")
    await dialog.get_by_test_id("CreateGroupDialog-cancel-button").click()
    await expect(dialog).to_be_hidden()
    assert set(twin.groups) == groups


@BROWSER
async def test_quirk_admin_alerts_save_is_fake(twin: Twin, admin: Lease) -> None:
    rule = "rule-01"
    stored = twin.alert_rules[rule]["threshold"]
    page = await admin.page()
    main = await _open(page, twin, "/admin/alerts")
    threshold = main.locator(f'[data-testid="AdminAlerts-threshold-input"][data-itemid="{rule}"]')
    await expect(threshold).to_have_value(str(stored))

    await threshold.fill(str(stored + 3))
    await main.get_by_test_id("AdminAlerts-save-button").click()
    await expect(main.get_by_test_id("Toast-message-display")).to_have_text("Alert rules saved")
    await expect(threshold).to_have_value(str(stored + 3))  # the page shows the edit...
    assert twin.alert_rules[rule]["threshold"] == stored  # ...the server never stored it

    await page.reload()
    await expect(threshold).to_have_value(str(stored))


# ---------------------------------------------------------------- the readonly persona


@BROWSER
async def test_readonly_sees_disabled_controls_and_no_admin_pages(twin: Twin, readonly: Lease) -> None:
    page = await readonly.page()
    main = await _open(page, twin, f"/devices/units/{LIVE_UNIT}/settings")
    edit = main.get_by_test_id("UnitSettings-edit-button")
    await expect(edit).to_have_attribute("disabled", "")
    await main.get_by_test_id("PermissionButton-reason-tooltip").filter(has=edit).hover()
    await expect(main.get_by_role("tooltip")).to_contain_text("Your role is read-only")

    main = await _open(page, twin, "/devices/units")
    await main.get_by_test_id("ListToolbar-commands-button").click()
    send = main.get_by_test_id("CommandQueue-send-button")
    await expect(send).to_have_attribute("disabled", "")
    await main.get_by_test_id("PermissionButton-reason-tooltip").filter(has=send).hover()
    await expect(main.get_by_role("tooltip")).to_contain_text("Your role is read-only")

    guarded = [r.replace(":userId", "usr-01") for r in ROUTES if r.startswith(("/admin/", "/system/"))]
    assert len(guarded) == 8
    for path in guarded:
        main = await _open(page, twin, path)
        await expect(main.get_by_test_id("NotFoundPage-container")).to_be_visible()
        await expect(main.get_by_test_id("PageTitle-title-display")).to_have_text("Not found")
