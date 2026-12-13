"""The pw-test rule (spec 9.2): Playwright suites and tests in a tests repo become e2e_test nodes with the routes,
test ids and GraphQL operations they name, 'covers' edges to the route and operation nodes those resolve to, and
codemap.pwtest.e2e_tests_for, the read /argus:explain lists linked tests with."""

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from argus.codemap import impact, pwtest, sync, typescript
from argus.core.allowlists import CLEAN_DIAG_KEYS, RULE_NAMES
from argus.core.config import CodemapNames, RepoConfig, parse_config
from argus.core.enums import MacroOp
from argus.core.models import FRAME_SEP, Locator
from argus.store import db, navigation, route_values
from argus.store.pages import best_route, ensure_page
from conftest import ROOT

TWIN = ROOT / "tests" / "synthetic_twin"
CONFIG = parse_config((TWIN / "config.toml").read_text())

SPEC = """
import { test, expect } from '@playwright/test';

test.beforeEach(async ({ page }) => {
  await page.goto('/home');
});

test.describe('catalog', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/catalog?sort=name');
  });

  test('lists the items', async ({ page }) => {
    await expect(page.getByTestId('catalog-list')).toBeVisible();
  });

  test.describe('an item', () => {
    test.only('reserves it', async ({ page }) => {
      await page.goto(`/catalog/items/${7}`);
      const done = page.waitForResponse((r) => r.request().postDataJSON()?.operationName === 'ReserveItem');
      await page.locator('[data-testid="reserve-btn"]').click();
      await done;
    });

    test.skip('edits its settings', { tag: '@slow' }, async ({ page }) => {
      await page.goto('/catalog/items/7/settings#loans/limits');
      await page.route('**/graphql', (route) => route.fulfill({ json: { query: 'mutation UpdateLoanLimits { x }' } }));
      await mockOperation(page, 'CatalogItem');
    });
  });
});

it('works with it()', async () => {
  await fetch('/dashboard');
});

for (const persona of ['admin', 'readonly']) {
  test(`signs in as ${persona}`, async ({ page }) => {});
}
test(title, async () => {});
test.skip(({ browserName }) => browserName === 'webkit', 'not there');
test.describe.configure({ mode: 'serial' });
test.step('not a test', async () => {});
"""


def _facts() -> dict[str, dict[str, Any]]:
    facts = pwtest.extract(SPEC, "tests/catalog.spec.ts")
    return {n.name: dict(n.attrs, line=n.line, refs=n.refs) for n in facts.nodes if n.kind == "e2e_test"}


def test_suites_and_tests_become_nodes_named_by_their_title_path() -> None:
    nodes = _facts()
    assert set(nodes) == {
        "catalog",
        "catalog › lists the items",
        "catalog › an item",
        "catalog › an item › reserves it",
        "catalog › an item › edits its settings",
        "works with it()",
    }
    assert nodes["catalog › lists the items"]["line"] == 13
    assert nodes["catalog"].get("suite") is True and "suite" not in nodes["catalog › lists the items"]


def test_each_test_keeps_what_it_and_its_suites_name() -> None:
    nodes = _facts()
    listed = nodes["catalog › lists the items"]
    assert listed["routes"] == ["/catalog", "/home"]  # its suite's and the file's beforeEach
    assert listed["test_ids"] == ["catalog-list"] and listed["operations"] == []
    reserves = nodes["catalog › an item › reserves it"]
    assert reserves["routes"] == ["/catalog", "/catalog/items/:p", "/home"]
    assert reserves["test_ids"] == ["reserve-btn"] and reserves["operations"] == ["ReserveItem"]
    edits = nodes["catalog › an item › edits its settings"]
    assert edits["routes"] == ["/catalog", "/catalog/items/7/settings", "/home"]
    assert edits["operations"] == ["UpdateLoanLimits"]
    assert ("covers", "?op:CatalogItem", "") in edits["refs"]  # a name that may be a known operation
    assert "reserve-btn" not in edits["test_ids"]  # a sibling test's names stay with it
    suite = nodes["catalog › an item"]  # a suite names everything inside it
    assert suite["test_ids"] == ["reserve-btn"] and suite["operations"] == ["ReserveItem", "UpdateLoanLimits"]
    assert nodes["works with it()"]["routes"] == ["/dashboard", "/home"]


def test_refs_point_at_routes_and_operations() -> None:
    refs = _facts()["catalog › an item › reserves it"]["refs"]
    assert ("covers", "?url:/catalog/items/:p", "") in refs and ("covers", "?op:ReserveItem", "") in refs


def test_rule_counts_tests_extracted_and_dynamic_titles() -> None:
    counts = pwtest.extract(SPEC, "tests/catalog.spec.ts").counts
    assert counts == {"rule.pw-test.matches": 6, "rule.pw-test.missed": 2}  # `signs in as ${persona}`, title
    assert set(counts) <= CLEAN_DIAG_KEYS
    assert "pw-test" in RULE_NAMES
    assert {"rule.pw-test.matches", "rule.pw-test.missed"} <= CLEAN_DIAG_KEYS


def test_a_dynamic_suite_title_is_missed_and_its_tests_keep_the_rest_of_the_path() -> None:
    src = "test.describe(name, () => { test.describe('inner', () => { test('t', () => {}); }); });\n"
    facts = pwtest.extract(src, "a.spec.ts")
    assert [n.name for n in facts.nodes] == ["inner", "inner › t"]
    assert facts.counts == {"rule.pw-test.matches": 2, "rule.pw-test.missed": 1}


@pytest.mark.parametrize(
    ("path", "best"),
    [
        ("/catalog", "/catalog"),
        ("/catalog/items/7", "/catalog/items/:itemId"),
        ("/catalog/items/:p", "/catalog/items/:itemId"),
        ("/catalog/items/new", "/catalog/items/new"),
        ("/catalog/items/7/settings", "/catalog/items/:itemId/settings"),
        ("/", "/"),
        ("/members/3/extra", None),
        ("/api/members", None),
    ],
)
def test_best_route(path: str, best: str | None) -> None:
    patterns = ["/", "/catalog", "/catalog/items/:itemId", "/catalog/items/new", "/catalog/items/:itemId/settings"]
    assert best_route(path, [*patterns, "/members/*"]) == best


def test_spec_files_only() -> None:
    assert pwtest.is_spec("e2e/catalog.spec.ts") and pwtest.is_spec("x.test.ts")
    assert not pwtest.is_spec("e2e/helpers.ts") and not pwtest.is_spec("Page.spec.tsx")


# ---------------------------------------------------------------- through map sync

WEB = """
export const routes = [
  { path: '/catalog', element: <Catalog /> },
  { path: '/catalog/items/:itemId', element: <Item /> },
];
createBrowserRouter(routes);
function Catalog() { return <p />; }
function Item() { return <p />; }
const Q = gql`query ReserveItem { a }`;
"""


def _sync(tmp_path: Path) -> sqlite3.Connection:
    files = {"web/src/App.tsx": WEB, "e2e/tests/catalog.spec.ts": SPEC, "e2e/tests/helpers.ts": "export const x = 1;\n"}
    files["web/src/catalog.spec.ts"] = "test('a frontend unit test', () => {});\n"
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    conn = db.connect(tmp_path / "argus.db")
    repos = [RepoConfig(id="web", root="web", role="frontend"), RepoConfig(id="e2e", root="e2e", role="tests")]
    sync.sync(conn, repos, tmp_path, CodemapNames())
    return conn


def _covers(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    sql = (
        "SELECT s.name, d.name FROM code_edges e JOIN code_nodes s ON s.node_id = e.src"
        " JOIN code_nodes d ON d.node_id = e.dst WHERE e.kind = 'covers'"
    )
    return {(r[0], r[1]) for r in conn.execute(sql)}


def test_sync_links_tests_to_routes_and_operations(tmp_path: Path) -> None:
    conn = _sync(tmp_path)
    tests = {r[0]: r[1] for r in conn.execute("SELECT name, repo_id FROM code_nodes WHERE kind = 'e2e_test'")}
    assert set(tests) == set(_facts()) and set(tests.values()) == {"e2e"}  # not the frontend's own spec file
    covers = _covers(conn)
    assert ("catalog › lists the items", "/catalog") in covers
    assert ("catalog › an item › reserves it", "/catalog/items/:itemId") in covers
    assert ("catalog › an item › reserves it", "ReserveItem") in covers
    assert not {d for _, d in covers} - {"/catalog", "/catalog/items/:itemId", "ReserveItem"}
    assert conn.execute("SELECT count(*) FROM unresolved_edges").fetchone()[0] == 0  # unmatched refs are dropped
    attrs = json.loads(
        conn.execute("SELECT attrs FROM code_nodes WHERE name = 'catalog › lists the items'").fetchone()[0]
    )
    assert attrs["test_ids"] == ["catalog-list"]
    counts = sync.rule_counts(conn)
    assert (counts["rule.pw-test.matches"], counts["rule.pw-test.missed"]) == (6, 2)


def test_a_repo_whose_role_changes_is_read_again(tmp_path: Path) -> None:
    conn = _sync(tmp_path)
    count = "SELECT count(*) FROM code_nodes WHERE kind = 'e2e_test'"
    repos = [RepoConfig(id="web", root="web", role="frontend"), RepoConfig(id="e2e", root="e2e", role="other")]
    assert sync.sync(conn, repos, tmp_path, CodemapNames()).parsed == 2  # the e2e repo's two files
    assert conn.execute(count).fetchone()[0] == 0
    repos[1] = RepoConfig(id="e2e", root="e2e", role="tests")
    sync.sync(conn, repos, tmp_path, CodemapNames())
    assert conn.execute(count).fetchone()[0] == len(_facts())


def test_changed_root_reindexes_unchanged_files(tmp_path: Path) -> None:
    conn = _sync(tmp_path)
    (tmp_path / "e2e").rename(tmp_path / "other")
    repos = [RepoConfig(id="web", root="web", role="frontend"), RepoConfig(id="e2e", root="other", role="tests")]
    assert sync.sync(conn, repos, tmp_path, CodemapNames()).parsed == 2


def test_e2e_tests_for_pages_operations_and_test_ids(tmp_path: Path) -> None:
    conn = _sync(tmp_path)
    item = conn.execute("SELECT page_id FROM pages WHERE route_pattern = '/catalog/items/:itemId'").fetchone()[0]
    op = conn.execute("SELECT node_id FROM code_nodes WHERE kind = 'operation' AND name = 'ReserveItem'").fetchone()[0]
    reserves = ("catalog › an item › reserves it", "e2e", "tests/catalog.spec.ts", 18)
    assert pwtest.e2e_tests_for(conn, page_ids=[item]) == [reserves]  # suites are left out: titles carry them
    assert pwtest.e2e_tests_for(conn, operation_ids=[op]) == [reserves]
    assert pwtest.e2e_tests_for(conn, test_ids=["catalog-list", "nope"]) == [
        ("catalog › lists the items", "e2e", "tests/catalog.spec.ts", 13)
    ]
    with db.write(conn):
        section = ensure_page(conn, "/catalog/items/:itemId#loans/limits")
    assert pwtest.e2e_tests_for(conn, page_ids=[section]) == [reserves]  # a Section is covered on its host route
    assert pwtest.e2e_tests_for(conn) == [] and pwtest.e2e_tests_for(conn, page_ids=[9999]) == []
    both = pwtest.e2e_tests_for(conn, page_ids=[item], test_ids=["catalog-list"])
    assert [t[0] for t in both] == ["catalog › lists the items", "catalog › an item › reserves it"]


def test_code_search_leaves_e2e_tests_out(tmp_path: Path) -> None:
    """A test title reads like ticket text but reaches no page: in search it would only crowd real code out."""
    conn = _sync(tmp_path)
    found = [n for n, _ in impact.search_nodes(conn, "catalog lists the items reserves it")]
    kinds = {conn.execute("SELECT kind FROM code_nodes WHERE node_id = ?", (n,)).fetchone()[0] for n in found}
    assert found and "e2e_test" not in kinds


# ---------------------------------------------------------------- page objects a spec imports

POM_FILES = {
    "web/src/App.tsx": "export const routes = [\n  { path: '/catalog', element: <Catalog /> },\n"
    "  { path: '/dashboard', element: <Catalog /> },\n];\ncreateBrowserRouter(routes);\n"
    "function Catalog() { return <p />; }\n"
    "const D = gql`query DashboardStats { a }`;\n",
    "e2e/tests/shop.spec.ts": "import { test } from '@playwright/test';\nimport { CatalogPage } from '../pom';\n\n"
    "test('opens the catalog', async ({ page }) => {\n  await new CatalogPage(page).open();\n});\n"
    "test('another test in the file', async () => {});\n",
    "e2e/pom/index.ts": "export * from './CatalogPage';\n",  # a barrel: one hop
    "e2e/pom/CatalogPage.ts": "import { nav } from './helpers/nav';\n"
    "export class CatalogPage {\n  constructor(private page: Page) {}\n"
    "  async open() { await this.page.goto('/catalog'); await this.page.getByTestId('catalog-grid').click(); }\n"
    "  async reserve() { await fetch('/api/reserve'); }\n}\n",
    "e2e/pom/helpers/nav.ts": "import { CatalogPage } from '../CatalogPage';\nimport { far } from './far';\n"
    "export const nav = { home: '/dashboard', stats: 'query DashboardStats { a }' };\n"
    "export const menu = '[data-testid=\"nav-menu\"]';\n",
    "e2e/pom/helpers/far.ts": "export const far = '[data-testid=\"far-id\"]';\n",  # a fourth hop: too far
}


def _sync_poms(tmp_path: Path, files: dict[str, str]) -> sqlite3.Connection:
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    conn = db.connect(tmp_path / "argus.db")
    repos = [RepoConfig(id="web", root="web", role="frontend"), RepoConfig(id="e2e", root="e2e", role="tests")]
    sync.sync(conn, repos, tmp_path, CodemapNames())
    return conn


def _titles(conn: sqlite3.Connection, **kw: Any) -> list[str]:
    return [t[0] for t in pwtest.e2e_tests_for(conn, **kw)]


def test_a_spec_inherits_what_the_page_objects_it_imports_name(tmp_path: Path) -> None:
    conn = _sync_poms(tmp_path, POM_FILES)
    both = ["opens the catalog", "another test in the file"]  # page objects count per spec file
    assert _titles(conn, test_ids=["catalog-grid"]) == both  # through the barrel
    assert _titles(conn, test_ids=["nav-menu"]) == both  # three hops, past a cycle back to CatalogPage
    assert _titles(conn, test_ids=["far-id"]) == []
    covers = _covers(conn)
    assert {("opens the catalog", "/catalog"), ("opens the catalog", "/dashboard")} <= covers
    assert ("opens the catalog", "DashboardStats") in covers
    catalog = conn.execute("SELECT page_id FROM pages WHERE route_pattern = '/catalog'").fetchone()[0]
    assert _titles(conn, page_ids=[catalog]) == both
    clients = conn.execute("SELECT name, rel_path FROM code_nodes WHERE kind = 'api_client'").fetchall()
    assert [tuple(r) for r in clients] == [("GET /api/reserve", "pom/CatalogPage.ts")]  # still read as TypeScript
    assert conn.execute("SELECT count(*) FROM unresolved_edges").fetchone()[0] == 0


def test_a_changed_page_object_updates_the_specs_that_import_it(tmp_path: Path) -> None:
    conn = _sync_poms(tmp_path, POM_FILES)
    page = tmp_path / "e2e/pom/CatalogPage.ts"
    page.write_text(page.read_text().replace("catalog-grid", "catalog-tiles"))
    repos = [RepoConfig(id="web", root="web", role="frontend"), RepoConfig(id="e2e", root="e2e", role="tests")]
    assert sync.sync(conn, repos, tmp_path, CodemapNames()).parsed == 1  # the spec is not parsed again
    assert _titles(conn, test_ids=["catalog-grid"]) == []
    assert len(_titles(conn, test_ids=["catalog-tiles"])) == 2
    (tmp_path / "e2e/pom/index.ts").write_text("export const nothing = 1;\n")  # the spec reaches no page object
    sync.sync(conn, repos, tmp_path, CodemapNames())
    assert _titles(conn, test_ids=["catalog-tiles", "nav-menu"]) == []
    stored = [
        json.loads(r[0]).get("pom_test_ids")
        for r in conn.execute("SELECT attrs FROM code_nodes WHERE kind = 'e2e_test'")
    ]
    assert stored and all(not ids for ids in stored)


# ---------------------------------------------------------------- the twin's e2e repo


@pytest.fixture(scope="module")
def twin(tmp_path_factory: pytest.TempPathFactory) -> sqlite3.Connection:
    conn = db.connect(tmp_path_factory.mktemp("pw") / "argus.db")
    sync.sync(conn, CONFIG.source_repos, TWIN, CONFIG.codemap.names)
    return conn


def test_the_twin_declares_a_tests_repo() -> None:
    assert [(r.id, r.role) for r in CONFIG.source_repos if r.role == "tests"] == [("e2e", "tests")]


def test_twin_tests_cover_its_routes_and_operations(twin: sqlite3.Connection) -> None:
    covered = {d for _, d in _covers(twin)}
    assert {"/devices/units", "/devices/units/:unitId/:tabId", "/zone-reports"} <= covered
    assert {"/config-tool/transfer", "CreateUnitCheck", "UpdateUnitSettings", "ZoneReportStats"} <= covered
    settings = twin.execute("SELECT page_id FROM pages WHERE route_pattern = '/devices/units/:unitId/:tabId'")
    titles = [t[0] for t in pwtest.e2e_tests_for(twin, page_ids=[settings.fetchone()[0]])]
    assert "unit settings › airflow section › saves the airflow limit" in titles
    by_id = pwtest.e2e_tests_for(twin, test_ids=["ConfirmCheckDialog-confirm-button"])
    assert [t[0] for t in by_id] == ["units › schedules a check from a unit page"]
    counts = sync.rule_counts(twin)
    assert counts["rule.pw-test.matches"] > 0 and counts["rule.pw-test.missed"] == 1  # one title built in a loop


@pytest.mark.parametrize(
    ("value", "hit"), [("DashboardPage", True), ("ÉtéPage", False), ("PageéX", True), ("Page", False)]
)
def test_candidate_names(value: str, hit: bool) -> None:
    assert bool(pwtest._CANDIDATE.fullmatch(value)) is hit


def test_candidate_is_linear_on_adversarial_input() -> None:
    start = time.perf_counter()
    assert not pwtest._CANDIDATE.fullmatch("Aa" + "A" * 20_000 + "!")
    assert time.perf_counter() - start < 1


def test_inherit_page_objects_walks_three_hops_handles_cycles_and_persists_pom_test_ids(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "argus.db")
    with db.write(conn):
        conn.execute("INSERT INTO repos(repo_id, root, role) VALUES ('e2e', 'e2e', 'tests')")
        conn.execute(
            "INSERT INTO indexed_files(repo_id, rel_path, blake3_hash, lang, last_synced_ms)"
            " VALUES ('e2e', 'tests/shop.spec.ts', 'h', 'ts', 1)"
        )
        nid = conn.execute(
            "INSERT INTO code_nodes(repo_id, rel_path, kind, name, terms, line, attrs)"
            " VALUES ('e2e', 'tests/shop.spec.ts', 'e2e_test', 'opens', 'opens', 1, '{}')"
        ).lastrowid
        assert nid is not None
        modules: dict[tuple[str, str], dict[str, Any]] = {
            ("e2e", "tests/shop.spec.ts"): {"imports": ["./barrel"]},
            ("e2e", "pom/index.ts"): {"imports": ["./Page"]},
            ("e2e", "pom/Page.ts"): {
                "imports": ["./nav"],
                "pw_refs": {"routes": ["/catalog"], "test_ids": ["grid"]},
            },
            ("e2e", "pom/nav.ts"): {
                "imports": ["./Page", "./far"],
                "pw_refs": {"operations": ["DashboardStats"], "test_ids": ["menu"]},
            },
            ("e2e", "pom/far.ts"): {"pw_refs": {"test_ids": ["too-far"]}},
        }
        edges = {
            ("tests/shop.spec.ts", "./barrel"): "pom/index.ts",
            ("pom/index.ts", "./Page"): "pom/Page.ts",
            ("pom/Page.ts", "./nav"): "pom/nav.ts",
            ("pom/nav.ts", "./Page"): "pom/Page.ts",
            ("pom/nav.ts", "./far"): "pom/far.ts",
        }
        inherited = pwtest.inherit_page_objects(
            conn,
            [(nid, "e2e", "tests/shop.spec.ts", {})],
            modules,
            lambda r, f, s: (r, edges[f, s]) if (f, s) in edges else None,
        )
        assert inherited == {nid: [("covers", "?url:/catalog", ""), ("covers", "?op:DashboardStats", "")]}
        attrs = json.loads(conn.execute("SELECT attrs FROM code_nodes WHERE node_id = ?", (nid,)).fetchone()[0])
        assert attrs["pom_test_ids"] == ["grid", "menu"]
        # Dropping the import clears stale pom_test_ids on the next resolve.
        pwtest.inherit_page_objects(conn, [(nid, "e2e", "tests/shop.spec.ts", attrs)], {}, lambda *_: None)
        cleared = json.loads(conn.execute("SELECT attrs FROM code_nodes WHERE node_id = ?", (nid,)).fetchone()[0])
        assert cleared["pom_test_ids"] == []
    conn.close()


def test_sync_parses_tests_repo_page_object_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    real_parse = typescript.parse

    def counted(text: str, rel_path: str) -> Any:
        nonlocal calls
        calls += 1
        return real_parse(text, rel_path)

    monkeypatch.setattr(typescript, "parse", counted)
    pom = tmp_path / "CatalogPage.ts"
    pom.write_text("export class CatalogPage { open() { return '/catalog'; } }\n")
    task = sync._Task(
        repo_id="e2e",
        rel="pom/CatalogPage.ts",
        path=str(pom),
        ts=typescript.TsContext(repo_id="e2e", root=str(tmp_path)),
        tests=True,
    )
    parsed = sync._parse(task)
    assert parsed is not None
    facts = parsed[4]
    assert calls == 1 and facts.pw_refs == {"routes": ["/catalog"]}


@pytest.mark.parametrize(
    ("expr", "anchors"),
    [
        ("getByTestId('save')", {"frame_chain": "", "test_id": "save"}),
        (
            'getByRole("button", { exact: true, name: "Save" })',
            {"frame_chain": "", "aria_role": "button", "aria_name": "Save"},
        ),
        (
            "frameLocator('#a').locator('iframe.b').contentFrame().locator('.x > y')",
            {"frame_chain": f"#a{FRAME_SEP}iframe.b", "stable_selector": ".x > y"},
        ),
        ("getByRole('tab')", {"frame_chain": "", "aria_role": "tab"}),
        ("frameLocator('#a').getByText('Saved')", {"frame_chain": "#a", "stable_selector": "text=Saved"}),
        ("getByTestId('a').nth(1)", None),
        ("getByLabel('Name')", None),
    ],
)
def test_parse_locator(expr: str, anchors: dict[str, str] | None) -> None:
    assert pwtest.parse_locator(expr) == anchors


def test_harvest_reads_the_twins_page_object_and_spec() -> None:
    pom = (TWIN / "e2e" / "pom" / "UnitsListPage.ts").read_text()
    got = pwtest.harvest(typescript.parse(pom, "pom/UnitsListPage.ts"), pom)
    assert got["opens"] == ["/devices/units"] and got["paths"] == ["/devices/units"]
    assert {"frame_chain": "#module-main", "test_id": "SearchField-search-input"} in got["locators"]
    assert all(loc["frame_chain"] == "#module-main" for loc in got["locators"]) and len(got["locators"]) == 3
    spec = (TWIN / "e2e" / "tests" / "unit-settings.spec.ts").read_text()
    got = pwtest.harvest(typescript.parse(spec, "tests/unit-settings.spec.ts"), spec)
    assert got["opens"] == ["/devices/units/:p/settings"] and got["paths"] == ["/devices/units/TEST-UNIT-01/settings"]
    named = {"frame_chain": "#module-main", "aria_role": "spinbutton", "aria_name": "Airflow limit"}
    assert named in got["locators"] and not any(loc.get("aria_role") == "alert" for loc in got["locators"])


def test_harvest_skips_what_is_no_anchor_alone() -> None:
    text = (
        "const row = page.getByTestId('row').nth(1);\n"
        "page.getByLabel('Name'); page.getByText('Saved'); other.getByTestId('x');\n"
        'page.locator(`[data-id="${id}"]`); page.goto(`/items/${id}`);\n'
    )
    assert pwtest.harvest(typescript.parse(text, "a.ts"), text) == {
        "opens": ["/items/:p"],
        "locators": [{"frame_chain": "", "stable_selector": "text=Saved"}],
    }


def test_sync_seeds_unconfirmed_locators_and_spec_route_values(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "argus.db")
    sync.sync(conn, CONFIG.source_repos, TWIN, CONFIG.codemap.names)
    page = ensure_page(conn, "/devices/units")
    locs = navigation.locators_for_page(conn, page)
    assert "SearchField-search-input" in [loc.intent for loc in locs]
    assert all(loc.frame_chain == "#module-main" for loc in locs) and not navigation.has_navigation(conn, page)
    path, source, _ = route_values.learned(conn)["/devices/units/:unitId/:tabId"]
    assert path.startswith("/devices/units/TEST-UNIT-01/") and source == "spec"
    tab = ensure_page(conn, "/devices/units/:unitId/:tabId")
    assert "spinbutton Airflow limit" in [loc.intent for loc in navigation.locators_for_page(conn, tab)]
    with db.write(conn):  # a confirmed row is never replaced by a seed
        navigation.save_locator(conn, Locator(page_id=page, intent="SearchField-search-input", test_id="mine"), "b1")
        pwtest.seed(conn)
    assert navigation.get_locator(conn, page, "SearchField-search-input") == Locator(
        page_id=page, intent="SearchField-search-input", test_id="mine"
    )
    assert navigation.has_navigation(conn, page)
    conn.close()


NAV_SPEC = (
    "const ITEM = 'item-7';\n"
    "test('history', async ({ page }) => {\n"
    "  await page.goto(`/items/${ITEM}/overview`);\n"
    "  await page.getByRole('tab', { name: 'History' }).click();\n"
    "  await expect(page).toHaveURL('/items/item-7/history');\n"
    "});\n"
    "test('edits first', async ({ page }) => {\n"
    "  await page.goto('/items');\n  await page.getByTestId('name').fill('x');\n"
    "  await page.getByRole('link', { name: 'Item' }).click();\n"
    "  await expect(page).toHaveURL('/items/item-7/overview');\n"
    "});\n"
    "test('a button', async ({ page }) => {\n"
    "  await page.goto('/items');\n  await page.getByRole('button', { name: 'Open' }).click();\n"
    "  await expect(page).toHaveURL('/items/item-7/overview');\n"
    "});\n"
)


def test_harvest_keeps_a_goto_one_navigation_click_and_the_url_it_reached() -> None:
    got = pwtest.harvest(typescript.parse(NAV_SPEC, "t.spec.ts"), NAV_SPEC)
    tab = {"frame_chain": "", "aria_role": "tab", "aria_name": "History"}
    # a fill, or a button (which may write), drops the chain: only the first test is a macro
    assert got["macros"] == [{"from": "/items/item-7/overview", "click": tab, "to": "/items/item-7/history"}]


def test_a_spec_macro_is_seeded_unverified_and_never_over_one_argus_has(conn: sqlite3.Connection) -> None:
    start, end = ensure_page(conn, "/items/:id/overview"), ensure_page(conn, "/items/:id/history")
    got = pwtest.harvest(typescript.parse(NAV_SPEC, "t.spec.ts"), NAV_SPEC)
    conn.execute("INSERT INTO repos(repo_id, root, role) VALUES ('t', 't', 'tests')")
    conn.execute(
        "INSERT INTO indexed_files(repo_id, rel_path, blake3_hash, lang, last_synced_ms, module)"
        " VALUES ('t', 't.spec.ts', 'h', 'ts', 1, ?)",
        (json.dumps({"pw_seed": got}),),
    )
    with db.write(conn):
        pwtest.seed(conn)
    macro = navigation.macro_for_page(conn, end)
    assert macro is not None and [(s.op, s.target) for s in macro.steps] == [
        (MacroOp.GOTO, "/items/item-7/overview"),
        (MacroOp.CLICK, "tab History"),
    ]
    assert navigation.get_locator(conn, start, "tab History") is not None  # the click resolves on the start page
    assert not navigation.has_navigation(conn, end)  # unverified: the budget does not skip the page for it
    with db.write(conn):
        conn.execute("UPDATE nav_macros SET verified_build = 'b1'")
        pwtest.seed(conn)  # a second sync leaves the replayed macro alone
    assert navigation.has_navigation(conn, end)
    assert [tuple(r) for r in conn.execute("SELECT verified_build FROM nav_macros")] == [("b1",)]
