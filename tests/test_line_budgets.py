"""Per-layer statement budgets (spec section 13). Raising one needs the user's sign-off.

A budget counts `ast.stmt` nodes, so docstrings, comments, blank lines and vertical formatting are free."""

import ast
from pathlib import Path

from conftest import ROOT

# ceil(measured * 1.10 / 25) * 25, measured 2026-12-10 (spec 13); raised 2026-12-11 to the least that fits the
# zero-config work (user decision): core, store, codemap, integrations, engine, surface; views still fit. Raised
# 2026-12-11 for snapshot folding (user decision): integrations +25. Raised 2026-12-11 to the least that fits honest
# verification (user decision: UNVERIFIED, criterion steps, discovered data, the partial sweep): core, store,
# integrations, engine, views, surface. Raised 2026-12-11 to the least that fits the verify gaps after PR #17 (the
# user's sign-off on PR #17 covers it): integrations, engine. Raised 2026-12-11 to the least that fits the report's
# verify evidence (the user's sign-off on the verify work covers it): views. Set 2026-12-11 to the measured use for the
# code-learning work (user decision: ceilings codemap +560, integrations +235, engine +90, surface +70, core +30,
# views +10 over the caps of that day; the v1 import retired, so store and surface went down), and again for the
# runtime work (same ceilings): core, store, codemap, integrations; and on 2026-12-12 for the unattended-run work
# (same ceilings): every layer. Lowered 2026-12-12 to the measured use after the engine refactor: engine, views;
# raised 2026-12-12 to the measured use of the audit fixes (within the same signed-off ceilings): every layer
# Raised 2026-12-12 past its ceiling (user decision): surface 1568, so close says when it read no Build
# Raised 2026-12-12 (user decision): lib total 15,000, split in proportion to each layer's use; hooks stay 550.
# From here a cap holds headroom: raising one past these needs the user's sign-off again.
# Approved architecture rebalance transfers 100 surface and 50 views statements to engine.
# Approved evidence verification work keeps the same total and file limits.
# VERIFY reliability work may raise measured shortfalls by 600 in total, up to 15,984.
# Manual Builds use 55 of the remaining 175 statements, measured per layer.
BUDGETS = {
    "core": 1328,
    "store": 1528,
    "codemap": 2903,
    "integrations": 4740,
    "engine": 2770,
    "views": 592,
    "surface": 2003,
}
LIB_TOTAL = 15_864
HOOKS_BUDGET = 550
FILE_CAP = 600  # ceil(largest file, hooks/guard.py's 480, * 1.20 / 25) * 25: no file absorbs a layer's slack


def _count(source: str) -> int:
    """Statements in the source; a bare string expression (a docstring) costs nothing."""
    return sum(
        isinstance(n, ast.stmt)
        and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str))
        for n in ast.walk(ast.parse(source))
    )


def _layer(directory: str) -> dict[Path, int]:
    return {p: _count(p.read_text(encoding="utf-8")) for p in (ROOT / directory).rglob("*.py")}


def _layers() -> dict[str, dict[Path, int]]:
    return {f"lib/argus/{k}": _layer(f"lib/argus/{k}") for k in BUDGETS} | {"hooks": _layer("hooks")}


def test_the_count_skips_docstrings_comments_and_formatting() -> None:
    source = (
        '"""Module."""\n\n# a comment\nclass A:\n    """Class."""\n\n'
        '    def f(\n        self,\n    ) -> int:\n        """Function."""\n        return 1\n'
    )
    assert _count(source) == 3  # class, def, return


def test_budgets_sum_to_the_agreed_total() -> None:
    assert sum(BUDGETS.values()) == LIB_TOTAL
    used = sum(sum(_layer(f"lib/argus/{k}").values()) for k in BUDGETS)
    assert used <= LIB_TOTAL, f"lib/argus: {used} / {LIB_TOTAL} statements"


def test_each_layer_fits_its_budget() -> None:
    budgets = {f"lib/argus/{k}": v for k, v in BUDGETS.items()} | {"hooks": HOOKS_BUDGET}
    over = []
    for name, files in _layers().items():
        if (used := sum(files.values())) > budgets[name]:
            top = sorted(files.items(), key=lambda kv: -kv[1])[:3]
            largest = ", ".join(f"{p.name} {n}" for p, n in top)
            over.append(f"{name}: {used} / {budgets[name]} statements; largest: {largest}")
    assert not over, "over budget:\n" + "\n".join(over)


def test_no_file_is_a_monolith() -> None:
    big = {str(p.relative_to(ROOT)): n for files in _layers().values() for p, n in files.items() if n > FILE_CAP}
    assert not big, f"files over {FILE_CAP} statements: {big}"


def test_no_code_outside_a_budgeted_layer() -> None:
    loose = [p.name for p in (ROOT / "lib" / "argus").glob("*.py") if p.name != "__init__.py"]
    assert not loose, f"not counted by any budget: {loose}"
    unknown = [d.name for d in (ROOT / "lib" / "argus").iterdir() if d.is_dir() and d.name not in BUDGETS]
    assert not {u for u in unknown if u != "__pycache__"}, f"layer without a budget: {unknown}"
