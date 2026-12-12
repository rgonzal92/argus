"""On the daemon's event loop a store write goes through `write_queue.awrite`: `db.write` waits for the lock by
blocking the whole loop for the busy timeout, so every browser lease would freeze with it."""

import ast
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "lib" / "argus"


def _blocking_writes(source: str) -> list[str]:
    """`db.write` written inside an `async def`, other than awrite's own (it takes a lock it already holds)."""
    return [
        f"{f.name}:{n.lineno}"
        for f in ast.walk(ast.parse(source))
        if isinstance(f, ast.AsyncFunctionDef) and f.name != "awrite"
        for n in ast.walk(f)
        if isinstance(n, ast.Attribute) and n.attr == "write" and isinstance(n.value, ast.Name) and n.value.id == "db"
    ]


def test_no_async_function_takes_the_write_lock_by_blocking() -> None:
    # shortcut: direct calls only; a plain helper that calls db.write from async code is not seen.
    found = {str(p.relative_to(LIB)): hits for p in LIB.rglob("*.py") if (hits := _blocking_writes(p.read_text()))}
    assert found == {}, f"use `async with awrite(conn)` here: {found}"


def test_the_check_sees_a_blocking_write() -> None:
    src = "async def f(conn):\n    with db.write(conn):\n        pass\n"
    assert _blocking_writes(src) == ["f:2"]
