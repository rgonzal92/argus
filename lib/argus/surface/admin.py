"""`admin setup`: guard_policy.json (0600, atomic), the Claude Code permission rules (printed; merged with
--write-settings) and, with `--grafana -`, the datasources. `admin doctor`: checks that change nothing; no asyncio or
playwright, so a browser channel is found with shutil.which and wheels with find_spec."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path

from argus.codemap.impact import MapFacts
from argus.core.config import parse_policy
from argus.integrations.vault import VaultError
from argus.store import bugs, db, grafana, navigation, pages
from argus.surface import cli, context
from argus.surface.context import Args, Ctx, Failure, Refused, Reply, Usage, write_file
from argus.views import setup

WHEELS = ("msgspec", "blake3", "zstandard", "ast_grep_py", "playwright", "PIL", "cryptography", "truststore")
LOCAL_SETTINGS = Path(".claude", "settings.json").with_suffix(".local.json")  # spelled so as not to read as a host
CHANNELS = {
    "chrome": ("/opt/google/chrome/chrome", "google-chrome"),
    "msedge": ("/opt/microsoft/msedge/msedge", "microsoft-edge"),
}
CHECKOUT = Path(cli.PKG).parents[1]  # this checkout: its hooks/ are the plugin's when it is installed from here
_PROBE = "argus run plan --answer 999999 probe"  # a coordinator-only command; the guard denies it to an explorer
_DENIED = "an explorer's coordinator command is denied"


def _git(ws: Path, *argv: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", "-C", str(ws), *argv], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _exclude(ws: Path) -> Path | None:
    """Add `.argus/` to the repo's own info/exclude (shared by its worktrees; never .gitignore) when the workspace
    is in a git work tree that does not ignore it yet. The file it added the line to, or None."""
    where = _git(ws, "rev-parse", "--is-inside-work-tree", "--git-path", "info/exclude")
    lines = where.stdout.splitlines() if where and where.returncode == 0 else []
    if lines[:1] != ["true"] or len(lines) != 2 or _ignored(ws):
        return None
    path = ws / lines[1]  # relative to the workspace, unless git printed an absolute path
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    with path.open("a", encoding="utf-8") as f:
        f.write(("\n" if text and not text.endswith("\n") else "") + ".argus/\n")
    return path


def _ignored(ws: Path) -> bool | None:
    """Whether git ignores the workspace's .argus/; None outside a git work tree (or without git)."""
    r = _git(ws, "check-ignore", "-q", ".argus/")
    return None if r is None or r.returncode not in (0, 1) else r.returncode == 0


def admin_setup(ctx: Ctx, args: Args) -> str:
    source, picks = args.opt("--grafana"), args.many("--uid") + args.many("--name")
    reviewed, write = args.flag("--deny-reviewed"), args.flag("--write-settings")
    args.finish(0, 0)
    cfg = ctx.config
    if picks and source is None:
        raise Usage("--uid and --name pick a datasource for --grafana -")
    if source is not None:
        try:
            found = setup.grafana_sources(json.loads(args.stdin()), cfg.grafana.service_label, picks)
        except ValueError as e:
            how = "pipe the list_datasources reply to argus admin setup --grafana - [--uid <uid> | --name <name>]"
            raise Refused(f"--grafana: {e}", next_step=how) from None
        with db.write(ctx.db()):
            grafana.put_sources(ctx.db(), [s for s, _ in found])
        return setup.grafana_stored(found)
    path = ctx.argus_dir / "guard_policy.json"
    settings = (ctx.workspace / LOCAL_SETTINGS).resolve()  # a symlink is written through, and stays a link
    try:
        previous = parse_policy(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    text, reviewed_ms = setup.guard_policy(cfg, previous, ctx.data_dir, reviewed_ms=db.now_ms() if reviewed else None)
    write_file(path, text)
    rules = setup.settings_rules(cfg, ctx.argus_dir, ctx.data_dir)
    if write:
        try:
            old = json.loads(settings.read_text(encoding="utf-8") if settings.exists() else "{}")
            merged = setup.merge_settings(old, rules)
        except ValueError as e:
            raise Refused(f"{settings}: {e}", next_step="fix it, or add the printed rules by hand") from None
        write_file(settings, json.dumps(merged, indent=2) + "\n")
    has_store = (ctx.argus_dir / context.STORE_FILE).exists()  # asking must not create the store
    stored = [s for k in ("loki", "tempo") if has_store and (s := grafana.source(ctx.db(), k))]
    return setup.setup_report(
        path, reviewed_ms, rules, settings, write, stored=stored, excluded=_exclude(ctx.workspace)
    )


def _sqlite_ok() -> bool:
    with closing(sqlite3.connect(":memory:")) as conn:
        try:
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
        except sqlite3.Error:
            return False
    return sqlite3.sqlite_version_info >= db.MIN_SQLITE


def _private(path: Path, mode: int) -> bool:
    """Absent, or owned by this user with exactly this mode."""
    return not path.exists() or ((st := path.lstat()).st_uid == os.getuid() and st.st_mode & 0o777 == mode)


def _settings_mode(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("permissions", {}).get("defaultMode")
    except (OSError, ValueError, AttributeError):
        return None


def _daemon(ws: Path) -> tuple[bool, str]:
    """A ping over the socket, as the client sends it. A daemon on another code version answers 75 and then drains
    and exits, as it would for the next command."""
    request = json.dumps({"v": cli.version(), "op": "ping", "argv": [], "cwd": str(ws), "stdin": None}).encode()
    path = cli.socket_path(str(ws))
    folder = os.path.dirname(path)
    if os.path.lexists(folder) and not cli.private(folder):
        return False, "not pinged: the socket dir is not private"  # as the client: none is trusted in it
    if (reply := cli.ask(path, request)) is None:
        return False, "not running"
    if reply[2] == context.EXIT_RELOAD:
        return False, "on another argus version"
    ok = reply[0] == "pong\n" and reply[2] == 0
    return ok, "running, same version" if ok else reply[1].strip() or f"ping exited {reply[2]}"


def _sign_ins(ctx: Ctx, personas: list[str], daemon: bool) -> dict[str, tuple[bool, str]]:
    """'persona <name>' -> (passed, detail): the daemon's own `auth status <name>`, a live check, when it runs;
    else 'stored, not checked'. A persona without a vault entry is not signed in; one whose profile folder is not
    a private one of ours fails. 'persona sign-ins' stands in when the vault cannot be read or none is listed."""
    try:
        saved = set(ctx.vault.names())
    except VaultError as e:
        return {"persona sign-ins": (False, str(e))}
    found = {} if personas else {"persona sign-ins": (True, "no personas listed in [auth]")}
    for p in personas:
        profile = ctx.data_dir / "profiles" / p
        if p not in saved:
            found[f"persona {p}"] = (False, "not signed in")
        elif not _private(profile, 0o700):
            found[f"persona {p}"] = (False, f"{profile} must be a folder of yours with mode 0700")
        elif not daemon:
            found[f"persona {p}"] = (True, "stored, not checked (no argus daemon to check it)")
        else:
            ask = {"v": cli.version(), "op": "auth status", "argv": [p], "cwd": str(ctx.workspace), "stdin": None}
            out, err, code = cli.ask(cli.socket_path(str(ctx.workspace)), json.dumps(ask).encode()) or ("", "", 3)
            bad = [line for line in out.splitlines() if ": signed in (" not in line]  # the first check not passed
            said = (bad or err.removeprefix("argus: ").splitlines() or ["no reply"])[0]
            if code == context.EXIT_UNAVAILABLE:  # the daemon has no browser to check with
                found[f"persona {p}"] = (True, f"stored, not checked: {said}")
            else:
                found[f"persona {p}"] = (True, "signed in, checked live") if code == 0 else (False, said)
    return found


def _guard(ctx: Ctx) -> dict[str, tuple[bool, str]]:
    """Run hooks/guard.py as gate.sh does, on a synthetic PreToolUse event of an argus-explorer running _PROBE: it
    must deny it under agent.scope. ARGUS_WS and XDG_RUNTIME_DIR are a temp folder holding a copy of the policy,
    so the denial's log line and the guard's runtime folders never land in the workspace."""
    roots = [Path(r) for r in (os.environ.get("CLAUDE_PLUGIN_ROOT"), CHECKOUT) if r]
    script, py = next((g for r in roots if (g := r / "hooks" / "guard.py").is_file()), None), shutil.which("python3")
    if script is None:
        return {"guard script": (False, "no hooks/guard.py under " + " or ".join(map(str, roots)))}
    try:
        policy = (ctx.argus_dir / "guard_policy.json").read_bytes()
    except OSError:
        policy = b""  # the config check says what to do
    if not policy or py is None:
        return {"guard script": (True, str(script))}
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / ".argus").mkdir()
        (Path(tmp) / ".argus" / "guard_policy.json").write_bytes(policy)
        ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": _PROBE}, "cwd": tmp}
        ev |= {"agent_id": "argus-doctor", "agent_type": "argus-explorer"}
        env = {"ARGUS_WS": tmp, "XDG_RUNTIME_DIR": tmp, "PATH": os.environ.get("PATH", "")}
        argv = [py, "-I", "-S", str(script)]
        try:
            r = subprocess.run(
                argv, input=json.dumps(ev), capture_output=True, text=True, env=env, timeout=10, check=False
            )
            out = json.loads(r.stdout or "{}").get("hookSpecificOutput", {})
        except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
            out = {}
    said = f"{out.get('permissionDecision')}: {out.get('permissionDecisionReason')}" if out else "no decision"
    ok = out.get("permissionDecision") == "deny" and "[agent.scope]" in str(out.get("permissionDecisionReason"))
    return {"guard script": (True, str(script)), "guard self-test": (ok, _DENIED if ok else said)}


def _plugin_copy() -> tuple[bool, str]:
    """Claude Code runs a GitHub-marketplace plugin from its cache, not from this checkout: the newest cached
    hooks/guard.py must hold the same bytes as the checkout's. Read only."""
    cache = Path.home() / ".claude" / "plugins" / "cache"
    copies = sorted(cache.glob("*/argus/*/hooks/guard.py"), key=lambda g: g.stat().st_mtime_ns)
    if not copies:
        return True, "no cached copy (a marketplace added from a local folder loads this checkout in place)"
    try:
        same = copies[-1].read_bytes() == (CHECKOUT / "hooks" / "guard.py").read_bytes()
    except OSError as e:
        return False, f"not compared: {e}"
    return same, f"same as this checkout ({copies[-1]})" if same else str(copies[-1])


def _jira_fields(ctx: Ctx, mapped: dict[str, str]) -> tuple[bool, str]:
    """[jira.fields] against the field list the user saved; Jira itself is not asked."""
    if not mapped:
        return True, "none mapped"
    path = ctx.argus_dir / setup.FIELD_EXPORT
    try:
        export = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, f"not checked: no {path}"
    except (OSError, ValueError) as e:
        return False, f"not checked: {path}: {e}"
    return setup.jira_fields(mapped, export)


def _facts(ctx: Ctx) -> dict[str, tuple[bool, str]]:
    """Check name -> (passed, detail); views.setup.CHECKS says how bad a failure is and what to do."""
    missing = [w for w in WHEELS if find_spec(w) is None]
    sock = Path(cli.socket_path(str(ctx.workspace))).parent
    mounts = [m.split()[1:3] for m in Path("/proc/mounts").read_text(encoding="utf-8").splitlines()]
    under = [m for m in mounts if f"{ctx.workspace.resolve()}/".startswith(m[0].rstrip("/") + "/")]
    fs = max(under, key=lambda m: len(m[0]))[1]  # the type of the deepest mount holding the workspace
    browsers = ctx.data_dir / "browsers"
    cache = Path.home() / ".cache" / "ms-playwright"
    claude = (ctx.workspace / ".claude" / "settings.json", ctx.workspace / LOCAL_SETTINGS)
    found = {
        "python": (sys.version_info >= (3, 12), sys.version.split()[0]),
        "sqlite": (_sqlite_ok(), sqlite3.sqlite_version),
        "wheels": (not missing, ", ".join(missing) or "all installed"),
        "workspace": (fs not in ("9p", "drvfs", "v9fs"), f"{fs} filesystem"),
        "browser dir": (not any(browsers.glob("*")), str(browsers)),
        "ms-playwright": (not cache.exists(), str(cache)),
        "acli": (bool(shutil.which("acli")), "on PATH"),
        "vault key": (_private(ctx.data_dir / "vault.key", 0o600), str(ctx.data_dir / "vault.key")),
        "socket dir": (not sock.exists() or cli.private(str(sock)), str(sock)),
        "daemon": _daemon(ctx.workspace),
        "python3 for hooks": (bool(shutil.which("python3")), "on PATH"),
        "permission mode": (
            all(_settings_mode(p) != "bypassPermissions" for p in (*claude, Path.home() / ".claude" / "settings.json")),
            "checked",
        ),
    }
    try:
        cfg, policy = ctx.config, ctx.policy
    except Failure as e:
        return found | {"config": (False, e.reason)}
    mine = (cfg.app.staging_hosts, cfg.app.auth_hosts, setup.deny_entries(cfg.deny))
    same = (policy.staging_hosts, policy.auth_hosts, setup.deny_entries(policy.deny)) == mine
    return found | {
        "config": (True, "config.toml and guard_policy.json parse"),
        "policy": (same, "agrees with config.toml" if same else "differs from config.toml"),
        "deny list": (policy.deny.reviewed_ms > 0, "reviewed" if policy.deny.reviewed_ms else "not reviewed"),
        "browser channel": (any(map(shutil.which, CHANNELS[cfg.browser.channel])), cfg.browser.channel),
        **_sign_ins(ctx, [p.name for p in cfg.auth.personas], found["daemon"][0]),
        "jira fields": _jira_fields(ctx, cfg.jira.fields.mapped()),
    }


def _bench(ctx: Ctx) -> dict[str, float | None]:
    def mean(fn: Callable[[], object], n: int = 20) -> float:
        t0 = time.perf_counter()
        for _ in range(n):
            fn()
        return (time.perf_counter() - t0) * 1000 / n

    def cli() -> str:
        argv = [sys.executable, "-m", "argus.surface.cli", "--no-daemon", "ping"]
        return subprocess.run(argv, cwd=ctx.workspace, capture_output=True, text=True, check=False).stdout

    conn = ctx.db()
    page = next((p[0] for p in pages.listing(conn)), 0)
    return {
        "no_daemon": mean(cli, 3) if cli().startswith("pong") else None,
        "impact": mean(lambda: MapFacts(conn).impact_of_pages([page])),
        "locator": mean(lambda: navigation.get_locator(conn, page, "save")),
        "bug_search": mean(lambda: bugs.search(conn, "save button error")),
    }


def admin_doctor(ctx: Ctx, args: Args) -> Reply:
    bench = args.flag("--bench")
    args.finish(0, 0)
    ignored = _ignored(ctx.workspace)
    said = "not in a git work tree" if ignored is None else ".argus/ ignored" if ignored else ".argus/ not ignored"
    git = {"git ignore": (ignored is not False, said)}
    found = _facts(ctx) | git | _guard(ctx) | {"plugin copy": _plugin_copy()}
    report, failed = setup.doctor_report(found, version=cli.about())
    return Reply(out=report + ("\n\n" + setup.bench_table(_bench(ctx)) if bench else ""), exit=int(failed))
