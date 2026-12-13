"""Exercise the setup preview, conversion, failure recovery and update without touching a real installation."""

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from argus.core import channels
from argus.core.config import parse_config
from argus.store import db, runs
from argus.store.preflight import Unfinished
from argus.surface import admin, workspace
from argus.surface import cli as command
from argus.surface.context import Args, Ctx
from conftest import ROOT

URL = "https://app.example.org"
OLD = f"""# keep this
[app]
base_url = "{URL}"
[auth]
check_path = "/me" # custom
[[auth.personas]]
name = "login"
roles = ["viewer"]
[seed]
allowed_tenants = ["north"]
[[seed.recipes]]
kind = "unit"
persona = "login"
create = {{method="POST",url="/units"}}
id_path = "id"
teardown = {{method="DELETE",url="/units/{{id}}"}}
"""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = tmp_path / "project"
    ws.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(workspace, "find_channel", lambda preferred="chrome": "msedge")
    return ws


def preview(
    ws: Path, *, new: bool = False, runtime: str = "r1", indexer: str = "map1", settings: bool | None = None
) -> workspace.Plan:
    return workspace.plan(ws, runtime, indexer, "", url=URL if new else None, sources=None, settings=settings)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "app.test",
        "ftp://app.test",
        "https://app.test:0",
        "https://app.test:bad",
        "https://user:pw@app.test",
        "https://app.test?token=x",
        "https://app.test#fragment",
        "https://app.test/..",
        "https://app.test\\b",
        "https://app.test\nb",
    ],
)
def test_url_validation(bad: str) -> None:
    with pytest.raises(ValueError):
        workspace.target(bad)


def test_preview_is_read_only_and_settings_are_additive(root: Path) -> None:
    (root / "web").mkdir()
    (root / "web" / "a.tsx").write_text("export const A = 1")
    settings = root / workspace.SETTINGS
    settings.parent.mkdir()
    settings.write_text('{"permissions":{"allow":["Read"]},"sandbox":{"excludedCommands":["other"]}}')
    first = preview(root, new=True)
    assert not (root / ".argus").exists() and first.preview["browser"] == "msedge"
    assert "Edit(//tmp/**)" in first.preview["settings"]
    assert first.selected == [{"id": "web", "role": "frontend", "root": "web"}] and first.discover
    assert first.approval() != preview(root, new=True, settings=False).approval()
    admin.apply_workspace(first, Path("/bin/true"))
    ctx = Ctx(root)
    assert ctx.config.auth.origins == (URL,) and ctx.config.browser.channel == "msedge"
    assert ctx.config.source_repos[0].id == "web"
    merged = json.loads(settings.read_text())
    assert merged["permissions"]["allow"][:2] == ["Read", "Bash(argus:*)"]
    assert merged["permissions"]["allow"].count("Edit(//tmp/**)") == 1
    assert merged["sandbox"]["excludedCommands"] == ["other", "argus", "argus *"]
    assert not ctx.policy.deny.reviewed_ms
    admin.admin_setup(ctx, Args(["--deny-reviewed"]))
    assert ctx.policy.deny.reviewed_ms
    ctx.close()
    assert preview(root).preview["changes"] == []
    assert not preview(root, runtime="r2").discover
    assert preview(root, indexer="map2").discover
    with pytest.raises(ValueError, match="already"):
        preview(root, new=True)
    settings.write_text("{}")
    assert preview(root).preview["changes"] == ["settings"]
    (root / ".argus/config.toml").write_text(first.config + "\n# user edit\n")
    assert not preview(root).discover
    (root / ".argus/config.toml").write_text(first.config + '\n[deny]\nroutes=["/billing"]\n')
    assert preview(root).discover


def test_update_adds_tmp_once_and_honours_no_settings(root: Path) -> None:
    admin.apply_workspace(preview(root, new=True), Path("/bin/true"))
    settings = root / workspace.SETTINGS
    old = '{"permissions":{"allow":["Read"],"deny":["Edit(//tmp/private/**)"]}}'
    settings.write_text(old)
    skip = preview(root, settings=False)
    assert skip.preview["settings"] == "leave unchanged"
    admin.apply_workspace(skip, Path("/bin/true"))
    assert settings.read_text() == old
    admin.apply_workspace(preview(root, settings=True), Path("/bin/true"))
    admin.apply_workspace(preview(root, runtime="r2"), Path("/bin/true"))
    perms = json.loads(settings.read_text())["permissions"]
    assert perms["allow"][0] == "Read" and perms["allow"].count("Edit(//tmp/**)") == 1
    assert perms["deny"][0] == "Edit(//tmp/private/**)"


def test_skip_settings_and_no_sources_stay_skipped(root: Path) -> None:
    first = preview(root, new=True, settings=False)
    assert not first.selected and not first.discover and first.preview["warnings"]
    admin.apply_workspace(first, Path("/bin/true"))
    assert not (root / workspace.SETTINGS).exists()
    assert not preview(root).settings
    assert preview(root).preview["changes"] == []


def legacy(root: Path) -> Path:
    folder = root / ".argus"
    folder.mkdir()
    (folder / "config.toml").write_text(OLD)
    with sqlite3.connect(folder / "argus.db") as raw:
        for migration in db.MIGRATIONS[:10]:
            raw.executescript(migration)
        raw.execute("PRAGMA user_version=10")
        raw.execute(
            "INSERT INTO runs(run_id,mode,status,persona,created_ms,updated_ms)"
            " VALUES ('old', 'EXPLORE','REPORTED','login',1,1)"
        )
    return folder


def test_conversion_keeps_history_and_requires_a_new_login(root: Path) -> None:
    folder = legacy(root)
    vault = folder / "vault"
    vault.mkdir(mode=0o700)
    (vault / "login.bin").write_bytes(b"old")
    with pytest.raises(ValueError, match="update"):
        parse_config(OLD)
    before = preview(root)
    assert not (folder / "argus.db-shm").exists()
    assert before.preview["backup_and_convert"] and before.preview["login_required"]
    assert (folder / "config.toml").read_text() == OLD
    admin.apply_workspace(before, Path("/bin/true"))
    (backup,) = folder.glob("config.toml.*.bak")
    assert backup.read_text() == OLD and backup.stat().st_mode & 0o777 == 0o600
    assert "# custom" in (folder / "config.toml").read_text()
    ctx = Ctx(root)
    assert ctx.config.seed.allowed_tenants == ("north",) and ctx.config.seed.recipes[0].kind == "unit"
    assert not ctx.policy.deny.reviewed_ms
    assert ctx.vault.names() == [] and (vault / "login.bin").read_bytes() == b"old"
    old = runs.get(ctx.db(), "old")
    assert old and old.historical
    assert ctx.profile != Ctx(root.parent).profile
    ctx.close()
    assert not preview(root).preview["changes"]


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE runs SET status='EXPLORING'",
        "INSERT INTO pending_seeds VALUES('old','token')",
        "INSERT INTO fixtures_ledger(run_id,kind,remote_id,teardown_op,teardown_args,created_ms)"
        " VALUES('old','unit','1','delete','{}',1)",
    ],
)
def test_unfinished_work_blocks_both_preview_and_direct_upgrade(root: Path, sql: str) -> None:
    folder = legacy(root)
    path = folder / "argus.db"
    with sqlite3.connect(path) as raw:
        raw.execute(sql)
    with pytest.raises(Unfinished, match="old"):
        preview(root)
    with pytest.raises(Unfinished, match="old"):
        db.connect(path)
    with sqlite3.connect(path) as raw:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 10
    assert (folder / "config.toml").read_text() == OLD and not (folder / "setup.json").exists()


def test_inline_accounts_convert_and_unsupported_layout_stops() -> None:
    assert workspace.convert('[auth]\npersonas = [\n{name="a"},\n]\n# note\n') == "[auth]\n# note\n"
    with pytest.raises(ValueError, match="safely"):
        workspace.convert('auth = {personas=[{name="a"}]}\n')


def test_interrupted_apply_has_no_success_stamp_and_can_retry(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = legacy(root)
    with monkeypatch.context() as patch:

        def interrupt(*args: object, **kw: object) -> None:
            raise OSError("no space")

        patch.setattr(admin, "admin_setup", interrupt)
        with pytest.raises(OSError, match="no space"):
            admin.apply_workspace(preview(root), Path("/bin/true"))
    assert not (folder / "setup.json").exists()
    admin.apply_workspace(preview(root), Path("/bin/true"))
    assert not preview(root).preview["changes"]
    assert len(list(folder.glob("*.bak"))) == 1


def test_missing_browser_and_newer_workspace_stop(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace, "find_channel", lambda preferred="chrome": None)
    with pytest.raises(ValueError, match="Chrome"):
        preview(root, new=True)
    folder = legacy(root)
    (folder / "setup.json").write_text('{"format":999}')
    with pytest.raises(ValueError, match="format"):
        preview(root)


@pytest.mark.skipif(not channels.find_channel(), reason="needs a system browser")
def test_preview_and_stale_approval_do_not_install(root: Path) -> None:
    command = [str(ROOT / "scripts/workspace.py"), "setup", "--url", URL, "--sources", "[]"]
    home = Path.home()
    home.mkdir()
    fake = home / "uv"
    fake.write_text('#!/bin/sh\ntouch "$HOME/attempted"\nexit 1\n')
    fake.chmod(0o700)
    env = dict(os.environ, PATH=f"{home}:{os.environ['PATH']}")
    output = subprocess.check_output(command, text=True, cwd=root, env=env)
    approval = json.loads(output)["preview_id"]
    denied = subprocess.run(
        [*command, "--no-settings", "--apply", approval], text=True, capture_output=True, cwd=root, env=env
    )
    assert denied.returncode and "preview changed" in denied.stderr
    assert not (home / "attempted").exists()
    failed = subprocess.run([*command, "--apply", approval], cwd=root, env=env)
    assert failed.returncode and (home / "attempted").exists() and not (home / ".local/bin/argus").exists()
    assert not (root / ".argus").exists()


def test_preview_shows_nested_source_keys_and_rejects_equal_roots(root: Path) -> None:
    (root / "api/web").mkdir(parents=True)
    sources = [{"id": "api", "role": "backend", "root": "api"}, {"id": "ui", "role": "frontend", "root": "api/web"}]
    plan = workspace.plan(root, "r", "i", "", url=URL, sources=sources, settings=False)
    assert "ui:file.js" in plan.preview["warnings"][0]
    sources[1]["root"] = "api/web/.."
    with pytest.raises(ValueError, match="same folder"):
        workspace.plan(root, "r", "i", "", url=URL, sources=sources, settings=False)


@pytest.mark.parametrize("bad", ['model="bad name"', 'effort="huge"', "other={}", "mapper={foo=1}", "explorer=1"])
def test_invalid_subagents(bad: str) -> None:
    with pytest.raises(ValueError, match="subagents"):
        parse_config(f'[app]\nbase_url="{URL}"\n[subagents]\n{bad}')


def test_agent_updates(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from argus.store import agents

    cli = Path("/bin/true")
    subprocess.run(["git", "init", "-q", str(root.parent)], check=True)
    first = preview(root, new=True, settings=False)
    admin.apply_workspace(first, cli)
    cfg = root / ".argus/config.toml"
    cfg.write_text(
        first.config
        + """
[subagents]
model="sonnet"
effort="medium"
[subagents.explorer]
model="claude-opus-4-7"
[subagents.mapper]
effort="low"
"""
    )
    desired = parse_config(cfg.read_text()).subagents
    assert desired == {
        "explorer": {"model": "claude-opus-4-7", "effort": "medium"},
        "mapper": {"model": "sonnet", "effort": "low"},
    }
    plan = preview(root)
    folder = root / ".claude/agents"
    explorer = folder / "argus-explorer.md"
    assert not folder.exists() and not plan.discover
    assert agents.applied(root, "explorer") == "argus:argus-explorer"
    with pytest.raises(ValueError, match="Pending"):
        agents.applied(root, "mapper", desired["mapper"])
    admin.apply_workspace(plan, cli)
    assert preview(root).preview["changes"] == []
    for role, fields in desired.items():
        path = folder / f"argus-{role}.md"
        assert agents.applied(root, role, fields) == f"argus-{role}"
        assert admin._ignored(root, str(path.relative_to(root)))
        text = path.read_text()
        for key, value in fields.items():
            text = text.replace(f'\n{key}: "{value}"', "")
        assert text == (ROOT / "agents" / path.name).read_text()
    if shutil.which("claude"):
        subprocess.run(["claude", "plugin", "validate", str(folder)], check=True)
    templates = root / "templates"
    shutil.copytree(ROOT / "agents", templates)
    monkeypatch.setattr(agents, "TEMPLATES", templates)
    template = templates / explorer.name
    template.write_text(template.read_text() + "\nUpdated\n")
    admin.apply_workspace(preview(root), cli)
    assert explorer.read_text().endswith("Updated\n")
    explorer.unlink()
    with pytest.raises(ValueError, match="Missing"):
        agents.applied(root, "explorer")
    admin.apply_workspace(preview(root), cli)
    cfg.write_text(first.config)
    assert agents.applied(root, "explorer") == "argus-explorer"
    admin.apply_workspace(preview(root), cli)
    assert not list(folder.iterdir())
    assert agents.applied(root, "explorer") == "argus:argus-explorer"
    cfg.write_text(first.config + '\n[subagents.explorer]\nmodel="inherit"\n')
    explorer.symlink_to(template)
    with pytest.raises(ValueError):
        preview(root)
    explorer.unlink()
    explorer.write_text("user file")
    with pytest.raises(ValueError, match="conflict"):
        preview(root)
    assert explorer.read_text() == "user file"


@pytest.mark.parametrize("legacy", [False, True])
def test_matching_installation_is_required_to_resume(root: Path, legacy: bool) -> None:
    content = workspace.runtime_files(ROOT)
    assert {f"hooks/{n}" for n in ("guard.py", "gate.sh", "hooks.json")} <= content.keys()
    if legacy:
        del content["hooks/gate.sh"], content["hooks/hooks.json"]
    runtime = workspace.fingerprint(content)
    base = Path.home() / ".local/lib/argus" / runtime
    for key, raw in content.items():
        (base / key).parent.mkdir(parents=True, exist_ok=True)
        (base / key).write_bytes(raw)
    (base / ".runtime-id").write_text(runtime)
    cli = base / ".venv/bin/argus"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o700)
    folder = root / ".argus"
    folder.mkdir()
    (folder / "setup.json").write_text(json.dumps({"runtime": runtime}))
    assert "matching plugin" in workspace.mismatch(str(root), runtime)
    assert not workspace.mismatch(str(root), "other", stopping=True)
    (folder / "setup.json").write_text(json.dumps({"runtime": runtime, "verification": 2}))
    assert not workspace.mismatch(str(root), runtime)
    assert str(cli) in workspace.mismatch(str(root), "other")
    path = folder / "argus.db"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE runs(run_id,status)")
        con.execute("INSERT INTO runs VALUES('run_old','CLOSED')")
    assert "run status run_old" in workspace.mismatch(str(root), "other", stopping=True)
    with pytest.raises(Unfinished, match="run status run_old"):
        workspace.inspect_store(path)
    gate = base / "hooks/gate.sh"
    if legacy:
        gate.write_bytes(b"extra")
    else:
        gate.unlink()
    assert workspace.previous_cli(runtime) is None
    if legacy:
        gate.unlink()
    else:
        gate.write_bytes(content["hooks/gate.sh"])
    (base / "uv.lock").write_text("modified")
    assert "Restore matching installation" in workspace.mismatch(str(root), runtime)
    with pytest.raises(Unfinished, match="Restore the matching"):
        workspace.inspect_store(path)
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT status FROM runs").fetchone() == ("CLOSED",)


def test_invalid_marker_stops_before_daemon(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = root / ".argus"
    folder.mkdir()
    (folder / "setup.json").write_text("{")
    monkeypatch.chdir(root)
    assert command.main(["run", "status"]) == 3
    assert "Restore setup.json" in capsys.readouterr().err
