"""A temp argus workspace over the synthetic twin, shared by the engine, surface and CLI end-to-end tests.

Fixtures:
  mapped (session, in conftest.py)  Mapped(store, base, repos): the twin's sources copied into one git repo per
                     source repo, with a commit naming KEY that touches the zone reports page, synced into a template
                     store at `store`. Built once per pytest run by `load_or_build_mapped`, shared read-only by all
                     xdist workers.
  acli   (function)  the fake acli first on PATH, serving TICKET; returns its issues folder (writes.jsonl, the
                     record of every Jira write, sits next to it). Take it into a module with `acli = tw.acli`.

Helpers: `config_toml(cfg)` writes a WorkspaceConfig back as config.toml text, `ref(snapshot, pattern)` finds an
element's ref in a browser snapshot."""

import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import msgspec
import pytest

from argus.codemap import outcomes, sync
from argus.core.config import RepoConfig, WorkspaceConfig, parse_config
from argus.core.enums import MacroOp
from argus.core.models import MacroStep, NavMacro, ac_macro_name
from argus.integrations.vault import Vault
from argus.store import db, navigation, research
from conftest import ROOT

TWIN_DIR = ROOT / "tests" / "synthetic_twin"
FAKE_BIN = TWIN_DIR / "bin"
KEY = "DEMO-7"
ZONE_REPORTS = "apps/main/src/reports/ZoneReportsPage.tsx"  # in the web repo
TICKET = {
    "key": KEY,
    "fields": {
        "summary": "Show the drift minutes on the zone reports",
        "description": "AC1: the drift badge on /zone-reports shows a number\n"
        "AC2: the units grid on /devices/units lists the units",
    },
}


def declare_routes(conn: sqlite3.Connection) -> None:
    """Back the fixture's pages with a current frontend route index."""
    conn.execute("INSERT INTO repos(repo_id,root,role,head_sha) VALUES('web','.','frontend','head')")
    conn.execute(
        "INSERT INTO indexed_files(repo_id,rel_path,blake3_hash,lang,last_synced_ms) "
        "VALUES('web','routes.ts','a','ts',1)"
    )
    conn.execute("""INSERT INTO code_nodes(node_id,repo_id,rel_path,kind,name,terms)
                    SELECT page_id,'web','routes.ts','route',route_pattern,route_pattern FROM pages""")
    conn.execute("INSERT INTO page_nodes SELECT page_id,page_id FROM pages")


def screen_facts(conn: sqlite3.Connection, *, fault: bool = False) -> str:
    facts = []
    for i, route in enumerate(["/zone-reports", "/devices/units"] + ["/devices/units/:unitId/:tabId"] * fault, 1):
        row = conn.execute(
            """SELECT repo_id,rel_path,line FROM pages JOIN page_nodes USING(page_id)
            JOIN code_nodes USING(node_id) WHERE kind='route' AND route_pattern=? LIMIT 1""",
            (route,),
        ).fetchone()
        facts.append({"kind": "route", "ac": f"AC-{i}", "note": route, "sources": [list(row)]})
        renderer = conn.execute(
            """SELECT c.repo_id,c.rel_path,c.line FROM pages JOIN page_nodes USING(page_id)
            JOIN code_edges e ON e.src=page_nodes.node_id JOIN code_nodes c ON c.node_id=e.dst
            WHERE route_pattern=? AND c.kind='component' LIMIT 1""",
            (route,),
        ).fetchone()
        facts.append(
            {"kind": "rule", "ac": f"AC-{i}", "note": "Check current display settings", "sources": [list(renderer)]}
        )
    return json.dumps(facts)


def static_result(
    conn: sqlite3.Connection, goal: str, route: str, literal: str, *, ticket: str | None = KEY, ref: str = f"AC-{1}"
) -> None:
    """A source check found the exact static text on this screen."""
    conn.execute(
        "INSERT INTO research VALUES(?,'independent','Static display','[]',?)",
        (research.scope(research.criterion(ticket, ref, goal)), json.dumps({"static": route, "literal": literal})),
    )


def reusable_check(
    conn: sqlite3.Connection,
    run_id: str,
    page_id: int,
    route: str = "/dashboard",
    ref: str = f"AC-{1}",
    goal: str = "the badge shows a number",
    text: str = "number",
) -> None:
    static_result(conn, goal, route, text, ref=ref)
    navigation.save_macro(
        conn,
        NavMacro(
            name=ac_macro_name(KEY, ref, goal),
            target_page_id=page_id,
            steps=(MacroStep(op=MacroOp.WAIT, value=text),),
            assert_text=text,
        ),
        source_run=run_id,
    )


def display_rule(conn: sqlite3.Connection, ref: str, text: str, route: str, result: str) -> None:
    """The browser-free explorer double reads a Mode control and a conditional display."""
    source = 'export const Badge=()=> <span data-testid="result">'
    source += f"""{{settings.Mode === 'enabled' ? '{result}' : 'disabled'}}</span>;"""
    (rule,) = outcomes.rendered(source.encode(), "Badge.tsx", {1}, 1, "Badge", "")
    key = research.scope(research.criterion(KEY, ref, text))
    conn.execute(
        "INSERT OR REPLACE INTO research VALUES(?,'rule','Check current display settings','[]',?)",
        (key, json.dumps(rule | {"screen": route})),
    )


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def commit(root: Path, message: str) -> None:
    git(root, "add", "-A")
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", message)


class Mapped:
    def __init__(self, store: Path, base: Path, repos: Sequence[RepoConfig]) -> None:
        self.store, self.base, self.repos = store, base, repos


def built_once(shared_root: Path, name: str, build: Callable[[Path], None]) -> Path:
    """`shared_root / name`, built by `build` once per pytest run across xdist workers: the first worker builds it
    under an exclusive lock and marks it `.ready`; the others wait on the lock and reuse it. A folder left without
    `.ready` (a worker died mid-build) is wiped and built again. The kernel drops the lock when its holder exits."""
    base = shared_root / name
    with (shared_root / f"{name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (base / ".ready").exists():
            shutil.rmtree(base, ignore_errors=True)
            base.mkdir()
            build(base)
            (base / ".ready").touch()
    return base


def load_or_build_mapped(shared_root: Path) -> Mapped:
    """The twin's sources copied into one git repo per source repo, with a commit naming the ticket that touches
    the zone reports page, synced into a template store; built once per run (`built_once`)."""
    cfg: WorkspaceConfig = parse_config((TWIN_DIR / "config.toml").read_text(encoding="utf-8"))
    base = built_once(shared_root, "twin-mapped", lambda b: _populate_mapped(b, cfg))
    return Mapped(base / "template.db", base, cfg.source_repos)


def _populate_mapped(base: Path, cfg: WorkspaceConfig) -> None:
    skip = shutil.ignore_patterns("node_modules", "dist")
    for repo in cfg.source_repos:
        shutil.copytree(TWIN_DIR / repo.root, base / repo.root, ignore=skip)
        git(base / repo.root, "init", "-q")
        commit(base / repo.root, "init")
    web = base / next(r.root for r in cfg.source_repos if r.id == "web")
    with (web / ZONE_REPORTS).open("a", encoding="utf-8") as f:
        f.write("// the drift minutes come from the zone report stats call\n")
    commit(web, f"{KEY} show the drift minutes")
    conn = db.connect(base / "template.db")
    sync.sync(conn, cfg.source_repos, base, cfg.codemap.names)
    conn.close()


def seed_vault(root: Path, entries: dict[str, bytes]) -> Path:
    """A vault holding `entries` at `root / "vault"`, its keyfile under `root / "data"`, for a fixture to copy into
    each test's workspace (`copy_vault`): the Scrypt key derivation runs once here, not once per test."""
    vault = Vault(root / "vault", root / "data")
    for name, data in entries.items():
        vault.put(name, data)
    return root


def copy_vault(seed: Path, argus_dir: Path, data_dir: Path) -> None:
    """A private copy of a `seed_vault` vault, modes kept: the vault into `argus_dir`, the keyfile into `data_dir`."""
    shutil.copytree(seed / "vault", argus_dir / "vault")
    shutil.copytree(seed / "data", data_dir)


@pytest.fixture
def acli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The fake acli on PATH, serving the ticket; returns its issues folder."""
    return fake_acli(tmp_path, monkeypatch)


def fake_acli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The `acli` fixture's work, for a module that wants it under another name or shape."""
    issues = tmp_path / "acli" / "issues"
    issues.mkdir(parents=True)
    (issues / f"{KEY}.json").write_text(json.dumps(TICKET), encoding="utf-8")
    monkeypatch.setenv("ACLI_FAKE_DIR", str(issues.parent))
    monkeypatch.setenv("PATH", f"{FAKE_BIN}{os.pathsep}{os.environ['PATH']}")
    return issues


def _toml(value: object) -> str:
    """A value as TOML, tables inline; None fields are left out (TOML has no null)."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items() if v is not None) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(value)


def config_toml(cfg: WorkspaceConfig) -> str:
    """The config as .argus/config.toml text: one top-level key per section, each an inline table."""
    return "\n".join(f"{k} = {_toml(v)}" for k, v in msgspec.to_builtins(cfg).items()) + "\n"


def ref(text: str, pattern: str) -> str:
    """The ref of the snapshot line matching `pattern` (a role and name)."""
    m = re.search(pattern + r"(?: \[[^\]]*\])* \[ref=((?:f\d+)?e\d+)\]", text)
    assert m, text
    return m.group(1)
