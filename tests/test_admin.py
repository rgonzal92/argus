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
from argus.core.config import parse_policy
from argus.store import grafana
from argus.surface import admin, cli
from argus.surface.context import Ctx, Reply, invoke

runtime = test_daemon.runtime  # a fixture: a short XDG_RUNTIME_DIR, for a socket path under 108 bytes

CONFIG = """
[app]
staging_hosts = ["app.staging.example.com", "127.0.0.1:8123"]
auth_hosts = ["login.example.com"]

[auth]
personas = [{name = "admin"}]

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
    assert "mcp__grafana__list_datasources" in r.out and "admin setup --grafana -" in r.out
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
    assert doc["permissions"]["ask"] == ["Bash(argus bug publish --mint:*)", "Bash(argus admin setup:*)"]
    call(ctx, "--write-settings")
    again = json.loads(path.read_text())
    assert again == doc


def test_setup_denies_built_in_reads_of_the_secret_folders(ctx: Ctx) -> None:
    """Grep and Glob honour Read deny rules: they may not walk the vault, the approvals or the keyfile's folder."""
    path = _settings(ctx)
    assert call(ctx, "--write-settings").exit == 0
    deny = json.loads(path.read_text())["permissions"]["deny"]
    want = [ctx.argus_dir / "vault", ctx.argus_dir / "approvals", ctx.data_dir]
    assert deny == [f"Read(/{p.resolve()}/**)" for p in want] + [
        f"Read(/{(ctx.argus_dir / 'guard_policy.json').resolve()})"
    ]
    assert all(rule.startswith("Read(//") for rule in deny)  # '//' is an absolute path in a permission rule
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


def test_doctor_warns_on_a_playwright_cache_and_leaves_it_alone(ctx: Ctx, home: Path) -> None:
    cache = home / ".cache" / "ms-playwright"
    (cache / "chromium-1").mkdir(parents=True)
    before = (cache.stat().st_mtime_ns, sorted(p.name for p in cache.iterdir()))
    r = call(ctx, doctor=True)
    assert _line(r.out, "ms-playwright").startswith("WARN")
    assert (cache.stat().st_mtime_ns, sorted(p.name for p in cache.iterdir())) == before


def test_doctor_checks_the_vault(ctx: Ctx) -> None:
    call(ctx)
    ctx.data_dir.mkdir(parents=True)
    key = ctx.data_dir / "vault.key"
    key.write_bytes(b"k" * 48)
    key.chmod(0o644)
    r = call(ctx, doctor=True)
    assert _line(r.out, "vault key").startswith("FAIL")
    assert _line(r.out, "persona sign-ins").startswith("WARN") and "admin" in _line(r.out, "persona sign-ins")
    key.chmod(0o600)
    ctx.vault.put("admin", b"{}")  # auth login's entry: named for the persona
    r = call(ctx, doctor=True)
    assert _line(r.out, "vault key").startswith("PASS") and _line(r.out, "persona sign-ins").startswith("PASS")
    (ctx.argus_dir / "vault").chmod(0o755)
    assert "wider than 0700" in _line(call(ctx, doctor=True).out, "persona sign-ins")


def test_doctor_without_a_policy_says_to_run_setup(ctx: Ctx) -> None:
    r = call(ctx, doctor=True)
    assert _line(r.out, "config").startswith("FAIL") and "admin setup" in _line(r.out, "config")


def test_doctor_flags_a_policy_that_disagrees_with_the_config(ctx: Ctx) -> None:
    call(ctx)
    cfg = ctx.argus_dir / "config.toml"
    cfg.write_text(cfg.read_text().replace('"127.0.0.1:8123"', '"127.0.0.1:9000"'))
    assert _line(call(ctx, doctor=True).out, "policy").startswith("WARN")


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
