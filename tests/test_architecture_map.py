"""docs/ARGUS_ARCHITECTURE_MAP.md is generated from the source: the layers, each module with the first sentence of
its docstring and its public names, the imports between argus modules, the CLI's OPS table and the hook events.
It has no line counts, so only a change of structure makes it stale. The test fails when the file differs from
what the source gives; `ARGUS_UPDATE_MAP=1 uv run pytest tests/test_architecture_map.py` rewrites it."""

import ast
import json
import os
import re
from pathlib import Path

from argus.surface import cli
from conftest import ROOT
from test_architecture_dag import LAYER

LIB = ROOT / "lib" / "argus"
MAP = ROOT / "docs" / "ARGUS_ARCHITECTURE_MAP.md"
REGENERATE = "ARGUS_UPDATE_MAP=1 uv run pytest tests/test_architecture_map.py"


def _module(path: Path) -> str:
    parts = path.relative_to(LIB.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _modules() -> dict[str, tuple[Path, ast.Module]]:
    return {_module(p): (p, ast.parse(p.read_text(encoding="utf-8"))) for p in sorted(LIB.rglob("*.py"))}


def first_sentence(tree: ast.Module) -> str:
    """The docstring's first sentence, within its first paragraph, on one line."""
    doc = ast.get_docstring(tree) or ""
    para = " ".join(doc.split("\n\n")[0].split())
    m = re.match(r"(.+?\.)(?:\s|$)", para)
    return (m.group(1) if m else para).strip()


def public_names(tree: ast.Module) -> list[str]:
    """`__all__` when the module sets it, else its top-level functions, classes and assigned names without a
    leading underscore, in source order."""
    names: list[str] = []
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.TypeAlias):
            targets = [node.name]
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets) and isinstance(node, ast.Assign):
            return [str(v) for v in ast.literal_eval(node.value)]
        names += [n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)]
    return [n for n in dict.fromkeys(names) if not n.startswith("_")]


def argus_imports(tree: ast.Module, known: set[str]) -> list[str]:
    """The argus modules this one imports: `from argus.x import y` names argus.x.y when that is a module."""
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "argus"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "argus":
            base = str(node.module)
            found += [f"{base}.{a.name}" if f"{base}.{a.name}" in known else base for a in node.names]
    return sorted(set(found))


def _layer(module: str) -> str:
    parts = module.split(".")
    return parts[1] if len(parts) > 1 else "argus"


def render() -> str:
    mods = _modules()
    known = set(mods)
    out = [
        "# argus architecture map",
        "",
        "Generated from the source by `tests/test_architecture_map.py`; do not edit it by hand. After a change of",
        f"structure, regenerate it: `{REGENERATE}`.",
        "",
        "## Layers",
        "",
        "A layer imports only from layers of a lower level, and surface also from views",
        "(`tests/test_architecture_dag.py`). `hooks/` imports the standard library only.",
        "",
        "| Layer | Level |",
        "|---|---|",
        *(f"| {name} | {level} |" for name, level in sorted(LAYER.items(), key=lambda kv: (kv[1], kv[0]))),
        "",
        "## Modules",
    ]
    for layer in sorted(LAYER, key=lambda k: (LAYER[k], k)):
        out += ["", f"### {layer} (level {LAYER[layer]})", ""]
        for name, (_, tree) in mods.items():
            if _layer(name) != layer or name == f"argus.{layer}":
                continue
            summary, public = first_sentence(tree), public_names(tree)
            out.append(f"- `{name}`" + (f": {summary}" if summary else ""))
            out += [f"  - public: {', '.join(f'`{n}`' for n in public)}"] if public else []
    guard = ast.parse((ROOT / "hooks" / "guard.py").read_text(encoding="utf-8"))
    out += ["", "### hooks (standard library only)", "", f"- `hooks/guard.py`: {first_sentence(guard)}"]
    out += [f"  - public: {', '.join(f'`{n}`' for n in public_names(guard))}"]
    out += ["- `hooks/gate.sh`: " + (ROOT / "hooks" / "gate.sh").read_text(encoding="utf-8").splitlines()[1][2:]]
    out += ["", "## Imports between argus modules", "", "| Module | Imports |", "|---|---|"]
    for name, (_, tree) in mods.items():
        if deps := argus_imports(tree, known):
            out.append(f"| `{name}` | {', '.join(f'`{d}`' for d in deps)} |")
    out += [
        "",
        "## Operations (`surface/cli.py` OPS)",
        "",
        "| Op | Handler | Daemon only | Reads stdin | Body word | Unbooked | Daemon form |",
        "|---|---|---|---|---|---|---|",
    ]
    for op in sorted(cli.OPS):
        flags = (cli.DAEMON_ONLY, cli.READS_STDIN, cli.BODY_WORD, cli.UNBOOKED, cli.DAEMON_FORM)
        out.append(
            f"| `{op}` | `{cli.OPS[op][0]}` | " + " | ".join("yes" * bool(cli.OPS[op][1] & f) for f in flags) + " |"
        )
    out += ["", "## Hook events (`hooks/hooks.json`)", "", "| Event | Matcher | Command | Timeout (s) |"]
    out.append("|---|---|---|---|")
    for event, entries in json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"].items():
        for entry in entries:
            for hook in entry["hooks"]:
                matcher = str(entry["matcher"]).replace("|", "\\|")
                out.append(f"| {event} | `{matcher}` | `{hook['command']}` | {hook.get('timeout', '')} |")
    return "\n".join(out) + "\n"


def test_the_architecture_map_is_current() -> None:
    text = render()
    if os.environ.get("ARGUS_UPDATE_MAP") == "1":
        MAP.write_text(text, encoding="utf-8")
    current = MAP.read_text(encoding="utf-8") if MAP.exists() else ""
    assert current == text, f"{MAP.relative_to(ROOT)} is stale: {REGENERATE}"


def test_the_map_names_every_module_and_op() -> None:
    text = render()
    assert all(f"`{m}`" in text for m in _modules() if m.count(".") > 1)
    assert all(f"| `{op}` |" in text for op in cli.OPS)
    assert not re.search(r"\b\d[\d,]* lines\b", text)  # no line counts: they would make it stale on every edit


def test_public_names_and_imports_are_read_from_the_source() -> None:
    tree = ast.parse(
        '"""Doc. More."""\nimport argus.core.ids\nfrom argus.store import db, nope\n'
        "X = 1\n_y = 2\ndef f(): ...\nclass C: ...\n"
    )
    assert first_sentence(tree) == "Doc."
    assert public_names(tree) == ["X", "f", "C"]
    assert argus_imports(tree, {"argus.store.db"}) == ["argus.core.ids", "argus.store", "argus.store.db"]
