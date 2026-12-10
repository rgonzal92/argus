import shutil
import sqlite3
from pathlib import Path

import pytest

from argus.core.models import FRAME_SEP
from argus.store import bugs, db, navigation, pages
from argus.store.migrate_v1 import migrate, parse_locator
from argus.store.pages import ensure_page

# The four v1 tables the importer reads, in v1's own shapes (columns argus ignores included).
V1_SCHEMA = """
CREATE TABLE bugs(hash TEXT PRIMARY KEY, page TEXT, title TEXT, severity TEXT, classification TEXT,
  status TEXT DEFAULT 'OPEN', draft_path TEXT, first_seen TEXT, last_seen TEXT, seen_count INTEGER DEFAULT 1,
  last_run TEXT, symptom TEXT, jira_key TEXT, fixed_ts TEXT, heuristic TEXT, endpoint TEXT, pattern TEXT,
  ticket TEXT, first_build TEXT, last_build TEXT, fixed_build TEXT, regressed_count INTEGER DEFAULT 0,
  regressed_by TEXT, filed_runs TEXT);
CREATE TABLE sightings(run_id TEXT, src TEXT, hash TEXT, page TEXT, build TEXT, PRIMARY KEY(run_id, src, hash));
CREATE TABLE locators(page TEXT, name TEXT, locator TEXT, build TEXT, last_verified TEXT, stale INTEGER DEFAULT 0,
  top INTEGER DEFAULT 0, PRIMARY KEY(page, name));
CREATE TABLE questions(id INTEGER PRIMARY KEY, page TEXT NOT NULL, ticket TEXT, text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', answer TEXT, first_seen TEXT, last_seen TEXT, scope TEXT);
"""


@pytest.fixture
def v1(tmp_path: Path) -> Path:
    path = tmp_path / "v1.db"
    c = sqlite3.connect(path)
    c.executescript(V1_SCHEMA)
    c.executemany(
        "INSERT INTO bugs(hash, page, title, severity, classification, status, first_seen, last_seen, symptom,"
        " jira_key, endpoint, first_build, last_build, fixed_build, regressed_count)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "h1",
                "/items/42",
                "Save fails",
                "HIGH",
                "CONFIRMED",
                "OPEN",
                "2026-03-01T10:00:00Z",
                "2026-04-01T10:00:00+00:00",
                "500 on save",
                None,
                "POST /graphql",
                "b1",
                "b3",
                None,
                0,
            ),
            (
                "h2",
                "/dashboard",
                "NaN badge",
                "MEDIUM",
                "SUSPECTED",
                "OPEN",
                "2026-03-02 09:00:00",
                None,
                None,
                None,
                None,
                "b1",
                "b1",
                None,
                0,
            ),
            (
                "h3",
                "/members",
                "RBAC bypass",
                "CRITICAL",
                "CONFIRMED",
                "FILED",
                "2026-03-03T00:00:00",
                None,
                "x",
                "DEMO-12",
                None,
                "b2",
                "b4",
                None,
                0,
            ),
            (
                "h4",
                "/items/7",
                "Overflow",
                "weird",
                "CONFIRMED",
                "WONTFIX",
                None,
                None,
                "x",
                None,
                None,
                None,
                None,
                "b5",
                2,
            ),
        ],
    )
    c.executemany(
        "INSERT INTO sightings VALUES (?,?,?,?,?)",
        [
            ("r1", "explorer", "h1", "/items/42", "b1"),
            ("r1", "prepass", "h1", "/items/42", "b1"),
            ("r2", "explorer", "h1", "/items/42", "b3"),
            ("r9", "x", "unknown-hash", "/", "b1"),
        ],
    )
    c.executemany(
        "INSERT INTO locators(page, name, locator, build, last_verified, stale) VALUES (?,?,?,?,?,?)",
        [
            ("/items/42", "save button", "getByTestId('save')", "b3", "2026-04-01T10:00:00Z", 0),
            ("/items/42", "tab", "locator('#app').contentFrame().getByRole('tab', { name: \"Loans\" })", "b3", None, 0),
            ("/items/42", "text", "getByText('Hello')", "b3", None, 0),
            ("/items/42", "old", "getByTestId('old')", "b1", None, 1),
        ],
    )
    c.executemany(
        "INSERT INTO questions(page, ticket, text, status, answer, first_seen, last_seen, scope)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [
            (
                "/items/42",
                "DEMO-1",
                "Is the limit inclusive?",
                "resolved",
                "Yes",
                "2026-03-01T00:00:00Z",
                "2026-03-02T00:00:00Z",
                None,
            ),
            ("/items/42", "DEMO-1", "Open question", "open", None, None, None, None),
            ("/items/42", None, "Per tenant?", "resolved", "Only branch B", None, None, "branch-b"),
        ],
    )
    c.commit()
    c.close()
    return path


def test_import_counts_and_is_idempotent(conn: sqlite3.Connection, v1: Path) -> None:
    before = v1.read_bytes()
    report = migrate(conn, v1)
    assert (report.bugs, report.sightings, report.locators, report.locators_skipped, report.decisions) == (
        4,
        2,
        2,
        1,
        2,
    )
    assert report.values_remapped == 2  # the unknown status and the unknown severity
    again = migrate(conn, v1)
    assert (again.bugs, again.sightings, again.locators, again.decisions) == (0, 0, 0, 0)
    assert v1.read_bytes() == before


def test_imported_bug_fields(conn: sqlite3.Connection, v1: Path) -> None:
    migrate(conn, v1)
    rows = {
        r["fingerprint"]: r
        for r in conn.execute("SELECT b.*, p.route_pattern FROM bugs b JOIN pages p USING (page_id)")
    }
    h1, h2, h3, h4 = (rows[f"v1:h{i}"] for i in range(1, 5))
    assert (h1["status"], h1["strikes"], h1["route_pattern"], h1["first_build"], h1["last_build"]) == (
        "CONFIRMED",
        2,
        "/items/:id",
        "b1",
        "b3",
    )
    assert h1["first_seen_ms"] == 1772359200000 and h1["last_seen_ms"] == 1775037600000
    assert (h2["status"], h2["strikes"], h2["symptom"]) == ("SUSPECTED", 1, "")
    assert (h3["status"], h3["jira_key"]) == ("FILED", "DEMO-12")
    assert (h4["status"], h4["severity"], h4["fixed_build"], h4["regressed_count"]) == ("CONFIRMED", "MEDIUM", "b5", 2)
    assert h1["minhash"] is not None


def test_imported_locators_and_decisions(conn: sqlite3.Connection, v1: Path) -> None:
    migrate(conn, v1)
    pid = ensure_page(conn, "/items/:id")
    tab = navigation.get_locator(conn, pid, "tab")
    assert tab is not None and (tab.frame_chain, tab.aria_role, tab.aria_name) == ("#app", "tab", "Loans")
    assert navigation.get_locator(conn, pid, "old") is None
    rows = conn.execute("SELECT question, answer, tenant, ticket_key FROM decisions ORDER BY question").fetchall()
    assert [tuple(r) for r in rows] == [
        ("Is the limit inclusive?", "Yes", None, "DEMO-1"),
        ("Per tenant?", "Only branch B", "branch-b", None),
    ]


def test_imports_land_on_the_code_maps_page_for_the_path(conn: sqlite3.Connection, v1: Path) -> None:
    with db.write(conn):
        mapped = ensure_page(conn, "/items/:itemId")  # the code map's name for /items/42
    migrate(conn, v1)
    on = {
        r[0]: r[1]
        for r in conn.execute("SELECT b.fingerprint, p.route_pattern FROM bugs b JOIN pages p USING (page_id)")
    }
    assert (on["v1:h1"], on["v1:h4"], on["v1:h2"]) == ("/items/:itemId", "/items/:itemId", "/dashboard")
    assert navigation.get_locator(conn, mapped, "save button") is not None
    assert {r[0] for r in conn.execute("SELECT page_id FROM decisions")} == {mapped}
    assert pages.page_id(conn, "/items/:id") is None  # no orphan page beside the mapped one


def test_rerun_after_a_rebind_imports_nothing(conn: sqlite3.Connection, v1: Path) -> None:
    migrate(conn, v1)
    with db.write(conn):
        bugs.rebind_fingerprint(conn, _bug_id(conn, "v1:h1"), "f" * 64)
    assert migrate(conn, v1).bugs == 0
    assert conn.execute("SELECT count(*) FROM bugs").fetchone()[0] == 4


def test_out_of_order_sightings_keep_the_v1_last_build(conn: sqlite3.Connection, v1: Path) -> None:
    c = sqlite3.connect(v1)
    c.execute("INSERT INTO sightings VALUES ('r3', 'explorer', 'h1', '/items/42', 'b2')")  # read after b3
    c.commit()
    c.close()
    migrate(conn, v1)
    row = conn.execute("SELECT last_build, last_seen_ms FROM bugs WHERE fingerprint = 'v1:h1'").fetchone()
    assert tuple(row) == ("b3", 1775037600000)


def test_a_hash_sign_in_the_v1_path_still_opens_it_read_only(conn: sqlite3.Connection, v1: Path) -> None:
    odd = v1.parent / "v1#copy.db"
    shutil.copyfile(v1, odd)
    assert migrate(conn, odd).bugs == 4
    assert not (v1.parent / "v1").exists()  # the URI was not cut at '#' into a new, empty database


def _bug_id(conn: sqlite3.Connection, fingerprint: str) -> str:
    bug_id = bugs.find_by_fingerprint(conn, fingerprint)
    assert bug_id is not None
    return bug_id


def test_missing_v1_tables_are_skipped(conn: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    assert migrate(conn, path).bugs == 0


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
        ("getByTestId('a').nth(1)", None),
        ("getByLabel('Name')", None),
    ],
)
def test_parse_locator(expr: str, anchors: dict[str, str] | None) -> None:
    assert parse_locator(expr) == anchors
