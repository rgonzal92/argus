"""views/tables.py map_status: the mapper batch's header counts the rows it prints."""

from argus.codemap.impact import MapperBatch, MapperRow
from argus.views import tables

TOTALS = {"nodes": 10, "edges": 90, "unresolved_edges": 500}


def _row(i: int, src_len: int = 40) -> MapperRow:
    return (i, "web:" + "d/" * (src_len // 2) + f"f.tsx:{i}", "imports", "../x", "missing_file")


def _printed(out: str) -> list[str]:
    lines = out.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("<untrusted_evidence")) + 1
    return lines[start : next(i for i, line in enumerate(lines) if line.startswith("</untrusted_evidence"))]


def test_a_batch_over_the_token_cap_says_how_many_rows_it_printed() -> None:
    rows = [_row(i, src_len=2_000) for i in range(100)]  # 100 rows far over the cap
    out = tables.map_status(TOTALS, [], MapperBatch(rows, 500, [], ""))
    printed = _printed(out)
    assert 0 < len(printed) < 100 and "more lines left out" not in out
    assert [line.split()[0] for line in printed] == [str(i) for i in range(len(printed))]  # the front, whole rows
    header = next(line for line in out.splitlines() if line.startswith("mapper batch"))
    assert header.startswith(f"mapper batch: {len(printed)} of 500 rows")
    assert f"the token cap left out {100 - len(printed)}" in header


def test_a_batch_under_the_cap_prints_every_row() -> None:
    out = tables.map_status(TOTALS, [], MapperBatch([_row(i) for i in range(100)], 500, [], ""))
    assert len(_printed(out)) == 100 and "mapper batch: 100 of 500 rows" in out
    assert "token cap" not in out


def test_imports_of_git_ignored_files_say_to_run_code_generation() -> None:
    out = tables.map_status(TOTALS, [], MapperBatch([], 0, [], "", (("web", 300),)))
    assert "web imports: 300 imports of git-ignored files" in out and "run the app's code generation" in out
    assert "git-ignored" not in tables.map_status(TOTALS, [], MapperBatch([], 0, [], ""))
