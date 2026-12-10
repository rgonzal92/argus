"""Per-layer line budgets (spec section 13). Raising one needs the user's sign-off."""

from conftest import ROOT

BUDGETS = {  # total 18,000: the 13,500 split scaled by 4/3, then 100 moved from integrations to views (spec 13)
    "core": 1615,
    "store": 2735,
    "codemap": 2665,
    "integrations": 4300,
    "engine": 3215,
    "views": 1060,
    "surface": 2410,
}
HOOKS_BUDGET = 580


def _lines(directory: str) -> int:
    root = ROOT / directory
    return sum(len(p.read_text(encoding="utf-8").splitlines()) for p in root.rglob("*.py")) if root.exists() else 0


def test_budgets_sum_to_the_agreed_total() -> None:
    assert sum(BUDGETS.values()) == 18_000


def test_each_layer_fits_its_budget() -> None:
    over = {k: _lines(f"lib/argus/{k}") for k in BUDGETS if _lines(f"lib/argus/{k}") > BUDGETS[k]}
    assert not over, f"over budget: {over}"
    assert _lines("hooks") <= HOOKS_BUDGET


def test_no_code_outside_a_budgeted_layer() -> None:
    loose = [p.name for p in (ROOT / "lib" / "argus").glob("*.py") if p.name != "__init__.py"]
    assert not loose, f"not counted by any budget: {loose}"
    unknown = [d.name for d in (ROOT / "lib" / "argus").iterdir() if d.is_dir() and d.name not in BUDGETS]
    assert not {u for u in unknown if u != "__pycache__"}, f"layer without a budget: {unknown}"
