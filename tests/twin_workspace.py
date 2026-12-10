"""A temp argus workspace over the synthetic twin, shared by the engine, surface and CLI end-to-end tests.

Fixtures (take them into a test module by assignment, `mapped, acli = tw.mapped, tw.acli`, so pytest sees them):
  mapped (module)    Mapped(store, base, repos): the twin's sources copied into one git repo per source repo, with
                     a commit naming KEY that touches the dashboard page, synced into a template store at `store`
  acli   (function)  the fake acli first on PATH, serving TICKET; returns its issues folder (writes.jsonl, the
                     record of every Jira write, sits next to it)

Helpers: `config_toml(cfg)` writes a WorkspaceConfig back as config.toml text, `ref(snapshot, pattern)` finds an
element's ref in a browser snapshot."""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import msgspec
import pytest

from argus.codemap import sync
from argus.core.config import RepoConfig, WorkspaceConfig, parse_config
from argus.store import db
from conftest import ROOT

TWIN_DIR = ROOT / "tests" / "synthetic_twin"
FAKE_BIN = TWIN_DIR / "bin"
KEY = "DEMO-7"
DASHBOARD = "src/dashboard/DashboardPage.tsx"
TICKET = {
    "key": KEY,
    "fields": {
        "summary": "Show the overdue count on the dashboard",
        "description": "AC1: the overdue badge on /dashboard shows a number\n"
        "AC2: the catalog on /catalog lists the items",
    },
}


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def commit(root: Path, message: str) -> None:
    git(root, "add", "-A")
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", message)


class Mapped:
    def __init__(self, store: Path, base: Path, repos: Sequence[RepoConfig]) -> None:
        self.store, self.base, self.repos = store, base, repos


@pytest.fixture(scope="module")
def mapped(tmp_path_factory: pytest.TempPathFactory) -> Mapped:
    """The twin's sources copied into one git repo per source repo, with a commit naming the ticket that touches
    the dashboard page, synced into a template store."""
    cfg: WorkspaceConfig = parse_config((TWIN_DIR / "config.toml").read_text(encoding="utf-8"))
    base = tmp_path_factory.mktemp("twin-src")
    shutil.copytree(TWIN_DIR / "src", base / "src")
    for repo in cfg.source_repos:
        git(base / repo.root, "init", "-q")
        commit(base / repo.root, "init")
    web = base / next(r.root for r in cfg.source_repos if r.id == "web")
    with (web / DASHBOARD).open("a", encoding="utf-8") as f:
        f.write("// the overdue count comes from the stats call\n")
    commit(web, f"{KEY} show the overdue count")
    store = base / "template.db"
    conn = db.connect(store)
    sync.sync(conn, cfg.source_repos, base, cfg.codemap.names)
    conn.close()
    return Mapped(store, base, cfg.source_repos)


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
