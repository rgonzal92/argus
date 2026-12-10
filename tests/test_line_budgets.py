"""Per-layer line budgets (spec section 13). Raising one needs the user's sign-off."""

from conftest import ROOT

BUDGETS = {
    "core": 1210,  # lent 90 to codemap for /argus:explain (spec 13)
    "store": 2050,  # lent 350 to surface with the user's sign-off (spec 13)
    "codemap": 2000,  # 1,800 plus 200 lent by core, engine and views for /argus:explain (spec 13)
    "integrations": 3300,
    "engine": 2410,  # lent 200 to surface and 90 to codemap with the user's sign-off (spec 13)
    "views": 720,  # lent 80 to surface and codemap for /argus:explain (spec 13)
    "surface": 1810,  # 1,200 plus 610 lent by store, engine and views with the user's sign-off (spec 13)
}
HOOKS_BUDGET = 500


def _lines(directory: str) -> int:
    root = ROOT / directory
    return sum(len(p.read_text(encoding="utf-8").splitlines()) for p in root.rglob("*.py")) if root.exists() else 0


def test_budgets_sum_to_the_agreed_total() -> None:
    assert sum(BUDGETS.values()) == 13_500


def test_each_layer_fits_its_budget() -> None:
    over = {k: _lines(f"lib/argus/{k}") for k in BUDGETS if _lines(f"lib/argus/{k}") > BUDGETS[k]}
    assert not over, f"over budget: {over}"
    assert _lines("hooks") <= HOOKS_BUDGET


def test_no_code_outside_a_budgeted_layer() -> None:
    loose = [p.name for p in (ROOT / "lib" / "argus").glob("*.py") if p.name != "__init__.py"]
    assert not loose, f"not counted by any budget: {loose}"
    unknown = [d.name for d in (ROOT / "lib" / "argus").iterdir() if d.is_dir() and d.name not in BUDGETS]
    assert not {u for u in unknown if u != "__pycache__"}, f"layer without a budget: {unknown}"
