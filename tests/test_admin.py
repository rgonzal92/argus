"""surface/admin.py: `admin setup` (guard_policy.json, Claude Code permission rules, Grafana sources) and
`admin doctor`, in temp workspaces with HOME, XDG_RUNTIME_DIR and XDG_DATA_HOME pointed into the temp dir."""

import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import test_daemon
from argus.core import observability, sandbox
from argus.core import policy as pol
from argus.core.config import parse_policy
from argus.integrations.env_seed import WriteEnv
from argus.store import grafana
from argus.surface import admin, cli, workspace
from argus.surface.context import Ctx, Reply, invoke

runtime = test_daemon.runtime  # a fixture: a short XDG_RUNTIME_DIR, for a socket path under 108 bytes

CONFIG = """
[app]
staging_hosts = ["app.staging.example.com", "127.0.0.1:8123"]
auth_hosts = ["login.example.com"]

[auth]

[deny]
routes = ["/settings/danger/*"]
graphql_operations = ["PurgeAllRecords"]
http = [{method = "POST", path = "/api/commands/*"}]
"""


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    return home


@pytest.fixture
def ctx(tmp_path: Path, home: Path) -> Iterator[Ctx]:
    ws = tmp_path / "app"
    (ws / ".argus").mkdir(parents=True)
    (ws / ".argus" / "config.toml").write_text(CONFIG, encoding="utf-8")
    c = Ctx(ws)
    yield c
    c.close()


def call(ctx: Ctx, *argv: str, stdin: bytes | None = None, doctor: bool = False) -> Reply:
    return invoke(admin.admin_doctor if doctor else admin.admin_setup, ctx, list(argv), stdin=stdin)


def _policy(ctx: Ctx) -> dict[str, object]:
    doc = json.loads((ctx.argus_dir / "guard_policy.json").read_text())
    assert isinstance(doc, dict)
    return doc


def _reviewed(ctx: Ctx) -> int:
    deny = _policy(ctx)["deny"]
    assert isinstance(deny, dict)
    return int(deny["reviewed_ms"])


def _settings(ctx: Ctx) -> Path:
    return ctx.workspace / admin.LOCAL_SETTINGS


# ---------------------------------------------------------------- admin setup


def test_setup_writes_a_private_policy_the_network_layer_parses(ctx: Ctx) -> None:
    r = call(ctx)
    assert r.exit == 0, r.err
    path = ctx.argus_dir / "guard_policy.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    policy = parse_policy(path.read_text())
    assert policy.staging_hosts == ("app.staging.example.com", "127.0.0.1:8123")
    assert policy.auth_hosts == ("login.example.com",)
    assert policy.deny.routes == ("/settings/danger/*",) and policy.deny.reviewed_ms == 0
    assert policy.deny.http[0].method == "POST"
    doc = _policy(ctx)
    for section in ("jira", "grafana", "secrets", "approvals", "breaker"):
        assert section in doc
    assert doc["grafana"] == {
        "mcp_tool_patterns": ["mcp__*grafana*"],
        "read_tools": ["list_datasources", "query_loki_logs"],
        "bounded_tools": ["query_loki_logs"],
        "limit_key": "limit",
        "max_limit": 50,
        "range_keys": ["startRfc3339", "endRfc3339"],
        "max_range_s": 3600,
    }
    assert not [p for p in ctx.argus_dir.iterdir() if p.name.startswith(".")]  # no temp file left behind


def test_setup_prints_the_settings_rules_and_the_datasource_call_without_writing_settings(ctx: Ctx) -> None:
    r = call(ctx)
    assert "Bash(argus:*)" in r.out and "Bash(argus bug publish --mint:*)" in r.out
    assert "Bash(argus admin setup:*)" in r.out  # it rewrites the guard policy: the human approves each run
    assert "mcp__grafana__query_loki_logs" in r.out
    assert "mcp__grafana__list_datasources" in r.out and "admin setup --grafana @<file>" in r.out
    assert "--write-settings" in r.out
    assert not _settings(ctx).exists()


def test_deny_reviewed_is_kept_until_a_deny_entry_changes(ctx: Ctx) -> None:
    call(ctx)
    assert _reviewed(ctx) == 0
    assert call(ctx, "--deny-reviewed").exit == 0
    reviewed = _reviewed(ctx)
    assert reviewed > 0
    call(ctx)
    assert _reviewed(ctx) == reviewed
    cfg = ctx.argus_dir / "config.toml"
    cfg.write_text(cfg.read_text().replace('"PurgeAllRecords"', '"PurgeAllRecords", "DropTenant"'))
    call(ctx)
    assert _reviewed(ctx) == 0


def test_a_changed_http_deny_entry_also_resets_the_review(ctx: Ctx) -> None:
    call(ctx, "--deny-reviewed")
    cfg = ctx.argus_dir / "config.toml"
    cfg.write_text(cfg.read_text().replace('method = "POST"', 'method = "PUT"'))
    call(ctx)
    assert _reviewed(ctx) == 0


def test_an_unreadable_previous_policy_is_replaced_unreviewed(ctx: Ctx) -> None:
    (ctx.argus_dir / "guard_policy.json").write_text("{not json")
    assert call(ctx).exit == 0
    assert _reviewed(ctx) == 0


def test_write_settings_merges_and_never_removes(ctx: Ctx) -> None:
    path = _settings(ctx)
    path.parent.mkdir()
    path.write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"], "deny": ["Read(./secret)"]}, "x": 1}))
    r = call(ctx, "--write-settings")
    assert r.exit == 0, r.err
    doc = json.loads(path.read_text())
    assert doc["x"] == 1 and doc["permissions"]["deny"][0] == "Read(./secret)"
    assert doc["permissions"]["allow"][0] == "Bash(ls:*)" and "Bash(argus:*)" in doc["permissions"]["allow"]
    assert doc["permissions"]["ask"] == [
        "Bash(argus bug publish --mint:*)",
        "Bash(argus admin setup:*)",
        "Bash(argus bug reconcile:*)",
    ]
    call(ctx, "--write-settings")
    again = json.loads(path.read_text())
    assert again == doc


def test_setup_denies_built_in_reads_of_the_secret_folders(ctx: Ctx) -> None:
    """Grep and Glob honour Read deny rules: they may not walk the vault, the approvals or the keyfile's folder."""
    path = _settings(ctx)
    assert call(ctx, "--write-settings").exit == 0
    deny = json.loads(path.read_text())["permissions"]["deny"]
    want = [ctx.argus_dir / "vault", ctx.argus_dir / "approvals", ctx.data_dir]
    assert [r for r in deny if r.startswith("Read(")] == [f"Read(/{p.resolve()}/**)" for p in want] + [
        f"Read(/{(ctx.argus_dir / 'guard_policy.json').resolve()})"
    ]
    runtime = Path(os.environ["XDG_RUNTIME_DIR"]) / "argus"
    edits = [f"Edit(/{p.resolve()}/**)" for p in [*want, runtime] if p.resolve().is_relative_to("/tmp")]
    policy = (ctx.argus_dir / "guard_policy.json").resolve()
    if policy.is_relative_to("/tmp"):
        edits.append(f"Edit(/{policy})")
    assert sorted(r for r in deny if r.startswith("Edit(")) == sorted([*edits, f"Edit(//tmp/argus-{os.getuid()}/**)"])
    assert all(rule.startswith(("Read(//", "Edit(//")) for rule in deny)
    assert f"deny Read(/{ctx.data_dir.resolve()}/**)" in call(ctx).out


def test_write_settings_writes_through_a_symlinked_settings_file(ctx: Ctx, tmp_path: Path) -> None:
    target = tmp_path / "dotfiles" / "claude-settings.json"
    target.parent.mkdir()
    target.write_text('{"x": 1}')
    path = _settings(ctx)
    path.parent.mkdir()
    path.symlink_to(target)
    r = call(ctx, "--write-settings")
    assert r.exit == 0, r.err
    assert path.is_symlink() and path.readlink() == target, "the link stays a link"
    doc = json.loads(target.read_text())
    assert doc["x"] == 1 and "Bash(argus:*)" in doc["permissions"]["allow"]


def test_write_settings_refuses_a_malformed_settings_file(ctx: Ctx) -> None:
    path = _settings(ctx)
    path.parent.mkdir()
    path.write_text("[1, 2]")
    assert call(ctx, "--write-settings").exit == 1
    assert path.read_text() == "[1, 2]"


def test_grafana_sources_are_stored_from_the_datasource_list(ctx: Ctx) -> None:
    listing = [
        {"uid": "loki-1", "name": "Logs", "type": "loki"},
        {"uid": "tempo-1", "name": "Traces", "type": "tempo"},
        {"uid": "prom-1", "name": "Metrics", "type": "prometheus"},
    ]
    r = call(ctx, "--grafana", "-", stdin=json.dumps(listing).encode())
    assert r.exit == 0, r.err
    found = {k: s for k in ("loki", "tempo", "prometheus") if (s := grafana.source(ctx.db(), k))}
    assert set(found) == {"loki", "tempo"}
    assert found["loki"].datasource_uid == "loki-1" and found["loki"].service_label == "service_name"
    wrapped = call(ctx, "--grafana", "-", stdin=json.dumps({"datasources": listing[:1]}).encode())
    assert wrapped.exit == 0
    assert call(ctx, "--grafana", "-", stdin=b"[]").exit == 1
    assert call(ctx, "--grafana", "-", stdin=b'[{"type": "loki"}, 3]').exit == 1  # no uid
    assert call(ctx, "--grafana", "-", stdin=b"nope").exit == 1


TWO_LOKI = [
    {"uid": "loki-eu", "name": "Logs EU", "type": "loki"},
    {"uid": "loki-us", "name": "Logs US", "type": "loki"},
    {"uid": "tempo-1", "name": "Traces", "type": "tempo"},
]


def _uids(ctx: Ctx) -> dict[str, str]:
    return {k: s.datasource_uid for k in ("loki", "tempo") if (s := grafana.source(ctx.db(), k))}


def test_two_loki_sources_are_refused_without_a_choice_and_nothing_is_stored(ctx: Ctx) -> None:
    r = call(ctx, "--grafana", "-", stdin=json.dumps(TWO_LOKI).encode())
    assert r.exit == 1
    assert "Logs EU" in r.err and "loki-eu" in r.err and "Logs US" in r.err and "loki-us" in r.err
    assert "--uid" in r.err and "--name" in r.err
    assert _uids(ctx) == {}  # not even the one Tempo source: a refusal stores nothing


@pytest.mark.parametrize("pick", [["--uid", "loki-us"], ["--name", "Logs US"]])
def test_uid_or_name_picks_one_of_several_sources_and_the_reply_names_it(ctx: Ctx, pick: list[str]) -> None:
    r = call(ctx, "--grafana", "-", *pick, stdin=json.dumps(TWO_LOKI).encode())
    assert r.exit == 0, r.err
    assert _uids(ctx) == {"loki": "loki-us", "tempo": "tempo-1"}  # the only Tempo source needs no choice
    assert "Logs US" in r.out and "loki-us" in r.out and "Traces" in r.out and "Logs EU" not in r.out


def test_a_choice_matching_no_source_is_refused(ctx: Ctx) -> None:
    r = call(ctx, "--grafana", "-", "--uid", "loki-asia", stdin=json.dumps(TWO_LOKI).encode())
    assert r.exit == 1 and "loki-asia" in r.err
    assert _uids(ctx) == {}
    assert call(ctx, "--uid", "loki-us").exit == 2  # a choice means nothing without --grafana


def test_a_choice_per_kind_when_both_kinds_have_several(ctx: Ctx) -> None:
    listing = [*TWO_LOKI, {"uid": "tempo-2", "name": "Traces US", "type": "tempo"}]
    assert call(ctx, "--grafana", "-", "--uid", "loki-eu", stdin=json.dumps(listing).encode()).exit == 1
    r = call(ctx, "--grafana", "-", "--uid", "loki-eu", "--name", "Traces US", stdin=json.dumps(listing).encode())
    assert r.exit == 0, r.err
    assert _uids(ctx) == {"loki": "loki-eu", "tempo": "tempo-2"}


def test_plain_setup_keeps_a_stored_source_and_drops_the_grafana_step(ctx: Ctx) -> None:
    assert "admin setup --grafana @<file>" in call(ctx).out.splitlines()[-1]  # nothing stored: the step is next
    assert not (ctx.argus_dir / "argus.db").exists()  # asking did not create the store
    call(ctx, "--grafana", "-", stdin=json.dumps(TWO_LOKI[1:]).encode())
    r = call(ctx)
    assert r.exit == 0, r.err
    assert "--grafana" not in r.out and "next:" not in r.out
    assert "loki-us" in r.out  # it says what is stored instead
    assert _uids(ctx) == {"loki": "loki-us", "tempo": "tempo-1"}


# ---------------------------------------------------------------- .argus/ kept out of git


def _git(cwd: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *argv], cwd=cwd, capture_output=True, text=True, check=False)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    assert _git(path, "init", "-q").returncode == 0
    return path


def test_setup_in_a_git_workspace_excludes_argus_locally_once(ctx: Ctx) -> None:
    _repo(ctx.workspace)
    (ctx.workspace / ".git" / "info" / "exclude").unlink(missing_ok=True)  # the template may not make one
    assert _git(ctx.workspace, "check-ignore", "-q", ".argus/").returncode == 1
    r = call(ctx)
    assert r.exit == 0, r.err
    assert _git(ctx.workspace, "check-ignore", "-q", ".argus/").returncode == 0
    assert "info/exclude" in r.out
    call(ctx)
    exclude = (ctx.workspace / ".git" / "info" / "exclude").read_text()
    assert exclude.splitlines().count(".argus/") == 1
    assert not (ctx.workspace / ".gitignore").exists()


def test_setup_keeps_what_info_exclude_already_holds(ctx: Ctx) -> None:
    _repo(ctx.workspace)
    exclude = ctx.workspace / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text("*.log")  # no final newline
    call(ctx)
    assert exclude.read_text() == "*.log\n.argus/\n"


def test_setup_in_a_linked_worktree_writes_the_shared_exclude(ctx: Ctx, tmp_path: Path) -> None:
    main = _repo(tmp_path / "main")
    (main / "f").write_text("x")
    _git(main, "add", "f")
    assert _git(main, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x").returncode == 0
    wt = tmp_path / "wt"
    assert _git(main, "worktree", "add", "-q", str(wt)).returncode == 0
    (wt / ".argus").mkdir()
    (wt / ".argus" / "config.toml").write_text(CONFIG)
    c = Ctx(wt)
    try:
        assert call(c).exit == 0
    finally:
        c.close()
    assert ".argus/" in (main / ".git" / "info" / "exclude").read_text().splitlines()
    assert _git(wt, "check-ignore", "-q", ".argus/").returncode == 0


def test_setup_in_a_subfolder_of_a_repo_writes_the_repo_exclude(tmp_path: Path, home: Path) -> None:
    repo = _repo(tmp_path / "repo")
    ws = repo / "qa" / "app"
    (ws / ".argus").mkdir(parents=True)
    (ws / ".argus" / "config.toml").write_text(CONFIG)
    c = Ctx(ws)
    try:
        assert call(c).exit == 0
    finally:
        c.close()
    assert ".argus/" in (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert _git(ws, "check-ignore", "-q", ".argus/").returncode == 0
    assert not (ws / ".git").exists()


def test_setup_outside_git_touches_no_git_file(ctx: Ctx) -> None:
    r = call(ctx)
    assert r.exit == 0 and "info/exclude" not in r.out
    assert not (ctx.workspace / ".git").exists()


def test_doctor_warns_when_git_does_not_ignore_argus(ctx: Ctx) -> None:
    call(ctx)
    assert _line(call(ctx, doctor=True).out, "git ignore").startswith("PASS")  # not a git work tree
    _repo(ctx.workspace)
    (ctx.workspace / ".git" / "info" / "exclude").unlink(missing_ok=True)
    line = _line(call(ctx, doctor=True).out, "git ignore")
    assert line.startswith("WARN") and "argus admin setup" in line
    call(ctx)
    assert _line(call(ctx, doctor=True).out, "git ignore").startswith("PASS")


# ---------------------------------------------------------------- admin doctor


def _line(out: str, name: str) -> str:
    return next(line for line in out.splitlines() if f" {name}:" in line)


def test_doctor_reports_every_check(ctx: Ctx) -> None:
    call(ctx)
    r = call(ctx, doctor=True)
    first = r.out.splitlines()[0]
    assert first.startswith("doctor:") and "PASS" in first
    for name in ("python", "sqlite", "wheels", "workspace", "config", "deny list", "browser dir", "acli", "daemon"):
        assert _line(r.out, name).split()[0] in ("PASS", "WARN", "FAIL"), name
    assert _line(r.out, "python").startswith("PASS")
    assert _line(r.out, "sqlite").startswith("PASS")
    assert _line(r.out, "deny list").startswith("WARN")
    assert _line(r.out, "daemon").startswith("WARN")
    assert r.exit == (1 if "\nFAIL" in r.out else 0)


def test_doctor_fails_on_a_non_empty_argus_browser_dir(ctx: Ctx) -> None:
    call(ctx)
    (ctx.data_dir / "browsers" / "chromium-1").mkdir(parents=True)
    r = call(ctx, doctor=True)
    assert _line(r.out, "browser dir").startswith("FAIL") and r.exit == 1


def test_doctor_notes_a_playwright_cache_and_leaves_it_alone(ctx: Ctx, home: Path) -> None:
    cache = home / ".cache" / "ms-playwright"
    (cache / "chromium-1").mkdir(parents=True)
    before = (cache.stat().st_mtime_ns, sorted(p.name for p in cache.iterdir()))
    r = call(ctx, doctor=True)
    assert _line(r.out, "ms-playwright").startswith("PASS ms-playwright: ") and "never used" in r.out
    assert (cache.stat().st_mtime_ns, sorted(p.name for p in cache.iterdir())) == before


def test_doctor_checks_the_vault(ctx: Ctx) -> None:
    call(ctx)
    ctx.data_dir.mkdir(parents=True)
    key = ctx.data_dir / "vault.key"
    key.write_bytes(b"k" * 48)
    key.chmod(0o644)
    r = call(ctx, doctor=True)
    assert _line(r.out, "vault key").startswith("FAIL")
    assert _line(r.out, "sign-in").startswith("WARN") and "not signed in" in _line(r.out, "sign-in")
    key.chmod(0o600)
    ctx.vault.put("login", b"{}")
    r = call(ctx, doctor=True)
    assert _line(r.out, "vault key").startswith("PASS") and _line(r.out, "sign-in").startswith("PASS")
    (ctx.argus_dir / "vault").chmod(0o755)
    assert "wider than 0700" in _line(call(ctx, doctor=True).out, "sign-in")


def test_doctor_without_a_policy_says_to_run_setup(ctx: Ctx) -> None:
    r = call(ctx, doctor=True)
    assert _line(r.out, "config").startswith("FAIL") and "admin setup" in _line(r.out, "config")


def test_doctor_flags_a_policy_that_disagrees_with_the_config(ctx: Ctx) -> None:
    call(ctx)
    assert _line(call(ctx, doctor=True).out, "policy").startswith("PASS")
    cfg = ctx.argus_dir / "config.toml"
    original = cfg.read_text()
    cfg.write_text(original.replace('"127.0.0.1:8123"', '"127.0.0.1:9000"'))
    assert _line(call(ctx, doctor=True).out, "policy").startswith("WARN")
    cfg.write_text(original + '\n[grafana]\nserver = "obs"\n[grafana.tools]\nquery_loki = "custom_loki"\n')
    assert _line(call(ctx, doctor=True).out, "policy").startswith("WARN")
    call(ctx)
    assert _line(call(ctx, doctor=True).out, "policy").startswith("PASS")


def test_doctor_names_the_drifted_policy_sections_and_none_of_their_values(ctx: Ctx) -> None:
    call(ctx)
    cfg = ctx.argus_dir / "config.toml"
    original = cfg.read_text()
    cfg.write_text(original.replace('"127.0.0.1:8123"', '"127.0.0.1:9000"'))
    line = _line(call(ctx, doctor=True).out, "policy")
    assert "differs from config.toml (staging_hosts)" in line and "9000" not in line and "8123" not in line
    cfg.write_text(original + '\n[grafana]\nserver = "obs"\n[grafana.tools]\nquery_loki = "custom_loki"\n')
    line = _line(call(ctx, doctor=True).out, "policy")
    assert "differs from config.toml (grafana)" in line and "custom_loki" not in line and "obs" not in line


def test_a_policy_file_that_is_no_json_object_differs_as_malformed(ctx: Ctx) -> None:
    assert ctx.config is not None
    for text in ("[]", "{not json", '"policy"'):
        assert pol.policy_diff_sections(text, ctx.config, ctx.data_dir) == ["malformed"]


@pytest.mark.parametrize(("tools", "status"), [(True, "PASS"), (False, "WARN")])
def test_doctor_reports_the_landlock_abi_and_the_bash_sandbox_tools(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, tools: bool, status: str
) -> None:
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: tools)
    monkeypatch.setattr(sandbox, "landlock_abi", lambda: 7)
    call(ctx)
    line = _line(call(ctx, doctor=True).out, "sandbox")
    assert line.startswith(status) and "Landlock ABI 7" in line
    assert ("apt install bubblewrap socat" in line) is not tools


def test_setup_sandbox_confines_bash_away_from_the_secrets_and_keeps_what_is_there(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: True)
    path = _settings(ctx)
    path.parent.mkdir()
    mine = {
        "excludedCommands": ["docker *"],
        "autoAllowBashIfSandboxed": True,
        "network": {"allowedDomains": ["a.test"]},
    }
    path.write_text(json.dumps({"sandbox": {**mine, "filesystem": {"denyRead": ["/keep"], "allowWrite": ["/w"]}}}))
    r = call(ctx, "--write-settings", "--sandbox")
    assert r.exit == 0 and "sandbox" in r.out, r.err
    box = json.loads(path.read_text())["sandbox"]
    secret = [ctx.argus_dir / "vault", ctx.argus_dir / "approvals", ctx.argus_dir / "guard_policy.json", ctx.data_dir]
    paths = [str(p.resolve()) for p in secret]
    assert box["enabled"] is True and box["autoAllowBashIfSandboxed"] is True, "the user's own choice is kept"
    assert box["excludedCommands"] == ["docker *", "argus", "argus *"] and box["network"] == mine["network"]
    assert box["filesystem"] == {"denyRead": ["/keep", *paths], "allowWrite": ["/w"], "denyWrite": paths}
    assert all(p.startswith("/") and not p.startswith("//") for p in paths)  # a sandbox path, not a Read() rule
    call(ctx, "--write-settings", "--sandbox")
    assert json.loads(path.read_text())["sandbox"] == box, "a second run adds nothing"


def test_setup_sandbox_on_a_fresh_settings_file_does_not_let_sandboxed_bash_skip_the_prompt(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: True)
    assert call(ctx, "--write-settings", "--sandbox").exit == 0
    doc = json.loads(_settings(ctx).read_text())
    assert doc["sandbox"]["enabled"] is True and doc["sandbox"]["autoAllowBashIfSandboxed"] is False
    assert "Bash(argus:*)" in doc["permissions"]["allow"]
    assert call(ctx, "--write-settings").exit == 0
    assert json.loads(_settings(ctx).read_text())["sandbox"] == doc["sandbox"], "a plain run leaves the block alone"


def test_write_settings_lets_argus_out_of_a_sandbox_without_turning_it_on(ctx: Ctx) -> None:
    """A sandbox the human turned on with /sandbox shut argus in: `--write-settings` wrote permission rules only."""
    assert 'sandbox.excludedCommands would get (with --write-settings) "argus" and "argus *"' in call(ctx).out
    r = call(ctx, "--write-settings")
    assert 'sandbox.excludedCommands now holds "argus" and "argus *"' in r.out and "restart" not in r.out
    assert json.loads(_settings(ctx).read_text())["sandbox"] == {"excludedCommands": ["argus", "argus *"]}
    mine = {"enabled": True, "network": {"allowedDomains": ["a.example.com"]}, "filesystem": {"denyRead": ["/keep"]}}
    _settings(ctx).write_text(json.dumps({"sandbox": mine}))
    call(ctx, "--write-settings")
    assert json.loads(_settings(ctx).read_text())["sandbox"] == mine | {"excludedCommands": ["argus", "argus *"]}


def test_doctor_fails_when_the_bash_sandbox_is_on_and_argus_is_not_excluded(ctx: Ctx) -> None:
    call(ctx)
    line = _line(call(ctx, doctor=True).out, "sandbox exclusion")
    assert line.startswith("PASS") and "sandbox off" in line
    _settings(ctx).parent.mkdir()
    _settings(ctx).write_text('{"sandbox": {"enabled": true}}')
    r = call(ctx, doctor=True)
    line = _line(r.out, "sandbox exclusion")
    assert (
        r.exit == 1
        and line.startswith("FAIL")
        and line.endswith(
            "`! argus admin setup --write-settings` once (it adds the sandbox exclusion; nothing else needs a retry)"
        )
    )
    call(ctx, "--write-settings")
    line = _line(call(ctx, doctor=True).out, "sandbox exclusion")
    assert line.startswith("PASS") and "sandbox.excludedCommands" in line


def test_setup_sandbox_refuses_without_the_tools_or_without_write_settings(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: False)
    r = call(ctx, "--write-settings", "--sandbox")
    assert r.exit == 1 and "apt install bubblewrap socat" in r.err
    assert not _settings(ctx).exists() and not (ctx.argus_dir / "guard_policy.json").exists(), "nothing was written"
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: True)
    assert "--write-settings" in call(ctx, "--sandbox").err
    assert call(ctx, "--grafana", "-", "--write-settings", "--sandbox", stdin=b"[]").exit == 2
    path = _settings(ctx)
    path.parent.mkdir()
    path.write_text('{"sandbox": {"filesystem": "nope"}}')
    assert call(ctx, "--write-settings", "--sandbox").exit == 1
    assert path.read_text() == '{"sandbox": {"filesystem": "nope"}}'


def test_doctor_checks_the_mapped_jira_fields_against_a_field_export(ctx: Ctx, tmp_path: Path) -> None:
    """[jira.fields] ids against .argus/jira_fields.json (Jira's field list, saved by the user); no Jira call."""
    call(ctx)
    assert _line(call(ctx, doctor=True).out, "jira fields") == "PASS jira fields: none mapped"
    cfg = ctx.argus_dir / "config.toml"
    mapped = '\n[jira.fields]\nacceptance_criteria = "customfield_10001"\nenvironment = "environment"\n'
    cfg.write_text(cfg.read_text() + mapped)
    export = ctx.argus_dir / "jira_fields.json"
    line = _line(call(ctx, doctor=True).out, "jira fields")
    assert line.startswith(f"WARN jira fields: not checked: no {export}") and "rest/api/3/field" in line
    fields = [{"id": "customfield_10001", "name": "Acceptance Criteria"}, {"id": "environment", "name": "Environment"}]
    export.write_text(json.dumps([*fields, {"id": "customfield_10002", "name": "Severity"}]))
    line = _line(call(ctx, doctor=True).out, "jira fields")
    assert line == (
        "PASS jira fields: acceptance_criteria = customfield_10001 (Acceptance Criteria), "
        "environment = environment (Environment)"
    )
    export.write_text(json.dumps(fields[:1]))
    line = _line(call(ctx, doctor=True).out, "jira fields")
    assert line.startswith("WARN jira fields: not in Jira's field list: environment = environment")
    export.write_text('{"not": "a list"}')
    assert _line(call(ctx, doctor=True).out, "jira fields").startswith("WARN jira fields: not checked: ")


def test_doctor_warns_on_bypass_permissions(ctx: Ctx) -> None:
    (ctx.workspace / ".claude").mkdir()
    (ctx.workspace / ".claude" / "settings.json").write_text('{"permissions": {"defaultMode": "bypassPermissions"}}')
    assert _line(call(ctx, doctor=True).out, "permission mode").startswith("WARN")


def test_doctor_checks_the_socket_dir_mode(ctx: Ctx, tmp_path: Path) -> None:
    (tmp_path / "run" / "argus").mkdir(parents=True)
    os.chmod(tmp_path / "run" / "argus", 0o740)
    assert _line(call(ctx, doctor=True).out, "socket dir").startswith("FAIL")
    assert "not private" in _line(call(ctx, doctor=True).out, "daemon")
    os.chmod(tmp_path / "run" / "argus", 0o700)
    assert _line(call(ctx, doctor=True).out, "socket dir").startswith("PASS")


def test_doctor_pings_the_daemon(ctx: Ctx, runtime: Path) -> None:
    call(ctx)
    assert _line(call(ctx, doctor=True).out, "daemon") == "WARN daemon: not running: any argus command starts it"
    with test_daemon.running(ctx.workspace) as (d, _):
        assert _line(call(ctx, doctor=True).out, "daemon").startswith("WARN daemon: on another argus version")
    with test_daemon.running(ctx.workspace) as (d, _):
        d.version = cli.version()
        assert _line(call(ctx, doctor=True).out, "daemon") == "PASS daemon: running, same version"


def test_doctor_prints_the_version_and_commit(ctx: Ctx) -> None:
    out = call(ctx, doctor=True).out
    assert out.splitlines()[0].startswith("doctor:")
    assert cli.about() in out.splitlines()[:2]
    assert cli.head(str(admin.CHECKOUT))[:12] in cli.about()


def test_doctor_self_tests_the_guard_without_logging_in_the_workspace(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    call(ctx)
    out = call(ctx, doctor=True).out
    assert _line(out, "guard script").startswith("PASS") and "hooks/guard.py" in _line(out, "guard script")
    assert _line(out, "guard self-test") == "PASS guard self-test: an explorer's coordinator command is denied"
    assert not (ctx.argus_dir / "guard").exists()  # the probe ran against a temp copy of the policy


def test_doctor_fails_a_guard_that_lets_the_probe_through(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "plugin"
    (root / "hooks").mkdir(parents=True)
    (root / "hooks" / "guard.py").write_text("import sys\nsys.stdin.read()\n")  # decides nothing
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    call(ctx)
    r = call(ctx, doctor=True)
    assert _line(r.out, "guard self-test").startswith("FAIL") and r.exit == 1
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "nowhere"))
    monkeypatch.setattr(admin, "CHECKOUT", tmp_path / "nowhere")
    out = call(ctx, doctor=True).out
    assert _line(out, "guard script").startswith("WARN") and " guard self-test:" not in out


def test_doctor_bench_prints_the_latency_table(ctx: Ctx) -> None:
    r = call(ctx, "--bench", doctor=True)
    assert "Path" in r.out and "--no-daemon store command" in r.out and "Bug search" in r.out


def test_doctor_imports_no_asyncio_or_playwright(ctx: Ctx) -> None:
    code = (
        "import sys\nfrom pathlib import Path\n"
        "from argus.surface import admin\nfrom argus.surface.context import Ctx, invoke\n"
        f"r = invoke(admin.admin_doctor, Ctx(Path({str(ctx.workspace)!r})), [])\n"
        "assert r.out.startswith('doctor:'), r\n"
        "print(sorted(m for m in ('asyncio', 'playwright') if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=os.environ)
    assert out.stdout.strip() == "[]"


def _cached(home: Path, version: str, text: bytes) -> Path:
    """A copy of the plugin in Claude Code's cache, as a GitHub marketplace install leaves it."""
    guard = home / ".claude" / "plugins" / "cache" / "argus" / "argus" / version / "hooks" / "guard.py"
    guard.parent.mkdir(parents=True)
    guard.write_bytes(text)
    for name in ("hooks.json", "gate.sh"):
        guard.with_name(name).write_bytes((admin.CHECKOUT / "hooks" / name).read_bytes())
    return guard


def test_doctor_passes_without_a_cached_plugin_copy(ctx: Ctx) -> None:
    line = _line(call(ctx, doctor=True).out, "plugin copy")
    assert line == (
        "PASS plugin copy: no cached copy (a marketplace added from a local folder loads this checkout in place)"
    )


def test_doctor_compares_the_cached_plugin_guard_with_the_checkout(ctx: Ctx, home: Path) -> None:
    mine = (admin.CHECKOUT / "hooks" / "guard.py").read_bytes()
    guard = _cached(home, "abc123", mine)
    assert _line(call(ctx, doctor=True).out, "plugin copy").startswith("PASS plugin copy: same as this checkout")
    guard.write_bytes(mine + b"# older\n")
    line = _line(call(ctx, doctor=True).out, "plugin copy")
    assert line.startswith("WARN plugin copy: ") and str(guard) in line
    assert "claude plugin marketplace update argus && claude plugin update argus@argus" in line
    assert "then /reload-plugins (or restart Claude Code)" in line
    assert guard.read_bytes() == mine + b"# older\n"  # read only


def test_doctor_judges_the_newest_cached_copy(ctx: Ctx, home: Path) -> None:
    """Claude Code may keep an older version's folder beside the one it runs: the newest decides."""
    mine = (admin.CHECKOUT / "hooks" / "guard.py").read_bytes()
    old = _cached(home, "old", b"# stale\n")
    _cached(home, "new", mine)
    os.utime(old, (1, 1))
    assert _line(call(ctx, doctor=True).out, "plugin copy").startswith("PASS plugin copy: same as this checkout")


def test_doctor_checks_truststore_and_resolves_symlinked_workspace_mounts(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "truststore" in admin.WHEELS
    link = tmp_path / "ws_link"
    link.symlink_to(ctx.workspace)
    resolved = str(ctx.workspace.resolve())
    real_read = Path.read_text

    def fake_mounts(self: Path, *a: object, **kw: object) -> str:
        if str(self) == "/proc/mounts":
            return f"none / ext4 rw 0 0\nC: {resolved} 9p rw 0 0\n"
        return real_read(self, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", fake_mounts)
    c = Ctx(link, data_dir=ctx.data_dir)
    assert _line(call(c, doctor=True).out, "workspace").startswith("FAIL workspace: 9p")


def test_doctor_fails_a_dangling_symlink_or_the_wrong_file_type(ctx: Ctx, tmp_path: Path) -> None:
    call(ctx)
    ctx.data_dir.mkdir(parents=True)
    ctx.vault.put("login", b"{}")
    ctx.profile.parent.mkdir(mode=0o700)
    profile, key, sock = ctx.profile, ctx.data_dir / "vault.key", tmp_path / "run" / "argus"
    profile.symlink_to(tmp_path / "gone")
    sock.parent.mkdir()
    sock.symlink_to(tmp_path / "gone")
    r = call(ctx, doctor=True)
    assert _line(r.out, "sign-in").startswith("WARN") and "must be a folder" in _line(r.out, "sign-in")
    assert _line(r.out, "socket dir").startswith("FAIL")
    profile.unlink()
    profile.write_bytes(b"")
    profile.chmod(0o700)
    assert "must be a folder" in _line(call(ctx, doctor=True).out, "sign-in")
    key.rename(tmp_path / "key")
    key.mkdir(mode=0o700)
    key.chmod(0o600)
    assert _line(call(ctx, doctor=True).out, "vault key").startswith("FAIL")
    key.chmod(0o700)
    key.rmdir()
    key.symlink_to(tmp_path / "gone")
    assert _line(call(ctx, doctor=True).out, "vault key").startswith("FAIL")


def test_doctor_shows_the_mode_owner_and_type_it_checked(ctx: Ctx, tmp_path: Path) -> None:
    """The guard refuses `ls -ld`/`stat` on these paths, so doctor says what it saw."""
    call(ctx)
    ctx.data_dir.mkdir(parents=True, exist_ok=True)
    ctx.vault.put("login", b"{}")
    key, vault, approvals = ctx.data_dir / "vault.key", ctx.argus_dir / "vault", ctx.argus_dir / "approvals"
    r = call(ctx, doctor=True).out
    assert _line(r, "vault key") == f"PASS vault key: {key}: regular file, mode 0600, yours"
    assert _line(r, "vault dir").startswith(f"PASS vault dir: {vault}: folder, mode 0700, yours")
    assert _line(r, "approvals") == f"PASS approvals: {approvals}: absent (made at the first Jira write token)"
    key.chmod(0o644)
    ctx.data_dir.chmod(0o775)
    vault.rename(tmp_path / "vault")
    vault.symlink_to(tmp_path / "vault")
    approvals.mkdir(mode=0o755)
    r = call(ctx, doctor=True).out
    assert _line(r, "vault key").startswith(f"FAIL vault key: {key}: regular file, mode 0644, yours: must be")
    assert _line(r, "data dir").startswith(f"FAIL data dir: {ctx.data_dir}: folder, mode 0775, yours: must be")
    assert _line(r, "vault dir").startswith(f"FAIL vault dir: {vault}: a symlink: must be")
    assert _line(r, "approvals").startswith(f"FAIL approvals: {approvals}: folder, mode 0755, yours: must be")


FOUND = {
    "seed": {
        "found": [
            {
                "kind": "unit",
                "create": {"method": "POST", "url": "/api/units"},
                "id_path": "id",
                "teardown": {"method": "DELETE", "url": "/api/units/{id}"},
            }
        ]
    }
}


def _recipes(ctx: Ctx) -> list[str]:
    env = WriteEnv(ctx.db(), ctx.cas, ctx.policy, ctx.config.seed, ctx.config.app.base_url, None)
    return [r.kind for r in env.active_recipes]


def test_discovered_seed_recipes_work_only_while_the_review_was_made_with_them(ctx: Ctx) -> None:
    found = ctx.argus_dir / "discovered.json"
    found.write_text(json.dumps(FOUND))
    call(ctx)
    assert ctx.config.seed.found[0].kind == "unit" and _recipes(ctx) == []  # kept at load, not used unreviewed
    call(ctx, "--deny-reviewed")
    assert parse_policy((ctx.argus_dir / "guard_policy.json").read_text()).deny.seed_digest == ctx.config.seed.digest
    assert ctx.config.seed.digest and _recipes(ctx) == ["unit"]
    found.write_text(json.dumps(FOUND).replace("/api/units", "/api/accounts"))
    assert _reviewed(ctx) > 0 and _recipes(ctx) == []  # changed with no new setup: nothing is used
    assert "deny" in pol.policy_diff_sections(
        (ctx.argus_dir / "guard_policy.json").read_text(), ctx.config, ctx.data_dir
    )
    call(ctx, "--write-settings")
    assert _reviewed(ctx) == 0 and _recipes(ctx) == []  # and a plain setup resets the review


def test_only_the_asked_kinds_of_grafana_source_are_looked_at() -> None:
    listing = [{"uid": "t1", "type": "tempo"}, {"uid": "t2", "type": "tempo"}, {"uid": "l1", "type": "loki"}]
    (found,) = observability.grafana_sources(listing, "service_name", kinds=("loki",))
    assert (found[0].kind, found[0].datasource_uid) == ("loki", "l1")
    with pytest.raises(ValueError, match="2 tempo datasources"):
        observability.grafana_sources(listing, "service_name")
    with pytest.raises(ValueError, match="no Loki or Tempo"):
        observability.grafana_sources(listing[:2], "service_name", kinds=("loki",))


@pytest.mark.parametrize("name", ["gate.sh", "hooks.json"])
def test_doctor_detects_old_entrypoint(ctx: Ctx, home: Path, name: str) -> None:
    guard = _cached(home, "one", (admin.CHECKOUT / "hooks/guard.py").read_bytes())
    guard.with_name(name).write_bytes(b"old")
    assert _line(call(ctx, doctor=True).out, "plugin copy").startswith("WARN")


@pytest.mark.parametrize("override", [True, False])
def test_packaged_doctor(ctx: Ctx, home: Path, monkeypatch: pytest.MonkeyPatch, override: bool) -> None:
    root = home / "runtime"
    for key, raw in workspace.runtime_files(admin.CHECKOUT).items():
        (root / key).parent.mkdir(parents=True, exist_ok=True)
        (root / key).write_bytes(raw)
    monkeypatch.setattr(admin, "CHECKOUT", root)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    if override:
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    call(ctx)
    out = call(ctx, doctor=True).out
    assert "PASS guard self-test" in out and str(root) in _line(out, "runtime directory")
    for role in ("explorer", "mapper"):
        assert f"model=inherit effort=inherit applied=argus:argus-{role}" in _line(out, role)
    guard = _cached(home, "broken", b"old")
    guard.with_name("gate.sh").unlink()
    line = _line(call(ctx, doctor=True).out, "plugin copy")
    assert "not compared" in line and "update" not in line
    for shell, expected in [
        ("exit 1", "shell failure"),
        ("exit 0", "silent approval"),
        ("echo '{}{}'", "malformed"),
        ("""echo '{"hookSpecificOutput":{},"hookSpecificOutput":{}}'""", "malformed"),
        ("""echo '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}'""", "incorrect"),
    ]:
        (root / "hooks/gate.sh").write_text(shell)
        assert expected in _line(call(ctx, doctor=True).out, "guard self-test")
