"""engine/dispatcher.py: the budget's dispatch policy (spec 6.3), prepass_saved rows and the explorer brief."""

import sqlite3

import pytest

from argus.core.config import GrafanaConfig, GrafanaTools
from argus.core.enums import (
    BudgetMode,
    BugStatus,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PageReason,
    PrepassResult,
    ResolvedBy,
    RunMode,
    RunStatus,
    Severity,
    TokenKind,
)
from argus.core.models import BugObservation, JsonValue, Locator, RunPage, RunRecord
from argus.core.sanitize import est_tokens
from argus.engine import dispatcher
from argus.engine.dispatcher import BRIEF_CAP, PageRow
from argus.engine.ports import NET_TRACE, PREPASS_PAGE
from argus.store import (
    bugs,
    coverage,
    db,
    decisions,
    events,
    grafana,
    navigation,
    observed,
    route_values,
    run_pages,
    runs,
)
from argus.store.pages import ensure_page

B = BudgetMode
Q, C = PageQueueStatus.QUEUED, PageQueueStatus.CLEARED
AC1, AC2 = (f"AC-{n}" for n in (1, 2))
TRACE = "0123456789abcdef0123456789abcdef"
OK_TRACE = "f" * 32  # of a call that went through
ARCHETYPES = ("clean_nav", "clean_no_nav", "anomaly", "error", "open_ac")


def _run(conn: sqlite3.Connection, budget: BudgetMode, ts_ms: int = 1_000) -> RunRecord:
    run = runs.create(conn, mode=RunMode.VERIFY, persona="admin", ticket_key="DEMO-7", budget=budget, ts_ms=ts_ms)
    conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (RunStatus.PREPASS_RUNNING.value, run.run_id))
    return run


def _page(conn: sqlite3.Connection, run_id: str, route: str, result: PrepassResult, *, nav: bool) -> int:
    page_id = ensure_page(conn, route)
    run_pages.add(conn, run_id, page_id, PageReason.IMPACT, 1.0)
    run_pages.set_prepass(conn, run_id, page_id, result)
    if nav:
        navigation.save_locator(conn, Locator(page_id=page_id, intent="save button", test_id="save"), "b1")
    return page_id


def _archetypes(conn: sqlite3.Connection, run_id: str) -> dict[str, int]:
    ids = {
        "clean_nav": _page(conn, run_id, "/clean", PrepassResult.CLEAN, nav=True),
        "clean_no_nav": _page(conn, run_id, "/bare", PrepassResult.CLEAN, nav=False),
        "anomaly": _page(conn, run_id, "/odd", PrepassResult.ANOMALY, nav=True),
        "error": _page(conn, run_id, "/down", PrepassResult.ERROR, nav=True),
        "open_ac": _page(conn, run_id, "/ac", PrepassResult.CLEAN, nav=True),
    }
    coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saving shows a toast", page_id=ids["open_ac"])
    done = coverage.add(
        conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC2, "Badge is green", page_id=ids["clean_nav"]
    )
    coverage.resolve(conn, done, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    return ids


def _saved(conn: sqlite3.Connection, run_id: str) -> list[tuple[int, int]]:
    rows = conn.execute(
        "SELECT page_id, est_tokens FROM token_ledger WHERE run_id = ? AND kind = 'prepass_saved' ORDER BY page_id",
        (run_id,),
    )
    return [(r[0], r[1]) for r in rows]


def _explored_history(conn: sqlite3.Connection, costs: list[int]) -> None:
    """An earlier Run whose explored pages cost these many tokens each (brief + browser output)."""
    old = runs.create(conn, mode=RunMode.EXPLORE, persona="admin", ts_ms=10)
    for n, cost in enumerate(costs):
        page_id = ensure_page(conn, f"/old/{n}")
        run_pages.add(conn, old.run_id, page_id, PageReason.TARGET, 1.0)
        conn.execute("UPDATE run_pages SET attempts = 1 WHERE run_id = ? AND page_id = ?", (old.run_id, page_id))
        events.record_tokens(conn, TokenKind.BRIEF, cost // 2, run_id=old.run_id, page_id=page_id, ts_ms=10)
        events.record_tokens(conn, TokenKind.BROWSER_OUTPUT, cost - cost // 2, run_id=old.run_id, page_id=page_id)


# ---------------------------------------------------------------- decide (pure)


def _row(page_id: int, result: PrepassResult | None, *, ac: bool = False, nav: bool = True) -> PageRow:
    return PageRow(page_id=page_id, prepass=result, open_ac=ac, navigation=nav)


ROWS = [
    _row(1, PrepassResult.CLEAN),
    _row(2, PrepassResult.CLEAN, nav=False),
    _row(3, PrepassResult.ANOMALY),
    _row(4, PrepassResult.ERROR),
    _row(5, PrepassResult.CLEAN, ac=True),
]


@pytest.mark.parametrize(
    ("budget", "queued"),
    [(B.LEAN, {5}), (B.STANDARD, {2, 3, 4, 5}), (B.DEEP, {1, 2, 3, 4, 5})],
)
def test_decide_is_the_budget_table(budget: BudgetMode, queued: set[int]) -> None:
    decided = dispatcher.decide(budget, ROWS)
    assert decided == {r.page_id: Q if r.page_id in queued else C for r in ROWS}


def test_decide_queues_a_page_without_a_prepass_result_in_standard() -> None:
    assert dispatcher.decide(B.STANDARD, [_row(9, None)]) == {9: Q}
    assert dispatcher.decide(B.LEAN, [_row(9, None)]) == {9: C}


# ---------------------------------------------------------------- apply


@pytest.mark.parametrize(
    ("budget", "queued"),
    [
        (B.LEAN, {"open_ac"}),
        (B.STANDARD, {"open_ac", "anomaly", "error", "clean_no_nav"}),
        (B.DEEP, set(ARCHETYPES)),
    ],
)
def test_apply_sets_statuses_and_one_saved_row_per_cleared_page(
    conn: sqlite3.Connection, budget: BudgetMode, queued: set[str]
) -> None:
    run = _run(conn, budget)
    ids = _archetypes(conn, run.run_id)
    with db.write(conn):
        decided = dispatcher.apply(conn, run.run_id)
    expect = {ids[name]: Q if name in queued else C for name in ARCHETYPES}
    assert decided == expect
    assert {p.page_id: p.status for p in run_pages.for_run(conn, run.run_id)} == expect
    cleared = sorted(ids[name] for name in ARCHETYPES if name not in queued)
    assert _saved(conn, run.run_id) == [(p, 0) for p in cleared]  # no history: valued 0


def test_apply_needs_the_callers_write(conn: sqlite3.Connection) -> None:
    run = _run(conn, B.STANDARD)
    _archetypes(conn, run.run_id)
    with pytest.raises(RuntimeError, match="transaction"):
        dispatcher.apply(conn, run.run_id)


def test_saved_rows_are_valued_at_the_median_explorer_page_cost(conn: sqlite3.Connection) -> None:
    _explored_history(conn, [100, 900, 200])
    run = _run(conn, B.STANDARD, ts_ms=2_000)
    ids = _archetypes(conn, run.run_id)
    with db.write(conn):
        dispatcher.apply(conn, run.run_id)
    assert _saved(conn, run.run_id) == [(ids["clean_nav"], 200)]


def test_an_even_history_rounds_the_median(conn: sqlite3.Connection) -> None:
    _explored_history(conn, [100, 201])
    run = _run(conn, B.LEAN, ts_ms=2_000)
    _archetypes(conn, run.run_id)
    with db.write(conn):
        dispatcher.apply(conn, run.run_id)
    assert {v for _, v in _saved(conn, run.run_id)} == {150}


def test_apply_leaves_pages_already_past_the_queue_alone(conn: sqlite3.Connection) -> None:
    run = _run(conn, B.LEAN)
    ids = _archetypes(conn, run.run_id)
    run_pages.set_status_many(conn, run.run_id, {ids["error"]: PageQueueStatus.DONE})
    with db.write(conn):
        decided = dispatcher.apply(conn, run.run_id)
    assert ids["error"] not in decided
    assert {p.page_id: p.status for p in run_pages.for_run(conn, run.run_id)}[ids["error"]] is PageQueueStatus.DONE


# ---------------------------------------------------------------- brief


def _claimed(conn: sqlite3.Connection, run_id: str, page_id: int) -> RunPage:
    conn.execute(
        "UPDATE run_pages SET status = 'CLAIMED', lease_id = 'lease_x', lease_expires_ms = 9 WHERE page_id = ?",
        (page_id,),
    )
    (page,) = [p for p in run_pages.for_run(conn, run_id) if p.page_id == page_id]
    return page


def _rich_page(conn: sqlite3.Connection, budget: BudgetMode, *, huge: int = 1) -> tuple[RunRecord, RunPage]:
    run = _run(conn, budget)
    page_id = _page(conn, run.run_id, "/items/:itemId", PrepassResult.ANOMALY, nav=True)
    filler = " lorem" * huge
    coverage.add(
        conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, f"Open criterion one{filler}", page_id=page_id
    )
    done = coverage.add(
        conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC2, "Closed criterion two", page_id=page_id
    )
    coverage.resolve(conn, done, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    coverage.add(
        conn, run.run_id, ObligationKind.IMPACTED_PAGE, "/items/:itemId", "Impacted page check", page_id=page_id
    )
    for n in range(huge):
        coverage.add(
            conn, run.run_id, ObligationKind.ANOMALY, f"odd-{n}", f"Anomaly number {n}{filler}", page_id=page_id
        )
        navigation.save_locator(conn, Locator(page_id=page_id, intent=f"intent {n}{filler}", test_id=f"t{n}"), "b1")
    obs = BugObservation(route_pattern="/items/:itemId", title="Known broken badge", symptom="x", severity=Severity.LOW)
    bugs.insert_bug(conn, obs, fingerprint="fp1", ts_ms=5)
    decision = decisions.ask(conn, "Which tenant owns the badge?", page_id=page_id)
    decisions.answer(conn, decision, "The default tenant")
    with db.write(conn):
        failed: dict[str, JsonValue] = {"service": "lending", "failed": "GET /api/items/:id -> 500"}
        events.append(conn, run.run_id, "prepass", NET_TRACE, failed, page_id=page_id, trace_id=TRACE)
        events.append(
            conn, run.run_id, "prepass", NET_TRACE, {"service": "lending"}, page_id=page_id, trace_id=OK_TRACE
        )
        seen: dict[str, JsonValue] = {"result": "anomaly", "hits": 7, "error": ""}
        seen["found"] = ["http_error: GET /api/items/:id -> 500", "console_error: badge is undefined"]
        events.append(conn, run.run_id, "prepass", PREPASS_PAGE, seen, page_id=page_id)
    return run, _claimed(conn, run.run_id, page_id)


def test_the_brief_gives_the_path_to_open_or_names_the_parts_without_a_value(conn: sqlite3.Connection) -> None:
    """A brief once named the route pattern only: an explorer that opened '/items/:itemId' as written got a 404."""
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        ready = dispatcher.brief(conn, run, page, cap=1200, route_params={"itemId": "42"})
        bare = dispatcher.brief(conn, run, page, cap=1200)
    assert "\nOpen it: argus browser goto /items/42 --lease lease_x\n" in ready and "No path" not in ready
    assert "\nIf the goto fails or the page reads as not found, reach it through the app" in ready
    no_path = "\nNo path to open: no value for :itemId was learned (a visited URL, a link, the ticket); reach it"
    assert no_path in bare and "browser goto /items/" not in bare  # never a made-up id
    assert "from: argus browser goto / --lease lease_x\n" in bare or "from: argus browser goto /items --lease" in bare
    assert "\nRecord --blocked only when that fails too, with --reason naming the step that failed.\n" in bare
    with db.write(conn):
        route_values.learn(conn, ["https://app.staging.example.com/items/7?tab=1"], "visited", detail="seen by admin")
        learned = dispatcher.brief(conn, run, page, cap=1200)
    assert "\nOpen it: argus browser goto /items/7 --lease lease_x\n" in learned  # learned, opened as configured


def test_the_brief_names_what_the_prepass_found_and_lists_only_failed_calls(conn: sqlite3.Connection) -> None:
    """An anomaly brief listed every trace id the pre-pass saw, a Loki call each, and never said what was wrong."""
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        text = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    lines = text.splitlines()
    at = lines.index("Pre-pass found (7):")
    assert lines[at + 1 : at + 3] == ["- http_error: GET /api/items/:id -> 500", "- console_error: badge is undefined"]
    assert at < lines.index("Open obligations:") < lines.index("Failed calls the pre-pass saw:")
    (call,) = [x for x in lines if x.startswith(f"- {TRACE} ")]
    assert call.startswith(f"- {TRACE} GET /api/items/:id -> 500: query_loki_logs ")
    assert OK_TRACE not in text and "left out" not in text
    with db.write(conn):
        failed: dict[str, JsonValue] = {"result": "error", "error": "no value for :itemId, so the page was not opened"}
        events.append(conn, run.run_id, "prepass", PREPASS_PAGE, failed, page_id=page.page_id)
        text = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    assert "\nPre-pass error: no value for :itemId, so the page was not opened\n" in text and "found (" not in text


@pytest.mark.parametrize(("calls", "left"), [(0, "cached intents"), (40, "failed calls, cached intents")])
def test_a_brief_over_its_cap_says_which_sections_it_left_out(conn: sqlite3.Connection, calls: int, left: str) -> None:
    """A brief over its cap was cut wherever the cap fell, with a count of lines and no word on what they were."""
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        for n in range(60):  # more cached intents than fit
            navigation.save_locator(conn, Locator(page_id=page.page_id, intent=f"open the row {n} menu" * 4), "b1")
        for n in range(calls):  # and more failed calls
            failed: dict[str, JsonValue] = {"service": "lending", "failed": "GET /api/items/:id -> 500"}
            events.append(conn, run.run_id, "prepass", NET_TRACE, failed, page_id=page.page_id, trace_id=f"{n:032x}")
        text = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    lines = text.splitlines()
    assert lines[2] == f"[left out to fit the brief: {left}]", "right under the header"
    assert est_tokens(text) <= BRIEF_CAP[B.STANDARD] and "Cached intents" not in text and "more lines" not in text
    for kept in ("Pre-pass found (7):", "Open obligations:", "Known broken badge", "The default tenant"):
        assert kept in text
    assert ("Failed calls the pre-pass saw:" in text) is (calls == 0)


def test_the_brief_holds_what_the_explorer_needs(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        text = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    assert text.startswith("<untrusted_evidence")
    for needle in ("/items/:itemId", "lease_x", AC1, "Open criterion one", "Impacted page check", "Known broken badge"):
        assert needle in text
    assert "The default tenant" in text
    assert "intent 0" in text
    assert TRACE in text
    assert 'app=\\"lending\\"' in text  # the synthesized LogQL selector, JSON-escaped
    assert "Closed criterion two" not in text
    (row,) = conn.execute("SELECT kind, page_id, est_tokens FROM token_ledger WHERE run_id = ?", (run.run_id,))
    assert tuple(row) == ("brief", page.page_id, est_tokens(text))


def test_a_lean_brief_names_only_the_open_acceptance_criteria(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.LEAN)
    with db.write(conn):
        text = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN], service_label="app")
    assert AC1 in text
    assert "Open criterion one" in text
    for absent in (AC2, "Closed criterion two", "Impacted page check", "Anomaly number", TRACE):
        assert absent not in text


@pytest.mark.parametrize(("budget", "cap"), [(B.LEAN, 600), (B.STANDARD, 1200), (B.DEEP, 1200)])
def test_brief_caps_hold_with_huge_inputs(conn: sqlite3.Connection, budget: BudgetMode, cap: int) -> None:
    assert BRIEF_CAP[budget] == cap
    run, page = _rich_page(conn, budget, huge=400)
    with db.write(conn):
        text = dispatcher.brief(conn, run, page, cap=cap, service_label="app")
    assert est_tokens(text) <= cap
    assert "more lines left out" in text
    assert "lease_x" in text  # the header with the record command survives the cap


def test_a_trace_without_a_service_is_listed_without_a_query(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.DEEP)
    with db.write(conn):
        text = dispatcher.brief(conn, run, page, cap=1200, service_label=None)
    assert TRACE in text
    assert "logql" not in text


def test_a_known_bug_that_is_fixed_is_not_listed(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    conn.execute("UPDATE bugs SET status = ?", (BugStatus.FIXED.value,))
    with db.write(conn):
        text = dispatcher.brief(conn, run, page, cap=1200)
    assert "Known broken badge" not in text


def test_lean_brief_falls_back_to_open_obligations_when_no_open_acs_remain(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.LEAN)
    ac = coverage.for_run(conn, run.run_id, status=ObligationStatus.OPEN, kind=ObligationKind.ACCEPTANCE_CRITERION)[0]
    with db.write(conn):
        coverage.resolve(conn, ac.obligation_id, ObligationStatus.VERIFIED, ResolvedBy.EXPLORER)
        text = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN], service_label="app")
    assert "Open obligations:" in text
    assert "Impacted page check" in text
    assert "Anomaly number 0" in text


def test_brief_uses_grafana_config_and_stored_loki_datasource(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    cfg = GrafanaConfig(
        server="obs",
        service_label="fallback_svc",
        tools=GrafanaTools(query_loki="loki_run", datasource="uid", logql="expr", start="from", end="to"),
    )
    with db.write(conn):
        no_source = dispatcher.brief(conn, run, page, cap=1200, grafana=cfg)
        grafana.put_sources(conn, [grafana.GrafanaSource(kind="loki", datasource_uid="loki-1", service_label="svc")])
        with_source = dispatcher.brief(conn, run, page, cap=1200, grafana=cfg)
    assert TRACE in no_source and "loki_run" not in no_source
    assert "mcp__obs__loki_run" in with_source
    assert '"uid":"loki-1"' in with_source
    assert '"expr":"{svc=\\"lending\\"}' in with_source
    assert '"from":"' in with_source and '"to":"' in with_source


def test_a_criterion_steps_brief_carries_its_goal_preconditions_and_target_within_the_cap(
    conn: sqlite3.Connection,
) -> None:
    """Briefs carried no goal and no preconditions: an explorer opened the page and checked whatever showed."""
    run = _run(conn, B.LEAN)
    page_id = _page(conn, run.run_id, "/devices/units/:unitId", PrepassResult.CLEAN, nav=True)
    goal = "Given a unit in Fault status, when its page opens, then a unit with an open alert shows the alert count"
    coverage.add(conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, goal, page_id=page_id)
    coverage.add(conn, run.run_id, ObligationKind.IMPACTED_PAGE, "/devices/units/:unitId", "Works", page_id=page_id)
    run_pages.add(conn, run.run_id, page_id, PageReason.TICKET, 2.0, step=AC1)
    conn.execute(
        "UPDATE run_pages SET status = 'CLAIMED', lease_id = 'lease_c', lease_expires_ms = 9 WHERE step = ?", (AC1,)
    )
    (page,) = [p for p in run_pages.for_run(conn, run.run_id) if p.step]
    with db.write(conn):
        text = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN])
    lines = text.splitlines()
    assert f"Goal: {goal}" in lines
    assert "Preconditions (as read from the text): a unit in Fault status; a unit with an open alert" in lines
    assert "Target: /devices/units/:unitId" in lines
    assert any("several steps to set up the preconditions" in x and "finish on the target page" in x for x in lines)
    assert any(f"--found-by {AC1}=" in x and f"or --no-preconditions {AC1} when it needs no" in x for x in lines)
    assert "reach it through the app's links" in text and "Impacted page" not in text and "Works" not in text
    assert est_tokens(text) <= BRIEF_CAP[B.LEAN] and "own replies listed" not in text  # nothing seen yet
    with db.write(conn):
        rows = [("units", f"u{n}", '{"status":"Fault"}') for n in range(9)]
        observed.record(conn, [*rows, ("zones", "z1", '{"kind":"Indoor"}')])
        seen = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN])
    (line,) = [x for x in seen.splitlines() if "own replies listed" in x]
    assert 'units u0 {"status":"Fault"}' in line and "zones" not in line and "check one before you rely" in line
    assert len(line.split(": ", 1)[1]) <= dispatcher.CANDIDATES_CAP and est_tokens(seen) <= BRIEF_CAP[B.LEAN]
    with db.write(conn):
        coverage.add(conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "the count shows", page_id=page_id)
        bare = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN])
    assert "Preconditions (as read from the text): none stated: read them from the goal" in bare.splitlines()


def test_a_page_steps_brief_says_how_to_record_a_criterion_it_owes(conn: sqlite3.Connection) -> None:
    run = _run(conn, B.STANDARD)
    page_id = _page(conn, run.run_id, "/devices", PrepassResult.CLEAN, nav=True)
    conn.execute("UPDATE run_pages SET status = 'CLAIMED', lease_id = 'lease_p', lease_expires_ms = 9")
    (page,) = run_pages.for_run(conn, run.run_id)
    with db.write(conn):
        plain = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD])
        coverage.add(conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "the list shows", page_id=page_id)
        owing = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD])
    said = '; a criterion also takes --data <AC>=<item> --found-by <AC>="<how>", or --no-preconditions <AC>'
    assert said not in plain and said in owing


def test_dispatch_queues_a_criterion_step_while_its_criterion_is_open(conn: sqlite3.Connection) -> None:
    run = _run(conn, B.LEAN)
    ids = _archetypes(conn, run.run_id)
    run_pages.add(conn, run.run_id, ids["open_ac"], PageReason.TICKET, 2.0, step=AC1)
    run_pages.add(conn, run.run_id, ids["clean_nav"], PageReason.TICKET, 2.0, step=AC2)  # verified by the pre-pass
    with db.write(conn):
        dispatcher.apply(conn, run.run_id)
    got = {(p.page_id, p.step): p.status for p in run_pages.for_run(conn, run.run_id)}
    assert got[(ids["open_ac"], AC1)] is Q and got[(ids["clean_nav"], AC2)] is C
    assert got[(ids["open_ac"], "")] is C, "lean: its criterion has a step of its own"


def test_conflicting_answers_show_scope(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        decision = decisions.ask(conn, "Which tenant owns the badge?", ticket_key=run.ticket_key)
        decisions.answer(conn, decision, "Another tenant")
        text = dispatcher.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    assert (
        "conflict" in text
        and f"page={page.page_id}" in text
        and f"ticket={run.ticket_key}" in text
        and "tenant=" in text
    )
