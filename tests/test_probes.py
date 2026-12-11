"""Probe plumbing: the values just outside each constraint, the renderer, and the `probe` command running the
registered probes in a session. The defects the probes find are in test_defects.py."""

import secrets

import msgspec
import pytest
from playwright.async_api import StorageState

from argus.codemap.impact import Constraint
from argus.core.config import GuardPolicy
from argus.core.enums import Severity
from argus.core.models import ApiCall, BugObservation, JsonValue, ProbeResult
from argus.integrations import probes
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.netlayer import NetConfig
from argus.integrations.session import Session, SessionError
from synthetic_twin.app.server import Twin
from twin_browser import *  # noqa: F403
from twin_browser import BROWSER, TwinStore, seed_recipes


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
    assert outside("required", "") == [] and outside("regex", "^a$") == [] and outside("max", "n") == []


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
