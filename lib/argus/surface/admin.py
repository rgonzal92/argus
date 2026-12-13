"""`admin setup`: guard_policy.json (0600, atomic), the Claude Code permission rules (printed; merged with
--write-settings, which also lets argus out of the Bash sandbox; --sandbox turns that sandbox on) and, with
`--grafana -`, the datasources.
`admin doctor`: checks that change nothing; no asyncio or playwright, so a browser channel is found with
shutil.which and wheels with find_spec."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import msgspec

from argus.codemap import discover
from argus.codemap.impact import MapFacts
from argus.core import policy as pol
from argus.core import sandbox
from argus.core.auth import AuthStatus
from argus.core.config import SESSION, WorkspaceConfig, channel_installed, parse_config, parse_policy
from argus.core.models import DoctorCheck
from argus.core.observability import grafana_sources
from argus.core.sanitize import mask
from argus.core.subagents import ROLES
from argus.integrations.vault import VaultError
from argus.store import agents, bugs, db, fs, grafana, navigation, pages
from argus.surface import cli, context, workspace
from argus.surface.context import Args, Ctx, Failure, Refused, Reply, Usage, write_file
from argus.views import setup
from argus.views.setup import CheckKind as K
from argus.views.setup import doctor_check as chk

WHEELS = ("msgspec", "blake3", "zstandard", "ast_grep_py", "playwright", "PIL", "cryptography", "truststore", "graphql")
LOCAL_SETTINGS = Path(".claude", "settings.json").with_suffix(".local.json")  # spelled so as not to read as a host
CHECKOUT = Path(cli.PKG).parents[1]  # this checkout: its hooks/ are the plugin's when it is installed from here
_PROBE = "argus run plan --answer 999999 probe"  # a coordinator-only command; the guard denies it to an explorer
_DENIED = "an explorer's coordinator command is denied"


def _git(ws: Path, *argv: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", "-C", str(ws), *argv], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _exclude(ws: Path, pattern: str = ".argus/") -> Path | None:
    """Add a Workspace path to the repo's info/exclude (shared by its worktrees; never .gitignore) when the workspace
    is in a git work tree that does not ignore it yet. The file it added the line to, or None."""
    where = _git(ws, "rev-parse", "--is-inside-work-tree", "--git-path", "info/exclude")
    lines = where.stdout.splitlines() if where and where.returncode == 0 else []
    if lines[:1] != ["true"] or len(lines) != 2 or _ignored(ws, pattern):
        return None
    if pattern != ".argus/":
        prefix = _git(ws, "rev-parse", "--show-prefix")
        if not prefix or prefix.returncode or len(prefix.stdout.splitlines()) != 1:
            raise ValueError("Cannot determine workspace path for Git exclusions")
        pattern = "/" + re.sub(r"([*?\[\\])", r"\\\1", prefix.stdout.rstrip("\n")) + pattern
    path = ws / lines[1]  # relative to the workspace, unless git printed an absolute path
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    with path.open("a", encoding="utf-8") as f:
        f.write(("\n" if text and not text.endswith("\n") else "") + pattern + "\n")
    return path


def _ignored(ws: Path, pattern: str = ".argus/") -> bool | None:
    """Whether git ignores the workspace path; None outside a git work tree (or without git)."""
    r = _git(ws, "check-ignore", "-q", pattern)
    return None if r is None or r.returncode not in (0, 1) else r.returncode == 0


def settings_rules(cfg: WorkspaceConfig, argus_dir: Path, data_dir: Path) -> dict[str, list[str]]:
    """Claude Code allow/ask/deny permission rules for `admin setup`."""
    g = cfg.grafana
    secret = [
        f"/{(argus_dir / 'vault').resolve()}/**",
        f"/{(argus_dir / 'approvals').resolve()}/**",
        f"/{data_dir.resolve()}/**",
        f"/{(argus_dir / 'guard_policy.json').resolve()}",
    ]
    # A later session can fall back to /tmp even when setup has XDG_RUNTIME_DIR.
    runtime = {f"//tmp/argus-{os.getuid()}/**", f"/{Path(cli.socket_path(str(argus_dir.parent))).parent.resolve()}/**"}
    return {
        "allow": [
            "Bash(argus:*)",
            "Edit(//tmp/**)",
            g.mcp_name(g.tools.list_datasources),
            g.mcp_name(g.tools.query_loki),
        ],
        "ask": ["Bash(argus bug publish --mint:*)", "Bash(argus admin setup:*)", "Bash(argus bug reconcile:*)"],
        "deny": [f"Read({p})" for p in secret]
        + [f"Edit({p})" for p in [*secret, *sorted(runtime)] if p.startswith("//tmp/")],
    }


def merge_settings(existing: object, rules: Mapping[str, list[str]]) -> dict[str, Any]:
    """Add missing permission rules without removing existing entries; ValueError on malformed JSON."""
    perms = existing.get("permissions", {}) if isinstance(existing, dict) else None
    if not isinstance(perms, dict) or not all(isinstance(perms.get(k, []), list) for k in rules):
        raise ValueError("expected a JSON object whose permissions hold lists of rules")
    merged = {k: perms.get(k, []) + [r for r in rules[k] if r not in perms.get(k, [])] for k in rules}
    return {**existing, "permissions": perms | merged} if isinstance(existing, dict) else {}


def _with(have: object, new: Sequence[str]) -> list[str]:
    """`have` and the entries of `new` it lacks; ValueError when it is no list."""
    if not isinstance(have, list):
        raise ValueError("expected a list of entries")
    return have + [v for v in new if v not in have]


def sandbox_settings(existing: object, secret: Sequence[Path] = ()) -> dict[str, Any]:
    """Claude Code's `sandbox` settings block. `argus` is always excluded from the Bash sandbox: it must reach its
    daemon, which holds the vault. With `secret` paths the sandbox is also turned on: a shell command may neither
    read nor write them, whatever it runs (a permission `Read` rule does not bind a shell); without, it is neither
    turned on nor off. Keeps the keys and list entries already there; ValueError when they are not the objects and
    lists Claude Code expects."""
    box = {} if existing is None else existing
    fs = box.get("filesystem", {}) if isinstance(box, dict) else None
    if not isinstance(box, dict) or not isinstance(fs, dict):
        raise ValueError("expected sandbox and its filesystem to be JSON objects")
    paths = [str(p.resolve()) for p in secret]  # plain absolute paths: the '//' form belongs to permission rules
    fs = fs | {key: _with(fs.get(key, []), paths) for key in ("denyRead", "denyWrite")}
    excluded = _with(box.get("excludedCommands", []), ["argus", "argus *"])
    if not secret:
        return box | {"excludedCommands": excluded}
    preset = {"autoAllowBashIfSandboxed": False}  # a sandboxed command still asks, unless the user chose otherwise
    return preset | box | {"enabled": True, "excludedCommands": excluded, "filesystem": fs}


def jira_fields(mapped: Mapping[str, str], export: object) -> tuple[bool, str]:
    """Validate [jira.fields] ids against Jira's exported field list."""
    items = export if isinstance(export, list) else []
    names = {d["id"]: str(d.get("name", "")) for d in items if isinstance(d, dict) and isinstance(d.get("id"), str)}
    if not names:
        return False, "not checked: expected a JSON list of {id, name}"
    if missing := [f"{r} = {f}" for r, f in mapped.items() if f not in names]:
        return False, f"not in Jira's field list: {', '.join(missing)}"
    return True, ", ".join(f"{r} = {f} ({names[f]})" for r, f in mapped.items())


def apply_workspace(plan: workspace.Plan, cli: Path) -> None:
    """Apply an approved Workspace change from the installed runtime."""

    root = plan.root
    ctx = context.Ctx(root)
    cfg = parse_config(plan.config)
    if plan.settings:
        merged = merge_settings(
            json.loads(workspace.read(root / workspace.SETTINGS) or b"{}"),
            settings_rules(cfg, ctx.argus_dir, ctx.data_dir),
        )
        sandbox_settings(merged.get("sandbox"))
    workspace.inspect_store(ctx.argus_dir / "argus.db")
    if plan.original:
        subprocess.run([cli, "admin", "daemon-stop"], cwd=root, check=True)
    folder = ctx.argus_dir
    folder.mkdir(mode=0o700, exist_ok=True)
    workspace.inspect_store(folder / "argus.db")
    if workspace.read(folder / "config.toml") != plan.original:
        raise ValueError("The configuration changed. Preview again.")
    legacy = plan.preview["backup_and_convert"]
    if legacy:
        backup = folder / f"config.toml.{workspace.digest(plan.original)[:12]}.bak"
        if not fs.exclusive_create(backup, plan.original) and workspace.read(backup) != plan.original:
            raise ValueError(f"Backup already exists with different content at {backup}")
        print(f"Backed up config at {backup}")
    if legacy or not plan.original:
        fs.atomic_write(folder / "config.toml", plan.config.encode())
    try:
        ctx.db()
        flags = ["--discover"] * plan.discover + ["--write-settings"] * plan.settings
        report = admin_setup(ctx, context.Args(flags), selected=plan.selected, reset_review=legacy)
        print(mask(report))
        for change in plan.agent_changes:
            if change.content:
                _exclude(root, str(change.path.relative_to(root)))
            change.apply()
        plan.state.update(workspace.snapshot(root, plan.settings))
        fs.atomic_write(folder / "setup.json", (json.dumps(plan.state, indent=2) + "\n").encode())
    except Exception:
        if legacy and workspace.read(folder / "config.toml") == plan.config.encode():
            fs.atomic_write(folder / "config.toml", plan.original)
        raise
    finally:
        ctx.close()


def admin_setup(
    ctx: Ctx, args: Args, *, selected: list[dict[str, str]] | None = None, reset_review: bool = False
) -> str:
    source, picks = args.opt("--grafana"), args.many("--uid") + args.many("--name")
    reviewed, write, boxed = args.flag("--deny-reviewed"), args.flag("--write-settings"), args.flag("--sandbox")
    learn = args.flag("--discover")
    args.finish(0, 0)
    cfg = ctx.config
    if learn and (reviewed or source is not None):
        raise Usage("--discover goes alone: read what it found, then run argus admin setup --deny-reviewed")
    change = _discover(ctx, selected) if learn else ""
    cfg = ctx.config
    if picks and source is None:
        raise Usage("--uid and --name pick a datasource for --grafana -")
    if boxed and (not write or source is not None):
        raise Usage("--sandbox goes with --write-settings, not --grafana: it is written into the settings file")
    if boxed and not sandbox.bwrap_available():
        why = "--sandbox: Claude Code's Bash sandbox needs bubblewrap and socat, and one is not on PATH"
        raise Refused(why, next_step="sudo apt install bubblewrap socat, then run this again")
    if source is not None:
        try:
            found = grafana_sources(json.loads(args.stdin()), cfg.grafana.service_label, picks)
        except ValueError as e:
            how = "argus admin setup --grafana @<file with the list_datasources reply> [--uid <uid> | --name <name>]"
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
    text, reviewed_ms = pol.guard_policy(
        cfg, None if reset_review else previous, ctx.data_dir, reviewed_ms=db.now_ms() if reviewed else None
    )
    write_file(path, text)
    rules = settings_rules(cfg, ctx.argus_dir, ctx.data_dir)
    if write:
        try:
            old = json.loads(settings.read_text(encoding="utf-8") if settings.exists() else "{}")
            merged = merge_settings(old, rules)
            secret = [*(ctx.argus_dir / n for n in ("vault", "approvals", "guard_policy.json")), ctx.data_dir]
            merged["sandbox"] = sandbox_settings(merged.get("sandbox"), secret if boxed else ())
        except ValueError as e:
            raise Refused(f"{settings}: {e}", next_step="fix it, or add the printed rules by hand") from None
        write_file(settings, json.dumps(merged, indent=2) + "\n")
    has_store = (ctx.argus_dir / context.STORE_FILE).exists()
    stored = [s for k in ("loki", "tempo") if has_store and (s := grafana.source(ctx.db(), k))]
    exc = _exclude(ctx.workspace)
    done = "\nBash sandbox on: shell commands cannot reach the secrets" * boxed
    hosts = cfg.app.staging_hosts
    report = setup.setup_report(path, reviewed_ms, rules, settings, write, stored=stored, excluded=exc, hosts=hosts)
    return change + report + done


def _discover(ctx: Ctx, selected: list[dict[str, str]] | None) -> str:
    """Write .argus/discovered.json from the local source and return its diff. A discovery the config cannot take
    is undone and refused."""
    path = ctx.argus_dir / context.DISCOVERED
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    mine = parse_config((ctx.argus_dir / "config.toml").read_text(encoding="utf-8"))
    new, change = discover.diff(old, discover.learn(ctx.db(), ctx.workspace, mine, selected=selected))
    write_file(path, new)
    if ctx.config and ctx.discovered_error:
        write_file(path, old) if old else path.unlink()
        raise Refused(ctx.discovered_error)
    return f"{change or 'discovered.json: nothing new'}\n"


def _sqlite_ok() -> bool:
    with closing(sqlite3.connect(":memory:")) as conn:
        try:
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
        except sqlite3.Error:
            return False
    return sqlite3.sqlite_version_info >= db.MIN_SQLITE


def _settings_mode(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("permissions", {}).get("defaultMode")
    except (OSError, ValueError, AttributeError):
        return None


def _daemon(ws: Path) -> tuple[bool, str]:
    request = json.dumps({"v": cli.version(), "op": "ping", "argv": [], "cwd": str(ws), "stdin": None}).encode()
    path = cli.socket_path(str(ws))
    folder = os.path.dirname(path)
    if os.path.lexists(folder) and not cli.private(folder):
        return False, "not pinged: the socket dir is not private"
    if (reply := cli.ask(path, request)) is None:
        return False, "not running"
    if reply[2] == context.EXIT_RELOAD:
        return False, "on another argus version"
    ok = reply[0] == "pong\n" and reply[2] == 0
    return ok, "running, same version" if ok else reply[1].strip() or f"ping exited {reply[2]}"


def _sign_ins(ctx: Ctx, daemon: bool) -> list[DoctorCheck]:
    try:
        saved = ctx.vault.names()
    except VaultError as e:
        return [chk(K.SIGN_IN, False, str(e))]
    profile = ctx.profile
    if SESSION not in saved:
        ok, detail = False, "not signed in"
    elif not fs.inspect_private(profile, is_dir=True, exact_mode=0o700):
        ok, detail = False, f"{fs.describe_path(profile)}; it must be a folder of yours with mode 0700"
    elif not daemon:
        ok, detail = True, "stored, not checked (no argus daemon to check it)"
    else:
        req = {"v": cli.version(), "op": "auth status", "argv": ["--json"], "cwd": str(ctx.workspace)}
        payload = json.dumps(req | {"stdin": None}).encode()
        out, err, code = cli.ask(cli.socket_path(str(ctx.workspace)), payload) or ("", "", 3)
        fallback = (err.removeprefix("argus: ").splitlines() or ["no reply"])[0]
        if code == context.EXIT_UNAVAILABLE:
            ok, detail = True, f"stored, not checked: {fallback}"
        else:
            try:
                row = msgspec.json.decode(out, type=AuthStatus)
            except msgspec.DecodeError:
                row = None
            ok = row is not None and row.signed_in
            detail = "signed in, checked live" if ok else setup.first_auth_problem(row, fallback)
    return [chk(K.SIGN_IN, ok, detail)]


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate hook field")
    return dict(pairs)


def _guard(ctx: Ctx) -> list[DoctorCheck]:
    """Run hooks/gate.sh on a synthetic explorer PreToolUse event: it must deny under agent.scope."""
    root = Path(os.environ.get("CLAUDE_PLUGIN_ROOT") or CHECKOUT).resolve()
    script = root / "hooks/guard.py"
    py = shutil.which("python3")
    try:
        for name in workspace.HOOKS:
            contents = (root / "hooks" / name).read_bytes()
            if name == "hooks.json":
                groups = json.loads(contents, object_pairs_hook=_unique)["hooks"]["PreToolUse"]
                commands = [
                    h["command"] for g in groups if g["matcher"] == "*" for h in g["hooks"] if h["type"] == "command"
                ]
                if commands != ['sh "${CLAUDE_PLUGIN_ROOT}/hooks/gate.sh"']:
                    raise ValueError
    except (ValueError, KeyError, TypeError):
        return [chk(K.GUARD_SELF_TEST, False, "malformed hooks.json")]
    except OSError as exc:
        kind = K.GUARD_SCRIPT if name == "guard.py" and isinstance(exc, FileNotFoundError) else K.GUARD_SELF_TEST
        return [chk(kind, False, str(exc))]
    raw = (ctx.argus_dir / "guard_policy.json").read_bytes() if (ctx.argus_dir / "guard_policy.json").is_file() else b""
    if not raw or py is None:
        return [chk(K.GUARD_SCRIPT, True, str(script))]
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / ".argus").mkdir()
        (Path(tmp) / ".argus" / "guard_policy.json").write_bytes(raw)
        ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": _PROBE}, "cwd": tmp}
        ev |= {"agent_id": "argus-doctor", "agent_type": "argus-explorer"}
        env = {"CLAUDE_PROJECT_DIR": tmp, "XDG_RUNTIME_DIR": f"{tmp}/run", "PATH": os.environ.get("PATH", "")}
        argv = ["sh", str(script.with_name("gate.sh").resolve())]
        try:
            r = subprocess.run(argv, input=json.dumps(ev), capture_output=True, text=True, env=env, cwd=tmp, timeout=10)
            if r.returncode or r.stderr:
                said = f"shell failure (exit {r.returncode}, stderr={bool(r.stderr)})"
            elif not r.stdout.strip():
                said = "silent approval"
            else:
                out = json.loads(r.stdout, object_pairs_hook=_unique)["hookSpecificOutput"]
                said = (
                    _DENIED
                    if (
                        out["hookEventName"] == "PreToolUse"
                        and out["permissionDecision"] == "deny"
                        and out["permissionDecisionReason"].startswith("argus guard [agent.scope]: ")
                    )
                    else "incorrect decision"
                )
        except subprocess.TimeoutExpired:
            said = "shell timed out"
        except OSError as exc:
            said = f"shell failure ({exc})"
        except (ValueError, TypeError, KeyError, AttributeError):
            said = "malformed hook output"
    ok = said == _DENIED
    return [chk(K.GUARD_SCRIPT, True, str(script)), chk(K.GUARD_SELF_TEST, ok, _DENIED if ok else said)]


def _plugin_copy() -> DoctorCheck:
    cache = Path.home() / ".claude" / "plugins" / "cache"
    try:
        copies = list(cache.glob("*/argus/*/hooks"))
        if not copies:
            msg = "no cached copy (a marketplace added from a local folder loads this checkout in place)"
            return chk(K.PLUGIN_COPY, True, msg)
        copies = [folder / "guard.py" for folder in copies]
        copies.sort(key=lambda g: g.stat().st_mtime_ns)
        same = [copies[-1].with_name(n).read_bytes() for n in workspace.HOOKS] == [
            (CHECKOUT / "hooks" / n).read_bytes() for n in workspace.HOOKS
        ]
    except OSError as e:
        return chk(K.COPY_UNKNOWN, False, f"not compared: {e}", name=K.PLUGIN_COPY.value)
    return chk(K.PLUGIN_COPY, same, f"same as this checkout ({copies[-1]})" if same else str(copies[-1]))


def _jira_fields(ctx: Ctx, mapped: dict[str, str]) -> DoctorCheck:
    """[jira.fields] against the field list the user saved; Jira itself is not asked."""
    if not mapped:
        return chk(K.JIRA_FIELDS, True, "none mapped")
    path = ctx.argus_dir / pol.FIELD_EXPORT
    try:
        ok, detail = jira_fields(mapped, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        ok, detail = False, f"not checked: no {path}"
    except (OSError, ValueError) as e:
        ok, detail = False, f"not checked: {path}: {e}"
    return chk(K.JIRA_FIELDS, ok, detail)


def _checks(ctx: Ctx) -> list[DoctorCheck]:
    """All doctor checks in report order."""
    missing = [w for w in WHEELS if find_spec(w) is None]
    sock = Path(cli.socket_path(str(ctx.workspace))).parent
    mounts = [m.split()[1:3] for m in Path("/proc/mounts").read_text(encoding="utf-8").splitlines()]
    under = [m for m in mounts if f"{ctx.workspace.resolve()}/".startswith(m[0].rstrip("/") + "/")]
    fstype = max(under, key=lambda m: len(m[0]))[1]
    browsers, cache = ctx.data_dir / "browsers", Path.home() / ".cache" / "ms-playwright"
    sjson = Path(".claude") / "settings.json"
    paths = (ctx.workspace / sjson, ctx.workspace / LOCAL_SETTINGS, Path.home() / sjson)
    perms_ok = all(_settings_mode(p) != "bypassPermissions" for p in paths)
    daemon_ok, daemon_msg = _daemon(ctx.workspace)
    ignored = _ignored(ctx.workspace)
    git_msg = "not in a git work tree" if ignored is None else ".argus/ ignored" if ignored else ".argus/ not ignored"
    try:
        cfg, policy, cfg_err = ctx.config, ctx.policy, ""
    except Failure as e:
        cfg, policy, cfg_err = None, None, e.reason
    pfile = ctx.argus_dir / "guard_policy.json"
    drift = pol.policy_diff_sections(pfile.read_text(encoding="utf-8"), cfg, ctx.data_dir) if cfg else []
    same = cfg is not None and not drift
    if cfg and policy:
        cfg_rows = [
            chk(
                K.CONFIG,
                True,
                "config.toml and guard_policy.json parse" + f"; {ctx.discovered_error}" * bool(ctx.discovered_error),
            ),
            chk(
                K.POLICY, same, "agrees with config.toml" if same else f"differs from config.toml ({', '.join(drift)})"
            ),
            chk(K.DENY_LIST, policy.deny.reviewed_ms > 0, "reviewed" if policy.deny.reviewed_ms else "not reviewed"),
        ]
        for role in ROLES:
            try:
                fields = cfg.subagents.get(role, {})
                detail = f"model={fields.get('model', 'inherit')} effort={fields.get('effort', 'inherit')}"
                definition = agents.applied(ctx.workspace, role)
                detail += f" applied={definition}"
                agents.applied(ctx.workspace, role, fields)
                cfg_rows.append(chk(K.CONFIG, True, detail, name=role))
            except ValueError as exc:
                cfg_rows.append(chk(K.CONFIG, False, f"{detail} {exc}", name=role))
    else:
        cfg_rows = [chk(K.CONFIG, False, cfg_err)]
    ch = cfg.browser.channel if cfg else None
    abi, tools = sandbox.landlock_abi(), sandbox.bwrap_available()
    have = "on PATH" if tools else "not both on PATH"
    boxed, out = cli.sandbox_state(str(ctx.workspace))
    box = '"argus *" is in sandbox.excludedCommands' if out else "Bash sandbox off in the settings files"
    return [
        chk(K.CONFIG, True, str(CHECKOUT.resolve()), name="runtime directory"),
        chk(K.PYTHON, sys.version_info >= (3, 12), sys.version.split()[0]),
        chk(K.SQLITE, _sqlite_ok(), sqlite3.sqlite_version),
        chk(K.WHEELS, not missing, ", ".join(missing) or "all installed"),
        chk(K.WORKSPACE, fstype not in ("9p", "drvfs", "v9fs"), f"{fstype} filesystem"),
        *cfg_rows,
        chk(K.BROWSER_DIR, not any(browsers.glob("*")), str(browsers)),
        chk(K.MS_PLAYWRIGHT, not cache.exists(), str(cache)),
        *([chk(K.BROWSER_CHANNEL, channel_installed(ch), ch)] if ch else []),
        chk(K.ACLI, bool(shutil.which("acli")), "on PATH"),
        *([_jira_fields(ctx, cfg.jira.fields.mapped())] if cfg else []),
        chk(
            K.VAULT_KEY,
            fs.inspect_private(ctx.data_dir / "vault.key", is_dir=False, exact_mode=0o600),
            fs.describe_path(ctx.data_dir / "vault.key"),
        ),
        chk(
            K.VAULT_DIR,
            fs.inspect_private(ctx.argus_dir / "vault", is_dir=True, loose_mask=0o077),
            fs.describe_path(ctx.argus_dir / "vault"),
        ),
        chk(
            K.DATA_DIR,
            fs.inspect_private(ctx.data_dir, is_dir=True, loose_mask=0o022),
            fs.describe_path(ctx.data_dir),
        ),
        chk(
            K.APPROVALS,
            fs.inspect_private(approved := ctx.argus_dir / "approvals", is_dir=True, loose_mask=0o077),
            fs.describe_path(approved)
            if os.path.lexists(approved)
            else f"{approved}: absent (made at the first Jira write token)",
        ),
        *(_sign_ins(ctx, daemon_ok) if cfg else []),
        chk(K.SOCKET_DIR, not os.path.lexists(sock) or cli.private(str(sock)), fs.describe_path(sock)),
        chk(K.DAEMON, daemon_ok, daemon_msg),
        chk(K.PYTHON3_FOR_HOOKS, bool(shutil.which("python3")), "on PATH"),
        chk(K.PERMISSION_MODE, perms_ok, "checked"),
        chk(K.GIT_IGNORE, ignored is not False, git_msg),
        *_guard(ctx),
        _plugin_copy(),
        chk(K.SANDBOX, tools, f"Landlock ABI {abi if abi > 0 else 'none'}, bubblewrap and socat {have}"),
        chk(K.SANDBOX_EXCLUSION, out or not boxed, box if out or not boxed else "Bash sandbox on, argus not excluded"),
    ]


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
    report, failed = setup.doctor_report(_checks(ctx), version=cli.about())
    return Reply(out=report + ("\n\n" + setup.bench_table(_bench(ctx)) if bench else ""), exit=int(failed))
