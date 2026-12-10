"""`admin setup`: guard_policy.json (0600, atomic), the Claude Code permission rules (printed; merged with
--write-settings) and, with `--grafana -`, the datasources. `admin doctor`: checks that change nothing; no asyncio or
playwright, so a browser channel is found with shutil.which and wheels with find_spec."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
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
from argus.surface.context import Args, Ctx, Failure, Refused, Reply, write_file
from argus.views import setup

WHEELS = ("msgspec", "blake3", "zstandard", "ast_grep_py", "playwright", "PIL", "cryptography")
LOCAL_SETTINGS = Path(".claude", "settings.json").with_suffix(".local.json")  # spelled so as not to read as a host
CHANNELS = {
    "chrome": ("/opt/google/chrome/chrome", "google-chrome"),
    "msedge": ("/opt/microsoft/msedge/msedge", "microsoft-edge"),
}


def admin_setup(ctx: Ctx, args: Args) -> str:
    source = args.opt("--grafana")
    reviewed, write = args.flag("--deny-reviewed"), args.flag("--write-settings")
    args.finish(0, 0)
    cfg = ctx.config
    if source is not None:
        try:
            found = setup.grafana_sources(json.loads(args.stdin()), cfg.grafana.service_label)
        except ValueError as e:
            raise Refused(
                f"--grafana: {e}", next_step="pipe the list_datasources reply to argus admin setup --grafana -"
            ) from None
        with db.write(ctx.db()):
            grafana.put_sources(ctx.db(), found)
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
    return setup.setup_report(path, reviewed_ms, rules, settings, write)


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


def _signed_out(ctx: Ctx, personas: list[str]) -> tuple[bool, str]:
    try:
        missing = [p for p in personas if p not in ctx.vault.names()]
    except VaultError as e:
        return False, str(e)
    return not missing, ", ".join(missing) or "every persona signed in"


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
    under = [m for m in mounts if f"{ctx.workspace}/".startswith(m[0].rstrip("/") + "/")]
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
        "persona sign-ins": _signed_out(ctx, [p.name for p in cfg.auth.personas]),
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
    report, failed = setup.doctor_report(_facts(ctx))
    return Reply(out=report + ("\n\n" + setup.bench_table(_bench(ctx)) if bench else ""), exit=int(failed))
