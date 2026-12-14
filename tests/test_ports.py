"""engine/ports.py: what the engine is handed instead of importing it. The adapters below are the shapes the
real ones (codemap.impact, integrations.jira) must fit; mypy checks the fit."""

import asyncio
import sqlite3
from collections.abc import Collection, Sequence

from argus.codemap.impact import ImpactHit, MapFacts
from argus.core.enums import PrepassResult, Severity, SignalKind
from argus.core.fingerprint import content_hash
from argus.core.models import BugObservation, MonitorHit
from argus.engine import ports
from argus.engine.ports import CodeFacts, EnvReport, Hit, PageCheck, PageOutcome, PageTask


class FakeFacts:
    def touched_files(self, ticket_key: str) -> set[str]:
        return {"web:src/dashboard/DashboardPage.tsx"}

    def impact_of_files(self, files: Collection[str]) -> Sequence[ImpactHit]:
        return [ImpactHit(page_id=1, route="/dashboard", score=2.0, depth=0)]

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[ImpactHit]:
        return []

    def search_code(self, text: str, *, limit: int = 20) -> Sequence[ImpactHit]:
        return []

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        return {"flag": ["showBeta"]}

    def sweep_required(self, ticket_key: str) -> bool | None:
        return True

    def services(self, page_id: int) -> list[str]:
        return ["lending"]

    def criterion_hint(self, page_id: int, text: str) -> str:
        return ""

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        return None if obs.top_frame is None else ({"web:src/a.ts"}, "its stack frame")


def test_adapters_fit_the_ports() -> None:
    facts: CodeFacts = FakeFacts()
    hits: Sequence[Hit] = facts.impact_of_files({"web:src/dashboard/DashboardPage.tsx"})
    assert [(h.page_id, h.route, h.score) for h in hits] == [(1, "/dashboard", 2.0)]
    obs = BugObservation(route_pattern="/dashboard", title="t", symptom="s", severity=Severity.LOW)
    assert facts.place(1, obs) is None


def test_the_code_map_fits_the_code_facts_port(conn: sqlite3.Connection) -> None:
    """codemap.impact.MapFacts cannot import the engine (the layer DAG), so mypy checks the fit here."""
    facts: CodeFacts = MapFacts(conn)
    assert facts.impact_of_files({"web:src/a.ts"}) == [] and facts.touched_files("DEMO-1") == set()
    obs = BugObservation(route_pattern="/dashboard", title="t", symptom="s", severity=Severity.LOW)
    assert facts.place(1, obs) is None and facts.dark_features(1) == {} and facts.services(1) == []


def test_a_page_check_is_awaited_with_a_task() -> None:
    task = PageTask(
        run_id="run_1",
        page_id=1,
        route="/dashboard",
        build="b1",
    )
    assert (task.tenant, task.macro, task.ac_macros) == (None, None, ())
    hit = MonitorHit(kind=SignalKind.BAD_TEXT, sig_key="NaN|badge", message="NaN", url="/dashboard", ts_ms=1)

    async def check(t: PageTask) -> PageOutcome:
        return PageOutcome(result=PrepassResult.ANOMALY, hits=(hit,), trace_ids=("t1",))

    async def run(fn: PageCheck) -> PageOutcome:
        return await fn(task)

    out = asyncio.run(run(check))
    assert (out.result, out.hits, out.findings, out.ac_passed, out.evidence_cas, out.error) == (
        PrepassResult.ANOMALY,
        (hit,),
        (),
        {},
        (),
        "",
    )


def test_names_and_env_report() -> None:
    name = ports.ac_macro_name("DEMO-7", f"AC-{2}", "The badge shows a number")
    assert name == f"ac:DEMO-7:AC-{2}:{content_hash(b'The badge shows a number')[:8]}"  # rewritten text: a new name
    assert name.startswith(ports.ac_macro_prefix("DEMO-7"))
    assert ports.ac_macro_name("DEMO-7", f"AC-{2}", "The badge shows a count") != name
    assert (ports.BROWSER_STEP, ports.NET_TRACE) == ("browser.step", "net.trace")
    env = EnvReport(build="b1", healthy=False, detail="503 from /health")
    assert (env.build, env.healthy, env.detail) == ("b1", False, "503 from /health")
