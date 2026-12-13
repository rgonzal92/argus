"""Probe plumbing: the values just outside each constraint, the renderer, and the `probe` command running
the registered probes in a Session through `env_seed.WriteEnv` on the active Lease.
Target aiming and Restore safety live on `WriteEnv`'s interface in test_env_seed.py; defects in test_defects.py."""

from unittest.mock import AsyncMock, Mock

import msgspec
import pytest
from playwright.async_api import Page

from argus.codemap.impact import Constraint
from argus.core.config import SeedConfig
from argus.core.enums import FixtureStatus, Severity
from argus.core.models import BugObservation, ProbeResult
from argus.integrations import probes
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import WriteEnv, teardown
from argus.integrations.netlayer import NetConfig
from argus.integrations.session import LeaseBrowser, Session, SessionError
from synthetic_twin.app.server import LIVE_UNIT, Twin
from twin_browser import BROWSER, TwinStore, app_url, main_frame, new_run, seed_recipes

SETTINGS = f"/devices/units/{LIVE_UNIT}/settings"


async def _save_settings(lease: Lease) -> None:
    """Save the unit settings form unchanged (Edit, then Save) on the page already open, and wait for the toast."""
    frame = main_frame(await lease.page())
    await frame.get_by_test_id("UnitSettings-edit-button").click()
    await frame.get_by_test_id("UnitSettings-save-button").click()
    await frame.get_by_test_id("Toast-message-display").filter(has_text="Settings saved").wait_for()
    await lease.network.idle()


def test_values_just_outside_each_constraint() -> None:
    def outside(rule: str, value: str) -> list[object]:
        return [v for v, _ in probes._outside(Constraint(node="V", field="f", rule=rule, value=value))]

    assert outside("max", "10000000000") == [10000000001]
    assert outside("max_length", "65536") == [] and outside("max_length", "-1") == []
    assert outside("min", "0") == [-1] and outside("min", ">0") == [0]
    assert outside("max", "10") == [11] and outside("max", "<10") == [10]
    assert outside("max_length", "3") == ["xxxx"] and outside("min_length", "2") == ["x"]
    assert outside("enum", "PUBLIC|STAFF") == [probes.NOT_IN_ENUM]
    assert outside("min", "0.5") == [0.49] and outside("min", ">0.5") == [0.5]
    assert outside("max", "2.5") == [2.51] and outside("max", "<2.5") == [2.5]
    assert outside("max", "n") == [] and outside("max", "inf") == [] and outside("min_length", "1.5") == []
    assert outside("required", "") == ["", None]
    assert outside("regex", "^a$") == ["!!!argus-invalid!!!"] and outside("regex", "^!") == ["argus invalid 0"]
    assert outside("regex", ".*") == [] and outside("regex", "(") == []
    assert outside("regex", '@"^[^<>]*$') == [] and outside("regex", "Patterns.Name") == []
    formats = ("email", "uuid", "date", "date-time", "uri", "URL", "credit_card")
    bad = ["not-an-email", "not-a-uuid", "not-a-date", "not-a-datetime", "not a uri", "not a uri", "0000000000000000"]
    assert [v for t in formats for v in outside("type", t)] == bad and outside("type", "int32") == []


@pytest.mark.asyncio
async def test_oversized_length_is_explained_before_provision() -> None:
    result = await probes.boundary_inputs(
        Mock(),
        Mock(),
        target="Save",
        constraints=[Constraint(node="V", field="name", rule="max_length", value="2000000000")],
    )
    assert not result.ran and "65536" in result.reason


def test_render_lists_findings_and_created_records() -> None:
    bug = BugObservation(route_pattern="/x", title="t", symptom="s", severity=Severity.HIGH)
    text = probes.render(ProbeResult(probe="p", ran=True, reason="r", findings=(bug,), created_ids=("7",)))
    assert text.splitlines() == ["probe p: ran (r)", "finding: t: s", "created (in the fixtures ledger): 7"]


@BROWSER
async def test_the_probe_command_runs_dispatched_probes(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    assert set(probes.PROBE_NAMES) >= {
        "nav_resilience",
        "network_fault",
        "boundary_inputs",
        "double_submit",
    }
    recipes = tuple(seed_recipes(twin).values())
    runner = probes.dispatcher(
        admin,
        probes.ProbeEnv(
            writes=lambda s: WriteEnv(
                s.conn, s.cas, admin.network.cfg.policy, SeedConfig(recipes=tuple(recipes)), s.base_url, s.run_id
            )
        ),
    )
    s = Session(
        LeaseBrowser(admin, twin_store.conn, twin.origin("app"), twin_store.run_id, None, "explorer", None),
        twin_store.conn,
        twin_store.cas,
        base_url=twin.origin("app"),
        run_id=twin_store.run_id,
        run_probe=runner,
    )
    await s.goto("/devices/units")
    assert "probe nav_resilience: ran (back, forward and reload held)" in await s.probe("nav_resilience")
    assert "probe network_fault: not run (name the call" in await s.probe("network_fault")
    await s.goto("/zone-reports")  # the page that does not handle a failed call (README "Planted defects")
    assert "unhandled" in await s.probe("network_fault", "ZoneReportStats")
    refused = await s.probe("boundary_inputs", "UpdateUnitSettings")  # the pool's policy is not reviewed
    assert "probe boundary_inputs: not run (the deny list has not been reviewed" in refused
    with pytest.raises(SessionError, match="unknown probe 'no_such_probe'"):
        await s.probe("no_such_probe")


@BROWSER
async def test_boundary_inputs_uses_the_active_lease(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    page = await admin.page()  # capture the settings form's call once, as admin
    await page.goto(app_url(twin, SETTINGS))
    await _save_settings(admin)

    recipes = tuple(seed_recipes(twin).values())
    airflow = Constraint(node="UnitSettingsInput", field="airflowLimit", rule="max", value="200")
    env = probes.ProbeEnv(
        writes=lambda s: WriteEnv(
            s.conn, s.cas, admin.network.cfg.policy, SeedConfig(recipes=tuple(recipes)), s.base_url, s.run_id
        ),
        constraints=lambda _pid: [airflow],
    )
    run_id = new_run(twin_store)
    s = Session(
        LeaseBrowser(admin, twin_store.conn, twin.origin("app"), run_id, None, "explorer", None),
        twin_store.conn,
        twin_store.cas,
        base_url=twin.origin("app"),
        run_id=run_id,
        run_probe=probes.dispatcher(admin, env),
    )
    await s.goto(SETTINGS)
    old_cfg: NetConfig = admin.network.cfg
    reviewed = msgspec.structs.replace(old_cfg.policy, deny=msgspec.structs.replace(old_cfg.policy.deny, reviewed_ms=1))
    admin.network.cfg = msgspec.structs.replace(old_cfg, policy=reviewed)
    try:
        out = await s.probe("boundary_inputs", "UpdateUnitSettings")
    finally:
        admin.network.cfg = old_cfg
    assert "probe boundary_inputs: ran" in out and "airflowLimit=201 accepted" in out, out
    done = await teardown(twin_store.conn, lambda _: admin.network, run_id)
    assert [(f.kind, st) for f, st in done] == [("unit", FixtureStatus.TORN_DOWN)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503])
async def test_navigation_probe_reports_reload_errors(status: int) -> None:
    page = Mock(spec=Page, url="https://example.com/items")
    page.go_back.return_value = page.go_forward.return_value = None
    page.reload.return_value = Mock(status=status)
    lease = Mock(spec=Lease, network=Mock(), context=Mock())
    lease.page.return_value = page
    lease.network.idle = AsyncMock()
    result = await probes.nav_resilience(lease, base_url=page.url, via="/", route="/items")
    assert result.ran and bool(result.findings) == (status == 503)
    if result.findings:
        assert "reload loaded HTTP 503" in result.findings[0].symptom
    lease.context.remove_listener.assert_called_once_with(*lease.context.on.call_args.args)


@pytest.mark.asyncio
@pytest.mark.parametrize("hits,broken", [(0, False), (1, False), (1, True)])
async def test_network_probe_distinguishes_unmatched_handled_and_broken(hits: int, broken: bool) -> None:
    frame = Mock(url="https://example.com/items")
    row = {"kind": "bad_text", "rule": "text", "selector": "span", "message": "NaN"}
    frame.evaluate = AsyncMock(return_value=[row] if broken else [])
    page = Mock(spec=Page, url=frame.url, frames=[frame])
    lease = Mock(spec=Lease, network=Mock(), context=Mock())
    lease.page.return_value = page
    lease.network.idle = AsyncMock()
    lease.network.arm_fault.return_value.hits = hits
    session = Mock(spec=Session, base_url=page.url)
    run = probes.dispatcher(lease, probes.ProbeEnv(writes=Mock()))
    text = await run(session, "network_fault", "GET /items")
    assert ("no call matched" if not hits else "unhandled: NaN" if broken else "handled: GET /items") in text
    assert ("finding:" in text) == broken
    lease.network.disarm.assert_called_once_with()
