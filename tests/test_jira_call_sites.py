"""The Jira boundary (spec section 7, ADR 0001) on the source: approvals.mint and jira.publish are called from one
place only, surface/cmd_misc.py's bug_publish, which the guard fences. Nothing else in lib/ or hooks/ may call them,
import them by name, or alias their modules."""

import ast
from pathlib import Path

from conftest import ROOT

FENCED = {("approvals", "mint"), ("jira", "publish")}
MODULES = {"approvals": "argus.store.approvals", "jira": "argus.integrations.jira"}
ALLOWED = ("lib/argus/surface/cmd_misc.py", "bug_publish")


def call_sites(source: str) -> list[tuple[int, str, str]]:
    """(line, enclosing function, problem) for every fenced call or import that dodges the call-site rule."""
    tree = ast.parse(source)
    found: list[tuple[int, str, str]] = []
    module_aliases = {mod: mod for mod in MODULES}  # local name -> fenced module short name
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                if node.module in MODULES.values() and (node.module.rsplit(".", 1)[1], a.name) in FENCED:
                    found.append((node.lineno, "", f"imports {a.name} by name"))
                if f"{node.module}.{a.name}" in MODULES.values() and a.asname and a.asname != a.name:
                    module_aliases[a.asname] = a.name
                    found.append((node.lineno, "", f"aliases {a.name} as {a.asname}"))
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name in MODULES.values() and a.asname:
                    module_aliases[a.asname] = a.name.rsplit(".", 1)[1]
                    found.append((node.lineno, "", f"aliases {a.name} as {a.asname}"))

    def visit(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            if isinstance(child, ast.Attribute):
                value = ast.unparse(child.value)  # 'jira', an alias, or 'argus.integrations.jira'
                owner = module_aliases.get(value, value.rsplit(".", 1)[-1])
                if (owner, child.attr) in FENCED:
                    found.append((child.lineno, fn, f"uses {owner}.{child.attr}"))
            visit(child, name)

    visit(tree, "")
    return sorted(found)


def _sources() -> list[Path]:
    return [p for d in ("lib", "hooks") if (ROOT / d).exists() for p in sorted((ROOT / d).rglob("*.py"))]


def test_mint_and_publish_are_used_only_by_bug_publish() -> None:
    problems, allowed = [], []
    for path in _sources():
        rel = path.relative_to(ROOT).as_posix()
        for line, fn, what in call_sites(path.read_text(encoding="utf-8")):
            if (rel, fn) == ALLOWED and what.startswith("uses"):
                allowed.append(what)
            else:
                problems.append(f"{rel}:{line} in {fn or '<module>'}: {what}")
    assert not problems, "\n".join(problems)
    assert sorted(set(allowed)) == ["uses approvals.mint", "uses jira.publish"], allowed


def test_the_call_site_rule_fires() -> None:
    bad = (
        "from argus.store.approvals import mint\n"
        "from argus.integrations import jira as j\n"
        "import argus.store.approvals as ap\n"
        "def helper(conn):\n"
        "    j.publish(conn)\n"
        "    ap.mint('d')\n"
        "    f = jira.publish\n"
        "    argus.store.approvals.mint('d')\n"
    )
    found = call_sites(bad)
    assert [line for line, _, _ in found] == [1, 2, 3, 5, 6, 7, 8]
    assert all(fn == "helper" for line, fn, _ in found if line > 4)
