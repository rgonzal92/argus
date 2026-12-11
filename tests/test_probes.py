"""Probe plumbing: the values just outside each constraint, aiming a captured call at a seeded or designated record,
the renderer, and the `probe` command running the registered probes in a session (borrowing a lease of a recipe's
persona). The defects the probes find are in test_defects.py."""

import secrets

import msgspec
import pytest
from playwright.async_api import StorageState

from argus.codemap.impact import Constraint
from argus.core.config import GuardPolicy
from argus.core.enums import FixtureStatus, Severity
from argus.core.models import ApiCall, BugObservation, JsonValue, ProbeResult
from argus.integrations import probes
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.env_seed import teardown
from argus.integrations.netlayer import NetConfig
from argus.integrations.session import Session, SessionError
from synthetic_twin.app.server import Twin
from twin_browser import BROWSER, RESTORE_LIMITS, TwinStore, app_url, members_frame, new_run, seed_recipes


def _cap(url: str, body: JsonValue, operation: str = "") -> probes._Captured:
    call = ApiCall(page_id=1, method="DELETE" if body is None else "POST", path_pattern="/x", is_write=True)
    return probes._Captured(msgspec.structs.replace(call, operation=operation), url, body)


def test_aim_binds_the_route_parameter_the_id_keys_and_the_recipes_scope(twin: Twin) -> None:
    recipes, gql, members = seed_recipes(twin), twin.origin("app") + "/graphql", twin.origin("members")
    item = recipes["item"]
    update = _cap(gql, {"operationName": "UpdateItem", "variables": {"branch": "south", "id": "42"}}, "UpdateItem")
    assert probes._aim(update, item, "UpdateItem", "105") == (
        gql,
        {"operationName": "UpdateItem", "variables": {"branch": "north", "id": "105"}},
    )
    limits = _cap(gql, {"variables": {"branch": "south", "input": {"itemId": "1", "maxLoans": 5}}})
    aimed = probes._aim(limits, item, "UpdateLoanLimits", "105")
    assert aimed is not None and aimed[1] == {
        "variables": {"branch": "north", "input": {"itemId": "105", "maxLoans": 5}}
    }
    member = _cap(f"{members}/api/members/7", None)
    assert probes._aim(member, recipes["member"], "DELETE /api/members/:memberId", "105") == (
        f"{members}/api/members/105",
        None,
    )
    elsewhere = _cap(gql, {"variables": {"id": "42", "target": "42"}})  # the captured id stays where argus cannot bind
    assert probes._aim(elsewhere, item, "UpdateItem", "105") is None
    unbound = _cap(gql, {"variables": {"target": "42"}})  # no id argus knows how to bind
    assert probes._aim(unbound, item, "UpdateItem", "105") is None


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
    assert outside("regex", ".*") == [] and outside("regex", "(") == []  # matches anything; not a pattern
    assert (
        outside("regex", '@"^[^<>]*$') == [] and outside("regex", "Patterns.Name") == []
    )  # C# text as codemap keeps it
    formats = ("email", "uuid", "date", "date-time", "uri", "URL", "credit_card")
    bad = ["not-an-email", "not-a-uuid", "not-a-date", "not-a-datetime", "not a uri", "not a uri", "0000000000000000"]
    assert [v for t in formats for v in outside("type", t)] == bad and outside("type", "int32") == []


def test_aim_at_a_designated_record_needs_a_bound_position() -> None:
    gql = "http://app.example.com/graphql"
    same = _cap(gql, {"variables": {"branch": "south", "input": {"itemId": "1", "maxLoans": 1}}})
    assert probes._aim(same, RESTORE_LIMITS, "UpdateLoanLimits", "1") == (
        gql,
        {"variables": {"branch": "north", "input": {"itemId": "1", "maxLoans": 1}}},
    )
    other = _cap(gql, {"variables": {"input": {"itemId": "2", "maxLoans": 1}}})
    assert probes._aim(other, RESTORE_LIMITS, "UpdateLoanLimits", "1") is not None
    leak = _cap(gql, {"variables": {"input": {"itemId": "2", "copyOf": "2", "maxLoans": 1}}})
    assert probes._aim(leak, RESTORE_LIMITS, "UpdateLoanLimits", "1") is None  # item 2 is still in the call
    unbound = _cap(gql, {"variables": {"input": {"maxLoans": 1}}})  # '1' is there, but only as a value
    assert probes._aim(unbound, RESTORE_LIMITS, "UpdateLoanLimits", "1") is None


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
    runner = probes.dispatcher(probes.ProbeEnv(recipes=tuple(seed_recipes(twin).values())))
    s = Session(
        admin, twin_store.conn, twin_store.cas, base_url=twin.origin("app"), run_id=twin_store.run_id, run_probe=runner
    )
    await s.goto("/catalog")
    assert "probe nav_resilience: ran (back, forward and reload held)" in await s.probe("nav_resilience")
    assert "probe network_fault: not run (name the call" in await s.probe("network_fault")
    assert "unhandled" in await s.probe("network_fault", "CatalogItems")
    refused = await s.probe("boundary_inputs", "UpdateLoanLimits")  # the pool's policy is not reviewed
    assert "probe boundary_inputs: not run (the deny list has not been reviewed" in refused
    with pytest.raises(SessionError, match="unknown probe 'no_such_probe'"):
        await s.probe("no_such_probe")


@BROWSER
async def test_auth_matrix_skips_borrowing_when_unreviewed_and_releases_when_reviewed(
    admin: Lease, twin: Twin, twin_store: TwinStore, pool: Pool, personas: dict[str, StorageState]
) -> None:
    borrowed: list[str] = []

    async def lease_for(persona: str) -> Lease:
        lease = await pool.lease(f"matrix-{persona}-{secrets.token_hex(4)}", personas.get(persona), persona=persona)
        borrowed.append(lease.lease_id)
        return lease

    async def release(lease: Lease) -> None:
        await pool.release(lease.lease_id)

    runner = probes.dispatcher(probes.ProbeEnv(personas=("readonly", "anon"), lease_for=lease_for, release=release))
    s = Session(
        admin, twin_store.conn, twin_store.cas, base_url=twin.origin("app"), run_id=twin_store.run_id, run_probe=runner
    )
    await s.goto("/catalog")
    assert "the deny list has not been reviewed" in await s.probe("auth_matrix")
    assert borrowed == []  # unreviewed deny list: no extra Persona Leases opened

    old_cfg: NetConfig = admin.network.cfg
    reviewed_policy: GuardPolicy = msgspec.structs.replace(
        old_cfg.policy, deny=msgspec.structs.replace(old_cfg.policy.deny, reviewed_ms=1)
    )
    admin.network.cfg = msgspec.structs.replace(old_cfg, policy=reviewed_policy)
    try:
        assert "probe auth_matrix: not run (no sensitive call" in await s.probe("auth_matrix")
    finally:
        admin.network.cfg = old_cfg
    assert len(borrowed) == 2 and not set(borrowed) & set(pool.leases())


@BROWSER
async def test_boundary_inputs_borrows_a_lease_of_the_recipes_persona(
    admin: Lease, readonly: Lease, twin: Twin, twin_store: TwinStore, pool: Pool, personas: dict[str, StorageState]
) -> None:
    page = await admin.page()  # capture the settings form's call once, as admin
    await page.goto(app_url(twin, "/catalog/items/1/settings"))
    await members_frame(page).get_by_test_id("save-limits").click()
    await members_frame(page).get_by_role("status").filter(has_text="Saved").wait_for()
    await admin.network.idle()
    borrowed: list[Lease] = []

    async def lease_for(persona: str) -> Lease:
        borrowed.append(await pool.lease(f"seeder-{secrets.token_hex(4)}", personas.get(persona), persona=persona))
        return borrowed[-1]

    async def release(lease: Lease) -> None:
        await pool.release(lease.lease_id)

    max_loans = Constraint(node="UpdateLoanLimitsInput", field="maxLoans", rule="max", value="10")
    env = probes.ProbeEnv(
        recipes=lambda: tuple(seed_recipes(twin).values()),
        constraints=lambda _pid: [max_loans],
        lease_for=lease_for,
        release=release,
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
    await s.goto("/catalog/items/1/settings")
    old_cfg: NetConfig = readonly.network.cfg
    reviewed = msgspec.structs.replace(old_cfg.policy, deny=msgspec.structs.replace(old_cfg.policy.deny, reviewed_ms=1))
    readonly.network.cfg = msgspec.structs.replace(old_cfg, policy=reviewed)
    try:
        out = await s.probe("boundary_inputs", "UpdateLoanLimits")
    finally:
        readonly.network.cfg = old_cfg
    assert "probe boundary_inputs: ran" in out and "maxLoans=11 refused" in out, out  # readonly may not save it
    assert [b.persona for b in borrowed] == ["admin"] and borrowed[0].lease_id not in pool.leases()
    done = await teardown(twin_store.conn, lambda _: admin.network, run_id)  # the item admin seeded
    assert [(f.kind, st) for f, st in done] == [("item", FixtureStatus.TORN_DOWN)]
