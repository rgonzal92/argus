"""The code map against the synthetic twin's source repos (Atlas Ops: web, gateway, services, e2e): every rule family,
cross-repo resolution, impact ranking and its in-process budget, dark features and constraints."""

import asyncio
import json
import math
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import msgspec
import pytest

import twin_workspace as tw
from argus.codemap import csharp, graphql, impact, sync, typescript
from argus.core.config import RepoConfig, parse_config
from argus.core.enums import Severity
from argus.core.models import BugObservation
from argus.store import db
from argus.views import dossier
from conftest import ROOT
from synthetic_twin.app.server import ROUTES

TWIN = ROOT / "tests" / "synthetic_twin"
CONFIG = parse_config((TWIN / "config.toml").read_text())
NAMES = CONFIG.codemap.names
REPOS = list(CONFIG.source_repos)
UNIT = "/devices/units/:unitId/:tabId"  # the unit page: its settings tab sends UpdateUnitSettings
DETACHED = "/detached/devices/:deviceId/:tabId"  # the same unit page, opened on its own
ZONES = "/zone-reports"
SKIP = shutil.ignore_patterns("node_modules", "dist")  # build output, never source


@pytest.fixture(scope="module")
def twin(tmp_path_factory: pytest.TempPathFactory) -> sqlite3.Connection:
    conn = db.connect(tmp_path_factory.mktemp("map") / "argus.db")
    sync.sync(conn, REPOS, TWIN, NAMES)
    return conn


def _ids(conn: sqlite3.Connection, name: str) -> list[int]:
    return [r[0] for r in conn.execute("SELECT node_id FROM code_nodes WHERE name = ?", (name,))]


def _page(conn: sqlite3.Connection, route: str) -> int:
    return int(conn.execute("SELECT page_id FROM pages WHERE route_pattern = ?", (route,)).fetchone()[0])


def _edge(conn: sqlite3.Connection, src: str, dst: str, kind: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM code_edges e JOIN code_nodes s ON s.node_id = e.src JOIN code_nodes d ON d.node_id = e.dst"
            " WHERE s.name = ? AND d.name = ? AND e.kind = ?",
            (src, dst, kind),
        ).fetchone()
    )


def test_every_route_style_becomes_a_page(twin: sqlite3.Connection) -> None:
    routes = {r[0] for r in twin.execute("SELECT route_pattern FROM pages")}
    assert routes == set(ROUTES)  # JSX routes, pathless layout and guard routes, useRoutes objects, splat mounts


@pytest.mark.parametrize(
    ("src", "dst", "kind"),
    [
        # Atlas Ops has no lazy() route and no component calling an imported REST function, and no store sends from
        # an arrow property: those rules are pinned on small sources below (lazy and higher-order exports, an imported
        # REST function, a store's arrow property).
        (UNIT, "UnitDetailPage", "renders"),  # a named export wrapped in observer()
        ("/admin/users/:userId", "/", "renders"),  # nested inside a pathless guard route (RequirePermission)
        ("/config-tool/transfer", "ConfigTransferPage", "renders"),  # object routes for useRoutes
        ("/config-tool/transfer", "/config-tool/*", "renders"),  # descendant of the shell's splat route
        ("/logout", "/", "renders"),  # nested page inside the shell's layout route
        ("UnitsListPage", "FleetStore", "reads_store"),
        ("UnitDetailPage", "SessionStore", "reads_store"),
        ("SessionStore", "GET /me", "calls_operation"),  # an HTTP call in a store's method
        ("POST /api/config-transfers", "ConfigTransfersController.Create", "served_by"),
        ("UnitDetailPage", "UnitDetail", "calls_operation"),  # a wrapper hook around useQuery(imported gql const)
        ("UnitOverviewTab", "CreateUnitCheck", "calls_operation"),  # a generated-style mutation hook
        ("DELETE /api/config-transfers/:p", "ConfigTransfersController.Delete", "served_by"),  # web -> services
        ("UpdateUnitSettings", "UnitMutations.UpdateUnitSettingsAsync", "served_by"),  # -> gateway resolver
        ("UpdateUnitSettings", "UnitSettingsInput", "validates"),  # SDL input type
        ("UnitMutations.UpdateUnitSettingsAsync", "PUT /api/units/:p/settings", "invokes"),  # typed C# client
        ("PUT /api/units/:p/settings", "UnitsController.UpdateSettings", "served_by"),  # gateway -> services
        ("UnitsController.UpdateSettings", "UpdateUnitSettingsHandler", "invokes"),  # mediator
        ("UpdateUnitSettingsHandler", "UpdateUnitSettingsValidator", "validates"),  # FluentValidation
        ("UnitSettingsTab", "canEditAirflow", "guards"),
        ("App", "RequirePermission:admin", "guards"),
        ("ConfigTransfersController.Delete", "Authorize:admin", "guards"),
        ("ConfigTransfersController.Delete", "DeleteConfigTransfer.Handler", "invokes"),  # a nested vertical slice
        ("UnitChecksController.Delete", "CancelUnitCheck.Handler", "invokes"),
        ("CancelUnitCheck.Handler", "CancelUnitCheck.Validator", "validates"),
        ("ZoneReportsController.Get", "GetZoneReportStats.Handler", "invokes"),  # Send(new X.Query(org))
        ("GetZoneReportStats.Handler", "GetZoneReportStats.Validator", "validates"),
    ],
)
def test_edges_across_files_and_repos(twin: sqlite3.Connection, src: str, dst: str, kind: str) -> None:
    assert _edge(twin, src, dst, kind)


def test_each_mediator_handler_validates_only_its_own_message(twin: sqlite3.Connection) -> None:
    rows = twin.execute(
        "SELECT s.name, d.name FROM code_edges e JOIN code_nodes s ON s.node_id = e.src"
        " JOIN code_nodes d ON d.node_id = e.dst WHERE e.kind = 'validates' AND s.kind = 'handler'"
    ).fetchall()
    assert {tuple(r) for r in rows} == {
        ("UpdateUnitSettingsHandler", "UpdateUnitSettingsValidator"),
        ("RunUnitDiagnosticsHandler", "RunUnitDiagnosticsValidator"),
        ("CancelUnitCheck.Handler", "CancelUnitCheck.Validator"),
        ("GetZoneReportStats.Handler", "GetZoneReportStats.Validator"),
    }  # DeleteConfigTransfer's slice has no validator, and no other slice's Command validator stands in for it


def test_prop_variants_are_recorded(twin: sqlite3.Connection) -> None:
    variants = {
        r[0]
        for r in twin.execute(
            "SELECT e.variant FROM code_edges e JOIN code_nodes d ON d.node_id = e.dst"
            " WHERE d.name = 'PermissionButton'"
        )
    }
    assert "data-testid=UnitSettings-edit-button,onClick,permission,variant=contained" in variants
    assert "data-testid,onClick,permission,variant=contained" in variants  # a test id built at run time


def test_only_the_planted_import_is_unresolved(twin: sqlite3.Connection) -> None:
    rows = twin.execute("SELECT target_text, reason FROM unresolved_edges").fetchall()
    assert [tuple(r) for r in rows] == [("@atlas/legacy/RetiredThermostatWidget", "unknown_alias")]
    edges = twin.execute("SELECT count(*) FROM code_edges").fetchone()[0]
    assert len(rows) / edges < 0.05  # under the mapper threshold


def test_unresolved_rows_name_their_source_for_the_mapper(twin: sqlite3.Connection) -> None:
    (row,) = sync.unresolved_rows(twin)
    src = twin.execute(
        "SELECT n.repo_id, n.rel_path, n.line FROM unresolved_edges u JOIN code_nodes n ON n.node_id = u.src"
    ).fetchone()
    want = (f"{src[0]}:{src[1]}:{src[2] or 0}", "imports", "@atlas/legacy/RetiredThermostatWidget", "unknown_alias")
    assert row[1:] == want
    assert sync.unresolved_rows(twin, limit=0) == []


def test_a_backend_validator_change_reaches_the_settings_page(twin: sqlite3.Connection) -> None:
    hits = impact.impact(twin, _ids(twin, "UpdateUnitSettingsValidator"))
    assert [h.route for h in hits] == [DETACHED, UNIT]  # both routes render the unit page and its settings tab
    assert [h.depth for h in hits] == [8, 8]


def test_a_shared_primitive_scores_lower_than_a_specific_component(twin: sqlite3.Connection) -> None:
    shared = impact.impact(twin, _ids(twin, "StatusChip"))
    specific = impact.impact(twin, _ids(twin, "FleetStore"))
    assert len(shared) == 5 and [h.route for h in specific] == ["/devices/units"]
    assert specific[0].score > max(h.score for h in shared)


def test_impact_budget(twin: sqlite3.Connection) -> None:
    """Spec budget 5 ms in-process; best of 20 so parallel tests do not make it flaky."""
    seeds = _ids(twin, "PermissionButton") + _ids(twin, "UpdateUnitSettingsValidator")
    runs = []
    for _ in range(20):
        t = time.perf_counter()
        impact.impact(twin, seeds)
        runs.append(time.perf_counter() - t)
    assert min(runs) < 0.005


def test_a_sync_with_nothing_changed_stays_in_budget(twin: sqlite3.Connection) -> None:
    """Spec budget 50 ms in-process; best of 5 for the same reason."""
    reports = [sync.sync(twin, REPOS, TWIN, NAMES) for _ in range(5)]
    assert all(r.parsed == r.removed == 0 for r in reports) and min(r.elapsed_ms for r in reports) < 50


def test_dark_features_of_the_settings_page(twin: sqlite3.Connection) -> None:
    dark = impact.dark_features(twin, _page(twin, UNIT))
    tabs = ["canEditAirflow", "canEditUnits", "canRunDiagnostics", "canScheduleChecks", "canUsePanel"]
    assert dark["flag"] == [*tabs, "readOnlyReason", "readOnlyReason"]  # read in the overview and settings tabs
    assert dark["query_param"] == ["section"]
    shell = ["ProfileMenu.Menu", "TopNav.Menu", "UnsavedChangesDialog.Dialog"]  # from the shell the page renders in
    assert dark["overlay"] == sorted(["ConfirmDialog.Dialog", "UnitSettingsTab.Drawer", *shell])
    assert "storage_key" not in dark  # Atlas Ops reads no literal storage key in a component (see the report)
    guards = impact.dark_features(twin, _page(twin, ZONES))["guard"]
    assert guards == ["RequirePermission:admin", "usePermission:reports:view"]  # main's App guards admin routes


def test_constraints_reach_from_the_page_to_the_backend_validator(twin: sqlite3.Connection) -> None:
    got = {(c.node, c.field, c.rule, c.value) for c in impact.constraints(twin, _page(twin, UNIT))}
    assert ("UpdateUnitSettingsValidator", "AirflowLimit", "max", "200") in got
    assert ("UpdateUnitSettingsValidator", "FanSpeed", "min", ">0") in got
    assert ("UnitSettingsInput", "unitId", "required", "") in got  # no Atlas Ops input has an enum-typed field
    assert ("UnitMutations.CreateUnitCheckAsync", "", "guard_branch", "string.IsNullOrWhiteSpace(input.Note)") in got
    reports = {(c.node, c.field, c.rule, c.value) for c in impact.constraints(twin, _page(twin, "/reports"))}
    assert ("PdfPreviewDialog", "", "guard_branch", "!res.ok") in reports  # a guard branch in a component


def test_evidence_is_the_one_rule_a_criterion_names_a_field_of(twin: sqlite3.Connection) -> None:
    facts, unit = impact.MapFacts(twin), _page(twin, UNIT)
    assert facts.criterion_hint(unit, "the airflow limit takes values up to TBD") == (
        "airflowLimit: max 200, min 20 (UnitSettingsTab, UpdateUnitSettingsValidator)"  # the form and the API agree
    )
    assert facts.criterion_hint(unit, "the page shows a banner?") == ""  # no field named
    assert facts.criterion_hint(unit, "airflow limit and fan speed are TBD") == ""  # two fields fit: no guess


def test_zod_form_rules_are_constraints_and_their_drift_from_the_back_end_is_noted(twin: sqlite3.Connection) -> None:
    unit = _page(twin, UNIT)
    got = {(c.node, c.field, c.rule, c.value) for c in impact.constraints(twin, unit) if c.node == "UnitSettingsTab"}
    assert {
        ("UnitSettingsTab", "airflowLimit", "max", "200"),
        ("UnitSettingsTab", "alias", "max_length", "12"),  # min/max on a string is a length
        ("UnitSettingsTab", "fanSpeed", "min", "0"),
        ("UnitSettingsTab", "notes", "max_length", "500"),
    } <= got
    assert ("UnitSettingsTab", "purgeDuration", "regex", r"^\d{2,}:[0-5]\d:[0-5]\d$") in got
    assert impact.drift(twin, unit) == [
        "fanSpeed min: front end 0, back end >0"
    ]  # the form takes 0, the API refuses it
    assert "front end and back end disagree" in dossier.page_dossier(twin, unit)
    probed = {(c.node, c.field) for c in impact.MapFacts(twin).constraints(unit)}  # what a write probe sends
    assert ("UpdateUnitSettingsValidator", "FanSpeed") in probed and not any(n == "UnitSettingsTab" for n, _ in probed)


def test_services_behind_a_page(twin: sqlite3.Connection) -> None:
    assert impact.services(twin, _page(twin, UNIT)) == ["atlas-device-service", "atlas-gateway"]
    assert impact.services(twin, _page(twin, ZONES)) == ["atlas-device-service", "atlas-gateway"]
    assert impact.services(twin, _page(twin, "/reports")) == []  # its GraphQL and PDF calls have no C# behind them


def test_types_become_enum_constraints(twin: sqlite3.Connection) -> None:
    rows = twin.execute(
        "SELECT n.name, c.value FROM schema_constraints c JOIN code_nodes n USING (node_id)"
        " WHERE n.repo_id = 'web' AND c.rule = 'enum' AND n.kind = 'validator'"
    ).fetchall()
    assert {tuple(r) for r in rows} == {
        (
            "AtlasMessage",
            "accessToken|frameVisibility|organizationSwitch|organizationChange|link|_self|_blank|detach"
            "|setWindowTitle|blockClose|blockReleased|colorScheme|sharedSessionStorage|cacheRevalidation",
        ),
        ("CalendarMode", "day|week|month"),
        ("ColorSchemeMode", "system|light|dark"),
        ("CommandStatus", "Queued|Running|Done|Failed"),
        ("Editing", "create|rename"),
        ("FieldName", "name|address|contactEmail|alarmDelayMinutes|timezone"),
        ("GroupMode", "Auto|Manual|Off"),
        ("ModuleId", "main|config-tool|analytics"),
        ("OriginKey", "main|config_tool|analytics"),
        ("Persona", "admin|readonly"),
        ("UnitStatus", "Online|Offline|Fault"),
        ("UnitStatusValue", "Online|Offline|Fault"),
    }


def test_covering_set_keeps_the_riskiest_page_per_variant() -> None:
    hits = [(i, f"/p{i}", 2, "variant=a" if i % 2 else "variant=b", i / 10) for i in range(1, 11)]
    hits.append((99, "/p99", 2, "variant=c", 0.0))
    hits.append((98, "/p98", 2, "variant=d", 0.05))
    kept = impact._covering_set(hits)
    assert [h[1] for h in kept] == ["/p10", "/p9", "/p98"]


def test_covering_set_groups_call_sites_that_differ_only_by_identity_props() -> None:
    hits = [
        (1, "/a", 2, "testId=a,variant=primary", 0.9),
        (2, "/b", 2, "testId=b,variant=primary", 0.8),
        (3, "/c", 2, "aria-label=Save, then close,variant=primary", 0.7),
        (4, "/d", 2, "variant=ghost", 0.1),
        (5, "/e", 2, "key=k1,onClick", 0.5),
        (6, "/f", 2, "onClick", 0.4),
    ]
    assert [h[1] for h in impact._covering_set(hits)] == ["/a", "/e", "/d"]


# ---------------------------------------------------------------- graph walks against the recursive SQL they replaced

_OLD_BACKWARD = """
WITH RECURSIVE reach(node_id, seed, depth, variant) AS (
  SELECT value, value, 0, '' FROM json_each(:seeds)
  UNION
  SELECT e.src, r.seed, r.depth + 1, CASE WHEN r.depth = 0 THEN e.variant ELSE r.variant END
    FROM code_edges e JOIN reach r ON e.dst = r.node_id WHERE r.depth < 12
)
SELECT r.seed, pn.page_id, p.route_pattern, min(r.depth), r.variant, p.risk
  FROM reach r JOIN page_nodes pn ON pn.node_id = r.node_id JOIN pages p ON p.page_id = pn.page_id
 GROUP BY r.seed, pn.page_id, r.variant
"""
_OLD_WALK = """
WITH RECURSIVE reach(node_id, depth) AS (
  SELECT node_id, 0 FROM page_nodes WHERE page_id IN (SELECT value FROM json_each(:pages))
  UNION
  SELECT value, 0 FROM json_each(:seeds)
  UNION
  SELECT e.{to}, r.depth + 1 FROM code_edges e JOIN reach r ON e.{frm} = r.node_id
   WHERE r.depth < 12 AND e.kind != 'covers'
)
SELECT n.node_id, n.kind, n.name, n.repo_id, n.rel_path, coalesce(n.line, 0), min(r.depth)
  FROM reach r JOIN code_nodes n USING (node_id) GROUP BY n.node_id
"""
_VARIANTS = ["", "", "", "variant=a", "variant=b"]
_EDGE_KINDS = ["renders", "imports", "calls_operation", "invokes"]


def _old_reach(conn: sqlite3.Connection, seeds: list[int]) -> dict[int, list[tuple[int, str, int, str, float]]]:
    per_seed: dict[int, list[tuple[int, str, int, str, float]]] = {}
    for seed, page_id, route, depth, variant, risk in conn.execute(_OLD_BACKWARD, {"seeds": json.dumps(seeds)}):
        per_seed.setdefault(seed, []).append((page_id, route, depth, variant, risk))
    return per_seed


def _old_walk(conn: sqlite3.Connection, seeds: list[int], page_ids: list[int], up: bool) -> dict[int, impact.Node]:
    sql = _OLD_WALK.format(to="src" if up else "dst", frm="dst" if up else "src")
    rows = conn.execute(sql, {"pages": json.dumps(page_ids), "seeds": json.dumps(seeds)})
    return {r[0]: impact.Node(*r) for r in rows}


def _graph(path: Path, rng: random.Random, nodes: int, edges: int, pages: int, levels: int = 9) -> sqlite3.Connection:
    """A code map of `nodes` nodes in `levels` levels, routes on level 0: each edge leaves a node of a random level,
    half the time a Zipf-popular one (hubs), and points one or two levels down to a Zipf-popular node (shared
    primitives, so diamonds); a few point back up (cycles) or at themselves, some repeat a pair with another
    variant or kind, and e2e tests 'cover' routes."""
    conn = db.connect(path)
    conn.execute("BEGIN")
    conn.execute("INSERT INTO repos(repo_id, root, role) VALUES ('web', '/web', 'frontend')")
    conn.execute(
        "INSERT INTO indexed_files(repo_id, rel_path, blake3_hash, lang, last_synced_ms)"
        " VALUES ('web', 'a.ts', '', 'ts', 0)"
    )
    level = [0] * pages + [1 + i * (levels - 1) // (nodes - pages) for i in range(nodes - pages)]
    by_level = [[n for n in range(nodes) if level[n] == lv] for lv in range(levels)]
    tests = set(rng.sample(by_level[-1], max(1, len(by_level[-1]) // 20)))
    conn.executemany(
        "INSERT INTO code_nodes(node_id, repo_id, rel_path, kind, name, terms, line)"
        " VALUES (?, 'web', 'a.ts', ?, ?, '', ?)",
        [
            (n, "route" if level[n] == 0 else "e2e_test" if n in tests else "component", f"n{n}", rng.choice([None, n]))
            for n in range(nodes)
        ],
    )

    def popular(members: list[int]) -> int:
        return members[min(len(members) - 1, int(rng.paretovariate(1.2)) - 1)]

    rows: set[tuple[int, int, str, str]] = set()
    while len(rows) < edges:
        src = rng.randrange(nodes) if rng.random() < 0.5 else popular(by_level[rng.randrange(levels)])
        roll = rng.random()
        if src in tests:
            dst, kind = rng.randrange(pages), "covers"
        elif roll < 0.03:
            dst, kind = src, rng.choice(_EDGE_KINDS)
        elif roll < 0.10:
            dst, kind = rng.choice(by_level[max(0, level[src] - rng.randint(1, 3))]), rng.choice(_EDGE_KINDS)
        else:
            below = by_level[min(levels - 1, level[src] + rng.choice([1, 1, 2]))]
            dst, kind = popular(below), rng.choice(_EDGE_KINDS)
        rows.add((src, dst, kind, rng.choice(_VARIANTS)))
        if rng.random() < 0.05:
            rows.add((src, dst, rng.choice(_EDGE_KINDS), rng.choice(_VARIANTS)))
    conn.executemany("INSERT INTO code_edges(src, dst, kind, variant) VALUES (?, ?, ?, ?)", sorted(rows))
    conn.executemany(
        "INSERT INTO pages(page_id, route_pattern, risk) VALUES (?, ?, ?)",
        [(p + 1, f"/p{p}", round(rng.random(), 2)) for p in range(pages)],
    )
    page_nodes = {(p + 1, p) for p in range(pages)} | {(rng.randint(1, pages), rng.randrange(nodes)) for _ in range(5)}
    conn.executemany("INSERT INTO page_nodes(page_id, node_id) VALUES (?, ?)", sorted(page_nodes))
    conn.execute("COMMIT")
    return conn


def _expanded(conn: sqlite3.Connection, seeds: list[int]) -> dict[int, list[tuple[int, str, int, str, float]]]:
    """impact._masks as the rows _old_reach gives: per seed, (page_id, route, depth, variant, risk) by page, variant."""
    found, order, pages = impact._masks(conn, seeds)
    rows = {
        s: [(order[i], d, v) for v, d, b in masks for i in range(b.bit_length()) if b >> i & 1]
        for s, masks in found.items()
    }
    return {
        s: [(p, pages[p][0], d, v, pages[p][1]) for p, d, v in sorted(r, key=lambda h: (h[0], h[2]))]
        for s, r in rows.items()
    }


def _old_impact(conn: sqlite3.Connection, seeds: list[int], cover: bool) -> list[impact.ImpactHit]:
    """impact() as it was before masks: every hit of _old_reach, the covering set by a sort."""
    if not seeds:
        return []
    total = conn.execute("SELECT count(*) FROM page_nodes").fetchone()[0] or 1
    best: dict[int, impact.ImpactHit] = {}
    for hits in _old_reach(conn, seeds).values():
        pages = {h[0] for h in hits}
        irf = math.log(1 + total / len(pages))
        if cover and len(pages) > impact.COVER_ABOVE:
            groups: dict[str, tuple[int, str, int, str, float]] = {}
            for h in sorted(hits, key=lambda h: (-h[4], h[2], h[1])):
                groups.setdefault(impact._site_free(h[3]), h)
            hits = sorted(groups.values(), key=lambda h: (-h[4], h[2], h[1]))[: impact.COVER_GROUPS]
        for page_id, route, depth, _, risk in hits:
            score = round(irf * impact.DECAY**depth * (1 + risk), 4)
            hit = impact.ImpactHit(page_id=page_id, route=route, score=score, depth=depth)
            if page_id not in best or hit.score > best[page_id].score:
                best[page_id] = hit
    return sorted(best.values(), key=lambda h: (-h.score, h.route))


@pytest.mark.parametrize("seed", range(8))
def test_impact_and_walks_match_the_recursive_sql(seed: int, tmp_path: Path) -> None:
    rng = random.Random(seed)  # noqa: S311 - a reproducible test graph, not a secret
    n_pages = 8 if seed < 4 else 24  # 24: a seed reaches more than COVER_ABOVE pages, so the covering set runs
    edges = rng.randint(40, 200) if n_pages == 8 else rng.randint(200, 300)
    conn = _graph(tmp_path / "s.db", rng, nodes=rng.randint(30, 120), edges=edges, pages=n_pages)
    nodes = [r[0] for r in conn.execute("SELECT node_id FROM code_nodes")]
    covered = 0
    for _ in range(8):
        seeds = [*rng.sample(nodes, rng.randint(1, 12)), 0, 10**6]  # a page node and a node the map lacks
        seeds += seeds[:2]  # duplicates
        pages = rng.sample(range(1, 9), rng.randint(0, 3))
        assert list(_expanded(conn, seeds).items()) == list(_old_reach(conn, seeds).items())
        for up in (False, True):
            assert impact.walk_nodes(conn, seeds, pages, up=up) == _old_walk(conn, seeds, pages, up)
            assert impact.walk_nodes(conn, (), pages, up=up) == _old_walk(conn, [], pages, up)
        for cover in (True, False):
            assert impact.impact(conn, seeds, cover=cover) == _old_impact(conn, seeds, cover)
            reach = _old_reach(conn, seeds).values()
            covered += cover and any(len({h[0] for h in hits}) > impact.COVER_ABOVE for hits in reach)
    assert covered or n_pages == 8
    conn.close()


def test_impact_of_a_page_on_a_large_shared_graph_stays_fast(tmp_path: Path) -> None:
    """4,000 nodes and 5,000 edges, full of diamonds and cycles. The best run counts, sampled for up to 3 s: CI runs
    this beside browser tests on shared cores, so a quiet window, not a fixed count, keeps it from flaking."""
    rng = random.Random(7)  # noqa: S311 - a reproducible test graph, not a secret
    conn = _graph(tmp_path / "s.db", rng, nodes=4000, edges=5000, pages=100)
    page = max(range(1, 101), key=lambda p: len(impact.dependencies(conn, p)))
    assert len(impact.dependencies(conn, page)) >= 200
    facts = impact.MapFacts(conn)
    runs: list[float] = []
    tracer = sys.gettrace()  # CI runs under --cov: its tracer triples the time of this pure-Python walk
    sys.settrace(None)
    try:
        end = time.perf_counter() + 3
        while len(runs) < 20 or (min(runs) >= 0.05 and time.perf_counter() < end):
            t = time.perf_counter()
            facts.impact_of_pages([page])
            runs.append(time.perf_counter() - t)
    finally:
        sys.settrace(tracer)
    assert min(runs) < 0.05, f"best of {len(runs)}: {min(runs):.3f} s"
    conn.close()


# ---------------------------------------------------------------- incremental sync


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_incremental_sync_reparses_only_changed_files(tmp_path: Path) -> None:
    repo = tmp_path / "web"
    shutil.copytree(TWIN / "web", repo, ignore=SKIP)
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qam", "init", "--allow-empty")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "DEMO-1 add web")
    conn = db.connect(tmp_path / "s.db")
    cfg = [RepoConfig(id="web", root=str(repo), role="frontend")]
    first = sync.sync(conn, cfg, tmp_path, NAMES)
    assert first.parsed == len(sync.walk(repo)) and sync.sync(conn, cfg, tmp_path, NAMES).parsed == 0

    page = repo / tw.ZONE_REPORTS
    page.write_text(page.read_text().replace("'reports:view'", "'reports:read'"))
    (repo / "apps/config-tool/src/http.ts").unlink()
    again = sync.sync(conn, cfg, tmp_path, NAMES)
    assert (again.parsed, again.removed) == (1, 1)
    guards = {r[0] for r in conn.execute("SELECT name FROM code_nodes WHERE kind = 'guard'")}
    assert "usePermission:reports:read" in guards and "usePermission:reports:view" not in guards

    assert impact.files_for_ticket(repo, "DEMO-1") >= {"apps/main/src/App.tsx"}
    assert impact.files_for_ticket(repo, "DEMO-12") == set()
    assert conn.execute("SELECT max(churn_30d) FROM pages").fetchone()[0] > 0


def test_a_full_sync_or_a_change_of_rules_reads_every_file_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "web"
    shutil.copytree(TWIN / "web", repo, ignore=SKIP)
    _git(repo, "init", "-q")
    _commit(repo, "init")
    cfg = [RepoConfig(id="web", root=str(repo), role="frontend")]
    conn = db.connect(tmp_path / "s.db")
    every = sync.sync(conn, cfg, tmp_path, NAMES).parsed
    assert every == len(sync.walk(repo)) and sync.sync(conn, cfg, tmp_path, NAMES).parsed == 0
    assert sync.sync(conn, cfg, tmp_path, NAMES, full=True).parsed == every

    guards = "SELECT count(*) FROM code_nodes WHERE kind = 'guard' AND name GLOB 'usePermission:*'"
    assert conn.execute(guards).fetchone()[0] > 0
    unnamed = msgspec.structs.replace(NAMES, guard_hooks=())  # [codemap.names] changed: the rules read differently
    assert sync.sync(conn, cfg, tmp_path, unnamed).parsed == every
    assert conn.execute(guards).fetchone()[0] == 0
    assert sync.sync(conn, cfg, tmp_path, unnamed).parsed == 0

    monkeypatch.setattr(sync, "RULES_VERSION", sync.RULES_VERSION + 1)  # an extractor changed
    assert sync.sync(conn, cfg, tmp_path, unnamed).parsed == every
    assert sync.sync(conn, cfg, tmp_path, unnamed).parsed == 0
    conn.close()


def test_specs_with_a_query_doubled_slashes_or_a_javascript_folder_index_resolve(tmp_path: Path) -> None:
    (tmp_path / "src/icons").mkdir(parents=True)
    (tmp_path / "src/icons/Icon=Name.svg").write_text("<svg />")  # an asset: on disk, not indexed
    files = {"src/a/b/c/x.ts", "src/Dir/File.tsx", "src/old/index.js", "src/older/index.jsx"}
    ctx = typescript.TsContext(repo_id="r", root=str(tmp_path), aliases=(("@a/*", ("src/*",)),))
    for spec, want in [
        ("../../../icons/Icon=Name.svg?raw", "src/icons/Icon=Name.svg"),  # Vite's ?raw, ?url and the like
        ("../../..//Dir/File", "src/Dir/File.tsx"),
        ("@a//Dir/File", "src/Dir/File.tsx"),
        ("../../../old", "src/old/index.js"),
        ("@a/older", "src/older/index.jsx"),
    ]:
        assert typescript.resolve_spec(spec, "src/a/b/c/x.ts", ctx, files) == (want, None), spec


def test_tsconfig_with_comments_and_trailing_commas(tmp_path: Path) -> None:
    jsonc = '{ // c\n "compilerOptions": { "baseUrl": "src", /* x */ "paths": {"@a/*": ["lib/*"],}, }, }'
    (tmp_path / "tsconfig.json").write_text(jsonc)
    ctx = typescript.ts_context(tmp_path, "r", NAMES)
    assert ctx.base_url == "src" and ctx.aliases == (("@a/*", ("lib/*",)),)


def test_tsconfig_extends_merges_options_with_the_child_winning(tmp_path: Path) -> None:
    (tmp_path / "configs").mkdir()
    base = {"compilerOptions": {"baseUrl": "../src", "paths": {"@a/*": ["lib/*"]}}}
    (tmp_path / "configs" / "tsconfig.base.json").write_text(json.dumps(base))
    (tmp_path / "tsconfig.mid.json").write_text('{"extends": "./configs/tsconfig.base", "compilerOptions": {}}')
    (tmp_path / "tsconfig.json").write_text('{"extends": "./tsconfig.mid.json"}')
    ctx = typescript.ts_context(tmp_path, "r", NAMES)
    assert ctx.base_url == "src" and ctx.aliases == (("@a/*", ("lib/*",)),)  # baseUrl is relative to its file
    (tmp_path / "tsconfig.json").write_text(
        '{"extends": "./tsconfig.mid.json", "compilerOptions": {"paths": {"@b/*": ["b/*"]}}}'
    )
    assert typescript.ts_context(tmp_path, "r", NAMES).aliases == (("@b/*", ("b/*",)),)


# ---------------------------------------------------------------- full and incremental agree


def _commit(repo: Path, message: str = "change") -> None:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", message)


Key = tuple[str, str, str, str]


def _snapshot(
    conn: sqlite3.Connection,
) -> tuple[set[tuple[str, ...]], set[tuple[Key, Key, str, str]], list[tuple[Key, str, str, str]]]:
    """Files, nodes, edges and unresolved rows by stable keys, so two stores can be compared."""
    key = {
        r[0]: (r[1], r[2], r[3], r[4])
        for r in conn.execute("SELECT node_id, repo_id, rel_path, kind, name FROM code_nodes")
    }
    rows = {tuple(r) for r in conn.execute("SELECT repo_id, rel_path, kind, name, line, attrs FROM code_nodes")}
    rows |= {tuple(r) for r in conn.execute("SELECT repo_id, rel_path, blake3_hash, module FROM indexed_files")}
    edges = {(key[s], key[d], k, v) for s, d, k, v in conn.execute("SELECT src, dst, kind, variant FROM code_edges")}
    unresolved = sorted(
        (key[s], k, t, r) for s, k, t, r in conn.execute("SELECT src, kind, target_text, reason FROM unresolved_edges")
    )
    return rows, edges, unresolved


def _matches_a_full_sync(conn: sqlite3.Connection, cfg: list[RepoConfig], base: Path, store: Path) -> None:
    """Sync incrementally, then check the result equals a full sync into a fresh store."""
    sync.sync(conn, cfg, base, NAMES)
    fresh = db.connect(store)
    sync.sync(fresh, cfg, base, NAMES, full=True)
    assert _snapshot(conn) == _snapshot(fresh), store.stem
    fresh.close()


def _unresolved(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    return {(r[0], r[1]) for r in conn.execute("SELECT target_text, reason FROM unresolved_edges")}


def _indexed(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT rel_path FROM indexed_files")}


def test_incremental_sync_matches_a_full_sync_after_every_kind_of_change(tmp_path: Path) -> None:
    repo = tmp_path / "web"
    shutil.copytree(TWIN / "web", repo, ignore=SKIP)
    _git(repo, "init", "-q")
    _commit(repo, "init")
    cfg = [RepoConfig(id="web", root=str(repo), role="frontend")]
    conn = db.connect(tmp_path / "s.db")
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "initial.db")
    lib = repo / "libs/components/src"
    main = repo / "apps/main/src"

    _git(repo, "mv", "libs/components/src/StatusChip.tsx", "libs/components/src/Pill.tsx")
    _commit(repo)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "rename.db")  # git would report only the new path
    assert "libs/components/src/StatusChip.tsx" not in _indexed(conn)
    _git(repo, "mv", "libs/components/src/Pill.tsx", "libs/components/src/StatusChip.tsx")
    _commit(repo)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "rename-back.db")

    page = repo / tw.ZONE_REPORTS
    page.write_text(page.read_text().replace("'reports:view'", "'reports:read'"))
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "edit.db")
    _git(repo, "checkout", "--", tw.ZONE_REPORTS)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "revert.db")  # head_sha did not move
    assert _ids(conn, "usePermission:reports:view") and not _ids(conn, "usePermission:reports:read")

    (main / "extra").mkdir()
    (main / "extra/Draft.tsx").write_text("export function Draft() { return <p />; }\n")
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "untracked.db")
    (main / "extra/Draft.tsx").unlink()
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "untracked-deleted.db")
    assert not _ids(conn, "Draft")

    text = page.read_text().replace("<PageTitle", "<Later />\n      <PageTitle", 1)
    page.write_text("import { Later } from '@atlas/main/shared/Later';\n" + text)
    _commit(repo)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "import-waits.db")
    assert ("@atlas/main/shared/Later", "unknown_alias") in _unresolved(conn)
    (main / "shared").mkdir()
    (main / "shared/Later.tsx").write_text("export function Later() { return <i />; }\n")
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "import-target-added.db")  # the importer itself did not change
    assert _edge(conn, "ZoneReportsPage", "Later", "renders")
    assert _unresolved(conn) == {("@atlas/legacy/RetiredThermostatWidget", "unknown_alias")}

    (lib / "PermissionButton").mkdir()
    _git(repo, "mv", "libs/components/src/PermissionButton.tsx", "libs/components/src/PermissionButton/index.tsx")
    _commit(repo)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "moved-to-index.db")
    assert _edge(conn, "ZoneReportsPage", "PermissionButton", "renders")

    (repo / "apps/config-tool/src/http.ts").unlink()
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "import-target-deleted.db")
    assert ("../http", "missing_file") in _unresolved(conn)  # the stores import it
    _git(repo, "checkout", "--", "apps/config-tool/src/http.ts")
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "import-target-restored.db")

    (main / "extra/UsesUi.tsx").write_text(
        "import { StatusChip } from '@ui/StatusChip';\n"
        'export function UsesUi() { return <StatusChip status="Online" />; }\n'
    )
    _commit(repo)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "alias-unknown.db")
    tsconfig = repo / "tsconfig.json"
    paths = '"@ui/*": ["libs/components/src/*"], "@atlas/components"'
    tsconfig.write_text(tsconfig.read_text().replace('"@atlas/components"', paths, 1))
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "tsconfig-paths.db")  # no source file changed
    assert _edge(conn, "UsesUi", "StatusChip", "renders")

    (lib / "kit").mkdir()
    (lib / "kit/index.ts").write_text(
        "export { StatusChip } from '../StatusChip';\nexport { StatusChip as Tag } from '../StatusChip';\n"
        "export * from '../PermissionButton';\n"
    )
    (lib / "extra").mkdir()
    (lib / "extra/Barrel.tsx").write_text(
        "import { PermissionButton, StatusChip, Tag } from '../kit';\n"
        "export function Barrel() { return <div><StatusChip /><Tag /><PermissionButton /></div>; }\n"
    )
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "barrel.db")
    assert _edge(conn, "Barrel", "StatusChip", "renders") and _edge(conn, "Barrel", "PermissionButton", "renders")

    (main / "build").mkdir()
    (main / "build/BuildPage.tsx").write_text("export function BuildPage() { return <p />; }\n")
    (main / "Café.tsx").write_text("export function Cafe() { return <p />; }\n")
    (repo / ".gitignore").write_text("ignored/\n")
    (main / "ignored").mkdir()
    (main / "ignored/Hidden.tsx").write_text("export function Hidden() { return <p />; }\n")
    _commit(repo)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "skipped-dirs.db")
    files = _indexed(conn)
    assert "apps/main/src/Café.tsx" in files and "apps/main/src/build/BuildPage.tsx" not in files
    assert "apps/main/src/ignored/Hidden.tsx" not in files

    (main / "extra/Scratch.tsx").write_text("export function Scratch() { return <p />; }\n")
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "scratch.db")
    (repo / ".gitignore").write_text("ignored/\nScratch.tsx\n")  # still on disk, now ignored
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "scratch-ignored.db")
    assert "apps/main/src/extra/Scratch.tsx" not in _indexed(conn)


def test_a_generated_file_that_appears_resolves_its_imports_without_a_full_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "web"
    (repo / "src").mkdir(parents=True)
    (repo / "tsconfig.json").write_text('{"compilerOptions": {"paths": {"@gen/*": ["src/__generated__/*"]}}}')
    (repo / ".gitignore").write_text("__generated__/\n")  # codegen output: never indexed
    (repo / "src/Page.tsx").write_text(
        "import { Thing } from '@gen/graphql';\nimport { Gone } from './gone';\n"
        "export function Page() { return <p>{Thing}{Gone}</p>; }\n"
    )
    _git(repo, "init", "-q")
    _commit(repo, "init")
    cfg = [RepoConfig(id="web", root=str(repo), role="frontend")]
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, cfg, tmp_path, NAMES)
    assert _unresolved(conn) == {("@gen/graphql", "unknown_alias"), ("./gone", "missing_file")}
    assert sync.generated_imports(conn, cfg, tmp_path, NAMES) == (("web", 1),)  # the ignored one, not ./gone
    with db.write(conn):
        conn.execute(
            "INSERT INTO unresolved_edges(src,kind,target_text,reason) "
            "SELECT src,kind,target_text,reason FROM unresolved_edges WHERE target_text='@gen/graphql'"
        )
    assert sync.generated_imports(conn, cfg, tmp_path, NAMES) == (("web", 2),)
    calls: list[int] = []
    real = sync.resolve_all

    def counted(c: sqlite3.Connection, contexts: dict[str, typescript.TsContext]) -> tuple[int, int]:
        calls.append(1)
        return real(c, contexts)

    monkeypatch.setattr(sync, "resolve_all", counted)
    sync.sync(conn, cfg, tmp_path, NAMES)
    assert not calls  # the spec was tried again, still fails: nothing to rebuild

    (repo / "src/__generated__").mkdir()
    (repo / "src/__generated__/graphql.ts").write_text("export const Thing = 1;\n")  # codegen ran
    assert sync.sync(conn, cfg, tmp_path, NAMES).parsed == 0
    assert calls == [1] and _unresolved(conn) == {("./gone", "missing_file")}
    # Only ./gone remains. git check-ignore exits 1 when no candidate is ignored.
    assert sync.generated_imports(conn, cfg, tmp_path, NAMES) == ()
    assert sync.map_status(conn, cfg, tmp_path, NAMES).total == 1
    assert sync.unresolved_by_repo_kind(conn) == [("web", "imports", 1)]
    sync.sync(conn, cfg, tmp_path, NAMES)
    assert calls == [1]  # ./gone still finds nothing: no rebuild


def _add_links(repo: Path, outside: Path) -> None:
    (repo / "src/broken.ts").symlink_to("/nonexistent/argus-test")
    (repo / "src/Outside.tsx").symlink_to(outside)
    (repo / "src/Inside.tsx").symlink_to(repo / "src/Real.tsx")


def test_links_that_dangle_or_leave_the_repo_are_skipped(tmp_path: Path) -> None:
    outside = tmp_path / "Outside.tsx"
    outside.write_text("export function Outside() { return <p />; }\n")
    for name in ("plain", "web"):
        (tmp_path / name / "src").mkdir(parents=True)
        (tmp_path / name / "src/Real.tsx").write_text("export function Real() { return <p />; }\n")
    _add_links(tmp_path / "plain", outside)
    plain = db.connect(tmp_path / "plain.db")  # not a git repo: the tree is walked
    sync.sync(plain, [RepoConfig(id="web", root="plain", role="frontend")], tmp_path, NAMES)
    assert _indexed(plain) == {"src/Real.tsx", "src/Inside.tsx"}

    repo = tmp_path / "web"
    _git(repo, "init", "-q")
    _commit(repo, "init")
    cfg = [RepoConfig(id="web", root=str(repo), role="frontend")]
    conn = db.connect(tmp_path / "s.db")
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "initial.db")
    _add_links(repo, outside)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "untracked-links.db")
    _commit(repo)
    _matches_a_full_sync(conn, cfg, tmp_path, tmp_path / "committed-links.db")
    assert _indexed(conn) == {"src/Real.tsx", "src/Inside.tsx"}


def test_repos_dropped_from_the_config_lose_their_rows(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, REPOS, TWIN, NAMES)
    web = [r for r in REPOS if r.id == "web"]
    _matches_a_full_sync(conn, web, TWIN, tmp_path / "full.db")
    assert {r[0] for r in conn.execute("SELECT repo_id FROM repos")} == {"web"}
    assert {r[0] for r in conn.execute("SELECT DISTINCT repo_id FROM code_nodes")} == {"web"}


def test_the_process_pool_gives_the_serial_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "repo" / "src"
    src.mkdir(parents=True)
    count = sync.POOL_THRESHOLD + 6
    (src / "C0.tsx").write_text("export function C0() { return <p />; }\n")
    for i in range(1, count):
        (src / f"C{i}.tsx").write_text(
            f"import {{ C{i - 1} }} from './C{i - 1}';\nexport function C{i}() {{ return <C{i - 1} n={{{i}}} />; }}\n"
        )
    cfg = [RepoConfig(id="r", root="repo", role="frontend")]
    pooled = db.connect(tmp_path / "pooled.db")
    assert sync.sync(pooled, cfg, tmp_path, NAMES).parsed == count
    monkeypatch.setattr(sync, "POOL_THRESHOLD", 10**6)
    serial = db.connect(tmp_path / "serial.db")
    assert sync.sync(serial, cfg, tmp_path, NAMES).parsed == count
    assert _snapshot(pooled) == _snapshot(serial) and len(_snapshot(serial)[1]) == count - 1


# ---------------------------------------------------------------- rules on small sources


def _sync_files(tmp_path: Path, files: dict[str, str]) -> sqlite3.Connection:
    for rel, text in files.items():
        (tmp_path / "repo" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "repo" / rel).write_text(text)
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, [RepoConfig(id="r", root="repo", role="frontend")], tmp_path, NAMES)
    return conn


def _routes(conn: sqlite3.Connection, name: str) -> set[str]:
    return {h.route for h in impact.impact(conn, _ids(conn, name))}


def test_a_child_object_route_renders_inside_its_parent(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/router.tsx": "import { createBrowserRouter } from 'react-router-dom';\n"
            "import { Layout } from './Layout';\nimport { A } from './A';\n"
            "export const router = createBrowserRouter([\n"
            "  { path: '/', element: <Layout />, children: [{ path: 'a', element: <A /> }] },\n]);\n",
            "src/Layout.tsx": "export function Layout() { return <div />; }\n",
            "src/A.tsx": "export function A() { return <p />; }\n",
        },
    )
    assert _routes(conn, "Layout") == {"/", "/a"}


def test_re_exports_are_followed(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/shared/Badge.tsx": "export const Badge = () => <span />;\n",
            "src/shared/Button.tsx": "export default function Button() { return <button />; }\n",
            "src/shared/inner.ts": "export { default as Button } from './Button';\n",
            "src/shared/index.ts": "export { Badge } from './Badge';\nexport { Badge as Tag } from './Badge';\n"
            "export * from './inner';\n",
            "src/Page.tsx": "import { Badge, Tag, Button } from './shared';\n"
            "export function Page() { return <div><Badge /><Tag /><Button /></div>; }\n",
            "src/App.tsx": "import { Route, Routes } from 'react-router-dom';\nimport { Page } from './Page';\n"
            'export default function App() { return <Routes><Route path="/p" element={<Page />} /></Routes>; }\n',
        },
    )
    assert _routes(conn, "Badge") == {"/p"} and _routes(conn, "Button") == {"/p"}
    assert not _unresolved(conn)


def test_functions_sharing_a_rest_path_all_resolve(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/api.ts": "export function getMember(id: string) { return http.get(`/api/members/${id}`); }\n"
            "export function reloadMember(id: string) { return http.get(`/api/members/${id}`); }\n",
            "src/Page.tsx": "import { getMember } from './api';\n"
            "export function Page() { getMember('1'); return <div />; }\n",
            "Clients/LendingClient.cs": "public class LendingClient {\n"
            '  public Task<Item> GetItemAsync(string id) => _http.GetFromJsonAsync<Item>($"/api/items/{id}");\n'
            '  public Task<Item> FetchItemAsync(string id) => _http.GetFromJsonAsync<Item>($"/api/items/{id}");\n}\n',
            "Resolvers/ItemQueries.cs": '[ExtendObjectType("Query")]\npublic class ItemQueries {\n'
            "  private readonly LendingClient _lending;\n"
            "  public Task<Item> GetItemAsync(string id) => _lending.GetItemAsync(id);\n}\n",
            "Controllers/ItemsController.cs": '[Route("api/items")]\npublic class ItemsController : ControllerBase {\n'
            '  [HttpGet("{id}")]\n  public IActionResult Get(int id) => Ok();\n}\n',
        },
    )
    assert _edge(conn, "Page", "GET /api/members/:p", "calls_operation")
    assert _edge(conn, "ItemQueries.GetItemAsync", "GET /api/items/:p", "invokes")
    assert not _unresolved(conn)


def test_an_interface_typed_client_and_a_method_route(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "Clients/LendingClient.cs": "public class LendingClient {\n"
            '  public Task<Item> GetItemAsync(string id) => _http.GetFromJsonAsync<Item>($"/api/items/{id}");\n}\n',
            "Resolvers/ItemQueries.cs": '[ExtendObjectType("Query")]\npublic class ItemQueries {\n'
            "  private readonly ILendingClient _lending;\n"
            "  public Task<Item> GetItemAsync(string id) => _lending.GetItemAsync(id);\n}\n",
            "Controllers/ItemsController.cs": '[ApiController]\n[Route("api/items")]\n'
            "public class ItemsController : ControllerBase {\n"
            '  [HttpGet]\n  [Route("{id}")]\n  public IActionResult Get(int id) => Ok();\n}\n',
        },
    )
    assert _edge(conn, "ItemQueries.GetItemAsync", "GET /api/items/:p", "invokes")
    assert _edge(conn, "GET /api/items/:p", "ItemsController.Get", "served_by")
    assert not _unresolved(conn)


_ESCAPE = "System.Uri.EscapeDataString(ConvertToString({}, System.Globalization.CultureInfo.InvariantCulture))"
_BASE_V14 = "if (!string.IsNullOrEmpty(_baseUrl)) urlBuilder_.Append(_baseUrl);"
_BASE_V13 = "urlBuilder_.Append(BaseUrl != null ? BaseUrl.TrimEnd('/') : \"\")"


def _nswag_method(name: str, verb: str, params: str, url: list[str]) -> str:
    """A client method as NSwag writes it: an overload without a cancellation token that delegates, then the one
    that sends, its verb as HttpMethod("GET") and its URL appended piece by piece to urlBuilder_."""
    args = ", ".join(p.split()[-1] for p in params.split(", "))
    task = "System.Threading.Tasks.Task<Item>"
    lines = [
        f"        public virtual {task} {name}Async({params})",
        f"        {{\n            return {name}Async({args}, System.Threading.CancellationToken.None);\n        }}\n",
        f"        public virtual async {task} {name}Async({params},"
        " System.Threading.CancellationToken cancellationToken)",
        "        {\n            var client_ = _httpClient;",
        "            using (var request_ = new NET_HTTP.HttpRequestMessage())\n            {",
        f'                request_.Method = new NET_HTTP.HttpMethod("{verb}");',
        "                var urlBuilder_ = new System.Text.StringBuilder();",
        *(f"                {u}" for u in url),
        "                PrepareRequest(client_, request_, urlBuilder_);",
        "                var url_ = urlBuilder_.ToString();",
        "                request_.RequestUri = new System.Uri(url_, System.UriKind.RelativeOrAbsolute);",
        "                var response_ = await client_.SendAsync(request_,"
        " NET_HTTP.HttpCompletionOption.ResponseHeadersRead, cancellationToken).ConfigureAwait(false);",
        "                return await ReadObjectResponseAsync<Item>(response_, cancellationToken);",
        "            }\n        }\n",
    ]
    return "\n".join(lines) + "\n"


NSWAG = (
    "//----------------------\n// <auto-generated>\n//     Generated using the NSwag toolchain v14.0.3\n"
    "// </auto-generated>\n//----------------------\n\n#pragma warning disable 108\n\n"
    "namespace Toolshed.Lending.Client\n{\n    using System = global::System;\n\n"
    '    [System.CodeDom.Compiler.GeneratedCode("NSwag", "14.0.3 (NJsonSchema v11.0)")]\n'
    "    public partial interface IItemsClient\n    {\n"
    "        System.Threading.Tasks.Task<Item> GetItemAsync(int id);\n"
    "        System.Threading.Tasks.Task<Item> GetItemAsync(int id, System.Threading.CancellationToken ct);\n    }\n\n"
    '    [System.CodeDom.Compiler.GeneratedCode("NSwag", "14.0.3 (NJsonSchema v11.0)")]\n'
    "    public partial class ItemsClient : IItemsClient\n    {\n"
    "        private NET_HTTP.HttpClient _httpClient;\n\n"
    "        public ItemsClient(NET_HTTP.HttpClient httpClient)\n        {\n"
    "            _httpClient = httpClient;\n        }\n\n"
    "        partial void PrepareRequest(NET_HTTP.HttpClient client,"
    " NET_HTTP.HttpRequestMessage request, string url);\n"
    "        partial void PrepareRequest(NET_HTTP.HttpClient client,"
    " NET_HTTP.HttpRequestMessage request, System.Text.StringBuilder urlBuilder);\n\n"
    + _nswag_method(
        "GetItem",
        "GET",
        "int id",
        [
            _BASE_V14,
            '// Operation Path: "api/items/{id}"',
            'urlBuilder_.Append("api/items/");',
            f"urlBuilder_.Append({_ESCAPE.format('id')});",
        ],
    )
    + _nswag_method(
        "CreateReservation",
        "POST",
        "int itemId, int days",
        [
            _BASE_V14,
            'urlBuilder_.Append("api/items/");',
            f"urlBuilder_.Append({_ESCAPE.format('itemId')});",
            'urlBuilder_.Append("/reservations");',
            "urlBuilder_.Append('?');",
            f"urlBuilder_.Append(System.Uri.EscapeDataString(\"days\")).Append('=').Append({_ESCAPE.format('days')});",
            "urlBuilder_.Length--;",
        ],
    )
    + "    }\n\n"
    '    [System.CodeDom.Compiler.GeneratedCode("NSwag", "13.20 (NJsonSchema v10.9)")]\n'
    "    public partial class MembersClient : IMembersClient\n    {\n"
    + _nswag_method(
        "DeleteMember",
        "DELETE",
        "int id",
        [f'{_BASE_V13}.Append("/api/members/{{id}}");', f'urlBuilder_.Replace("{{id}}", {_ESCAPE.format("id")});'],
    )
    + _nswag_method(
        "ListMembers",
        "GET",
        "string branch",
        [
            f'{_BASE_V13}.Append("/api/members?");',
            f'urlBuilder_.Append(System.Uri.EscapeDataString("branch") + "=").Append({_ESCAPE.format("branch")});',
        ],
    )
    + "    }\n}\n"
)


_NET_HTTP = "System" + ".Net.Http"  # NSwag qualifies every type; split, as the clean-room rule reads a host in it


def _sync_repos(tmp_path: Path, repos: dict[str, dict[str, str]]) -> sqlite3.Connection:
    """Each repo's files (NET_HTTP standing for the namespace), synced as one backend repo each."""
    for repo, files in repos.items():
        for rel, text in files.items():
            (tmp_path / repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / repo / rel).write_text(text.replace("NET_HTTP", _NET_HTTP))
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, [RepoConfig(id=r, root=r, role="backend") for r in repos], tmp_path, NAMES)
    return conn


def test_nswag_generated_clients_link_gateway_calls_to_the_service(tmp_path: Path) -> None:
    conn = _sync_repos(
        tmp_path,
        {
            "lending-client": {
                "Client/LendingClient.g.cs": NSWAG,
                "Client/ItemsClient.cs": "namespace Toolshed.Lending.Client;\n\npublic partial class ItemsClient\n{\n"
                '    public string Branch { get; set; } = "";\n\n'
                "    partial void PrepareRequest(NET_HTTP.HttpClient client,"
                " NET_HTTP.HttpRequestMessage request, string url)\n"
                '        => request.Headers.Add("X-Branch", Branch);\n}\n',
            },
            "gateway": {
                "Resolvers/ItemQueries.cs": "using Toolshed.Lending.Client;\n\n"
                '[ExtendObjectType("Query")]\npublic class ItemQueries\n{\n'
                "    private readonly Toolshed.Lending.Client.IItemsClient _items;\n\n"
                "    public ItemQueries(IItemsClient items) => _items = items;\n\n"
                "    public Task<Item> GetItem(int id) => _items.GetItem(id);\n\n"
                "    public Task<Item> Reserve(int itemId, int days, CancellationToken ct)\n"
                "        => this._items.CreateReservationAsync(itemId, days, ct);\n\n"
                "    public Task<Item> RemoveMember(int id,"
                " [Service] Toolshed.Lending.Client.IMembersClient? members)\n"
                "        => members.DeleteMemberAsync(id);\n\n"
                "    public Task<Item> Members(string branch, [Service] MembersClient members)\n"
                "        => members.ListMembersAsync(branch);\n}\n",
            },
            "lending": {
                "Controllers/ItemsController.cs": '[Route("api/items")]\n'
                "public class ItemsController : ControllerBase\n{\n"
                '    [HttpGet("{id}")] public IActionResult Get(int id) => Ok();\n'
                '    [HttpPost("{itemId}/reservations")] public IActionResult Reserve(int itemId) => Ok();\n}\n',
                "Controllers/MembersController.cs": '[Route("api/members")]\n'
                "public class MembersController : ControllerBase\n{\n"
                "    [HttpGet] public IActionResult List() => Ok();\n"
                '    [HttpDelete("{id}")] public IActionResult Delete(int id) => Ok();\n}\n',
            },
        },
    )
    calls = {
        "ItemQueries.GetItem": ("GET /api/items/:p", "ItemsController.Get"),
        "ItemQueries.Reserve": ("POST /api/items/:p/reservations", "ItemsController.Reserve"),
        "ItemQueries.RemoveMember": ("DELETE /api/members/:p", "MembersController.Delete"),
        "ItemQueries.Members": ("GET /api/members", "MembersController.List"),
    }
    for resolver, (rest, handler) in calls.items():
        assert _edge(conn, resolver, rest, "invokes"), resolver
        assert _edge(conn, rest, handler, "served_by"), rest
    assert not _unresolved(conn)
    clients = conn.execute("SELECT name, attrs FROM code_nodes WHERE kind = 'api_client'").fetchall()
    methods = {name: json.loads(attrs)["cs_method"] for name, attrs in clients}
    assert methods["GET /api/items/:p"] == ["ItemsClient.GetItem"]  # one node for both overloads
    assert len(methods) == 4
    counts = sync.rule_counts(conn)
    assert (counts["rule.cs-rest-client.matches"], counts["rule.cs-rest-client.missed"]) == (4, 0)


def test_a_hand_written_http_client_wrapper_in_the_callers_repo(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "Clients/CatalogClient.cs": "public class CatalogClient(HttpClient http) : ICatalogClient\n{\n"
            '    public Task<string> GetNotesAsync(int id) => http.GetStringAsync($"api/catalog/{id}/notes");\n'
            '    public Task<Item> GetItemAsync(int id) => GetAsync<Item>($"api/catalog/{id}");\n'
            "    public async Task RemoveAsync(int id)\n    {\n"
            '        using var request = new HttpRequestMessage(HttpMethod.Delete, $"api/catalog/{id}");\n'
            "        await http.SendAsync(request);\n    }\n"
            '    public Task AddAsync(Item item) => http.PostAsJsonAsync("api/catalog", item);\n'
            "    private Task<T> GetAsync<T>(string path) => http.GetFromJsonAsync<T>(path);\n}\n",
            "Resolvers/CatalogQueries.cs": "public class CatalogQueries(ICatalogClient catalog)\n{\n"
            "    public Task<string> Notes(int id) => catalog.GetNotes(id);\n"
            "    public Task<Item> Item(int id) => catalog.GetItemAsync(id);\n"
            "    public Task Remove(int id) => catalog.RemoveAsync(id);\n"
            "    public Task Add(Item item) => catalog.AddAsync(item);\n}\n",
            "Controllers/CatalogController.cs": '[Route("api/catalog")]\n'
            "public class CatalogController : ControllerBase\n{\n"
            '    [HttpGet("{id}/notes")] public IActionResult Notes(int id) => Ok();\n'
            '    [HttpGet("{id}")] public IActionResult Get(int id) => Ok();\n'
            '    [HttpDelete("{id}")] public IActionResult Remove(int id) => Ok();\n'
            "    [HttpPost] public IActionResult Add() => Ok();\n}\n",
        },
    )
    calls = {
        "CatalogQueries.Notes": ("GET /api/catalog/:p/notes", "CatalogController.Notes"),
        "CatalogQueries.Item": ("GET /api/catalog/:p", "CatalogController.Get"),
        "CatalogQueries.Remove": ("DELETE /api/catalog/:p", "CatalogController.Remove"),
        "CatalogQueries.Add": ("POST /api/catalog", "CatalogController.Add"),
    }
    for resolver, (rest, handler) in calls.items():
        assert _edge(conn, resolver, rest, "invokes"), resolver
        assert _edge(conn, rest, handler, "served_by"), rest
    assert not _unresolved(conn)
    counts = sync.rule_counts(conn)
    assert (counts["rule.cs-rest-client.matches"], counts["rule.cs-rest-client.missed"]) == (4, 1)  # GetAsync(path)


_BODY = {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Order"}}}}


def _openapi_doc(paths: dict[str, dict[str, object]], schemas: dict[str, object] | None = None) -> str:
    doc = {"openapi": "3.0.1", "servers": [{"url": "https://api.example.com"}], "paths": paths}
    return json.dumps(doc | ({"components": {"schemas": schemas}} if schemas else {}))


def test_versioned_routes_extra_verbs_and_the_openapi_fallback(tmp_path: Path) -> None:
    conn = _sync_repos(
        tmp_path,
        {
            "client": {
                "Client/ShopClient.cs": "public class ShopClient {\n"
                '  public Task<Item> GetItemAsync(int id) => _http.GetFromJsonAsync<Item>($"api/v1/items/{id}");\n'
                '  public Task FlagAsync(int id) => _http.PatchAsync($"api/v2/items/{id}/flag", null);\n'
                '  public Task<Item> GetOrderAsync(int id) => _http.GetFromJsonAsync<Item>($"api/v1/orders/{id}");\n'
                '  public Task<Item> ListAsync() => _http.GetFromJsonAsync<Item>("api/v1/items");\n}\n',
            },
            "shop": {
                "Controllers/ItemsController.cs": '[Route("api/v{version:apiVersion}/items")]\n'
                "public class ItemsController : ControllerBase {\n"
                '  [HttpGet("{id}")] public IActionResult Get(int id) => Ok();\n'
                '  [HttpPut("{id}/flag")] [HttpPatch("{id}/flag")] public IActionResult Flag(int id) => Ok();\n'
                "  [HttpGet] public IActionResult List() => Ok();\n}\n",
                "docs/openapi.json": _openapi_doc(
                    {
                        "/api/v1/items": {"get": {"operationId": "ListItems"}},
                        "/api/v1/orders/{id}": {"get": {"operationId": "GetOrder"}, "delete": {}},
                    }
                ),
                "tsconfig.json": "{}",
                "package.json": '{"name": "openapi-tools"}',
            },
        },
    )
    assert _edge(conn, "GET /api/v1/items/:p", "ItemsController.Get", "served_by")  # v1 fits v{version}
    assert _edge(conn, "PATCH /api/v2/items/:p/flag", "ItemsController.Flag", "served_by")  # the second verb
    assert _edge(conn, "GET /api/v1/orders/:p", "openapi:GetOrder", "served_by")  # no controller: the contract
    assert _edge(conn, "GET /api/v1/items", "ItemsController.List", "served_by")
    assert not _edge(conn, "GET /api/v1/items", "openapi:ListItems", "served_by")  # the controller comes first
    assert not _unresolved(conn)
    assert [r[0] for r in conn.execute("SELECT rel_path FROM indexed_files WHERE lang = 'json'")] == [
        "docs/openapi.json"
    ]
    assert _indexed(conn).isdisjoint({"tsconfig.json", "package.json"})
    controller, contract = "shop:Controllers/ItemsController.cs", "shop:docs/openapi.json"
    assert controller in impact._endpoint_files(conn, "GET /api/v9/items/:id", [])  # a runtime version
    assert impact._endpoint_files(conn, "PATCH /api/v7/items/:id/flag", []) == {controller}  # rest_extra, no client
    assert impact._endpoint_files(conn, "DELETE /api/v1/orders/:id", []) == {contract}  # only in the contract


def test_a_rest_dto_and_a_graphql_input_of_one_name_keep_their_own_edges(tmp_path: Path) -> None:
    order = {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}
    conn = _sync_repos(
        tmp_path,
        {
            "gateway": {
                "Schema/schema.graphql": "input Order { name: String! }\n",
                "Schema/ops.graphql": "mutation SaveOrder($o: Order!) { saveOrder(o: $o) }\n",
            },
            "shop": {
                "swagger.json": _openapi_doc(
                    {"/api/orders": {"post": {"requestBody": _BODY, "operationId": "SaveOrder"}}}, {"Order": order}
                ),
                "Validators/OrderValidator.cs": "public class OrderValidator : AbstractValidator<Order> {\n"
                "  public OrderValidator() { RuleFor(x => x.Address).SetValidator(new AddrValidator()); }\n}\n"
                "public class AddrValidator : AbstractValidator<Addr> {\n"
                "  public AddrValidator() { RuleFor(x => x.Zip).NotEmpty(); }\n}\n",
            },
        },
    )
    rows = conn.execute(
        "SELECT s.name, d.name FROM code_edges e JOIN code_nodes s ON s.node_id = e.src"
        " JOIN code_nodes d ON d.node_id = e.dst WHERE e.kind = 'validates'"
    ).fetchall()
    assert {tuple(r) for r in rows} == {
        ("SaveOrder", "Order"),  # the GraphQL operation, to the SDL input
        ("openapi:SaveOrder", "openapi:Order"),  # the REST operation, to its schema
        ("OrderValidator", "AddrValidator"),  # SetValidator(new AddrValidator())
    }
    assert not _unresolved(conn)


def test_a_default_export_through_an_export_clause_is_rendered(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/Page.tsx": "function Page() { return <p />; }\nexport { Page as default };\n",
            "src/App.tsx": "import { Route, Routes } from 'react-router-dom';\nimport Page from './Page';\n"
            'export default function App() { return <Routes><Route path="/p" element={<Page />} /></Routes>; }\n',
        },
    )
    assert _edge(conn, "/p", "Page", "renders")
    assert not _unresolved(conn)


def test_styled_components_are_components(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/styles.ts": "import styled from '@emotion/styled';\nimport { Base } from './Base';\n"
            "export const Box = styled('div')({ padding: 4 });\n"
            "export const Card = styled(Base)(({ theme }) => ({ margin: theme.spacing(1) }));\n"
            "export const Title = styled.h1`font-size: 2em;`;\n"
            "export const Row = styled.div.attrs({ role: 'row' })`display: flex;`;\n",
            "src/Base.tsx": "export function Base() { return <div />; }\n",
            "src/Page.tsx": "import { Box, Card, Title, Row } from './styles';\n"
            "const Local = styled(Box)`color: red;`;\n"
            "export function Page() { return <Box><Card /><Title /><Row /><Local /></Box>; }\n",
        },
    )
    rendered = {r[0] for r in conn.execute("SELECT name FROM code_nodes WHERE kind = 'component'")}
    assert rendered == {"Base", "Box", "Card", "Title", "Row", "Local", "Page"}
    assert all(_edge(conn, "Page", c, "renders") for c in ("Box", "Card", "Title", "Row", "Local"))
    assert _edge(conn, "Card", "Base", "renders") and _edge(conn, "Local", "Box", "renders")  # what it styles
    assert not _unresolved(conn)


def test_a_default_export_wrapped_in_higher_order_calls_is_its_component(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/A.tsx": "function APage() { return <p />; }\nexport default observer(withRouter(APage));\n",
            "src/B.tsx": "function BPage() { return <p />; }\nexport default hoc(BPage, { title: 'b' });\n",
            "src/C.tsx": "export default memo(function CPage() { return <p />; });\n",
            "src/D.tsx": "function DPage() { return <p />; }\nexport default connect(mapState)(DPage);\n",
            "src/App.tsx": "import { lazy } from 'react';\nimport { Route, Routes } from 'react-router-dom';\n"
            "import B from './B';\nimport C from './C';\nimport D from './D';\n"
            "const A = lazy(() => import('./A'));\n"
            "export default function App() {\n  return (\n    <Routes>\n"
            '      <Route path="/a" element={<A />} />\n      <Route path="/b" element={<B />} />\n'
            '      <Route path="/c" element={<C />} />\n      <Route path="/d" element={<D />} />\n'
            "    </Routes>\n  );\n}\n",
        },
    )
    assert _edge(conn, "/a", "APage", "imports")  # through lazy()
    assert all(_edge(conn, f"/{p.lower()}", f"{p}Page", "renders") for p in "BCD")
    assert not _unresolved(conn)


def test_a_barrel_that_imports_then_exports_is_followed(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/shared/X.tsx": "export default function X() { return <i />; }\n",
            "src/shared/Y.tsx": "const Y = () => <b />;\nexport default Y;\n",
            "src/shared/Z.tsx": "export default function Z() { return <u />; }\n",
            "src/shared/index.ts": "import X from './X';\nimport Y from './Y';\n"
            "export { X };\nexport { Y as Why };\nexport { default as Z } from './Z';\n",
            "src/Page.tsx": "import { X, Why, Z } from './shared';\n"
            "export function Page() { return <div><X /><Why /><Z /></div>; }\n",
        },
    )
    assert all(_edge(conn, "Page", c, "renders") for c in "XYZ")
    assert not _unresolved(conn)


def test_hooks_with_a_document_they_cannot_read_invent_no_operation() -> None:
    src = (
        "import { ITEM } from './docs';\nexport function Page() {\n  useLazyQuery(Docs.ITEM);\n"
        "  useSuspenseQuery(ITEM);\n  useItemQuery();\n  return <p />;\n}\n"
    )
    facts = typescript.extract(src, "src/Page.tsx", typescript.TsContext(repo_id="r", root="/nowhere"))
    (page,) = [n for n in facts.nodes if n.kind == "component"]
    assert [r[1] for r in page.refs] == ["opconst:@./docs#ITEM", "?hook:r:src/Page.tsx#useItemQuery"]
    assert (facts.counts["rule.gql-hook.matches"], facts.counts["rule.gql-hook.missed"]) == (2, 1)


def test_a_fragment_interpolated_in_a_gql_template_is_not_an_anonymous_operation() -> None:
    src = "export const Q = gql`\n  ${ITEM_FIELDS}\n  query Items { items { ...ItemFields } }\n`;\n"
    facts = typescript.extract(src, "src/docs.ts", typescript.TsContext(repo_id="r", root="/nowhere"))
    assert [(n.kind, n.name, n.line) for n in facts.nodes] == [("operation", "Items", 3)]
    assert facts.counts == {"rule.gql-document.matches": 1}


def _calls(conn: sqlite3.Connection, src: str) -> set[str]:
    rows = conn.execute(
        "SELECT d.name FROM code_edges e JOIN code_nodes s ON s.node_id = e.src JOIN code_nodes d ON d.node_id = e.dst"
        " WHERE s.name = ? AND e.kind = 'calls_operation'",
        (src,),
    )
    return {r[0] for r in rows}


def test_a_hook_named_like_an_operation_links_only_to_a_known_operation(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/ops.graphql": "query Items { items { id } }\n",
            "src/Page.tsx": "import { useMediaQuery } from '@mui/material';\n"
            "import { useItemsQuery } from './generated';\n"
            "export function Page() { useMediaQuery('(min-width: 600px)'); useItemsQuery(); return <p />; }\n",
        },
    )
    assert _calls(conn, "Page") == {"Items"}  # the generated client is not there; useMediaQuery is no GraphQL hook
    assert _unresolved(conn) == {("./generated", "missing_file")}


def test_a_wrapper_hook_links_its_callers_to_the_operation_of_the_document_it_wraps(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/ops.graphql": "query Thing { thing { id } }\nquery Other { other { id } }\n",
            "src/documents.ts": "export const ThingDocument = gql`subscription ThingChanged { changed { id } }`;\n",
            "src/gen/graphql.ts": "export const OtherUpdatedDocument = {} as DocumentNode;\n",  # codegen output
            "src/hooks.ts": "import { ThingDocument } from './documents';\n"
            "import { OtherUpdatedDocument } from './gen/graphql';\n"
            "export function useThingSubscription(v) { return useSubscription(ThingDocument, v); }\n"
            "export const useOtherQuery = () => useQuery(OtherUpdatedDocument);\n",
            "src/Page.tsx": "import { useThingSubscription, useOtherQuery } from './hooks';\n"
            "const LOCAL = gql`query LocalItems { items { id } }`;\n"
            "function useLocalQuery() { return useQuery(LOCAL); }\n"
            "export function Page() { useThingSubscription(); useOtherQuery(); useLocalQuery(); return <p />; }\n",
            "src/ops2.graphql": "subscription OtherUpdated { other { id } }\nquery Local { a }\n",
        },
    )
    assert _calls(conn, "Page") == {"ThingChanged", "OtherUpdated", "LocalItems"}  # not Thing, Other or Local
    assert not _unresolved(conn)


def test_a_default_exported_document_links_to_its_operation(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/ThingDoc.ts": "export default gql`query ThingDoc { thing { id } }`;\n",
            "src/OtherDoc.ts": "const OTHER = gql`query OtherDoc { other { id } }`;\nexport default OTHER;\n",
            "src/Page.tsx": "import ThingDoc from './ThingDoc';\nimport OtherDoc from './OtherDoc';\n"
            "export function Page() { useQuery(ThingDoc); useQuery(OtherDoc); return <p />; }\n",
        },
    )
    assert _calls(conn, "Page") == {"ThingDoc", "OtherDoc"}
    assert not _unresolved(conn)


def test_empty_and_action_route_templates() -> None:
    src = (
        '[Route("api/[controller]/[action]")]\npublic class LoansController : ControllerBase {\n'
        '  [HttpGet("")] public IActionResult Overdue() => Ok();\n'
        '  [HttpPost("{id}")] public IActionResult Renew(string id) => Ok();\n}\n'
        '[Route("api/items")]\npublic class ItemsController : ControllerBase {\n'
        '  [HttpGet("")] public IActionResult List() => Ok();\n}\n'
    )
    rests = {n.name: n.attrs["rest"] for n in csharp.extract(src, "L.cs", "svc:L.cs").nodes if n.kind == "handler"}
    assert rests == {
        "LoansController.Overdue": "GET /api/loans/overdue",
        "LoansController.Renew": "POST /api/loans/renew/:p",
        "ItemsController.List": "GET /api/items",
    }


def _slice(name: str, message: str, validator: bool = True) -> str:
    rules = f"  public class Validator : AbstractValidator<{message}> {{ public Validator() => RuleFor(x => x.Id); }}\n"
    return (
        f"public static class {name} {{\n  public record {message}(string Id) : IRequest<bool>;\n"
        + (rules if validator else "")
        + f"  public class Handler : IRequestHandler<{message}, bool> {{ }}\n}}\n"
    )


def test_nested_mediator_slices_link_each_handler_to_its_own_validator(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "Features/CreateLoan.cs": _slice("CreateLoan", "Command"),
            "Features/ExtendLoan.cs": _slice("ExtendLoan", "Command"),
            "Features/ReturnLoan.cs": _slice("ReturnLoan", "Command", validator=False),
            "Features/GetLoan.cs": _slice("GetLoan", "Query"),
            "Controllers/LoansController.cs": '[Route("api/loans")]\npublic class LoansController : ControllerBase {\n'
            "  [HttpPost] public IActionResult Create(string id) => Ok(_m.Send(new CreateLoan.Command(id)));\n"
            '  [HttpGet("{id}")] public IActionResult Get(string id) => Ok(_m.Send(new GetLoan.Query(id)));\n'
            "}\n",
        },
    )
    validates = conn.execute(
        "SELECT s.name, d.name FROM code_edges e JOIN code_nodes s ON s.node_id = e.src"
        " JOIN code_nodes d ON d.node_id = e.dst WHERE e.kind = 'validates' ORDER BY 1"
    ).fetchall()
    assert [tuple(r) for r in validates] == [
        ("CreateLoan.Handler", "CreateLoan.Validator"),
        ("ExtendLoan.Handler", "ExtendLoan.Validator"),
        ("GetLoan.Handler", "GetLoan.Validator"),
    ]
    assert _edge(conn, "LoansController.Create", "CreateLoan.Handler", "invokes")
    assert _edge(conn, "LoansController.Get", "GetLoan.Handler", "invokes")
    invoked = conn.execute("SELECT count(*) FROM code_edges WHERE kind = 'invokes'").fetchone()[0]
    assert invoked == 2 and not _unresolved(conn)
    counts = sync.rule_counts(conn)
    assert (counts["rule.cs-mediator.matches"], counts["rule.cs-mediator.missed"]) == (2, 0)


def test_http_calls_inside_classes_are_read_and_a_store_calls_them(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/LoanStore.ts": "import { makeAutoObservable } from 'mobx';\nexport class LoanStore {\n"
            "  constructor() { makeAutoObservable(this); fetch(url); }\n"
            "  load = () => http.get('/api/loans');\n"
            "  async renew(id: string) { await http.put(`/api/loans/${id}`, {}); }\n}\n"
            "class Pinger { ping() { return fetch('/api/ping'); } }\n",
        },
    )
    assert _edge(conn, "LoanStore", "GET /api/loans", "calls_operation")
    assert _edge(conn, "LoanStore", "PUT /api/loans/:p", "calls_operation")
    assert _ids(conn, "POST /api/ping") == [] and len(_ids(conn, "GET /api/ping")) == 1  # a plain class: no store
    counts = sync.rule_counts(conn)
    assert (counts["rule.rest-call.matches"], counts["rule.rest-call.missed"]) == (3, 1)  # fetch(url) in a class


def test_an_awaited_call_with_type_arguments_is_read_like_any_other(tmp_path: Path) -> None:
    """The TypeScript grammar parses `await f<T>(x)` as a call of `await f`: the call is still read."""
    conn = _sync_files(
        tmp_path,
        {
            "src/load.ts": "export async function loadUnits() { return http.get('/api/units/all'); }\n",
            "src/UnitStore.ts": "import { makeAutoObservable } from 'mobx';\nexport class UnitStore {\n"
            "  constructor() { makeAutoObservable(this); }\n"
            "  async load() { const u = await http.get<Unit[]>('/api/units'); }\n"
            "  async save(u: Unit) { await http.post<Unit>('/api/units', u); }\n}\n",
            "src/Units.tsx": "import { loadUnits } from './load';\n"
            "export function Units() { useEffect(() => { void (async () => { await fetch<R>('/api/me'); "
            "await loadUnits<Unit[]>(); })(); }); return <div />; }\n",
        },
    )
    assert _edge(conn, "UnitStore", "GET /api/units", "calls_operation")
    assert _edge(conn, "UnitStore", "POST /api/units", "calls_operation")
    assert _edge(conn, "Units", "GET /api/me", "calls_operation")
    assert _edge(conn, "Units", "GET /api/units/all", "calls_operation")  # through the imported loadUnits


# ---------------------------------------------------------------- GraphQL reader


def test_graphql_reader() -> None:
    doc = graphql.parse(
        '"""doc"""\nquery Q($a: [ID!]! = [], $b: In) @live { x: real(a: "}") { ...F } other }\n'
        'fragment F on T { y }\ntype T { y: Int }\ninput In { a: Int! @deprecated(reason: "x") b: E }\n'
        'enum E { ONE @deprecated(reason: "gone") TWO @tag(name: "x", other: 1) }\n{ anonymous }'
    )
    q = doc.operations[0]
    assert (q.name, q.variables, q.root_fields) == ("Q", {"a": "[ID!]!", "b": "In"}, ("real", "other"))
    assert doc.inputs[0].fields == {"a": "Int!", "b": "E"} and doc.enums == {"E": ("ONE", "TWO")}
    assert doc.operations[1].name == "" and len(doc.operations) == 2


def test_graphql_reader_skips_directives_defaults_and_inline_fragments() -> None:
    doc = graphql.parse(
        'query Q($a: Int @dir(if: $c), $b: In = { x: [1, 2], y: { z: "}" } }, $d: [Int] = [1, [2]]) @live {\n'
        "  a @include(if: $a)\n  b @skip(if: true) { c }\n  ... on Query { real @dir }\n"
        "  ... @include(if: $x) { more { nested } }\n  ...Frag\n}\n"
        "input F { a: Int = 5 @deprecated, b: [Int] = [1, 2], c: G = { x: 1, y: [{ z: 2 }] }, d: String! }\n"
        "input H { e: Int! }\n"
    )
    (q,) = doc.operations
    assert q.variables == {"a": "Int", "b": "In", "d": "[Int]"}
    assert q.root_fields == ("a", "b", "real", "more")
    assert [(i.name, i.fields) for i in doc.inputs] == [
        ("F", {"a": "Int", "b": "[Int]", "c": "G", "d": "String!"}),
        ("H", {"e": "Int!"}),
    ]


# ---------------------------------------------------------------- MapFacts, the mapper's pairs, node search


def _file_of(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute("SELECT repo_id, rel_path FROM code_nodes WHERE name = ?", (name,)).fetchone()
    return f"{row[0]}:{row[1]}"


def test_map_facts_answer_from_the_map(twin: sqlite3.Connection) -> None:
    facts = impact.MapFacts(twin)
    assert [h.route for h in facts.impact_of_files({_file_of(twin, "FleetStore")})] == ["/devices/units"]
    assert facts.impact_of_files(set()) == [] and facts.impact_of_files({"web:src/nowhere.ts"}) == []
    settings = _page(twin, UNIT)
    assert UNIT in [h.route for h in facts.impact_of_pages([settings])]
    assert facts.dark_features(settings) == impact.dark_features(twin, settings)
    assert facts.services(settings) == ["atlas-device-service", "atlas-gateway"]
    obs = BugObservation(route_pattern=ZONES, title="t", symptom="s", severity=Severity.LOW)
    placed = facts.place(_page(twin, ZONES), obs)
    assert placed is not None and _file_of(twin, "ZoneReportsPage") in placed[0]
    assert all(f.startswith("web:") for f in placed[0]) and placed[1] == "the page's components (weak)"
    assert facts.place(9999, obs) is None


def test_code_search_reaches_the_pages_built_from_the_matching_code(twin: sqlite3.Connection) -> None:
    facts = impact.MapFacts(twin)
    hits = facts.search_code("Staff can update the airflow limit of a unit")
    assert {h.route for h in hits[:2]} == {DETACHED, UNIT}  # the two routes of the unit page and its settings tab
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)
    assert len({h.page_id for h in hits}) == len(hits)
    assert len(facts.search_code("Staff can update the airflow limit of a unit", limit=1)) == 1
    by_fragment = facts.search_code("the drift minutes from ZoneReportStat are wrong")  # a trigram: part of a name
    assert by_fragment and by_fragment[0].route == ZONES
    assert facts.search_code("") == [] and facts.search_code("zzqx wvvy") == []


@pytest.mark.parametrize(
    "text",
    [
        'AND OR NOT NEAR(airflow limit, 2) "unbalanced',
        "terms: col:value ^start * -minus +plus {a b} (x OR",
        "\"\" '' ` ;-- DROP TABLE code_nodes; \\ \x00 é ü 漢字 🙂",
        "a b c _ __ snake_case_name",
    ],
)
def test_code_search_takes_any_ticket_text(twin: sqlite3.Connection, text: str) -> None:
    hits = impact.MapFacts(twin).search_code(text)
    assert all(isinstance(h, impact.ImpactHit) for h in hits)
    assert twin.execute("SELECT count(*) FROM code_nodes").fetchone()[0] > 0


def test_map_facts_touched_files_come_from_commits_naming_the_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "web"
    (repo / "src").mkdir(parents=True)
    (repo / "src/A.tsx").write_text("export function A() { return <p />; }\n")
    (repo / "src/B.tsx").write_text("export function B() { return <p />; }\n")
    _git(repo, "init", "-q")
    _commit(repo, "init")
    (repo / "src/A.tsx").write_text("export function A() { return <b />; }\n")
    _commit(repo, "DEMO-3 bold A")
    # Merge commit whose message names the ticket (not the branch commit): must still report branch files.
    _git(repo, "checkout", "-qb", "feat")
    (repo / "src/B.tsx").write_text("export function B() { return <em />; }\n")
    _commit(repo, "tweak B")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "merge", "--no-ff", "-m", "Merge DEMO-4", "feat")
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, [RepoConfig(id="web", root="web", role="frontend")], tmp_path, NAMES)
    facts = impact.MapFacts(conn)
    assert facts.touched_files("DEMO-3") == {"web:src/A.tsx"}
    assert facts.touched_files("DEMO-4") == {"web:src/B.tsx"}
    assert facts.touched_files("DEMO-30") == set()
    # Second lookup for the same ticket hits the per-instance cache rather than spawning git again.
    calls = 0
    real = impact.files_for_ticket

    def counted(root: Path, key: str) -> set[str]:
        nonlocal calls
        calls += 1
        return real(root, key)

    monkeypatch.setattr(impact, "files_for_ticket", counted)
    assert facts.touched_files("DEMO-3") == {"web:src/A.tsx"} and calls == 0
    assert facts.touched_files("DEMO-5") == set() and calls == 1
    conn.close()


def test_recompute_risk_incorporates_bugs_and_locator_heals(twin: sqlite3.Connection) -> None:
    dash = _page(twin, ZONES)
    catalog = _page(twin, "/devices/units")
    twin.execute(
        "INSERT INTO bugs(bug_id, fingerprint, page_id, title, symptom, severity, status, first_seen_ms, last_seen_ms)"
        " VALUES ('b1', 'fp1', ?, 'Broken', '500', 'HIGH', 'CONFIRMED', 1, 1),"
        "        ('b2', 'fp2', ?, 'Invalid', 'nope', 'LOW', 'INVALID', 1, 1)",
        (dash, catalog),
    )
    twin.execute(
        "INSERT INTO locator_cache(page_id, intent, hit_count, heal_count) VALUES (?, 'save', 1, 3)",
        (catalog,),
    )
    impact.recompute_risk(twin, {})
    rows = {r[0]: (r[1], r[2], r[3]) for r in twin.execute("SELECT page_id, bug_ewma, heal_ewma, risk FROM pages")}
    assert rows[dash] == (1.0, 0.0, 0.5)
    assert rows[catalog] == (0.0, 0.75, 0.2)


def _copy(conn: sqlite3.Connection, path: Path) -> sqlite3.Connection:
    copy = db.connect(path)
    conn.backup(copy)
    return copy


def test_resolve_pairs_turn_unresolved_rows_into_edges(twin: sqlite3.Connection, tmp_path: Path) -> None:
    conn = _copy(twin, tmp_path / "s.db")
    (row,) = conn.execute("SELECT id, src, kind FROM unresolved_edges").fetchall()
    target = _file_of(conn, "FleetStore")
    pairs = [
        sync.ResolvePair(id=row["id"], file=target, name="FleetStore"),
        sync.ResolvePair(id=row["id"], file=target, name="FleetStore"),  # already resolved
        sync.ResolvePair(id=999, file=target),  # no such row
    ]
    with db.write(conn):
        assert sync.resolve_pairs(conn, pairs) == (1, [(row["id"], "already_resolved"), (999, "unknown_row")])
    assert conn.execute("SELECT count(*) FROM unresolved_edges").fetchone()[0] == 0
    dst = conn.execute("SELECT node_id FROM code_nodes WHERE name = 'FleetStore'").fetchone()[0]
    edge = conn.execute(
        "SELECT 1 FROM code_edges WHERE src = ? AND dst = ? AND kind = ?", (row["src"], dst, row["kind"])
    ).fetchone()
    assert edge is not None
    conn.close()


def test_a_pair_naming_no_node_leaves_the_row(twin: sqlite3.Connection, tmp_path: Path) -> None:
    conn = _copy(twin, tmp_path / "s.db")
    (uid,) = conn.execute("SELECT id FROM unresolved_edges").fetchone()
    target = _file_of(conn, "FleetStore")
    bad = [
        sync.ResolvePair(id=uid, file=target, name="NoSuchNode"),
        sync.ResolvePair(id=uid, file="web:src/nowhere.ts"),
        sync.ResolvePair(id=uid, file="no-colon"),
    ]
    with db.write(conn):
        assert sync.resolve_pairs(conn, bad) == (
            0,
            [(uid, "name_not_found"), (uid, "file_not_indexed"), (uid, "invalid_file_key")],
        )
    assert conn.execute("SELECT count(*) FROM unresolved_edges").fetchone()[0] == 1
    repo, _, rel = target.partition(":")
    n = conn.execute("SELECT count(*) FROM code_nodes WHERE repo_id = ? AND rel_path = ?", (repo, rel)).fetchone()[0]
    with db.write(conn):  # no name: every node the file declares
        assert sync.resolve_pairs(conn, [sync.ResolvePair(id=uid, file=target)]) == (n, [])
    conn.close()


def _mapped_copy(tmp_path: Path) -> tuple[sqlite3.Connection, Path]:
    for repo in REPOS:  # outside git: every sync hashes the whole tree
        shutil.copytree(TWIN / repo.root, tmp_path / repo.root, ignore=SKIP)
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, REPOS, tmp_path, NAMES)
    return conn, tmp_path / "web"


def _resolve_the_retired_widget(conn: sqlite3.Connection) -> int:
    """The twin's one unresolved row (UnitOverviewTab.tsx imports a retired alias), paired with FleetStore."""
    (uid,) = conn.execute("SELECT id FROM unresolved_edges").fetchone()
    with db.write(conn):
        added, refused = sync.resolve_pairs(conn, [sync.ResolvePair(id=uid, file=_file_of(conn, "FleetStore"))])
    assert (added, refused) == (1, [])
    return int(added)


def _mapper_edge(conn: sqlite3.Connection) -> bool:
    return _edge(conn, "UnitOverviewTab", "FleetStore", "imports")


def test_a_mapper_pair_survives_a_resync_that_leaves_its_source_alone(tmp_path: Path) -> None:
    conn, web = _mapped_copy(tmp_path)
    _resolve_the_retired_widget(conn)
    with (web / "libs/components/src/StatusChip.tsx").open("a") as f:
        f.write("// unrelated\n")
    assert sync.sync(conn, REPOS, tmp_path, NAMES).parsed == 1  # a re-resolve rebuilt every edge
    assert _mapper_edge(conn)
    assert conn.execute("SELECT count(*) FROM unresolved_edges").fetchone()[0] == 0
    sync.sync(conn, REPOS, tmp_path, NAMES, full=True)
    assert _mapper_edge(conn)
    conn.close()


def test_a_mapper_pair_is_dropped_when_its_source_file_changes(tmp_path: Path) -> None:
    conn, web = _mapped_copy(tmp_path)
    _resolve_the_retired_widget(conn)
    with (web / "apps/main/src/devices/UnitOverviewTab.tsx").open("a") as f:
        f.write("// the import may have changed\n")
    sync.sync(conn, REPOS, tmp_path, NAMES)
    assert not _mapper_edge(conn)
    assert conn.execute("SELECT count(*) FROM unresolved_edges").fetchone()[0] == 1  # back for the mapper
    assert conn.execute("SELECT value FROM meta WHERE key = ?", (sync.PAIRS_KEY,)).fetchone()[0] == "[]"
    conn.close()


def test_a_mapper_pair_is_dropped_when_its_target_goes(tmp_path: Path) -> None:
    conn, web = _mapped_copy(tmp_path)
    _resolve_the_retired_widget(conn)
    (web / "apps/main/src/stores/FleetStore.ts").unlink()
    sync.sync(conn, REPOS, tmp_path, NAMES)
    assert not _mapper_edge(conn)
    assert conn.execute("SELECT value FROM meta WHERE key = ?", (sync.PAIRS_KEY,)).fetchone()[0] == "[]"
    (web / "apps/main/src/stores/FleetStore.ts").write_text("export class FleetStore {}\n")  # back: the pair stays gone
    sync.sync(conn, REPOS, tmp_path, NAMES)
    assert not _mapper_edge(conn)
    conn.close()


# ---------------------------------------------------------------- placing a bug (own_change)


@pytest.fixture
def placed(mapped: tw.Mapped, tmp_path: Path) -> sqlite3.Connection:
    shutil.copy(mapped.store, tmp_path / "argus.db")
    return db.connect(tmp_path / "argus.db")


def _place(
    conn: sqlite3.Connection, route: str, *, endpoint: str | None = None, top_frame: str | None = None
) -> set[str] | None:
    obs = BugObservation(
        route_pattern=route, title="t", symptom="s", severity=Severity.HIGH, endpoint=endpoint, top_frame=top_frame
    )
    placed = impact.MapFacts(conn).place(_page(conn, route), obs)
    return placed[0] if placed else None


def test_a_graphql_endpoint_places_the_bug_on_its_operation_chain_and_its_caller(placed: sqlite3.Connection) -> None:
    found = _place(placed, UNIT, endpoint="POST /graphql UpdateUnitSettings")
    assert found is not None
    assert {
        "web:apps/main/src/devices/UnitSettingsTab.tsx",  # the page code that sends it
        "web:apps/main/src/graphql/units.graphql",
        "gateway:Resolvers/UnitMutations.cs",
        "gateway:Clients/DeviceServiceClient.cs",
        "services:Controllers/UnitsController.cs",
        "services:Handlers/UpdateUnitSettingsHandler.cs",
    } <= found
    shared = {"web:libs/components/src/PermissionButton.tsx", "web:apps/main/src/App.tsx"}
    assert not {*shared, "web:apps/shell/src/ShellLayout.tsx"} & found


def test_a_rest_endpoint_places_the_bug_on_its_client_and_controller(placed: sqlite3.Connection) -> None:
    found = _place(placed, "/config-tool/transfer", endpoint="DELETE /api/config-transfers/:id")
    assert found == {
        "web:apps/config-tool/src/stores/TransferStore.ts",  # the client: the page reaches the call through its store
        "services:Controllers/ConfigTransfersController.cs",
        "services:Features/DeleteConfigTransfer.cs",  # the slice the controller sends to
    }


def test_a_top_frame_places_the_bug_on_its_file_among_the_pages(placed: sqlite3.Connection) -> None:
    frame = "at PermissionButton (https://app.example.com/assets/PermissionButton-3f9a1c2b.js:5:3)"
    assert _place(placed, ZONES, top_frame=frame) == {"web:libs/components/src/PermissionButton.tsx"}
    by_name = _place(placed, ZONES, top_frame="ZoneReportsPage@https://app.example.com/assets/index.js:1:9")
    assert by_name == {f"web:{tw.ZONE_REPORTS}"}
    both = _place(placed, ZONES, top_frame=frame, endpoint="POST /graphql ZoneReportStats")
    assert (
        both and {"web:libs/components/src/PermissionButton.tsx", "web:apps/main/src/graphql/reports.graphql"} <= both
    )


def test_place_names_what_found_the_files(placed: sqlite3.Connection) -> None:
    """The note says what actually placed the bug: an endpoint the map does not know does not get the credit."""
    frame = "at PermissionButton (https://app.example.com/assets/PermissionButton-3f9a1c2b.js:5:3)"

    def via(endpoint: str | None = None, top_frame: str | None = None) -> str | None:
        obs = BugObservation(
            route_pattern=ZONES, title="t", symptom="s", severity=Severity.HIGH, endpoint=endpoint, top_frame=top_frame
        )
        found = impact.MapFacts(placed).place(_page(placed, ZONES), obs)
        return found[1] if found else None

    assert via(endpoint="GET /favicon.ico", top_frame=frame) == "its stack frame"
    assert via(endpoint="POST /graphql ZoneReportStats", top_frame=frame) == "its endpoint and its stack frame"
    assert via(endpoint="POST /graphql ZoneReportStats") == "its endpoint"
    assert via() == "the page's components (weak)" and via(endpoint="GET /favicon.ico") is None


def test_a_dotnet_frame_places_the_bug_on_its_handler(placed: sqlite3.Connection) -> None:
    """The log sweep's frames: `Ns.Class.Method(args)`, maybe with `in File.cs:line n` or an async state machine."""
    rows = placed.execute("SELECT name, repo_id || ':' || rel_path FROM code_nodes WHERE kind = 'handler'").fetchall()
    files = {name: {f for n, f in rows if n == name} for name, _ in rows}
    method = next(n for n in files if n.count(".") == 1 and "Mutations" in n)  # a resolver method: Class.Method
    want = _place(placed, UNIT, top_frame=f"Atlas.Api.{method}(Input input)")
    assert want and want <= files[method]  # the one the page reaches, of the repos that declare it
    cls, name = method.split(".")
    assert _place(placed, UNIT, top_frame=f"Atlas.Api.{cls}.{name}(Input input) in {cls}.cs:line 41") == want
    assert _place(placed, UNIT, top_frame=f"at Atlas.Api.{cls}.<{name}>d__7.MoveNext()") == want
    mediator = "CreateUnitCheckHandler"  # a handler class: its node is the class
    assert (
        _place(placed, UNIT, top_frame=f"Atlas.Handlers.{mediator}.Handle(CreateUnitCheckCommand command)")
        == (files[mediator])
    )
    assert _place(placed, UNIT, top_frame="Atlas.Api.NoSuchThing.Run()") is None
    assert _place(placed, UNIT, top_frame="System.Linq.Enumerable.First(IEnumerable source)") is None


def test_an_endpoint_or_frame_the_map_does_not_know_cannot_be_placed(placed: sqlite3.Connection) -> None:
    assert _place(placed, ZONES, endpoint="GET /favicon.ico") is None
    assert _place(placed, ZONES, top_frame="at vendorFn (https://cdn.example.com/lib.js:1:2)") is None
    without = _place(placed, ZONES)  # neither: the components the page is built from
    assert without and {f"web:{tw.ZONE_REPORTS}", "web:libs/components/src/PermissionButton.tsx"} <= without


DEPS: impact.Deps = [(1, "web", "src/Foo.tsx", "", "Foo"), (2, "web", "src/Dashboard.tsx", "", "DashboardPage")]


@pytest.mark.parametrize(
    ("frame", "want"),
    [
        ("at async Foo.Bar (https://app.example.com/assets/index-a1B2c3D4.js:1:2)", {"web:src/Foo.tsx"}),
        ("DashboardPage@https://app.example.com/assets/index.js:3:4", {"web:src/Dashboard.tsx"}),
        ("at https://app.example.com/assets/Foo.js:1:2", {"web:src/Foo.tsx"}),
        ("at new Foo (x.js)", set()),  # 'new' is not a function name the frame grammar reads
        ("@https://app.example.com/assets/Foo.js", set()),
    ],
)
def test_frame_files_reads_chrome_and_firefox_frames(conn: sqlite3.Connection, frame: str, want: set[str]) -> None:
    assert impact._frame_files(conn, frame, DEPS) == want


@pytest.mark.parametrize("frame", ["at " + "a" * 20_000 + " x", "a" * 20_000 + "(" + "b" * 20_000 + " ", " " * 20_000])
def test_frame_files_is_linear_on_adversarial_input(conn: sqlite3.Connection, frame: str) -> None:
    start = time.perf_counter()
    assert impact._frame_files(conn, frame, DEPS) == set()
    assert time.perf_counter() - start < 1


def test_an_absolute_child_path_is_not_joined_to_its_parent_twice(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/App.tsx": "import { Route, Routes } from 'react-router-dom';\nimport { Layout } from './Layout';\n"
            "import { A } from './A';\nexport default function App() { return <Routes>"
            "<Route path='/admin' element={<Layout />}><Route path='/admin/users' element={<A />} /></Route>"
            "</Routes>; }\n",
            "src/Layout.tsx": "export function Layout() { return <div />; }\n",
            "src/A.tsx": "export function A() { return <p />; }\n",
        },
    )
    pages = {str(r[0]) for r in conn.execute("SELECT route_pattern FROM pages")}
    assert "/admin/users" in pages and "/admin/admin/users" not in pages


def test_routes_of_a_module_under_a_splat_route_become_pages_at_the_shell_url(tmp_path: Path) -> None:
    """A module app's own routes ('/' and ':id') are served under the shell's mount ('/people/*'); a splat route
    whose module declares none is planned as the mount, its owning shell page."""
    conn = _sync_files(
        tmp_path,
        {
            "src/App.tsx": "import { Route, Routes } from 'react-router-dom';\n"
            "import { People } from './people/People';\nimport { Reports } from './reports/Reports';\n"
            "export default function App() { return <Routes><Route path='people/*' element={<People />} />"
            "<Route path='reports/*' element={<Reports />} /></Routes>; }\n",
            "src/people/People.tsx": "import { useRoutes } from 'react-router-dom';\n"
            "import { routes } from './routes';\nexport function People() { return useRoutes(routes); }\n",
            "src/people/routes.tsx": "import { List } from './List';\nimport { One } from './One';\n"
            "export const routes = [{ path: '/', element: <List /> }, { path: ':id', element: <One /> }];\n",
            "src/people/List.tsx": "export function List() { return <ul />; }\n",
            "src/people/One.tsx": "export function One() { return <p />; }\n",
            "src/reports/Reports.tsx": "export function Reports() { return <iframe src={window.reportsUrl} />; }\n",
        },
    )
    pages = {str(r[0]) for r in conn.execute("SELECT route_pattern FROM pages")}
    assert {"/people", "/people/:id", "/reports"} <= pages and "/:id" not in pages


def _edges(conn: sqlite3.Connection, kind: str) -> set[tuple[str, str]]:
    sql = (
        "SELECT s.name, d.name FROM code_edges e JOIN code_nodes s ON s.node_id = e.src"
        " JOIN code_nodes d ON d.node_id = e.dst WHERE e.kind = ?"
    )
    return {(str(a), str(b)) for a, b in conn.execute(sql, (kind,))}


def test_a_generated_client_and_an_object_form_hook_link_without_a_mapper(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "src/ItemsClient.ts": "export class ItemsClient {\n  getItem(id: string) {\n"
            '    let url_ = this.baseUrl + "/api/items/{id}";\n'
            '    url_ = url_.replace("{id}", encodeURIComponent("" + id));\n'
            '    let options_: RequestInit = { method: "PUT", headers: {} };\n'
            "    return this.http.fetch(url_, options_);\n  }\n"
            "  list() {\n    const key = '/not-a-call';\n    return this.cache.get(key);\n  }\n}\n",
            "src/docs.ts": "import { gql } from '@apollo/client';\n"
            "export const ItemsDocument = gql`query Items { items { id } }`;\n",
            "src/List.tsx": "import { useQuery } from 'urql';\nimport { ItemsDocument } from './docs';\n"
            "export function List() {\n  const [r] = useQuery({ query: ItemsDocument });\n  return <p />;\n}\n",
            "src/Edit.tsx": "export function Edit() {\n  const save = () => itemsClient.getItem('1');\n"
            "  return <button onClick={save} />;\n}\n",
            "src/ItemStore.ts": "import { makeAutoObservable } from 'mobx';\nexport class ItemStore {\n"
            "  constructor() { makeAutoObservable(this); }\n  load() { return this.itemsClient.getItem('1'); }\n"
            "  other() { return this.itemsClient.nothing(); }\n}\n",
        },
    )
    clients = {str(r[0]) for r in conn.execute("SELECT name FROM code_nodes WHERE kind = 'api_client'")}
    assert clients == {"PUT /api/items/:p"}
    assert ("List", "Items") in _edges(conn, "calls_operation")
    # a call on a <Name>Client receiver reaches that client method's REST call, from a component or a store
    assert {("Edit", "PUT /api/items/:p"), ("ItemStore", "PUT /api/items/:p")} <= _edges(conn, "calls_operation")
    conn.close()


def test_a_typed_client_reaches_its_action_by_operation_id_or_one_dropped_segment(tmp_path: Path) -> None:
    client = (
        "public class DeviceClient {\n  private readonly HttpClient _http;\n"
        '  public Task Get(string id) => _http.GetAsync($"/device/api/units/{id}");\n'
        '  public Task ListThings() => _http.GetAsync("/internal/things");\n'
        '  public Task Lost() => _http.GetAsync("/nowhere/else");\n}\n'
    )
    api = (
        '[Route("api/units")]\npublic class UnitsController : ControllerBase {\n'
        '  [HttpGet("{id}")] public IActionResult Get(string id) => Ok();\n}\n'
    )
    doc = {"openapi": "3.0.1", "paths": {"/v2/things": {"get": {"operationId": "ListThings", "responses": {}}}}}
    conn = _sync_files(
        tmp_path, {"Clients/DeviceClient.cs": client, "Api/UnitsController.cs": api, "openapi.json": json.dumps(doc)}
    )
    served = _edges(conn, "served_by")
    assert ("GET /device/api/units/:p", "UnitsController.Get") in served
    assert ("GET /internal/things", "openapi:ListThings") in served
    assert [str(r[0]) for r in conn.execute("SELECT target_text FROM unresolved_edges")] == ["rest:GET /nowhere/else"]
    conn.close()


def test_map_facts_give_the_contract_of_a_rest_call_whatever_its_id_looks_like(tmp_path: Path) -> None:
    ok = {"schema": {"required": ["id", "name"], "properties": {"id": {}, "name": {}}}}
    doc = {
        "swagger": "2.0",
        "paths": {
            "/api/Items/{id}": {
                "get": {
                    "responses": {
                        "200": ok,
                        "201": {"schema": {"required": ["created"]}},
                        "204": {},
                        "2XX": {"schema": {"required": ["other"]}},
                    }
                }
            }
        },
    }
    conn = _sync_files(tmp_path, {"openapi.json": json.dumps(doc)})
    facts = impact.MapFacts(conn)
    assert facts.contract("GET", "/api/items/:id") == ["id", "name"]
    assert facts.contract("GET", "/api/items/:id", 201) == ["created"]
    assert facts.contract("GET", "/api/items/:id", 204) == []
    assert facts.contract("GET", "/api/items/:id", 202) == ["other"]
    assert facts.contract("GET", "/api/items/first_item") == ["id", "name"]
    assert facts.contract("PUT", "/api/items/:id") == [] and facts.contract("GET", "/api/items") == []
    other = db.connect(tmp_path / "s.db")
    sync.sync(other, [], tmp_path)
    other.close()
    assert facts.contract("GET", "/api/items/:id") == []
    conn.close()


def test_zod_chains_read_like_the_back_ends_rules(tmp_path: Path) -> None:
    form = (
        "import { z } from 'zod';\nimport { useForm } from 'react-hook-form';\n"
        "const schema = z.object({\n  name: z.string().trim().min(1).max(40),\n  code: z.string().regex(/^[A-Z]+$/i),\n"
        "  mail: z.string().email('bad'),\n  mode: z.enum(['Auto', 'Off']),\n  note: z.string().optional(),\n"
        "  rows: z.array(z.object({ level: z.number().min(-5).max(9) })),\n  [dyn]: z.string(),\n});\n"
        "export function Form() {\n  useForm({ resolver: zodResolver(schema) });\n  return <form />;\n}\n"
        "export function Other() {\n  return <p />;\n}\n"
    )
    loose = "import { z } from 'zod';\nexport const loose = { size: z.number().nonnegative().max(3) };\n"
    conn = _sync_files(
        tmp_path,
        {"src/Form.tsx": form, "src/loose.ts": loose, "src/NotZod.tsx": "const s = { a: x.string().max(1) };\n"},
    )
    rows = {
        tuple(r)
        for r in conn.execute(
            "SELECT n.name, c.field, c.rule, c.value FROM schema_constraints c JOIN code_nodes n USING (node_id)"
        )
    }
    assert rows == {
        ("Form", "name", "min_length", "1"),
        ("Form", "name", "max_length", "40"),
        ("Form", "code", "regex", "^[A-Z]+$"),
        ("Form", "mail", "type", "email"),
        ("Form", "mode", "enum", "Auto|Off"),
        ("Form", "note", "nullable", ""),
        ("Form", "level", "min", "-5"),
        ("Form", "level", "max", "9"),
    }  # `loose` is named by no component: recorded nowhere
    conn.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_file_that_cannot_be_read_is_left_out_and_the_sync_goes_on(tmp_path: Path) -> None:
    """A file deleted, or made unreadable, while the sync walks: it is as good as gone, never a crash."""
    (tmp_path / "repo").mkdir()
    (locked := tmp_path / "repo" / "Locked.tsx").write_text("export const Locked = () => null;\n")
    locked.chmod(0)
    conn = _sync_files(tmp_path, {"Open.tsx": "export const Open = () => null;\n"})
    assert [r[0] for r in conn.execute("SELECT rel_path FROM indexed_files")] == ["Open.tsx"]
    gone = sync._Task(repo_id="r", rel="Gone.tsx", path=str(tmp_path / "Gone.tsx"), ts=None, tests=False)  # type: ignore[arg-type]
    assert sync._parse(gone) is None


def test_a_non_ascii_path_comes_back_from_git_as_written(tmp_path: Path) -> None:
    """git quotes such a path ("\\303\\251...") unless asked for NUL-separated names."""
    repo = tmp_path / "web"
    repo.mkdir()
    (repo / "Réglages.tsx").write_text("export const R = () => null;\n")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "DEMO-1 settings")
    assert impact.files_for_ticket(repo, "DEMO-1") == {"Réglages.tsx"}
    conn = db.connect(tmp_path / "s.db")
    sync.sync(conn, [RepoConfig(id="web", root=str(repo), role="frontend")], tmp_path, NAMES)
    assert sync.churn(conn) == {("web", "Réglages.tsx"): 1}


def test_a_repo_reached_through_a_symlink_is_walked_like_its_target(tmp_path: Path) -> None:
    (real := tmp_path / "real").mkdir()
    (real / "App.tsx").write_text("export const App = () => null;\n")
    (tmp_path / "link").symlink_to(real)
    assert sync.walk(tmp_path / "link") == {"App.tsx"}


def test_imported_schema_incremental_equals_fresh(tmp_path: Path) -> None:
    form = """import {rules as checks} from './barrel';
export function Form(){useForm({resolver:zodResolver(checks)});return <form/>}
export function Other(){return <form/>}"""
    schema = """import {z} from 'zod';
import {CODE as pattern} from './patterns';
const LOCAL=/local/;
export const rules=z.object({name:z.string().min(2).regex(LOCAL),
code:z.string().regex(pattern),unknown:z.string().regex(makePattern())});"""
    files = {
        "Form.tsx": form,
        "schema.ts": schema,
        "patterns.ts": "export const CODE=/alpha/i;",
        "barrel.ts": "export {rules} from './schema';",
    }
    conn = _sync_files(tmp_path, files)

    def rows(db_conn: sqlite3.Connection) -> set[tuple[str, ...]]:
        return {
            tuple(r)
            for r in db_conn.execute(
                "SELECT name,field,rule,value FROM code_nodes JOIN schema_constraints USING(node_id)"
            )
        }

    base = {("Form", "name", "min_length", "2"), ("Form", "name", "regex", "local")}
    assert rows(conn) == base | {("Form", "code", "regex", "alpha")}
    for case, (path, source, expected) in enumerate(
        [
            ("patterns.ts", "export const CODE=/beta/;", base | {("Form", "code", "regex", "beta")}),
            ("patterns.ts", "export const CODE=dynamic();", base),
            ("schema.ts", "export const rules=dynamic();", set()),
        ]
    ):
        files[path] = source
        (tmp_path / "repo" / path).write_text(source)
        sync.sync(conn, [RepoConfig(id="r", root="repo", role="frontend")], tmp_path, NAMES)
        fresh = _sync_files(tmp_path / str(case), files)
        assert rows(conn) == rows(fresh) == expected
        fresh.close()
    conn.close()


def test_ambiguous_barrel_and_shadowed_schema_are_skipped(tmp_path: Path) -> None:
    schema = "import {z} from 'zod';export const form=z.object({name:z.string().max(4)});"
    files = {
        "a.ts": schema,
        "b.ts": schema.replace("max(4)", "max(9)"),
        "barrel.ts": "export * from './a';export * from './b';",
        "Form.tsx": """import {form} from './barrel';
export function Form(){useForm({resolver:zodResolver(form)}); return <div/>}""",
        "Other.tsx": """import {form} from './a';
export function Other(form:any){useForm({resolver:zodResolver(form)});return <form/>}""",
        "Dynamic.tsx": """import {form} from './a';
export function Dynamic(){useForm({resolver:zodResolver(flag?form:other)});return <form/>}""",
    }
    conn = _sync_files(tmp_path, files)
    assert not conn.execute("SELECT * FROM schema_constraints WHERE field='name'").fetchall()
    conn.close()


def test_local_schema_imports_default_pattern_through_alias(tmp_path: Path) -> None:
    files = {
        "pattern.ts": "const code=/ABC/; export default code;",
        "Form.tsx": """import {z} from 'zod';import pattern from './pattern';
const schema=z.object({code:z.string().regex(pattern),[dynamic]:z.string().max(4)});
export function Form(){schema.parse(data);return <form/>}""",
    }
    conn = _sync_files(tmp_path, files)
    assert [tuple(row) for row in conn.execute("SELECT field,rule,value FROM schema_constraints")] == [
        ("code", "regex", "ABC")
    ]
    conn.close()


def test_imported_default_schema_and_conditional_schema(tmp_path: Path) -> None:
    files = {
        "rules.ts": """import {z} from 'zod';
export default z.object({title:z.string().min(3)});
export const conditional = flag ? z.object({wrong:z.string().max(4)}) : other;""",
        "Form.tsx": """import schema, {conditional} from './rules';
export function Form(){schema.parse(data);conditional.parse(data);return <form/>}""",
    }
    conn = _sync_files(tmp_path, files)
    assert [tuple(row) for row in conn.execute("SELECT field,rule,value FROM schema_constraints")] == [
        ("title", "min_length", "3")
    ]
    conn.close()


@pytest.mark.asyncio
async def test_single_file_read_and_background_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = []
    original = Path.read_bytes

    def read(path: Path) -> bytes:
        if path.name == "item.ts":
            reads.append(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    conn = _sync_files(tmp_path, {"item.ts": "export const item=1"})
    assert len(reads) == 1
    owner = threading.get_ident()
    calls = []

    def files(root: Path, key: str) -> set[str]:
        assert threading.get_ident() != owner
        calls.append(key)
        return {"item.ts"}

    monkeypatch.setattr(impact, "files_for_ticket", files)
    facts = impact.MapFacts(conn)
    await asyncio.to_thread(facts.history_loader("T-1"))
    assert facts.touched_files("T-1") == {"r:item.ts"} and calls == ["T-1"]
    conn.close()


def test_many_page_impact_uses_one_walk(tmp_path: Path) -> None:
    conn = _graph(tmp_path / "graph.db", random.Random(7), 4000, 5000, 100)  # noqa: S311 - reproducible test graph
    ids = [r[0] for r in conn.execute("SELECT page_id FROM pages")]
    expected = impact.impact(conn, [d[0] for p in ids for d in impact.dependencies(conn, p)])
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    assert impact.MapFacts(conn).impact_of_pages(ids) == expected
    assert len(statements) < 25
    conn.close()


def test_gateway_prefix_on_handler_must_be_unique(tmp_path: Path) -> None:
    client = (
        "public class DeviceClient {\n  private readonly HttpClient _http;\n"
        '  public Task Get(string id) => _http.GetAsync($"/api/units/{id}");\n}\n'
    )
    api = (
        '[Route("device/api/units")]\npublic class UnitsController : ControllerBase {\n'
        '  [HttpGet("{id}")] public IActionResult Get(string id) => Ok();\n}\n'
    )
    conn = _sync_files(tmp_path, {"Client.cs": client, "Api.cs": api})
    assert ("GET /api/units/:p", "UnitsController.Get") in _edges(conn, "served_by")
    (tmp_path / "repo" / "Other.cs").write_text(
        api.replace("device/", "other/").replace("UnitsController", "OtherController")
    )
    sync.sync(conn, [RepoConfig(id="r", root="repo", role="frontend")], tmp_path, NAMES, full=True)
    assert not _edges(conn, "served_by")
    conn.close()


def test_mapper_nested_ownership_and_export_lookup(tmp_path: Path) -> None:
    parent = RepoConfig(id="r", root="repo", role="backend")
    child = RepoConfig(id="ui", root="repo/ui", role="frontend")
    conn = _sync_files(
        tmp_path,
        {
            "App.js": "import {Icon} from './ui'; import Missing from './missing'; export const App=()=> <Icon/>",
            "ui/index.tsx": "export {default as Icon} from './Icon'; export * from './Loop'",
            "ui/Loop.ts": "export * from './index'",
            "ui/Icon.js": "export default class Icon extends React.PureComponent { render(){return <i/>} }",
            "ui/Empty.ts": "export const item = 42",
            "ui/Helpers.ts": "export const useItem = () => useContext(Item)",
            "ui/A.tsx": "export const Same=()=> <i/>",
            "ui/B.tsx": "export const Same=()=> <b/>",
            "ui/all.ts": "export * from './A'; export * from './B'",
            "ui/Other.js": "import App from '../App'; import Missing from './nope'; export default () => <p/>",
        },
    )
    for repos in ([parent, child], [child, parent]):
        report = sync.sync(conn, repos, tmp_path, full=repos[0] == child)
        assert report.unresolved == 2 and _edge(conn, "App", "Icon", "renders")
        assert conn.execute("SELECT 1 FROM code_nodes WHERE repo_id='ui' AND name='useItem'").fetchone()
        assert not conn.execute("SELECT 1 FROM indexed_files WHERE repo_id='r' AND rel_path LIKE 'ui/%'").fetchone()
        assert any("ui:file.js" in n for n in sync.map_status(conn, repos, tmp_path).notes)
    uid = next(r[0] for r in sync.unresolved_rows(conn) if r[1].startswith("r:"))
    bad = [
        ("unknown:Icon.js", "Icon", "unknown_repo"),
        ("r:ui/Icon.js", "", "wrong_root use ui:Icon.js"),
        ("ui:Empty.ts", "", "no_nodes"),
        ("ui:index.tsx", "Missing", "name_not_found"),
        ("ui:index.tsx", "", "name_required"),
        ("ui:all.ts", "Same", "ambiguous_target"),
        ("r:App.js", "App", "self_reference"),
    ]
    with db.write(conn):
        pairs = [sync.ResolvePair(id=uid, file=f, name=n) for f, n, _ in bad]
        pairs.append(sync.ResolvePair(id=uid, file="ui:index.tsx", name="Icon"))
        assert sync.resolve_pairs(conn, pairs) == (1, [(uid, r) for _, _, r in bad])
    assert sync.sync(conn, [child, parent], tmp_path, full=True).unresolved == 1
    assert _edge(conn, "App", "Icon", "imports")
    with db.write(conn):
        assert sync.resolve_pairs(conn, [pairs[-1]]) == (0, [(uid, "unknown_row")])
    assert sync.sync(conn, [parent], tmp_path).unresolved == 2
    assert _edge(conn, "App", "Icon", "renders")


@pytest.mark.parametrize(
    ("body", "name"),
    [
        ("export default () => <p/>", "default"),
        ("export default function(){return <p/>}", "default"),
        ("export default memo(() => <p/>)", "default"),
        ("export default function Card(){return <p/>}", "Card"),
        ("export default class extends React.Component {render(){return <p/>}}", "default"),
        ("export default class Card extends Component {render(){return <p/>}}", "Card"),
        ("var Card=()=> <p/>; export default Card", "Card"),
    ],
)
def test_default_jsx_targets(tmp_path: Path, body: str, name: str) -> None:
    conn = _sync_files(
        tmp_path,
        {"Card.js": body, "Page.jsx": "import C from './Card';import X from './missing';export const Page=()=> <C/>"},
    )
    assert _edge(conn, "Page", name, "renders")
    uid = sync.unresolved_rows(conn)[0][0]
    with db.write(conn):
        assert sync.resolve_pairs(conn, [sync.ResolvePair(id=uid, file="r:Card.js", name="default")]) == (1, [])
    assert _edge(conn, "Page", name, "imports")


def test_marks_follow_unchanged_sources_until_a_handler_appears(tmp_path: Path) -> None:
    client = 'public class DemoClient { private HttpClient _http; public Task Get() => _http.GetAsync("/outside"); }'
    conn = _sync_files(tmp_path, {"Client.cs": client})
    repos = [RepoConfig(id="r", root="repo", role="frontend")]

    def exclude() -> None:
        with db.write(conn):
            sync.mark_row(conn, sync.unresolved_rows(conn)[0][0], "external_service")

    exclude()
    report = sync.sync(conn, repos, tmp_path, full=True)
    assert report.excluded == 1 and report.unresolved == 0
    (tmp_path / "repo/Client.cs").write_text(client + "\n")
    assert sync.sync(conn, repos, tmp_path).unresolved == 1
    exclude()
    (tmp_path / "repo/Api.cs").write_text(
        '[Route("outside")] public class DemoController: ControllerBase { [HttpGet] public IActionResult Get()=>Ok(); }'
    )
    report = sync.sync(conn, repos, tmp_path)
    assert report.excluded == report.unresolved == 0 and _edges(conn, "served_by")


def test_barrel_uses_row_symbol_and_refuses_ambiguous_wildcards(tmp_path: Path) -> None:
    conn = _sync_files(
        tmp_path,
        {
            "Page.tsx": "import {Tag} from './all'; export const Page = () => <Tag/>",
            "all.ts": "export * from './a'; export * from './b'",
            "a.tsx": "const Chip=()=> <i/>; export {Chip as Tag}",
            "b.tsx": "export const Tag=()=> <b/>",
            "chosen.ts": "export {Tag} from './a'; export {Tag as Other} from './b'",
        },
    )
    (row,) = sync.unresolved_rows(conn)
    assert row[2] == "renders"
    with db.write(conn):
        assert sync.resolve_pairs(conn, [sync.ResolvePair(id=row[0], file="r:chosen.ts")]) == (1, [])
    assert _edges(conn, "renders") == {("Page", "Chip")}
