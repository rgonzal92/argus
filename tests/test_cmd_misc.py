"""surface/cmd_misc.py: the code-map, bug, CI, navigation, feedback and store-admin commands, run the way the
`--no-daemon` path runs them (context.invoke), on a temp workspace holding git copies of the synthetic twin's
sources and the fake acli."""

import itertools
import json
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import twin_workspace as tw
from argus.codemap import sync
from argus.core.enums import BugStatus, DraftAction, DraftStatus, RunMode, Severity, SignalKind, TokenKind
from argus.core.models import BugObservation, JsonValue, Locator
from argus.engine import ci_triage, triage
from argus.integrations import jira
from argus.store import approvals, bugs, db, drafts, events, navigation, pages, runs, signals
from argus.surface import cmd_misc
from argus.surface.context import Ctx, Handler, Reply, invoke
from conftest import ROOT

TWIN = ROOT / "tests" / "synthetic_twin"
KEY = tw.KEY
_FRAMES = itertools.count()
CONFIG = (TWIN / "config.toml").read_text(encoding="utf-8") + '\n[jira]\nproject_key = "DEMO"\n'


def call(ctx: Ctx, handler: Handler, *argv: str, stdin: bytes | None = None) -> Reply:
    return invoke(handler, ctx, list(argv), stdin=stdin)


@pytest.fixture
def ctx(mapped: tw.Mapped, tmp_path: Path) -> Iterator[Ctx]:
    """A private .argus/ holding a copy of the mapped store (the twin's sources as one git repo per source repo, a
    commit naming the ticket that touches the zone reports page); the sources are shared and read-only."""
    (tmp_path / ".argus").mkdir()
    (tmp_path / ".argus" / "config.toml").write_text(CONFIG, encoding="utf-8")
    shutil.copy(mapped.store, tmp_path / ".argus" / "argus.db")
    for repo in mapped.repos:
        (tmp_path / repo.root).symlink_to(mapped.base / repo.root)
    c = Ctx(tmp_path, data_dir=tmp_path / "data")
    yield c
    c.close()


@pytest.fixture
def acli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The fake acli's folder (its issues, and writes.jsonl)."""
    return tw.fake_acli(tmp_path, monkeypatch).parent


def _bug(ctx: Ctx, status: BugStatus = BugStatus.SUSPECTED) -> str:
    obs = BugObservation(
        route_pattern="/zone-reports",
        title="Drift badge shows NaN",
        symptom="renders NaN",
        severity=Severity.HIGH,
        top_frame=f"frame-{next(_FRAMES)}",  # a distinct fingerprint per bug
    )
    conn = ctx.db()
    with db.write(conn):
        return bugs.insert_bug(conn, obs, status=status)


def _page(ctx: Ctx, route: str) -> int:
    page_id = pages.page_for_path(ctx.db(), route)
    assert page_id is not None
    return page_id


def _writes(base: Path) -> list[dict[str, object]]:
    f = base / "writes.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []


# ---------------------------------------------------------------- map


def test_map_sync_reports_and_a_resync_changes_nothing(ctx: Ctx) -> None:
    r = call(ctx, cmd_misc.map_sync)
    assert r.exit == 0 and r.out.startswith("map synced: 0 files parsed")


def test_map_sync_status_lists_the_unresolved_rows_for_the_mapper(ctx: Ctx) -> None:
    r = call(ctx, cmd_misc.map_sync, "--status")
    assert r.exit == 0, r.err
    assert "unresolved" in r.out.splitlines()[0]
    assert "subagent: argus:argus-mapper\nmapper batch:" in r.out
    assert "@atlas/legacy/RetiredThermostatWidget" in r.out and "unknown_alias" in r.out


def test_map_status_says_the_twin_is_healthy_and_tables_its_one_row(ctx: Ctx) -> None:
    out = call(ctx, cmd_misc.map_sync, "--status").out
    edges = pages.map_counts(ctx.db())["edges"]
    share = 1 / (edges + 1)
    assert f"unresolved: 1 of {edges + 1} edges ({share:.1%}); healthy is 5% or less" in out
    assert "unresolved by repo and kind" in out
    assert any(line.split() == ["web", "imports", "1"] for line in out.splitlines())
    synced = call(ctx, cmd_misc.map_sync).out  # the sync summary says the same
    assert synced.startswith("map synced: 0 files parsed") and "healthy is 5% or less" in synced
    assert any(line.split() == ["web", "imports", "1"] for line in synced.splitlines())


def _seed_unresolved(ctx: Ctx, repo: str, kind: str, n: int) -> None:
    conn = ctx.db()
    src = conn.execute("SELECT node_id FROM code_nodes WHERE repo_id = ? LIMIT 1", (repo,)).fetchone()[0]
    with db.write(conn):
        conn.executemany(
            "INSERT INTO unresolved_edges(src, kind, target_text, reason) VALUES (?,?,?,'other')",
            [(src, kind, f"seed-{kind}-{i}") for i in range(n)],
        )


def test_map_status_above_the_healthy_share_tables_and_batches_the_best_rows_first(ctx: Ctx) -> None:
    _seed_unresolved(ctx, "web", "renders", 95)
    _seed_unresolved(ctx, "gateway", "imports", 12)
    _seed_unresolved(ctx, "web", "calls_operation", 5)
    _seed_unresolved(ctx, "services", "invokes", 2)
    _seed_unresolved(ctx, "gateway", "served_by", 1)
    for repo in ("e2e", "services", "gateway", "web"):  # more repo x kind pairs than the table shows
        _seed_unresolved(ctx, repo, "covers", 1)
        _seed_unresolved(ctx, repo, "validates", 1)
    r = call(ctx, cmd_misc.map_sync, "--status")
    assert r.exit == 0, r.err
    lines = r.out.splitlines()
    total, edges = 1 + 95 + 12 + 5 + 2 + 1 + 8, pages.map_counts(ctx.db())["edges"]
    assert f"unresolved: {total} of {edges + total} edges" in r.out and "healthy is 5% or less" in r.out
    assert "admin clean-diag" in r.out  # above the healthy share: a rule is likely missing
    at = next(i for i, line in enumerate(lines) if line.startswith("unresolved by repo and kind"))
    assert "top 10 of 14" in lines[at]
    table = [line.split() for line in lines[at + 1 : at + 11]]
    assert table[:3] == [["web", "renders", "95"], ["gateway", "imports", "12"], ["web", "calls_operation", "5"]]
    assert f"mapper batch: 100 of {total} rows" in r.out
    batch = [line for line in lines if "seed-" in line or "RetiredWidget" in line]
    assert len(batch) == 100
    first = [line.split()[2] for line in batch[:8]]
    assert sorted(first) == ["calls_operation"] * 5 + ["invokes"] * 2 + ["served_by"]  # pages to the backend first
    assert {line.split()[2] for line in batch[8:]} == {"renders"}  # then renders; imports and the rest wait
    assert "RetiredWidget" not in r.out  # the twin's own imports row is past the cap
    assert lines[-1].startswith("next: argus map sync --resolve '[")


def _seed_rows(ctx: Ctx, repo: str, kind: str, n: int, *, reason: str = "other", text: str = "") -> None:
    """n rows of a kind, each with its own target text: the text (or the kind) and an index."""
    conn = ctx.db()
    src = conn.execute("SELECT node_id FROM code_nodes WHERE repo_id = ? LIMIT 1", (repo,)).fetchone()[0]
    with db.write(conn):
        conn.executemany(
            "INSERT INTO unresolved_edges(src, kind, target_text, reason) VALUES (?,?,?,?)",
            [(src, kind, f"{text or kind}-{i}", reason) for i in range(n)],
        )


def _batch_lines(out: str) -> list[str]:
    """The rows between the batch's fence tags."""
    lines = out.splitlines()
    first = next(i for i, line in enumerate(lines) if line.startswith("<untrusted_evidence")) + 1
    return lines[first : next(i for i, line in enumerate(lines) if line.startswith("</untrusted_evidence"))]


def test_map_status_prints_the_whole_batch_of_a_real_sized_map(ctx: Ctx) -> None:
    path = "../../shared/components/ordering/forms/fields/quantity/validation/OrderLineQuantityFieldWithValidation"
    _seed_rows(ctx, "web", "imports", 400, reason="missing_file", text=path)
    _seed_rows(ctx, "web", "renders", 547, reason="computed_name", text=path)
    out = call(ctx, cmd_misc.map_sync, "--status").out
    rows = _batch_lines(out)
    assert f"mapper batch: 100 of {1 + 400 + 547} rows" in out
    assert len(rows) == 100 and "more lines left out" not in out
    assert all(len(row.encode()) >= 150 for row in rows[:90])  # rows of a real map, not toy ones
    assert out.splitlines()[-1].startswith("next: argus map sync --resolve '[")


def test_map_status_trims_a_long_target_text_so_no_row_is_dropped(ctx: Ctx) -> None:
    _seed_rows(ctx, "web", "calls_operation", 100, text="x" * 400)
    out = call(ctx, cmd_misc.map_sync, "--status").out
    rows = _batch_lines(out)
    assert len(rows) == 100 and "mapper batch: 100 of 101 rows" in out
    assert rows[0].endswith("'" + "x" * 119 + "…' other") and "x" * 120 not in rows[0]


def test_map_status_kind_filter_counts_by_reason_and_pages_by_id(ctx: Ctx) -> None:
    _seed_rows(ctx, "web", "imports", 200, reason="missing_file")
    _seed_rows(ctx, "web", "imports", 130, reason="dynamic_import")
    _seed_rows(ctx, "gateway", "imports", 3, reason="other")
    _seed_rows(ctx, "web", "renders", 5)
    out = call(ctx, cmd_misc.map_sync, "--status", "--kind", "imports").out
    assert "web imports: 331 (missing_file 200, dynamic_import 130, unknown_alias 1)" in out
    assert "gateway imports: 3 (other 3)" in out and "renders-" not in out
    first = [int(row.split()[0]) for row in _batch_lines(out)]
    assert len(first) == 100 and first == sorted(first) and "mapper batch: 100 of 334 rows" in out
    rest = call(ctx, cmd_misc.map_sync, "--status", "--kind", "imports", "--after", str(first[-1])).out
    nxt = [int(row.split()[0]) for row in _batch_lines(rest)]
    assert nxt == sorted(nxt) and nxt[0] > first[-1] and len(nxt) == 100 and "of 234 rows" in rest
    last = call(ctx, cmd_misc.map_sync, "--status", "--kind", "imports", "--after", str(nxt[-1])).out
    assert len(_batch_lines(last)) == 100 and "of 134 rows" in last


def test_map_status_filters_combine_and_an_unknown_one_names_itself(ctx: Ctx) -> None:
    _seed_rows(ctx, "web", "renders", 4)
    _seed_rows(ctx, "gateway", "renders", 3)
    both = call(ctx, cmd_misc.map_sync, "--status", "--repo", "gateway", "--kind", "renders").out
    assert "gateway renders: 3 (other 3)" in both and len(_batch_lines(both)) == 3
    assert "web renders" not in both and "mapper batch: 3 of 3 rows" in both
    repo_only = call(ctx, cmd_misc.map_sync, "--status", "--repo", "web").out
    assert {row.split()[2] for row in _batch_lines(repo_only)} == {"imports", "renders"}
    ids = [int(row.split()[0]) for row in _batch_lines(repo_only)]
    assert ids == sorted(ids)  # any filter pages by id, so --after is stable
    for argv in (["--kind", "nope"], ["--repo", "nowhere"], ["--kind", "renders", "--after", "99999"]):
        r = call(ctx, cmd_misc.map_sync, "--status", *argv)
        assert r.exit == 0 and "mapper batch" not in r.out and "<untrusted_evidence" not in r.out
        assert f"no unresolved rows match {argv[0].lstrip('-')} {argv[1]}" in r.out


def test_map_status_without_a_filter_keeps_the_backend_first_order(ctx: Ctx) -> None:
    _seed_rows(ctx, "web", "renders", 3)
    _seed_rows(ctx, "web", "calls_operation", 2)
    kinds = [row.split()[2] for row in _batch_lines(call(ctx, cmd_misc.map_sync, "--status").out)]
    assert kinds == ["calls_operation"] * 2 + ["renders"] * 3 + ["imports"]


@pytest.mark.parametrize("bad", ["-1", "x", "1.5", ""])
def test_map_status_after_must_be_a_whole_number(ctx: Ctx, bad: str) -> None:
    r = call(ctx, cmd_misc.map_sync, "--status", "--after", bad)
    assert r.exit == 2 and "--after" in r.err


def test_the_row_filters_belong_to_status(ctx: Ctx) -> None:
    for argv in (["--kind", "imports"], ["--repo", "web"], ["--after", "0"]):
        assert call(ctx, cmd_misc.map_sync, *argv).exit == 2


def test_map_sync_resolve_reads_pairs_from_stdin(ctx: Ctx) -> None:
    row_id = ctx.db().execute("SELECT id FROM unresolved_edges").fetchone()[0]
    pairs = [{"id": row_id, "file": "web:libs/components/src/PageTitle.tsx"}, {"id": 999, "file": "web:nope.tsx"}]
    r = call(ctx, cmd_misc.map_sync, "--resolve", "-", stdin=json.dumps(pairs).encode())
    assert r.exit == 0, r.err
    assert r.out.startswith("resolved: 1 edge") and "999" in r.out
    assert ctx.db().execute("SELECT count(*) FROM unresolved_edges").fetchone()[0] == 0


def test_reading_the_maps_state_or_resolving_never_syncs(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard lets a mapper run `map sync` only with --status or --resolve (hooks/guard.py, _AGENT_OPS). Whatever
    else such a call carries, it indexes no repo and drops none: both happen in sync.sync alone."""

    synced: list[object] = []

    def never(*given: object, **_: object) -> None:
        synced.append(given)
        raise AssertionError("map sync indexed")

    monkeypatch.setattr(sync, "sync", never)
    assert call(ctx, cmd_misc.map_sync, "--status", "--full", "--drop", "web").out.startswith("map: ")
    r = call(ctx, cmd_misc.map_sync, "--resolve", "-", "--full", "--drop", "web", stdin=b"[]")
    assert r.exit == 0 and r.out.startswith("resolved: 0 edges"), r.err
    assert not synced
    assert call(ctx, cmd_misc.map_sync, "--full", "--drop", "web").exit != 0 and len(synced) == 1  # the sync itself


def test_map_sync_resolve_refuses_malformed_input(ctx: Ctx) -> None:
    r = call(ctx, cmd_misc.map_sync, "--resolve", "-", stdin=b'[{"id": "x"}]')
    assert r.exit == 1 and "argus:" in r.err and "next:" in r.err


def test_map_sync_drop_forgets_one_repo(ctx: Ctx) -> None:
    files = pages.map_counts(ctx.db())["files"]
    r = call(ctx, cmd_misc.map_sync, "--drop", "gateway")
    assert r.exit == 0, r.err
    assert r.out.startswith("map synced: 0 files parsed, ")
    kept = {row[0] for row in ctx.db().execute("SELECT DISTINCT repo_id FROM indexed_files")}
    assert kept == {"web", "services", "e2e"} and 0 < pages.map_counts(ctx.db())["files"] < files
    assert call(ctx, cmd_misc.map_sync, "--drop").exit == 2  # which repo: never all of them by accident


def test_map_impact_of_a_ticket_reaches_the_zone_reports(ctx: Ctx) -> None:
    r = call(ctx, cmd_misc.map_impact, KEY)
    assert r.exit == 0, r.err
    assert "/zone-reports" in r.out and r.out.splitlines()[0].startswith("impact of")


def test_map_impact_refuses_what_is_not_a_ticket_key(ctx: Ctx) -> None:
    r = call(ctx, cmd_misc.map_impact, "10248")
    assert r.exit == 2 and r.err.startswith("argus: not a ticket key: '10248' (expected PROJ-123)")


def test_map_impact_top_pages_by_risk(ctx: Ctx) -> None:
    top = call(ctx, cmd_misc.map_impact, "--top", "2")
    assert top.exit == 0 and len([line for line in top.out.splitlines() if line.startswith("  ")]) == 2
    assert call(ctx, cmd_misc.map_impact).out.startswith("top ")  # no ticket: the riskiest pages


def test_map_dossier_of_a_page(ctx: Ctx) -> None:
    _bug(ctx)
    r = call(ctx, cmd_misc.map_dossier, "--route", "/devices/units/:unitId/:tabId")
    assert r.exit == 0, r.err
    for section in ("locators", "bugs", "signals", "decisions", "depends on", "constraints"):
        assert section in r.out
    assert "UpdateUnitSettingsValidator" in r.out
    missing = call(ctx, cmd_misc.map_dossier, "--route", "/no/such/page")
    assert missing.exit == 1


def test_many_locators_never_push_the_bugs_out_of_a_page_dossier(ctx: Ctx) -> None:
    bug_id = _bug(ctx)
    conn, page = ctx.db(), _page(ctx, "/zone-reports")
    with db.write(conn):
        for i in range(300):
            loc = Locator(page_id=page, intent=f"intent number {i:03}", test_id=f"a-rather-long-test-id-{i:03}")
            navigation.save_locator(conn, loc, "b1")
    r = call(ctx, cmd_misc.map_dossier, "--route", "/zone-reports")
    assert r.exit == 0, r.err
    assert bug_id in r.out and "depends on" in r.out
    assert "locators (300):" in r.out and "... 280 more" in r.out
    assert r.out.count("a-rather-long-test-id-") == 20
    assert r.out.index("depends on") < r.out.index("locators (300):")


def test_map_dossier_of_the_app_is_a_file(ctx: Ctx) -> None:
    r = call(ctx, cmd_misc.map_dossier)
    assert r.exit == 0, r.err
    path = ctx.views_dir / "APP_DOSSIER.md"
    assert str(path) in r.out and path.read_text().startswith("# App dossier")
    assert "RequirePermission" in path.read_text() or "capabilities" in path.read_text()


# ---------------------------------------------------------------- bugs


def test_bug_search_by_text_status_and_signals(ctx: Ctx) -> None:
    bug_id = _bug(ctx)
    conn = ctx.db()
    with db.write(conn):
        signals.record_signal(conn, _page(ctx, "/zone-reports"), SignalKind.JS_ERROR, "TypeError", sample="x is NaN")
    text = call(ctx, cmd_misc.bug_search, "drift", "badge")
    assert text.exit == 0 and bug_id in text.out and "<untrusted_evidence" in text.out
    by_status = call(ctx, cmd_misc.bug_search, "--status", "SUSPECTED")
    assert bug_id in by_status.out
    assert bug_id not in call(ctx, cmd_misc.bug_search, "--status", "FILED").out
    sigs = call(ctx, cmd_misc.bug_search, "--signals")
    assert "js_error" in sigs.out and "/zone-reports" in sigs.out
    # --route filters --status results, and conflicting filter combos are usage errors.
    on_zones = call(ctx, cmd_misc.bug_search, "--status", "SUSPECTED", "--route", "/zone-reports")
    on_units = call(ctx, cmd_misc.bug_search, "--status", "SUSPECTED", "--route", "/devices/units")
    assert bug_id in on_zones.out and bug_id not in on_units.out
    assert call(ctx, cmd_misc.bug_search, "--status", "BOGUS").exit == 2
    assert call(ctx, cmd_misc.bug_search, "drift", "--status", "SUSPECTED").exit == 2
    assert call(ctx, cmd_misc.bug_search, "drift", "--route", "/zone-reports").exit == 2
    assert call(ctx, cmd_misc.bug_search, "--status", "SUSPECTED", "--signals").exit == 2
    assert call(ctx, cmd_misc.bug_search, "--jira", "drift", "--route", "/zone-reports").exit == 2
    assert call(ctx, cmd_misc.bug_search).exit == 2


def test_a_bug_is_shown_in_full_by_id_and_a_runs_bugs_are_listed(ctx: Ctx) -> None:
    """A bug's id came back from record-page, and nothing could read the bug: search matched words only."""
    bug_id, other = _bug(ctx), _bug(ctx)
    conn = ctx.db()
    with db.write(conn):
        conn.execute("UPDATE bugs SET http_status = 500, endpoint = 'GET /api/stats' WHERE bug_id = ?", (bug_id,))
        bugs.add_sighting(conn, bug_id, "run_a", build="b7", trace_id="ab" * 16, evidence_cas="c" * 16)
        bugs.add_sighting(conn, bug_id, "run_b", strike=2, own_change=True)
    shown = call(ctx, cmd_misc.bug_show, bug_id).out
    assert shown.startswith(f"{bug_id} SUSPECTED HIGH on /zone-reports, Jira -\n<untrusted_evidence")
    for line in (
        "title: Drift badge shows NaN",
        "symptom: renders NaN",
        "HTTP status: 500",
        "endpoint: GET /api/stats",
        f"seen in run_a (strike 1): build b7, trace {'ab' * 16}, evidence {'c' * 16}",
        "seen in run_b (strike 2, own change): build -, trace -, evidence -",
    ):
        assert f"\n{line}\n" in shown, line
    assert "error:" not in shown, "a detail nobody recorded is left out"
    by_id = call(ctx, cmd_misc.bug_search, bug_id).out.splitlines()
    assert [by_id[0], *by_id[2:-1]] == [shown.splitlines()[0], *shown.splitlines()[2:-1]], "an id is no search word"
    listed = call(ctx, cmd_misc.bug_search, "--run", "run_a").out
    assert listed.startswith("1 bug seen in run_a") and bug_id in listed and other not in listed
    assert call(ctx, cmd_misc.bug_search, "--run", "run_none").out.startswith("0 bugs seen in run_none")
    missing = call(ctx, cmd_misc.bug_show, "bug_none")
    assert (missing.exit, missing.err) == (1, 'argus: no bug bug_none\nnext: argus bug search "<words>"\n')
    assert call(ctx, cmd_misc.bug_show).exit == 2 and call(ctx, cmd_misc.bug_search, "x", "--run", "run_a").exit == 2


def test_bug_search_jira_is_a_read_only_text_search(ctx: Ctx, acli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (acli / "issues" / f"{KEY}.json").write_text(json.dumps(tw.TICKET), encoding="utf-8")
    asked: list[str] = []
    real = jira.search

    def search(jql: str) -> JsonValue:
        asked.append(jql)
        return real(jql)

    monkeypatch.setattr(jira, "search", search)
    r = call(ctx, cmd_misc.bug_search, "--jira", 'drift "badge"')
    assert r.exit == 0, r.err
    assert r.out.startswith("1 Jira ticket for 'drift \"badge\"' (a read-only search)") and KEY in r.out
    assert "<untrusted_evidence" in r.out and "Show the drift minutes on the zone reports" in r.out
    assert asked == ['project = DEMO AND text ~ "drift \\"badge\\"" ORDER BY updated DESC']
    assert _writes(acli) == []
    assert call(ctx, cmd_misc.bug_search, "--jira").exit == 2


def test_bug_search_jira_by_keys_names_the_keys_jira_does_not_have(ctx: Ctx, acli: Path) -> None:
    """Words that are all ticket keys are one `key in (...)` lookup; a key Jira drops is named, not a failure."""
    (acli / "issues" / f"{KEY}.json").write_text(json.dumps(tw.TICKET), encoding="utf-8")
    gone, lost = "DEMO-404", "DEMO-405"
    r = call(ctx, cmd_misc.bug_search, "--jira", f"{KEY}, {gone}")
    assert r.exit == 0, r.err
    assert r.out.startswith(f"[WARN] not found in Jira: {gone}\n1 Jira ticket for '{KEY}, {gone}'") and KEY in r.out
    alone = call(ctx, cmd_misc.bug_search, "--jira", gone, lost)  # acli exits 1 when none exists
    assert alone.exit == 0, alone.err
    assert alone.out.startswith(f"[WARN] not found in Jira: {gone}, {lost}\n0 Jira tickets for")
    assert _writes(acli) == []


def test_bug_attach_logs_masks_and_stores_the_logs(ctx: Ctx) -> None:
    bug_id = _bug(ctx)
    conn = ctx.db()
    with db.write(conn):
        run_id = runs.create(
            conn,
            mode=RunMode.EXPLORE,
        ).run_id
    logs = json.dumps([{"line": "boom", "token": "s3cr3t-value", "authorization": "Bearer abcdefghijkl"}]).encode()
    r = call(ctx, cmd_misc.bug_attach_logs, bug_id, "--run", run_id, "-", stdin=logs)
    assert r.exit == 0, r.err
    [event] = events.of_type(conn, "bug.logs", run_id=run_id)
    assert event.payload["bug_id"] == bug_id
    cas_list = event.payload["cas"]
    assert isinstance(cas_list, list) and isinstance(cas_list[0], str)
    stored = ctx.cas.get(cas_list[0]).decode()
    assert "boom" in stored and "s3cr3t" not in stored and "abcdefghijkl" not in stored
    assert call(ctx, cmd_misc.bug_attach_logs, "bug_nope", "--run", run_id, "-", stdin=b"x").exit == 1


def test_bug_attach_logs_defaults_to_the_run_that_last_saw_the_bug(ctx: Ctx) -> None:
    conn = ctx.db()
    obs = BugObservation(route_pattern="/zone-reports", title="Drift NaN", symptom="NaN", severity=Severity.HIGH)
    with db.write(conn):
        run_id = runs.create(
            conn,
            mode=RunMode.EXPLORE,
        ).run_id
        bug_id = triage.observe(conn, run_id, obs, own_change=None, page_id=_page(ctx, "/zone-reports"), actor="x")
    r = call(ctx, cmd_misc.bug_attach_logs, bug_id, "-", stdin=b"ERROR boom")
    assert r.exit == 0, r.err
    assert [e.payload["bug_id"] for e in events.of_type(conn, "bug.logs", run_id=run_id)] == [bug_id]
    assert "--run" in call(ctx, cmd_misc.bug_attach_logs, _bug(ctx), "-", stdin=b"x").err  # never seen in a Run


def test_bug_update_status_ignore_and_stage(ctx: Ctx) -> None:
    bug_id = _bug(ctx)
    assert call(ctx, cmd_misc.bug_update, bug_id, "--status", "INVALID").exit == 0
    found = bugs.get(ctx.db(), bug_id)
    assert found is not None and found.status is BugStatus.INVALID
    conn = ctx.db()
    with db.write(conn):
        sig = signals.record_signal(conn, _page(ctx, "/zone-reports"), SignalKind.JS_ERROR, "E")
    assert call(ctx, cmd_misc.bug_update, "--ignore", str(sig)).exit == 0
    assert signals.active(conn) == []
    assert call(ctx, cmd_misc.bug_update, "--ignore", "424242").exit == 1
    confirmed = _bug(ctx, BugStatus.CONFIRMED)
    staged = call(ctx, cmd_misc.bug_update, confirmed, "--stage")
    assert staged.exit == 0, staged.err
    draft_id = staged.out.split()[1]
    draft = drafts.get(conn, draft_id)
    assert draft is not None and draft.target_key == "DEMO" and draft.status is DraftStatus.STAGED
    assert "bug publish --preview" in staged.out
    assert call(ctx, cmd_misc.bug_update, bug_id, "--stage").exit == 1  # INVALID is not CONFIRMED


def test_bug_update_stages_a_regressed_bug_too(ctx: Ctx) -> None:
    staged = call(ctx, cmd_misc.bug_update, _bug(ctx, BugStatus.REGRESSED), "--stage")
    assert staged.exit == 0, staged.err
    draft = drafts.get(ctx.db(), staged.out.split()[1])
    assert draft is not None and draft.status is DraftStatus.STAGED


def _staged_draft(ctx: Ctx) -> str:
    out = call(ctx, cmd_misc.bug_update, _bug(ctx, BugStatus.CONFIRMED), "--stage").out
    return out.split()[1]


def test_bug_publish_preview_mint_and_publish(ctx: Ctx, acli: Path) -> None:
    draft_id = _staged_draft(ctx)
    draft = drafts.get(ctx.db(), draft_id)
    assert draft is not None
    preview = call(ctx, cmd_misc.bug_publish, "--preview", draft_id)
    assert preview.exit == 0 and draft.payload_sha256 in preview.out and "Drift badge shows NaN" in preview.out
    assert f"argus bug publish --mint {draft_id} --sha {draft.payload_sha256}" in preview.out  # the hash it shows
    assert call(ctx, cmd_misc.bug_publish, "--mint", draft_id).exit == 2  # a mint names the hash it approves
    minted = call(ctx, cmd_misc.bug_publish, "--mint", draft_id, "--sha", draft.payload_sha256)
    assert minted.exit == 0, minted.err
    assert "token:" not in minted.out and "token=" not in minted.out and "[masked]" not in minted.out
    [token_file] = list(ctx.approvals_dir.glob("*.json"))
    assert str(token_file) in minted.out
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    command = f"argus bug publish {draft_id} --approve-token {token_file.stem}"
    assert command in minted.out
    assert _writes(acli) == []
    published = call(ctx, cmd_misc.bug_publish, draft_id, "--approve-token", token_file.stem)
    assert published.exit == 0, published.err
    [write] = _writes(acli)
    assert write["payload"] == draft.payload
    after = drafts.get(ctx.db(), draft_id)
    assert after is not None and after.status is DraftStatus.PUBLISHED and after.result_key is not None
    assert after.result_key in published.out
    again = call(ctx, cmd_misc.bug_publish, draft_id, "--approve-token", token_file.stem)
    assert again.exit == 1 and len(_writes(acli)) == 1


def test_a_mint_approves_only_the_payload_the_preview_showed(ctx: Ctx, acli: Path) -> None:
    """The store is not a secret: a payload, or its stored hash, changed after the preview is not minted."""
    draft_id, conn = _staged_draft(ctx), ctx.db()
    shown = call(ctx, cmd_misc.bug_publish, "--preview", draft_id).out.split("--sha ")[1].split()[0]
    conn.execute(
        "UPDATE jira_drafts SET payload = json_set(payload, '$.summary', 'other'), payload_sha256 = ?"
        " WHERE draft_id = ?",
        (shown, draft_id),
    )  # the stored hash kept: only a recomputed one sees the change
    minted = call(ctx, cmd_misc.bug_publish, "--mint", draft_id, "--sha", shown)
    assert minted.exit == 1 and "preview it again" in minted.err and not list(ctx.approvals_dir.glob("*.json"))
    again = call(ctx, cmd_misc.bug_publish, "--preview", draft_id).out
    assert "other" in again and shown not in again  # the preview recomputes the hash of what it shows


def test_bug_publish_refuses_a_bad_token_and_bad_usage(ctx: Ctx, acli: Path) -> None:
    draft_id = _staged_draft(ctx)
    bad = call(ctx, cmd_misc.bug_publish, draft_id, "--approve-token", "0" * 32)
    assert bad.exit == 1 and _writes(acli) == []
    assert call(ctx, cmd_misc.bug_publish, "--preview", "draft_nope").exit == 1
    assert call(ctx, cmd_misc.bug_publish, draft_id).exit == 2
    assert call(ctx, cmd_misc.bug_publish, "--preview", draft_id, "--mint").exit == 2


# ---------------------------------------------------------------- CI, navigation, feedback


def test_ci_triage_reads_a_log_from_stdin(ctx: Ctx) -> None:
    log = (
        "=================================== FAILURES ===================================\n"
        "_________________________________ test_login _________________________________\n"
        "tests/test_app.py:12: AssertionError\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_app.py::test_login - AssertionError: expected 200\n"
    )
    r = call(ctx, cmd_misc.ci_triage, "-", stdin=log.encode())
    assert r.exit == 0, r.err
    assert r.out.startswith("1 failure") and "test_login" in r.out and "assertion" in r.out
    assert call(ctx, cmd_misc.ci_triage, "-", stdin=b"all green\n").out.startswith("0 failures")


def test_ci_triage_reads_a_report_file_and_refuses_a_missing_or_malformed_one(ctx: Ctx, tmp_path: Path) -> None:
    report = tmp_path / "junit.xml"
    report.write_text(
        '<testsuites><testsuite name="tests/a.spec.ts"><testcase classname="tests/a.spec.ts" name="saves">'
        '<failure message="Error: expect(received).toBe(expected)">tests/a.spec.ts:9:5</failure>'
        "</testcase></testsuite></testsuites>"
    )
    r = call(ctx, cmd_misc.ci_triage, str(report))
    assert r.exit == 0 and r.out.startswith("1 failure") and "saves" in r.out and "assertion" in r.out, r.err
    r = call(ctx, cmd_misc.ci_triage, str(tmp_path / "gone.xml"))
    assert r.exit != 0 and "no CI report at" in r.err
    report.write_text("<testsuites><testsuite>")
    r = call(ctx, cmd_misc.ci_triage, str(report))
    assert r.exit != 0 and "not a well-formed JUnit XML report" in r.err and "internal error" not in r.err


def test_ci_triage_reads_tests_root_from_the_callers_folder(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Path | None] = []

    def triage(log: str, *, conn: sqlite3.Connection, tests_root: Path | None) -> list[object]:
        seen.append(tests_root)
        return []

    monkeypatch.setattr(ci_triage, "triage", triage)
    there = ctx.workspace / "web"
    r = invoke(cmd_misc.ci_triage, ctx, ["--tests-root", "e2e", "-"], stdin=b"", cwd=there)
    assert r.exit == 0, r.err
    assert seen == [there / "e2e"]
    # Without --tests-root, default to the workspace's configured 'tests' repo.
    r2 = invoke(cmd_misc.ci_triage, ctx, ["-"], stdin=b"", cwd=there)
    assert r2.exit == 0, r2.err
    tests_repo = next(repo for repo in ctx.config.source_repos if repo.role == "tests")
    assert seen[-1] == ctx.workspace / tests_repo.root


def test_nav_stats(ctx: Ctx) -> None:
    conn = ctx.db()
    with db.write(conn):
        navigation.save_locator(conn, Locator(page_id=_page(ctx, "/zone-reports"), intent="save", test_id="s"), "b1")
    r = call(ctx, cmd_misc.nav_stats)
    assert r.exit == 0 and "/zone-reports" in r.out and "1 locator" in r.out.splitlines()[0]


def test_feedback_analyze(ctx: Ctx) -> None:
    r = call(ctx, cmd_misc.feedback_analyze, "--days", "3")
    assert r.exit == 0 and "Nothing to tune" in r.out


# ---------------------------------------------------------------- admin store ops


def test_admin_quota_counts_tokens_and_storage(ctx: Ctx) -> None:
    conn = ctx.db()
    with db.write(conn):
        events.record_tokens(conn, TokenKind.BRIEF, 1234)
    r = call(ctx, cmd_misc.admin_quota)
    assert r.exit == 0 and "brief" in r.out and "1,234" in r.out and "store" in r.out


def test_admin_gc(ctx: Ctx) -> None:
    ctx.cas.put(b"orphan")
    r = call(ctx, cmd_misc.admin_gc)
    assert r.exit == 0 and r.out.startswith("gc:")


def test_admin_clean_diag_writes_counts_only(ctx: Ctx) -> None:
    (ctx.argus_dir / "guard").mkdir()
    (ctx.argus_dir / "guard" / "denials.log").write_text('{"rule": "jira"}\n{"rule": "secrets"}\n')
    r = call(ctx, cmd_misc.admin_clean_diag)
    assert r.exit == 0, r.err
    path = ctx.views_dir / "CLEAN_DIAG.json"
    assert str(path) in r.out
    doc = json.loads(path.read_text())
    assert doc["guard.denials"] == 2 and doc["map.files"] > 0
    assert all(isinstance(v, int) for v in doc.values())
    rules = {k: v for k, v in doc.items() if k.startswith("rule.")}
    assert rules == sync.rule_counts(ctx.db()) and rules["rule.route-jsx.matches"] > 0  # per-rule counts of map sync


def test_ping(ctx: Ctx) -> None:
    assert call(ctx, cmd_misc.ping).out.startswith("pong")


def test_no_daemon_modules_import_no_asyncio_or_playwright() -> None:
    code = (
        "import sys\n"
        "import argus.surface.cmd_misc, argus.surface.admin\n"
        "import argus.views.tables, argus.views.dossier, argus.views.setup\n"
        "print(sorted(m for m in ('asyncio', 'playwright') if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_admin_gc_sweeps_expired_approval_tokens(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    approvals.mint(ctx.approvals_dir, "draft_1", DraftAction.COMMENT, "DEMO-1", "0" * 64)
    monkeypatch.setattr(approvals, "now_ms", lambda: db.now_ms() + approvals.TTL_MS + 1)
    assert call(ctx, cmd_misc.admin_gc).exit == 0
    assert list(ctx.approvals_dir.iterdir()) == []


def test_reconcile_claim_only_after_publisher_stops(ctx: Ctx, acli: Path) -> None:
    did = _staged_draft(ctx)
    conn = ctx.db()

    def recover(*args: str) -> Reply:
        return call(ctx, cmd_misc.bug_reconcile, did, *args)

    assert recover().exit == 2
    assert recover("--confirmed-absent", "--published", "DEMO-1").exit == 2
    assert recover("--confirmed-absent").exit == 1
    with db.write(conn):
        assert drafts.claim(conn, did)
    with jira._publication_lock(ctx.approvals_dir):
        assert recover("--confirmed-absent").exit == 1
    assert recover("--published", "PROJ-42").exit == 1
    assert "bug reconcile" in call(ctx, cmd_misc.bug_publish, "--preview", did).out
    assert "claimed" in call(ctx, cmd_misc.bug_publish, "--mint", did, "--sha", "x").err
    assert "--stage --confirmed-absent" in recover("--confirmed-absent").out
    assert recover("--published", "DEMO-42").exit == 1
    assert (draft := drafts.get(conn, did)) and draft.status is DraftStatus.FAILED
    with db.write(conn):
        did = drafts.stage(conn, DraftAction.COMMENT, "DEMO-5", {"body": "hello"}).draft_id
        assert drafts.claim(conn, did)
    assert recover("--published", "DEMO-6").exit == 1
    assert recover("--published", "DEMO-5").exit == 0
    assert _writes(acli) == []


def test_status_exclusions_and_undo(ctx: Ctx) -> None:
    _seed_unresolved(ctx, "web", "served_by", 1)
    uid = str(sync.unresolved_rows(ctx.db(), kind="served_by")[0][0])
    other = str(sync.unresolved_rows(ctx.db(), kind="imports")[0][0])

    def status(*args: str) -> str:
        result = call(ctx, cmd_misc.map_sync, "--status", *args)
        assert result.exit == 0, result.err
        return result.out

    for row, reason in [(other, "test_client"), (uid, "other")]:
        assert call(ctx, cmd_misc.map_sync, "--status", "--mark-unresolvable", row, "--reason", reason).exit == 1
    assert call(ctx, cmd_misc.map_sync, "--status", "--reopen", uid, "--drop", "web").exit == 2
    assert "test_client" in status("--mark-unresolvable", uid, "--reason", "test_client")
    assert "1 unresolvable excluded" in status() and "served_by" not in status()
    assert "unresolved: 1 of" in status()
    assert "test_client" in status("--unresolvable")
    assert "test_client" not in status("--unresolvable", "--after", uid)
    assert "reopened" in status("--reopen", uid)
    assert "served_by" in status() and "unresolved: 2 of" in status()


@pytest.mark.parametrize(
    "flags",
    [
        ["--reopen", "1"],
        ["--status", "--mark-unresolvable", "1"],
        ["--status", "--reason", "external_service"],
        ["--status", "--reopen", "1", "--unresolvable"],
        ["--status", "--unresolvable", "--kind", "imports"],
        ["--status", "--reopen", "1", "--after", "1"],
        ["--status", "--unresolvable", "--repo", "web"],
        ["--status", "--reopen", "1", "--full"],
        ["--status", "--reopen", "1", "--resolve", "-"],
    ],
)
def test_exclusion_flags_require_one_status_action(ctx: Ctx, flags: list[str]) -> None:
    assert call(ctx, cmd_misc.map_sync, *flags).exit == 2
