"""codemap/discover.py: repos, [codemap.names] and [deny] candidates read off local source, and `admin setup
--discover`, which writes them to .argus/discovered.json and prints the diff."""

import json
import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import msgspec
import pytest

from argus.codemap import discover
from argus.core.config import CodemapNames, parse_config
from argus.store import db
from argus.surface import admin
from argus.surface.context import Ctx, invoke
from conftest import ROOT

TWIN = ROOT / "tests" / "synthetic_twin"
TWIN_CONFIG = parse_config((TWIN / "config.toml").read_text())


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def test_repos_get_their_role_from_their_files_and_siblings_count_only_as_git_repos(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _write(ws, {"web/src/App.tsx": "", "web/src/a.spec.ts": "", "api/Api.cs": "", "e2e/a.spec.ts": "", "docs/x.md": ""})
    _write(ws, {"node_modules/x/Y.tsx": "", ".hidden/Z.cs": ""})
    assert discover.repos(ws) == [
        {"id": "api", "root": "api", "role": "backend"},
        {"id": "e2e", "root": "e2e", "role": "tests"},
        {"id": "web", "root": "web", "role": "frontend"},
    ]
    bare = tmp_path / "bare"
    bare.mkdir()
    _write(tmp_path, {"svc/.git/HEAD": "", "svc/Api.cs": "", "loose/Other.cs": ""})
    assert discover.repos(bare) == [{"id": "svc", "root": "../svc", "role": "backend"}]


def test_the_twins_names_are_found_from_its_code_alone() -> None:
    web = TWIN / "web"
    paths = [p for ext in ("*.ts", "*.tsx") for p in web.rglob(ext) if "node_modules" not in p.parts]
    found = discover.names({str(p.relative_to(web)): p.read_text() for p in paths})
    assert msgspec.convert(found, CodemapNames) == TWIN_CONFIG.codemap.names


def test_a_modal_is_no_guard_and_a_membership_hook_is_one() -> None:
    found = discover.names(
        {
            "Modal.tsx": "export function Modal({ open, title, children }: { open: boolean; title: string;"
            " children: any }) {\n  if (!open) return null;\n  return <div>{title}</div>;\n}\n",
            "useRole.ts": "export const useRole = (role: string) => {\n  return roles().has(role);\n};\n",
            "useThing.ts": "export function useThing(a: string, b: number) {\n  return list.includes(a);\n}\n",
        }
    )
    assert found == {"guard_hooks": ["useRole"]}


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "argus.db")
    yield c
    c.close()


def test_deny_candidates_leave_a_plain_delete_by_id_alone(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        conn.execute("INSERT INTO repos(repo_id, root, role) VALUES ('r', 'r', 'backend')")
        conn.execute("INSERT INTO indexed_files VALUES ('r', 'f', 'h', 'csharp', 1, NULL)")
        rows = [
            ("operation", "PurgeAllRecords", {"op_type": "mutation"}),
            ("operation", "DeleteAccount", {"op_type": "mutation"}),
            ("operation", "DeleteUnit", {"op_type": "mutation"}),
            ("operation", "BillingSummary", {"op_type": "query"}),
            ("handler", "A.Delete", {"rest": "DELETE /api/units/:p"}),
            ("handler", "A.Clear", {"rest": "DELETE /api/units"}),
            ("handler", "A.Drop", {"rest": "DELETE /api/tenants/:p"}),
            ("handler", "A.Pay", {"rest": "POST /api/payments/:p/capture"}),
            ("handler", "A.Bill", {"rest": "GET /api/billing"}),
            ("api_client", "POST /api/webhooks", {}),
        ]
        for kind, name, attrs in rows:
            conn.execute(
                "INSERT INTO code_nodes(repo_id, rel_path, kind, name, terms, attrs) VALUES ('r','f',?,?,'',?)",
                (kind, name, json.dumps(attrs)),
            )
    assert discover.deny(conn) == {
        "graphql_operations": ["DeleteAccount", "PurgeAllRecords"],
        "http": [
            {"method": "DELETE", "path": "/api/tenants/*"},
            {"method": "DELETE", "path": "/api/units"},
            {"method": "POST", "path": "/api/payments/*/capture"},
            {"method": "POST", "path": "/api/webhooks"},
        ],
    }


def test_admin_setup_discover_writes_the_file_prints_the_diff_and_never_reviews(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    for repo in ("web", "gateway", "services", "e2e"):
        shutil.copytree(TWIN / repo, ws / repo, ignore=shutil.ignore_patterns("node_modules"))
    (ws / ".argus").mkdir()
    (ws / ".argus" / "config.toml").write_text('[app]\nstaging_hosts = ["127.0.0.1"]\n')
    ctx = Ctx(ws, data_dir=tmp_path / "data")
    try:
        assert invoke(admin.admin_setup, ctx, ["--discover", "--deny-reviewed"]).exit == 2
        r = invoke(admin.admin_setup, ctx, ["--discover"])
        assert r.exit == 0 and '+    "names": {' in r.out and "NOT reviewed" in r.out
        cfg = ctx.config
        assert {(x.id, x.role) for x in cfg.source_repos} == {(x.id, x.role) for x in TWIN_CONFIG.source_repos}
        assert cfg.codemap.names == TWIN_CONFIG.codemap.names
        assert ctx.db().execute("SELECT count(*) FROM code_nodes WHERE kind = 'guard'").fetchone()[0] > 0
        assert cfg.seed.found == () and '"found": [' in r.out  # no persona is configured: the recipe waits
        assert "nothing new" in invoke(admin.admin_setup, ctx, ["--discover"]).out
        toml = ctx.argus_dir / "config.toml"
        toml.write_text(toml.read_text() + '[auth]\npersonas = [{name = "admin"}]\n')
        (unit,) = ctx.config.seed.found
        assert (unit.kind, unit.persona, unit.id_path, unit.teardown.url) == ("unit", "admin", "id", "/api/units/{id}")
        assert unit.create.body == {"name": "E2E unit", "zone": "Z1", "airflowLimit": 120}
        toml.write_text(toml.read_text() + '[deny]\nhttp = [{method = "DELETE", path = "/api/units/*"}]\n')
        assert '-    "found": [' in invoke(admin.admin_setup, ctx, ["--discover"]).out and not ctx.config.seed.found
    finally:
        ctx.close()
