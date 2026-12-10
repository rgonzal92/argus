"""Probe plumbing: the values just outside each constraint, the renderer, and the `probe` command running the
registered probes in a session. The defects the probes find are in test_defects.py."""

from collections.abc import Iterator

import pytest

from argus.codemap.impact import Constraint
from argus.core.enums import Severity
from argus.core.models import BugObservation, ProbeResult
from argus.integrations import probes
from argus.integrations.browser_pool import Lease
from argus.integrations.session import PROBES, Session
from synthetic_twin.app.server import Twin
from twin_browser import *  # noqa: F403
from twin_browser import BROWSER, TwinStore, seed_recipes


@pytest.fixture
def registered(twin: Twin) -> Iterator[None]:
    saved = dict(PROBES)
    probes.register(probes.ProbeEnv(recipes=tuple(seed_recipes(twin).values())))
    yield
    PROBES.clear()
    PROBES.update(saved)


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
async def test_the_probe_command_runs_registered_probes(
    admin: Lease, twin: Twin, twin_store: TwinStore, registered: None
) -> None:
    assert set(PROBES) >= {"nav_resilience", "network_fault", "auth_matrix", "boundary_inputs", "double_submit"}
    s = Session(admin, twin_store.conn, twin_store.cas, base_url=twin.origin("app"), run_id=twin_store.run_id)
    await s.goto("/catalog")
    assert "probe nav_resilience: ran (back, forward and reload held)" in await s.probe("nav_resilience")
    assert "probe network_fault: not run (name the call" in await s.probe("network_fault")
    assert "unhandled" in await s.probe("network_fault", "CatalogItems")
    refused = await s.probe("boundary_inputs", "UpdateLoanLimits")  # the pool's policy is not reviewed
    assert "probe boundary_inputs: not run (the deny list has not been reviewed" in refused
