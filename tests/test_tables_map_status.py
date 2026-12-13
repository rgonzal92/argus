"""views/tables.py map_status: the mapper batch's header counts the rows it prints."""

import sqlite3

import test_triage as triage
from argus.codemap.sync import MapperRow, MapStatus
from argus.store import bugs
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
    out = tables.map_status(MapStatus(TOTALS, [], rows, 500, []))
    printed = _printed(out)
    assert 0 < len(printed) < 100 and "more lines left out" not in out
    assert [line.split()[0] for line in printed] == [str(i) for i in range(len(printed))]  # the front, whole rows
    header = next(line for line in out.splitlines() if line.startswith("mapper batch"))
    assert header.startswith(f"mapper batch: {len(printed)} of 500 rows")
    assert f"the token cap left out {100 - len(printed)}" in header


def test_a_batch_under_the_cap_prints_every_row() -> None:
    out = tables.map_status(MapStatus(TOTALS, [], [_row(i) for i in range(100)], 500, []))
    assert len(_printed(out)) == 100 and "mapper batch: 100 of 500 rows" in out
    assert "token cap" not in out


def test_imports_of_git_ignored_files_say_to_run_code_generation() -> None:
    out = tables.map_status(MapStatus(TOTALS, [], [], 0, [], generated=(("web", 300),)))
    assert "web imports: 300 imports of git-ignored files" in out and "run the app's code generation" in out
    assert "git-ignored" not in tables.map_status(MapStatus(TOTALS, [], [], 0, []))


def test_two_strikes_share_one_placement_read(conn: sqlite3.Connection) -> None:
    run = triage._run(conn)
    key = triage._observe(conn, run.run_id)
    triage._reverify(conn, run.run_id, key, True)
    reads = []
    conn.set_trace_callback(lambda sql: reads.append(sql) if "bug.observed" in sql else None)
    try:
        text = tables.bug_detail(conn, triage._bug(conn, key), bugs.run_sightings(conn, run.run_id))
        assert "strike 1" in text and "strike 2" in text
        assert len(reads) == 1
    finally:
        conn.set_trace_callback(None)


def test_health_boundary_includes_five_percent() -> None:
    assert "within it" in tables.unresolved(19, 1, [])[0]
    assert "above it" in tables.unresolved(18, 1, [])[0]
