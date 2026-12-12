"""Probe plumbing: the values just outside each constraint, the renderer, and the `probe` command running
the registered probes in a Session through `env_seed.WriteEnv` (borrowing a Lease of a recipe's Persona).
Target aiming and Restore safety live on `WriteEnv`'s interface in test_env_seed.py; defects in test_defects.py."""

import contextlib
import secrets
from collections.abc import AsyncIterator

import msgspec
import pytest
from playwright.async_api import StorageState

from argus.codemap.impact import Constraint
from argus.core.config import GuardPolicy
from argus.core.enums import FixtureStatus, Severity
from argus.core.models import BugObservation, ProbeResult
from argus.integrations import probes
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.env_seed import WriteEnv, teardown
from argus.integrations.netlayer import NetConfig
from argus.integrations.session import Session, SessionError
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


def test_render_lists_findings_and_created_records() -> None:
    bug = BugObservation(route_pattern="/x", title="t", symptom="s", severity=Severity.HIGH)
    text = probes.render(ProbeResult(probe="p", ran=True, reason="r", findings=(bug,), created_ids=("7",)))
    assert text.splitlines() == ["probe p: ran (r)", "finding: t: s", "created (in the fixtures ledger): 7"]


@BROWSER
async def test_the_probe_command_runs_dispatched_probes(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    assert set(probes.PROBE_NAMES) >= {
        "nav_resilience",
        "network_fault",
        "auth_matrix",
        "boundary_inputs",
        "double_submit",
    }
    recipes = tuple(seed_recipes(twin).values())
    runner = probes.dispatcher(
        probes.ProbeEnv(
            writes=lambda s: WriteEnv(s.conn, s.cas, s.lease.network.cfg.policy, recipes, s.base_url, s.run_id)
        )
    )
    s = Session(
        admin, twin_store.conn, twin_store.cas, base_url=twin.origin("app"), run_id=twin_store.run_id, run_probe=runner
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
async def test_auth_matrix_borrows_lazily_and_releases_every_borrowed_lease(
    admin: Lease, twin: Twin, twin_store: TwinStore, pool: Pool, personas: dict[str, StorageState]
) -> None:
    borrowed: list[str] = []

    @contextlib.asynccontextmanager
    async def borrow(persona: str) -> AsyncIterator[Lease]:
        lease = await pool.lease(f"matrix-{persona}-{secrets.token_hex(4)}", personas.get(persona), persona=persona)
        borrowed.append(lease.lease_id)
        try:
            yield lease
        finally:
            await pool.release(lease.lease_id)

    recipes = tuple(seed_recipes(twin).values())
    runner = probes.dispatcher(
        probes.ProbeEnv(
            writes=lambda s: WriteEnv(
                s.conn,
                s.cas,
                s.lease.network.cfg.policy,
                recipes,
                s.base_url,
                s.run_id,
                personas=("readonly", "anon"),
                borrow=borrow,
            )
        )
    )
    run_id = new_run(twin_store)
    s = Session(admin, twin_store.conn, twin_store.cas, base_url=twin.origin("app"), run_id=run_id, run_probe=runner)
    await s.goto("/devices/units")
    assert "the deny list has not been reviewed" in await s.probe("auth_matrix")
    assert borrowed == []  # unreviewed deny list: zero extra Persona Leases opened

    old_cfg: NetConfig = admin.network.cfg
    reviewed_policy: GuardPolicy = msgspec.structs.replace(
        old_cfg.policy, deny=msgspec.structs.replace(old_cfg.policy.deny, reviewed_ms=1)
    )
    admin.network.cfg = msgspec.structs.replace(old_cfg, policy=reviewed_policy)
    try:
        # Still zero Leases borrowed on a page with no captured sensitive calls
        assert "probe auth_matrix: not run (no sensitive call" in await s.probe("auth_matrix")
        assert borrowed == []

        # Capture a covered sensitive call on the unit settings page -> extra Leases borrowed & released
        await s.goto(SETTINGS)
        await _save_settings(admin)
        assert "probe auth_matrix: ran" in await s.probe("auth_matrix")
    finally:
        admin.network.cfg = old_cfg
    assert len(borrowed) == 2 and not set(borrowed) & set(pool.leases())
    await teardown(twin_store.conn, lambda _: admin.network, run_id)


@BROWSER
async def test_boundary_inputs_borrows_a_lease_of_the_recipes_persona(
    admin: Lease, readonly: Lease, twin: Twin, twin_store: TwinStore, pool: Pool, personas: dict[str, StorageState]
) -> None:
    page = await admin.page()  # capture the settings form's call once, as admin
    await page.goto(app_url(twin, SETTINGS))
    await _save_settings(admin)
    borrowed: list[Lease] = []

    @contextlib.asynccontextmanager
    async def borrow(persona: str) -> AsyncIterator[Lease]:
        lease = await pool.lease(f"seeder-{secrets.token_hex(4)}", personas.get(persona), persona=persona)
        borrowed.append(lease)
        try:
            yield lease
        finally:
            await pool.release(lease.lease_id)

    recipes = tuple(seed_recipes(twin).values())
    airflow = Constraint(node="UnitSettingsInput", field="airflowLimit", rule="max", value="200")
    env = probes.ProbeEnv(
        writes=lambda s: WriteEnv(
            s.conn, s.cas, s.lease.network.cfg.policy, recipes, s.base_url, s.run_id, borrow=borrow
        ),
        constraints=lambda _pid: [airflow],
    )
    run_id = new_run(twin_store)
    s = Session(
        readonly,
        twin_store.conn,
        twin_store.cas,
        base_url=twin.origin("app"),
        run_id=run_id,
        run_probe=probes.dispatcher(env),
    )
    await s.goto(SETTINGS)
    old_cfg: NetConfig = readonly.network.cfg
    reviewed = msgspec.structs.replace(old_cfg.policy, deny=msgspec.structs.replace(old_cfg.policy.deny, reviewed_ms=1))
    readonly.network.cfg = msgspec.structs.replace(old_cfg, policy=reviewed)
    try:
        out = await s.probe("boundary_inputs", "UpdateUnitSettings")
    finally:
        readonly.network.cfg = old_cfg
    assert "probe boundary_inputs: ran" in out and "airflowLimit=201 refused" in out, out
    assert [b.persona for b in borrowed] == ["admin"] and borrowed[0].lease_id not in pool.leases()
    done = await teardown(twin_store.conn, lambda _: admin.network, run_id)
    assert [(f.kind, st) for f, st in done] == [("unit", FixtureStatus.TORN_DOWN)]
