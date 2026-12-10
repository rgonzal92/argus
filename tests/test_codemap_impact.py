"""The code map against the synthetic twin's parse-only source: every rule family, cross-repo
resolution, impact ranking and its in-process budget, dark features and constraints."""

import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from argus.codemap import graphql, impact, sync
from argus.core.config import RepoConfig, parse_config
from argus.store import db
from conftest import ROOT

TWIN = ROOT / "tests" / "synthetic_twin"
TWIN_SRC = TWIN / "src"
CONFIG = parse_config((TWIN / "config.toml").read_text())
NAMES = CONFIG.codemap.names
REPOS = list(CONFIG.source_repos)


@pytest.fixture(scope="module")
def twin(tmp_path_factory: pytest.TempPathFactory) -> sqlite3.Connection:
    conn = db.connect(tmp_path_factory.mktemp("map") / "store.db")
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
    assert routes == {
        "/",
        "/catalog",
        "/catalog/items/:itemId",
        "/catalog/items/:itemId/settings",
        "/dashboard",
        "/members",
        "/members/:memberId",
    }


@pytest.mark.parametrize(
    ("src", "dst", "kind"),
    [
        ("/catalog/items/:itemId/settings", "SettingsPage", "imports"),  # through lazy()
        ("/catalog", "CatalogPage", "renders"),  # default export wrapped in observer()
        ("/members", "MembersPage", "renders"),  # object routes for useRoutes
        ("/members", "/members/*", "renders"),  # descendant of a splat route
        ("/dashboard", "/", "renders"),  # nested page inside the layout route
        ("CatalogPage", "CatalogStore", "reads_store"),
        ("ItemPage", "CatalogItem", "calls_operation"),  # useQuery(imported gql const)
        ("ItemPage", "ReserveItem", "calls_operation"),  # generated hook
        ("MembersPage", "DELETE /api/members/:p", "calls_operation"),  # REST via an imported function
        ("DELETE /api/members/:p", "MembersController.Delete", "served_by"),  # frontend repo -> services repo
        ("UpdateLoanLimits", "CatalogMutations.UpdateLoanLimitsAsync", "served_by"),  # -> gateway resolver
        ("UpdateLoanLimits", "UpdateLoanLimitsInput", "validates"),  # SDL input type
        ("CatalogMutations.UpdateLoanLimitsAsync", "PUT /api/items/:p/limits", "invokes"),  # typed C# client
        ("PUT /api/items/:p/limits", "ItemsController.UpdateLimits", "served_by"),  # gateway -> services
        ("ItemsController.UpdateLimits", "UpdateLoanLimitsHandler", "invokes"),  # mediator
        ("UpdateLoanLimitsHandler", "UpdateLoanLimitsValidator", "validates"),  # FluentValidation
        ("SettingsPage", "canEditLimits", "guards"),
        ("ItemPage", "RequirePermission:items:reserve", "guards"),
        ("MembersController.Delete", "Authorize:admin", "guards"),
    ],
)
def test_edges_across_files_and_repos(twin: sqlite3.Connection, src: str, dst: str, kind: str) -> None:
    assert _edge(twin, src, dst, kind)


def test_prop_variants_are_recorded(twin: sqlite3.Connection) -> None:
    variants = {
        r[0]
        for r in twin.execute(
            "SELECT e.variant FROM code_edges e JOIN code_nodes d ON d.node_id = e.dst WHERE d.name = 'Button'"
        )
    }
    assert "onClick,testId=save-limits,variant=danger" in variants and "onClick,variant=ghost" in variants


def test_only_the_planted_import_is_unresolved(twin: sqlite3.Connection) -> None:
    rows = twin.execute("SELECT target_text, reason FROM unresolved_edges").fetchall()
    assert [tuple(r) for r in rows] == [("@toolshed/legacy/RetiredWidget", "unknown_alias")]
    edges = twin.execute("SELECT count(*) FROM code_edges").fetchone()[0]
    assert len(rows) / edges < 0.05  # under the mapper threshold


def test_a_backend_validator_change_reaches_the_settings_page(twin: sqlite3.Connection) -> None:
    hits = impact.impact(twin, _ids(twin, "UpdateLoanLimitsValidator"))
    assert [h.route for h in hits] == ["/catalog/items/:itemId/settings"]
    assert hits[0].depth == 7


def test_a_shared_primitive_scores_lower_than_a_specific_component(twin: sqlite3.Connection) -> None:
    shared = impact.impact(twin, _ids(twin, "Button"))
    specific = impact.impact(twin, _ids(twin, "CatalogStore"))
    assert len(shared) == 7 and [h.route for h in specific] == ["/catalog"]
    assert specific[0].score > max(h.score for h in shared)


def test_impact_budget(twin: sqlite3.Connection) -> None:
    """Spec budget 5 ms in-process; best of 20 so parallel tests do not make it flaky."""
    seeds = _ids(twin, "Button") + _ids(twin, "UpdateLoanLimitsValidator")
    runs = []
    for _ in range(20):
        t = time.perf_counter()
        impact.impact(twin, seeds)
        runs.append(time.perf_counter() - t)
    assert min(runs) < 0.005


def test_dark_features_of_the_settings_page(twin: sqlite3.Connection) -> None:
    dark = impact.dark_features(twin, _page(twin, "/catalog/items/:itemId/settings"))
    assert dark["flag"] == ["canEditLimits"]
    assert dark["query_param"] == ["section"]
    assert dark["overlay"] == ["SettingsPage.Drawer"]
    assert "local:toolshed.branch" in dark["storage_key"]  # from the shell layout the page renders in
    assert impact.dark_features(twin, _page(twin, "/dashboard"))["guard"] == ["usePermission:reports:view"]


def test_constraints_reach_from_the_page_to_the_backend_validator(twin: sqlite3.Connection) -> None:
    page = _page(twin, "/catalog/items/:itemId/settings")
    got = {(c.node, c.field, c.rule, c.value) for c in impact.constraints(twin, page)}
    assert ("UpdateLoanLimitsValidator", "MaxLoans", "max", "10") in got
    assert ("UpdateLoanLimitsValidator", "LoanDays", "min", ">0") in got
    assert ("UpdateLoanLimitsInput", "visibility", "enum", "PUBLIC|STAFF") in got
    assert ("SettingsPage", "", "guard_branch", "maxLoans < 0") in got


def test_services_behind_a_page(twin: sqlite3.Connection) -> None:
    assert impact.services(twin, _page(twin, "/members")) == ["toolshed-lending"]
    settings = _page(twin, "/catalog/items/:itemId/settings")
    assert impact.services(twin, settings) == ["toolshed-gateway", "toolshed-lending"]


def test_types_become_enum_constraints(twin: sqlite3.Connection) -> None:
    rows = twin.execute(
        "SELECT n.name, c.value FROM schema_constraints c JOIN code_nodes n USING (node_id)"
        " WHERE n.repo_id = 'web' AND c.rule = 'enum'"
    ).fetchall()
    assert {tuple(r) for r in rows} == {("LoanState", "active|overdue|returned"), ("Visibility", "PUBLIC|STAFF")}


def test_covering_set_keeps_the_riskiest_page_per_variant() -> None:
    hits = [(i, f"/p{i}", 2, "variant=a" if i % 2 else "variant=b", i / 10) for i in range(1, 11)]
    hits.append((99, "/p99", 2, "variant=c", 0.0))
    hits.append((98, "/p98", 2, "variant=d", 0.05))
    kept = impact._covering_set(hits)
    assert [h[1] for h in kept] == ["/p10", "/p9", "/p98"]


# ---------------------------------------------------------------- incremental sync


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_incremental_sync_reparses_only_changed_files(tmp_path: Path) -> None:
    repo = tmp_path / "web"
    shutil.copytree(TWIN_SRC / "web", repo)
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qam", "init", "--allow-empty")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "DEMO-1 add web")
    conn = db.connect(tmp_path / "s.db")
    cfg = [RepoConfig(id="web", root=str(repo), role="frontend")]
    first = sync.sync(conn, cfg, tmp_path, NAMES)
    assert first.parsed == len(sync._walk(repo)) and sync.sync(conn, cfg, tmp_path, NAMES).parsed == 0

    page = repo / "src/dashboard/DashboardPage.tsx"
    page.write_text(page.read_text().replace("'reports:view'", "'reports:read'"))
    (repo / "src/members/http.ts").unlink()
    again = sync.sync(conn, cfg, tmp_path, NAMES)
    assert (again.parsed, again.removed) == (1, 1)
    guards = {r[0] for r in conn.execute("SELECT name FROM code_nodes WHERE kind = 'guard'")}
    assert "usePermission:reports:read" in guards and "usePermission:reports:view" not in guards

    assert impact.files_for_ticket(repo, "DEMO-1") >= {"src/App.tsx"}
    assert impact.files_for_ticket(repo, "DEMO-12") == set()
    assert conn.execute("SELECT max(churn_30d) FROM pages").fetchone()[0] > 0


def test_tsconfig_with_comments_and_trailing_commas(tmp_path: Path) -> None:
    jsonc = '{ // c\n "compilerOptions": { "baseUrl": "src", /* x */ "paths": {"@a/*": ["lib/*"],}, }, }'
    (tmp_path / "tsconfig.json").write_text(jsonc)
    ctx = sync.ts_context(tmp_path, "r", NAMES)
    assert ctx.base_url == "src" and ctx.aliases == (("@a/*", ("lib/*",)),)


# ---------------------------------------------------------------- GraphQL reader


def test_graphql_reader() -> None:
    doc = graphql.parse(
        '"""doc"""\nquery Q($a: [ID!]! = [], $b: In) @live { x: real(a: "}") { ...F } other }\n'
        'fragment F on T { y }\ntype T { y: Int }\ninput In { a: Int! @deprecated(reason: "x") b: E }\n'
        "enum E { ONE TWO }\n{ anonymous }"
    )
    q = doc.operations[0]
    assert (q.name, q.variables, q.root_fields) == ("Q", {"a": "[ID!]!", "b": "In"}, ("real", "other"))
    assert doc.inputs[0].fields == {"a": "Int!", "b": "E"} and doc.enums == {"E": ("ONE", "TWO")}
    assert doc.operations[1].name == "" and len(doc.operations) == 2
