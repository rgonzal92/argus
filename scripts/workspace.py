#!/usr/bin/env -S python3 -IB
"""Bootstrap the exact installed plugin, even from a cache without Git metadata."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

if sys.version_info < (3, 12):  # noqa: UP036 - checked before uv runs
    sys.exit("Argus requires Python 3.12 or newer.")
PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
from argus.store import fs  # noqa: E402
from argus.surface import workspace  # noqa: E402


def files() -> dict[str, bytes]:
    lib = PLUGIN / "lib/argus"
    paths = [
        PLUGIN / p
        for p in (
            "pyproject.toml",
            "uv.lock",
            ".python-version",
            "hooks/guard.py",
            "lib/argus/store/schema.sql",
            "scripts/workspace.py",
        )
    ]
    paths.extend(lib.rglob("*.py"))
    return {str(p.relative_to(PLUGIN)): p.read_bytes() for p in sorted(paths)}


def fingerprint(content: dict[str, bytes]) -> str:
    return hashlib.sha256(
        json.dumps({k: workspace.digest(v) for k, v in content.items()}, sort_keys=True).encode()
    ).hexdigest()


def install(dest: Path, content: dict[str, bytes]) -> None:
    fs.ensure_private_dir(dest.parent)
    fs.ensure_private_dir(dest)
    for rel, data in content.items():
        fs.atomic_write(dest / rel, data)
    env = {k: v for k, v in os.environ.items() if k not in ("UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV", "PYTHONPATH")}
    subprocess.run(["uv", "sync", "--frozen", "--native-tls", "--no-build", "--no-dev"], cwd=dest, env=env, check=True)
    if not os.access(dest / ".venv/bin/argus", os.X_OK):
        raise RuntimeError("uv did not install the CLI. Check the project environment.")
    fs.atomic_write(dest / ".runtime-id", dest.name.encode())


def link_change(link: Path, cli: Path) -> str:
    if not link.is_symlink():
        if link.exists():
            raise ValueError(f"An unrelated file occupies {link}. Move it before continuing.")
        return f"Create {link}"
    old = link.resolve()
    if old == cli:
        return ""
    if old.parts[-3:] != (".venv", "bin", "argus") or not (old.parents[2] / "lib/argus/surface/cli.py").is_file():
        raise ValueError(f"Cannot verify the existing link at {link}. It will not be replaced.")
    return f"Switch {link} from {old}"


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("action", choices=("setup", "update"))
    parser.add_argument("--url")
    parser.add_argument("--sources", help="JSON list of {id, root, role} objects, or [] to skip")
    parser.add_argument("--settings", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--apply", metavar="PREVIEW_ID")
    # The installed interpreter receives the choices as data on stdin. Validate them and the preview again.
    args = parser.parse_args(json.load(sys.stdin) if sys.argv[1:] == ["--apply", "-"] else None)
    if (args.action == "setup") != (args.url is not None):
        parser.error("setup requires --url. update uses the existing URL.")
    root = Path.cwd()
    root = next((p for p in (root, *root.parents) if (p / ".argus").is_dir()), root)
    content = files()
    runtime = fingerprint(content)
    indexer = fingerprint({k: v for k, v in content.items() if "/codemap/" in k or k.endswith("schema.sql")})
    local = Path.home() / ".local"
    dest = local / "lib/argus" / runtime
    cli = dest / ".venv/bin/argus"
    link = local / "bin/argus"
    change = link_change(link, cli)
    ready = (
        os.access(cli, os.X_OK)
        and workspace.read(dest / ".runtime-id") == runtime.encode()
        and all(workspace.read(dest / p) == data for p, data in content.items())
    )
    if not ready and not shutil.which("uv"):
        raise ValueError("Install uv and put it on PATH before setup.")
    plan = workspace.plan(
        root,
        runtime,
        indexer,
        change or ("" if ready else "repair runtime"),
        url=args.url,
        sources=json.loads(args.sources) if args.sources is not None else None,
        settings=args.settings,
    )
    if str(link.parent) not in os.get_exec_path() or shutil.which("argus") not in (None, str(link), str(cli)):
        plan.preview["warnings"].append(f"Put {link.parent} first on PATH before running argus.")
    if not plan.preview["changes"]:
        for warning in plan.preview["warnings"]:
            print(warning)
        print("Workspace is current. No changes.")
        return
    if not args.apply:
        print(json.dumps(dict(plan.preview, preview_id=plan.approval()), indent=2))
        return
    if args.apply != plan.approval():
        raise ValueError("The preview changed. Review it again before applying.")
    if not ready:
        install(dest, content)
    if not ready and not change:
        print("CLI repaired. Run update again to check the Workspace.")
        return
    if Path(sys.prefix) != dest / ".venv":
        python = dest / ".venv/bin/python"
        result = subprocess.run(
            [python, "-IB", str(__file__), "--apply", "-"], input=json.dumps(sys.argv[1:]).encode(), check=False
        )
        sys.exit(result.returncode)
    from argus.surface import admin, context

    try:
        admin.apply_workspace(plan, cli)
    except context.Failure as exc:
        sys.exit(context.reply_for(exc).err)
    if change:
        link.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=link.parent) as tmp:
            new = Path(tmp) / "argus"
            new.symlink_to(cli)
            if link_change(link, cli) != change:
                raise ValueError("CLI link changed. Preview again.")
            os.replace(new, link)
    print(f"Workspace ready. CLI at {link}. Run argus admin doctor.")


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        RuntimeError,
        TypeError,
        AttributeError,
        KeyError,
        OSError,
        sqlite3.Error,
        subprocess.CalledProcessError,
        fs.PathError,
    ) as error:
        sys.exit(f"Argus setup stopped: {error}")
