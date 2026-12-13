"""Plan a Workspace change without importing the runtime. Apply only the approved plan."""

import hashlib
import json
import os
import re
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from argus.codemap.sources import nested_roots, ownership_notes, repos
from argus.core import subagents
from argus.core.channels import find_channel
from argus.store import agents
from argus.store.preflight import Unfinished, check_idle

FORMAT = 1
SETTINGS = ".claude/settings.local.json"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(path: Path) -> bytes:
    if path.is_symlink():
        raise ValueError(f"Refusing a symbolic link at {path}")
    return path.read_bytes() if path.exists() else b""


def target(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme not in ("https", "http")
        or not parts.hostname
        or "@" in parts.netloc
        or parts.port == 0
        or parts.netloc.endswith(":")
        or re.search(r"[\s\\?#\x00-\x1f\x7f]", url)
        or "%" in parts.netloc
        or any(p in (".", "..") for p in unquote(parts.path).split("/"))
    ):
        raise ValueError("Use the staging app's HTTP(S) URL without credentials, a query or a fragment.")
    return url


def convert(text: str) -> str:
    """Remove legacy account fields. Refuse to guess if any other TOML value would change."""
    expected = tomllib.loads(text)
    expected.get("auth", {}).pop("personas", None)
    for key in ("recipes", "restores", "found"):
        for recipe in expected.get("seed", {}).get(key, ()):
            recipe.pop("persona", None)
    if expected.get("auth") == {}:
        expected.pop("auth")
    kept: list[str] = []
    section = ""
    pending = ""
    for line in text.splitlines(keepends=True):
        if not pending and line.lstrip().startswith("["):
            section = line.lstrip().lstrip("[").partition("]")[0].strip()
        if section == "auth.personas" and not line.lstrip().startswith("#") and line.strip():
            continue
        if (
            pending
            or (section == "auth" and re.match(r"^\s*personas\s*=", line))
            or (section in ("seed.recipes", "seed.restores", "seed.found") and re.match(r"^\s*persona\s*=", line))
        ):
            pending += line
            try:
                tomllib.loads(pending)
            except tomllib.TOMLDecodeError:
                continue
            pending = ""
            continue
        kept.append(line)
    updated = "".join(kept)
    actual = tomllib.loads(updated)
    if actual.get("auth") == {}:
        actual.pop("auth")
    if pending or actual != expected:
        raise ValueError("Cannot safely convert this TOML layout. Remove legacy account fields by hand.")
    return updated


HOOKS = ("guard.py", "gate.sh", "hooks.json")


def runtime_files(plugin: Path, *, legacy: bool = False) -> dict[str, bytes]:
    lib = plugin / "lib/argus"
    paths = [
        plugin / p
        for p in (
            "pyproject.toml",
            "uv.lock",
            ".python-version",
            *(f"hooks/{name}" for name in (HOOKS[:1] if legacy else HOOKS)),
            "lib/argus/store/schema.sql",
            "scripts/workspace.py",
        )
    ]
    paths.extend(lib.rglob("*.py"))
    return {str(p.relative_to(plugin)): p.read_bytes() for p in sorted(paths)}


def fingerprint(content: dict[str, bytes]) -> str:
    return hashlib.sha256(json.dumps({k: digest(v) for k, v in content.items()}, sort_keys=True).encode()).hexdigest()


def previous_cli(runtime: str) -> Path | None:
    if not re.fullmatch("[a-f0-9]{64}", runtime):
        return None
    dest = Path.home() / ".local/lib/argus" / runtime
    cli = dest / ".venv/bin/argus"
    try:
        if (
            dest.resolve() == dest
            and cli.resolve() == cli
            and os.access(cli, os.X_OK)
            and read(dest / ".runtime-id") == runtime.encode()
            and fingerprint(
                runtime_files(dest, legacy=all(not os.path.lexists(dest / "hooks" / name) for name in HOOKS[1:]))
            )
            == runtime
        ):
            return cli
    except (OSError, ValueError):
        pass
    return None


def mismatch(root: str, current: str, *, stopping: bool = False) -> str:
    marker = Path(root) / ".argus/setup.json"
    try:
        state = json.loads(read(marker) or b"{}")
        runtime = state.get("runtime")
        if runtime:
            if stopping and current != runtime:
                inspect_store(marker.parent / "argus.db")
                return ""
            cli = previous_cli(runtime)
            if not cli:
                return f"Restore matching installation {runtime} before continuing. Preserve .argus and its Run data."
            if runtime != current:
                return (
                    f"Workspace uses runtime {runtime}. Resume with {cli} run status. Finish cleanup before updating."
                )
            if state.get("verification") != 2:
                return "Use the matching plugin or run /argus:update after cleanup."
    except Unfinished as exc:
        return str(exc)
    except (OSError, ValueError, AttributeError, TypeError, sqlite3.Error):
        return "Cannot verify Workspace runtime. Restore setup.json before continuing."
    return ""


def inspect_store(path: Path) -> int:
    if path.is_symlink():
        raise ValueError(f"Refusing a symbolic link at {path}")
    if not path.exists():
        return 0
    # Opening a clean WAL database in mode=ro alone still creates -wal and -shm files.
    query = "?mode=ro" if Path(f"{path}-wal").exists() else "?mode=ro&immutable=1"
    with closing(sqlite3.connect(path.as_uri() + query, uri=True)) as conn:
        try:
            check_idle(conn)
        except Unfinished as exc:
            runtime = json.loads(read(path.parent / "setup.json") or b"{}").get("runtime", "")
            cli = previous_cli(runtime)
            resume = (
                f"Resume with {cli} run status {str(exc).split()[0]}"
                if cli
                else "Restore the matching installation before continuing"
            )
            raise Unfinished(
                f"{exc} Runtime {runtime or 'unknown'}. {resume}. Keep results and leases intact."
            ) from None
        return int(conn.execute("PRAGMA user_version").fetchone()[0])


def snapshot(root: Path, settings: bool) -> dict[str, str]:
    folder = root / ".argus"
    policy = json.loads(read(folder / "guard_policy.json") or b"{}")
    policy.get("deny", {}).pop("reviewed_ms", None)  # a person's review is not configuration drift
    return {
        "config": digest(read(folder / "config.toml")),
        "policy": digest(json.dumps(policy, sort_keys=True).encode()),
        "discovery": digest(read(folder / "discovered.json")),
        "settings": digest(read(root / SETTINGS)) if settings else "",
    }


@dataclass
class Plan:
    root: Path
    original: bytes
    config: str
    selected: list[dict[str, str]]
    settings: bool
    discover: bool
    state: dict[str, Any]
    preview: dict[str, Any]
    agent_changes: list[agents.Change]

    def approval(self) -> str:
        return digest(json.dumps([self.state, self.preview, self.config], sort_keys=True).encode())[:24]


def plan(
    root: Path,
    runtime: str,
    indexer: str,
    link: str,
    *,
    url: str | None,
    sources: list[dict[str, str]] | None,
    settings: bool | None,
) -> Plan:
    folder = root / ".argus"
    if folder.is_symlink() or (root / ".claude").is_symlink():
        raise ValueError("Use real Workspace directories for .argus and .claude.")
    old = read(folder / "config.toml")
    if url is not None and (folder / "config.toml").exists():
        raise ValueError("This Workspace already has a config. Use /argus:update.")
    if url is None and not old:
        raise ValueError("No configuration found. Run /argus:setup first.")
    marker = folder / "setup.json"
    previous = json.loads(read(marker)) if marker.exists() else {}
    if marker.exists() and (not isinstance(previous, dict) or previous.get("format") != FORMAT):
        raise ValueError("Unknown Workspace format. Check the installed plugin before updating.")
    browser = tomllib.loads(old.decode()).get("browser", {}) if old else {}
    channel = find_channel(browser.get("channel", "chrome"))
    if not channel:
        raise ValueError("Install system Chrome or Edge before setup.")
    config = (
        convert(old.decode()) if old else f"[app]\nbase_url = {json.dumps(target(url or ''), ensure_ascii=False)}\n"
    )
    if not old and channel != "chrome":
        config += f'\n[browser]\nchannel = "{channel}"\n'
    doc = tomllib.loads(config)
    base = target(doc.get("app", {}).get("base_url", ""))
    configured = doc.get("source_repos", [])
    if configured and sources is not None:
        raise ValueError("Edit the existing source_repos entries in config.toml to change these folders.")
    discovered = json.loads(read(folder / "discovered.json") or b"{}")
    if sources is None:
        sources = configured or previous.get("sources", discovered.get("source_repos"))
    if sources is None:
        sources = repos(root)
    if not isinstance(sources, list):
        raise ValueError("Sources must be a JSON list.")
    for repo in sources:
        if not isinstance(repo, dict) or not all(isinstance(repo.get(k), str) for k in ("id", "root", "role")):
            raise ValueError("Each source needs an id, root and role.")
        if not repo["id"] or not repo["root"] or repo["role"] not in {"frontend", "backend", "tests", "other"}:
            raise ValueError("Each source needs an id, root and role.")
        if not (root / repo["root"]).is_dir():
            raise ValueError(f"Source folder missing: {repo['root']}. Restore it or change the source selection.")
    if len({r["id"] for r in sources}) != len(sources):
        raise ValueError("Duplicate source id")
    write = previous.get("write_settings", True) if settings is None else settings
    if type(write) is not bool:
        raise ValueError("Invalid write_settings value in setup.json")
    if write:
        json.loads(read(root / SETTINGS) or b"{}")
    store = folder / "argus.db"
    current = snapshot(root, write)
    inputs = {key: doc.get(key) for key in ("codemap", "deny", "seed")}
    state = dict(
        format=FORMAT,
        runtime=runtime,
        verification=2,
        indexer=indexer,
        sources=sources,
        write_settings=write,
        mapping=digest(json.dumps(inputs, sort_keys=True).encode()),
        **current,
    )
    resolved = subagents.resolve(doc.get("subagents", {}))
    hashes, files = agents.plan(root, resolved, previous.get("agent_hashes", {}))
    if resolved or "agent_hashes" in previous:
        state.update(subagents=resolved, agent_hashes=hashes)
    changes = [key for key, value in state.items() if previous.get(key) != value]
    if files and "agent_hashes" not in changes:
        changes.append("agent_hashes")
    if not store.exists():
        changes.append("store")
    if link:
        changes.append("cli")
    refresh = bool(set(changes) & {"indexer", "mapping", "sources", "store", "discovery", "format"}) and bool(sources)
    legacy = bool(old and old != config.encode())
    if not sources and discovered.get("source_repos"):
        raise ValueError("Existing discovered sources would be lost. Select those folders before updating.")
    preview = {
        "workspace": str(root),
        "url": base,
        "browser": channel,
        "sources": sources,
        "changes": changes,
        "subagents": resolved,
        "agent_files": {
            str(f.path): ("remove" if not f.content else "replace" if f.before else "create") for f in files
        },
        "cli": link or "current",
        "runtime": runtime[:12],
        "previous": previous.get("runtime", "")[:12],
        "schema": inspect_store(store) if changes else None,
        "discover": refresh,
        "settings": "merge permissions and sandbox exclusions. Edit(//tmp/**) allows writes to shared /tmp, "
        "including other apps' writable files. Command restrictions still apply."
        if write
        else "leave unchanged",
        "backup_and_convert": legacy,
        "login_required": legacy or not old,
        "warnings": ownership_notes(nested_roots({r["id"]: (root / r["root"]).resolve() for r in sources}))
        if sources
        else ["No sources. Code mapping and automatic discovery will be limited."],
    }
    return Plan(root, old, config, sources, write, refresh, state, preview, files)
