"""Local Claude Code agent definitions. Only an approved Workspace update owns these files."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from argus.core.subagents import ROLES
from argus.store import fs

TEMPLATES = Path(__file__).resolve().parents[3] / "agents"


def _path(root: Path, role: str) -> Path:
    folder = root / ".claude" / "agents"
    if folder.parent.is_symlink() or folder.is_symlink():
        raise ValueError(f"Refusing a symbolic link in {folder}")
    return folder / f"argus-{role}.md"


def _hash(path: Path) -> str:
    try:
        return hashlib.sha256(fs.read_regular(path, 1 << 20)).hexdigest()
    except FileNotFoundError:
        return ""
    except fs.PathError as exc:
        raise ValueError(str(exc)) from exc


def _render(role: str, fields: dict[str, str]) -> bytes:
    template = (TEMPLATES / f"argus-{role}.md").read_bytes()
    header, body = template.split(b"\n---\n", 1)
    settings = "".join(f"\n{k}: {json.dumps(v)}" for k, v in sorted(fields.items()))
    return header + settings.encode() + b"\n---\n" + body


@dataclass
class Change:
    path: Path
    before: str
    content: bytes

    def apply(self) -> None:
        if self.path.parent.is_symlink() or self.path.parent.parent.is_symlink() or _hash(self.path) != self.before:
            raise ValueError(f"{self.path} changed. Preview again.")
        if not self.content:
            self.path.unlink()
        elif self.before:
            fs.atomic_write(self.path, self.content)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not fs.exclusive_create(self.path, self.content):
                raise ValueError(f"{self.path} already exists. Preview again.")


def plan(
    root: Path, settings: dict[str, dict[str, str]], previous: dict[str, str]
) -> tuple[dict[str, str], list[Change]]:
    hashes, changes = {}, []
    for role in ROLES:
        if role not in settings and role not in previous:
            continue
        path = _path(root, role)
        current = _hash(path)
        if current and current != previous.get(role):
            raise ValueError(f"Local agent conflict at {path}. Move your file before updating.")
        content = b""
        if role in settings:
            content = _render(role, settings[role])
            hashes[role] = hashlib.sha256(content).hexdigest()
        if current != hashes.get(role, ""):
            changes.append(Change(path, current, content))
    return hashes, changes


def applied(root: Path, role: str, expected: dict[str, str] | None = None) -> str:
    """Only use the last approved definition, even if config.toml has since changed."""
    marker = root / ".argus/setup.json"
    try:
        try:
            state = json.loads(fs.read_regular(marker, 1 << 20))
        except FileNotFoundError:
            state = {}
        saved = state.get("agent_hashes", {}).get(role)
        settings = state.get("subagents", {}).get(role, {})
        if bool(settings) != bool(saved):
            raise ValueError(f"Inconsistent {role} settings in {marker}. Run /argus:update.")
        if saved is not None:
            path = _path(root, role)
            if not saved or _hash(path) != saved:
                raise ValueError(f"Missing or modified {path}. Restore the applied file or run /argus:update.")
        if expected is not None and expected != settings:
            raise ValueError(f"Pending {role} settings. Run /argus:update.")
    except (AttributeError, OSError, fs.PathError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot verify {role} from {marker}: {exc}") from exc
    return f"argus-{role}" if saved else f"argus:argus-{role}"
