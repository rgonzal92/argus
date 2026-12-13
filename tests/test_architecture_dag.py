"""The layer rules of the roadmap, enforced on the source: downward-only imports, no imports inside
functions, no forbidden or undeclared dependencies, and a standard-library-only hooks/ directory."""

import ast
import re
import sys
import tomllib
from pathlib import Path

from conftest import ROOT

LIB = ROOT / "lib" / "argus"
HOOKS = ROOT / "hooks"
LAYER = {"core": 0, "store": 1, "engine": 2, "codemap": 2, "integrations": 2, "views": 3, "surface": 3}
FORBIDDEN = {
    "pydantic",
    "marshmallow",
    "mcp",
    "fastembed",
    "sqlite_vec",
    "chromadb",
    "sqlalchemy",
    "onnxruntime",
    "huggingface_hub",
    "transformers",
    "torch",
    "cv2",
    "scipy",
    "tree_sitter_language_pack",
}
THIRD_PARTY = {
    "msgspec",
    "blake3",
    "zstandard",
    "ast_grep_py",
    "playwright",
    "PIL",
    "cryptography",
    "truststore",
    "graphql",
}
CORE_THIRD_PARTY = {"msgspec", "blake3"}  # core: no heavy imports
DYNAMIC_IMPORT_ALLOWED = {LIB / "surface" / "cli.py"}


def _py(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py")) if root.exists() else []


def _imports(tree: ast.Module) -> list[tuple[str, ast.stmt]]:
    out: list[tuple[str, ast.stmt]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [(a.name, node) for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.append((node.module, node))
        elif isinstance(node, ast.ImportFrom):
            out.append(("." * node.level + (node.module or ""), node))
    return out


def _top_level_import_nodes(tree: ast.Module) -> set[int]:
    ok: set[int] = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            ok.add(id(node))
        elif isinstance(node, ast.If) and ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}:
            ok |= {id(n) for n in node.body if isinstance(n, (ast.Import, ast.ImportFrom))}
    return ok


def _layer_of(path: Path) -> str:
    return path.relative_to(LIB).parts[0]


def test_lib_imports_follow_the_dag() -> None:
    problems = []
    for path in _py(LIB):
        if path.parent == LIB:
            if path.name != "__init__.py":
                problems.append(f"{path.relative_to(ROOT)}: module outside every layer; move it into one")
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        top = _top_level_import_nodes(tree)
        own = _layer_of(path)
        for name, node in _imports(tree):
            where = f"{path.relative_to(ROOT)}:{node.lineno}"
            if id(node) not in top:
                problems.append(f"{where}: import inside a function or block ({name})")
            if name.startswith("."):
                problems.append(f"{where}: relative import ({name}); use absolute argus.* imports")
                continue
            root = name.split(".")[0]
            if root in FORBIDDEN:
                problems.append(f"{where}: forbidden dependency {root}")
            elif root == "argus":
                target = name.split(".")[1] if "." in name else ""
                if target not in LAYER:
                    problems.append(f"{where}: import of unknown argus package {name}")
                elif target != own and not (LAYER[target] < LAYER[own] or (own == "surface" and target == "views")):
                    problems.append(f"{where}: {own} (L{LAYER[own]}) may not import {target} (L{LAYER[target]})")
            elif root not in sys.stdlib_module_names:
                allowed = CORE_THIRD_PARTY if own == "core" else THIRD_PARTY
                if root not in allowed:
                    problems.append(f"{where}: {root} is not an allowed dependency of {own}")
    assert not problems, "\n".join(problems)


def test_dynamic_imports_only_in_the_cli_fallback() -> None:
    problems = []
    for path in _py(LIB):
        if path in DYNAMIC_IMPORT_ALLOWED:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                fn = ast.unparse(node.func)
                if fn in {"importlib.import_module", "import_module", "__import__"}:
                    problems.append(f"{path.relative_to(ROOT)}:{node.lineno}: {fn}")
    assert not problems, "\n".join(problems)


def engine_import_findings(path: Path, source: str) -> list[str]:
    """The engine drives the browser only through injected ports, and only the pre-pass runs an event loop."""
    found = []
    for name, node in _imports(ast.parse(source)):
        root = name.split(".")[0]
        if root == "playwright":
            found.append(f"{node.lineno}: playwright; the browser is injected through engine.ports")
        elif root == "asyncio" and path.name != "prepass.py":
            found.append(f"{node.lineno}: asyncio outside engine/prepass.py")
    return found


def test_engine_imports_no_browser_and_asyncio_only_in_prepass() -> None:
    problems = [
        f"{path.relative_to(ROOT)}:{finding}"
        for path in _py(LIB / "engine")
        for finding in engine_import_findings(path, path.read_text(encoding="utf-8"))
    ]
    assert not problems, "\n".join(problems)


def test_the_engine_import_rules_fire() -> None:
    bad = "import asyncio\nfrom playwright.async_api import Page\nimport asyncio.tasks\n"
    assert [f.split(":")[0] for f in engine_import_findings(LIB / "engine" / "fsm.py", bad)] == ["1", "2", "3"]
    assert engine_import_findings(LIB / "engine" / "prepass.py", "import asyncio\n") == []


def test_hooks_are_standalone_stdlib() -> None:
    problems = []
    for path in _py(HOOKS):
        for name, node in _imports(ast.parse(path.read_text(encoding="utf-8"))):
            root = name.lstrip(".").split(".")[0]
            if name.startswith(".") or root not in sys.stdlib_module_names:
                problems.append(f"{path.relative_to(ROOT)}:{node.lineno}: {name} is not standard library")
    assert not problems, "\n".join(problems)


def _dist_name(spec: str) -> str:
    """'pydantic~=2.0', 'transformers[torch]>=4' -> 'pydantic', 'transformers'."""
    m = re.match(r"\s*([A-Za-z0-9._-]+)", spec)
    return m.group(1).lower() if m else spec.lower()


def test_dependency_names_ignore_version_and_extras() -> None:
    specs = ["pydantic~=2.0", "pydantic!=1", "transformers[torch]>=4", "torch ; python_version>'3'", "scipy"]
    assert [_dist_name(s) for s in specs] == ["pydantic", "pydantic", "transformers", "torch", "scipy"]


def test_declared_dependencies_are_allowed() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = [_dist_name(d) for d in project["project"]["dependencies"]]
    bad = [n for n in names if n.replace("-", "_") in FORBIDDEN or n in {"opencv-python", "huggingface-hub"}]
    assert not bad, bad
    assert "mcp" not in names


PERSISTENT = re.compile(r"\blaunch_persistent_context\b")
# The Workspace profiles (spec 8.1; user decision 2026-12-10) are the one use of a persistent context: the pool's.
PROFILE_MODULE = LIB / "integrations" / "browser_pool.py"
BROWSER_TEXT_RULES = (
    (re.compile(r"\bsync_api\b"), "Playwright's sync API; use playwright.async_api"),
    (PERSISTENT, "launch_persistent_context outside the pool's Workspace profiles (integrations/browser_pool.py)"),
    (re.compile(r"\bplaywright\s+install\b"), "a browser download; argus only uses the system channel"),
)


def browser_rule_findings(source: str, *, profiles: bool = False) -> list[str]:
    """The browser hard rules (spec section 8.1, ADR 0003), by line. `profiles`: the module that may open a
    Workspace profile with launch_persistent_context, on a system channel like any launch."""
    found = [
        f"{n}: {why}"
        for n, line in enumerate(source.splitlines(), 1)
        for pattern, why in BROWSER_TEXT_RULES
        if pattern.search(line) and not (profiles and pattern is PERSISTENT)
    ]
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("launch", "launch_persistent_context")
            and not any(k.arg == "channel" for k in node.keywords)
        ):
            found.append(f"{node.lineno}: .{node.func.attr}( without channel=; only a system channel may be launched")
    return found


def test_browser_rules_hold_in_lib() -> None:
    problems = [
        f"{path.relative_to(ROOT)}:{finding}"
        for path in _py(LIB)
        for finding in browser_rule_findings(path.read_text(encoding="utf-8"), profiles=path == PROFILE_MODULE)
    ]
    assert not problems, "\n".join(problems)


def test_only_the_pool_opens_a_persistent_context() -> None:
    users = [p.relative_to(ROOT) for p in _py(LIB) if PERSISTENT.search(p.read_text(encoding="utf-8"))]
    assert users == [PROFILE_MODULE.relative_to(ROOT)], users


def test_browser_text_rules_hold_in_scripts_skills_and_agents() -> None:
    """What a human or a model is told to run must not download a browser either."""
    files = [p for d in ("scripts", "skills", "agents") for p in sorted((ROOT / d).rglob("*")) if p.is_file()]
    assert files, "no scripts, skills or agents to scan"
    problems = [
        f"{path.relative_to(ROOT)}:{n}: {why}"
        for path in files
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        for pattern, why in BROWSER_TEXT_RULES
        if pattern.search(line)
    ]
    assert not problems, "\n".join(problems)


def test_the_browser_rules_fire() -> None:
    bad = (
        "from playwright.sync_api import sync_playwright\n"
        "async def f(pw, opts):\n"
        "    await pw.chromium.launch(headless=True)\n"
        "    await pw.chromium.launch(**opts)\n"
        "    await pw.chromium.launch_persistent_context('dir')\n"
        "    run('playwright install chromium')\n"
        "    await pw.chromium.launch(channel='chrome')\n"
        "    await pw.chromium.launch_persistent_context('dir', channel='chrome')\n"
    )
    assert sorted(int(f.split(":")[0]) for f in browser_rule_findings(bad)) == [1, 3, 4, 5, 5, 6, 8]
    pool = [int(f.split(":")[0]) for f in browser_rule_findings(bad, profiles=True)]
    assert sorted(pool) == [1, 3, 4, 5, 6]  # the pool may persist a profile, but on a system channel only


def test_the_checker_catches_violations(tmp_path: Path) -> None:
    """Guard against a DAG test that silently passes: the rules must fire on a bad module."""
    tree = ast.parse("import os\ndef f():\n    import json\n")
    top = _top_level_import_nodes(tree)
    flagged = [name for name, node in _imports(tree) if id(node) not in top]
    assert flagged == ["json"]
