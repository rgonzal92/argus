"""engine/hydrator.py: the ticket, its acceptance criteria and ambiguities, the Ticket dossier (T2), and drift."""

import sqlite3
import time
from collections.abc import Collection, Sequence
from pathlib import Path

import msgspec
import pytest

from argus.codemap.impact import ImpactHit
from argus.core.enums import BugStatus, ObligationKind, ObligationStatus, RunMode, RunStatus, Severity
from argus.core.models import BugObservation, JsonValue, RawTicket, RunRecord
from argus.core.sanitize import est_tokens
from argus.engine import fsm, hydrator
from argus.engine.hydrator import AcceptanceCriterion, Dossier, HydrateError
from argus.store import bugs, coverage, db, decisions, events, route_values, runs
from argus.store.cas import CAS
from argus.store.pages import ensure_page

KEY = "DEMO-7"
AC1, AC2, AC3, AC4 = (f"AC-{n}" for n in (1, 2, 3, 4))


class FakeFacts:
    def __init__(
        self, touched: set[str] | None = None, hits: Sequence[ImpactHit] = (), found: Sequence[ImpactHit] = ()
    ) -> None:
        self.touched = touched or set()
        self.hits = list(hits)
        self.found = list(found)
        self.page_calls: list[set[int]] = []
        self.searches: list[tuple[str, int]] = []

    def touched_files(self, ticket_key: str) -> set[str]:
        return set(self.touched)

    def impact_of_files(self, files: Collection[str]) -> Sequence[ImpactHit]:
        return self.hits if files else []

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[ImpactHit]:
        self.page_calls.append(set(page_ids))
        return self.hits

    def search_code(self, text: str, *, limit: int = 20) -> Sequence[ImpactHit]:
        self.searches.append((text, limit))
        return self.found[:limit]

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        return {}

    def sweep_required(self, ticket_key: str) -> bool | None:
        return True

    def services(self, page_id: int) -> list[str]:
        return []

    def criterion_hint(self, page_id: int, text: str) -> str:
        return ""

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        return None


@pytest.fixture
def cas(tmp_path: Path) -> CAS:
    return CAS(tmp_path / "cas")


def _adf(*blocks: JsonValue) -> JsonValue:
    return {"type": "doc", "version": 1, "content": list(blocks)}


def _para(*texts: str) -> JsonValue:
    return {"type": "paragraph", "content": [{"type": "text", "text": t} for t in texts]}


def _bullets(*items: str) -> JsonValue:
    return {"type": "bulletList", "content": [{"type": "listItem", "content": [_para(i)]} for i in items]}


def _verify_run(conn: sqlite3.Connection) -> RunRecord:
    return runs.create(conn, mode=RunMode.VERIFY, ticket_key=KEY, ts_ms=1)


def _get(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    run = runs.get(conn, run_id)
    assert run
    return run


def _dossier(cas: CAS, run: RunRecord) -> Dossier:
    assert run.dossier_cas
    return msgspec.json.decode(cas.get(run.dossier_cas), type=Dossier)


# ---------------------------------------------------------------- reading a ticket


def test_an_adf_description_is_flattened_to_text() -> None:
    raw: JsonValue = {
        "key": KEY,
        "fields": {
            "summary": "Badge count on the dashboard",
            "description": _adf(
                _para("Show the ", "unread count."),
                {
                    "type": "paragraph",
                    "content": [{"type": "text", "text": "a"}, {"type": "hardBreak"}, {"type": "text", "text": "b"}],
                },
                _bullets("AC1: the badge shows the unread count", "AC2: the badge hides at zero"),
            ),
        },
    }
    t = hydrator.ticket_from_json(raw)
    assert (t.key, t.summary) == (KEY, "Badge count on the dashboard")
    assert "Show the unread count." in t.description
    assert "a\nb" in t.description
    assert t.acs == (
        AcceptanceCriterion(id=AC1, text="the badge shows the unread count"),
        AcceptanceCriterion(id=AC2, text="the badge hides at zero"),
    )
    assert not t.acs_inferred


def _node(kind: str, *content: JsonValue, **attrs: JsonValue) -> JsonValue:
    return {"type": kind, "content": list(content), **({"attrs": attrs} if attrs else {})}


def test_cards_mentions_statuses_dates_tables_checklists_and_code_survive_flattening() -> None:
    def text(t: str) -> JsonValue:
        return {"type": "text", "text": t}

    doc = _adf(
        _node(
            "paragraph",
            text("See "),
            _node("inlineCard", url="https://app.example.com/x?a=1"),
            text(" by "),
            _node("mention", text="@Ana"),
            text(" "),
            _node("status", text="BLOCKED"),
            text(" due "),
            _node("date", timestamp="1765411200000"),
        ),
        _node("table", _node("tableRow", _node("tableHeader", _para("A")), _node("tableCell", _para("B")))),
        _node("orderedList", _node("listItem", _para("one")), _node("listItem", _para("two"))),
        _node("codeBlock", text("x = 1")),
        _para("Acceptance criteria:"),
        _node("taskList", _node("taskItem", text("the badge shows")), _node("taskItem", text("it hides at zero"))),
    )
    flat = hydrator.flatten_adf(doc)
    assert "See https://app.example.com/x?a=1 by @Ana [BLOCKED] due 2025-12-11" in flat
    assert "A | B\n" in flat and "1. one\n2. two\n" in flat and "```\nx = 1\n```\n" in flat
    t = hydrator.ticket_from_json({"key": KEY, "fields": {"summary": "S", "description": doc}})
    assert [ac.text for ac in t.acs] == ["the badge shows", "it hides at zero"]
    for odd in ("9" * 20, "9" * 400):  # out of range for a date: kept as written, never a hydration crash
        assert hydrator.flatten_adf(_adf(_node("paragraph", _node("date", timestamp=odd)))).strip() == odd


def test_a_plain_text_description_and_a_missing_one_are_read() -> None:
    t = hydrator.ticket_from_json({"key": KEY, "fields": {"summary": "S", "description": "AC1: works"}})
    assert t.acs == (AcceptanceCriterion(id=AC1, text="works"),)
    t2 = hydrator.ticket_from_json({"key": KEY, "fields": {"summary": "S", "description": None}})
    assert t2.description == ""


MAPPED = {
    "acceptance_criteria": "customfield_10001",
    "steps_to_reproduce": "customfield_10002",
    "environment": "environment",
    "severity": "customfield_10003",
    "build": "customfield_10004",
}


def test_mapped_fields_are_read_and_their_criteria_come_first() -> None:
    """[jira.fields]: criteria from the mapped field (ADF, unnumbered) come before the description's, a repeat
    once; the other roles are kept as text, from ADF, plain text, an option or a list."""
    raw: JsonValue = {
        "key": KEY,
        "fields": {
            "summary": "Badge count",
            "description": "AC1: the badge hides at zero\nAC2: the badge shows the count",
            "customfield_10001": _adf(_bullets("The badge shows the count", "the badge links to /inbox")),
            "customfield_10002": _adf(_para("Open the dashboard"), _para("Read the badge")),
            "environment": "staging, Chrome",
            "customfield_10003": {"self": "https://jira.example.com/x", "value": "High", "id": "1"},
            "customfield_10004": [{"name": "b41"}, {"name": "b42"}],
            "customfield_10099": "not mapped",
        },
    }
    t = hydrator.ticket_from_json(raw, MAPPED)
    assert [(a.id, a.text) for a in t.acs] == [
        (AC1, "The badge shows the count"),
        (AC2, "the badge links to /inbox"),
        (AC3, "the badge hides at zero"),  # the description's AC1 and AC2 take the next free numbers; a repeat goes
    ]
    assert t.details == (
        ("steps_to_reproduce", "Open the dashboard\nRead the badge"),
        ("environment", "staging, Chrome"),
        ("severity", "High"),
        ("build", "b41, b42"),
    )
    assert not t.acs_inferred
    rendered = hydrator.render(Dossier(run_id="run_1", mode=RunMode.VERIFY, ticket=t))
    assert "Steps to reproduce:" in rendered and "  Open the dashboard" in rendered
    assert "Environment: staging, Chrome" in rendered and "Build: b41, b42" in rendered


def test_numbered_criteria_in_a_field_keep_their_numbers_and_absent_fields_add_nothing() -> None:
    raw: JsonValue = {"key": KEY, "fields": {"summary": "S", "description": "", "customfield_10001": "AC2: two"}}
    t = hydrator.ticket_from_json(raw, MAPPED)
    assert [(a.id, a.text) for a in t.acs] == [(AC2, "two")] and t.details == ()
    plain = hydrator.ticket_from_json({"key": KEY, "fields": {"summary": "S", "description": "AC1: one"}})
    mapped = hydrator.ticket_from_json({"key": KEY, "fields": {"summary": "S", "description": "AC1: one"}}, MAPPED)
    assert hydrator.ticket_hash(plain) == hydrator.ticket_hash(mapped)  # nothing mapped is set: the same hash


def test_a_changed_mapped_field_changes_the_hash() -> None:
    def ticket(steps: str) -> hydrator.Ticket:
        fields: dict[str, JsonValue] = {"summary": "S", "description": "AC1: one", "customfield_10002": steps}
        return hydrator.ticket_from_json({"key": KEY, "fields": fields}, MAPPED)

    assert hydrator.ticket_hash(ticket("open it")) != hydrator.ticket_hash(ticket("open it twice"))


@pytest.mark.parametrize("raw", ["Error: work item was not found", {"key": KEY}, {"fields": {"summary": "s"}}, None])
def test_an_error_body_or_a_shapeless_issue_is_refused(raw: JsonValue) -> None:
    with pytest.raises(HydrateError):
        hydrator.ticket_from_json(raw)


def test_a_pasted_ticket_takes_its_first_line_as_the_summary() -> None:
    t = hydrator.ticket_from_paste("\n  Badge count  \nAC1: shows the count\n", KEY)
    assert (t.key, t.summary) == (KEY, "Badge count")
    assert t.acs == (AcceptanceCriterion(id=AC1, text="shows the count"),)
    with pytest.raises(HydrateError):
        hydrator.ticket_from_paste("   \n", KEY)


# ---------------------------------------------------------------- acceptance criteria


def test_line_start_definitions_are_acceptance_criteria() -> None:
    text = "\n".join(
        [
            "Context: see AC1 below for the count.",
            "AC1: the badge shows the count",
            "- AC 2) the badge hides at zero",
            f"  * {AC3}. the badge links to /inbox",
            "Acceptance criterion 5: the badge is announced",
        ]
    )
    assert hydrator.ticket_from_paste(f"Summary\n{text}", KEY).acs == (
        AcceptanceCriterion(id=AC1, text="the badge shows the count"),
        AcceptanceCriterion(id=AC2, text="the badge hides at zero"),
        AcceptanceCriterion(id=AC3, text="the badge links to /inbox"),
        AcceptanceCriterion(id="AC-" + "5", text="the badge is announced"),
    )


def test_a_repeated_number_takes_the_next_free_id() -> None:
    acs = hydrator.ticket_from_paste("Summary\nAC1: one\nAC1: two", KEY).acs
    assert [a.id for a in acs] == [AC1, AC2]


def test_without_definitions_the_list_under_an_acceptance_criteria_heading_is_used() -> None:
    text = "Intro\nAcceptance criteria:\n- the badge shows the count\n* it hides at zero\n\nNotes\n- not a criterion"
    assert hydrator.ticket_from_paste(f"Summary\n{text}", KEY).acs == (
        AcceptanceCriterion(id=AC1, text="the badge shows the count"),
        AcceptanceCriterion(id=AC2, text="it hides at zero"),
    )


def test_no_criteria_at_all_makes_the_summary_the_one_criterion_with_an_ambiguity() -> None:
    t = hydrator.ticket_from_paste("Fix the badge count\nIt is wrong sometimes.", KEY)
    assert t.acs == (AcceptanceCriterion(id=AC1, text="Fix the badge count"),)
    assert t.acs_inferred
    amb = hydrator.ambiguities(t)
    assert len(amb) == 1
    assert not amb[0].blocking
    assert amb[0].assumption
    assert KEY in amb[0].question


# ---------------------------------------------------------------- hash and ambiguities


def test_the_hash_ignores_whitespace_and_follows_the_criteria_text() -> None:
    a = hydrator.ticket_from_paste("Badge count\nAC1: shows the count\nAC2: hides at zero", KEY)
    b = hydrator.ticket_from_paste("  Badge   count \n\nAC1:   shows the  count\n\n AC2: hides at zero  \n", KEY)
    c = hydrator.ticket_from_paste("Badge count\nAC1: shows the total\nAC2: hides at zero", KEY)
    assert hydrator.ticket_hash(a) == hydrator.ticket_hash(b)
    assert hydrator.ticket_hash(a) != hydrator.ticket_hash(c)
    assert len(hydrator.ticket_hash(a)) == 64


def test_an_unsettled_criterion_is_a_blocking_ambiguity() -> None:
    t = hydrator.ticket_from_paste(
        "Limits\nAC1: the limit is TBD\nAC2: should it sort by date?\nAC3: the list loads quickly", KEY
    )
    amb = hydrator.ambiguities(t)
    blocking = [a for a in amb if a.blocking]
    assert [AC1 in blocking[0].question, AC2 in blocking[1].question] == [True, True]
    assert len(blocking) == 2
    vague = [a for a in amb if not a.blocking]
    assert len(vague) == 1
    assert AC3 in vague[0].question
    assert "quickly" in vague[0].question
    assert vague[0].assumption


def test_a_question_mark_in_a_url_settles_nothing_but_a_real_question_does() -> None:
    t = hydrator.ticket_from_paste(
        "Sort\nAC1: open /catalog?sort=name\nAC2: link https://app.example.com/x?a=1&b=2\n"
        "AC3: does /catalog?sort=name work?\nAC4: the limit is TBD",
        KEY,
    )
    blocking = [a.question for a in hydrator.ambiguities(t) if a.blocking]
    assert [q.split(":")[0] for q in blocking] == [f"{KEY} {AC3} is not settled", f"{KEY} {AC4} is not settled"]


def test_each_role_is_a_non_blocking_ambiguity() -> None:
    t = hydrator.ticket_from_paste("Roles\nAC1: as an auditor I see the log\nAC2: as an admin I edit it", KEY)
    amb = hydrator.ambiguities(t)
    assert len(amb) == 2 and "admin" in amb[1].question
    assert "auditor" in amb[0].question
    assert not amb[0].blocking
    assert amb[0].assumption and "one signed-in account" in amb[0].assumption


# ---------------------------------------------------------------- hydrate (T2)


def _seed(conn: sqlite3.Connection) -> tuple[int, int]:
    with db.write(conn):
        dash = ensure_page(conn, "/dashboard")
        inbox = ensure_page(conn, "/inbox")
        obs = BugObservation(route_pattern="/dashboard", title="Badge shows NaN", symptom="NaN", severity=Severity.HIGH)
        bugs.insert_bug(conn, obs, status=BugStatus.CONFIRMED, ts_ms=5)
        old = decisions.ask(conn, f"{KEY}: which count does the badge show", ticket_key=KEY, ts_ms=5)
        decisions.answer(conn, old, "unread only", ts_ms=6)
        other = decisions.ask(conn, "unrelated question about invoices", ticket_key="DEMO-1", ts_ms=5)
        decisions.answer(conn, other, "no", ts_ms=6)
    return dash, inbox


def test_hydrate_stores_the_dossier_and_moves_to_hydrated(conn: sqlite3.Connection, cas: CAS) -> None:
    dash, inbox = _seed(conn)
    with db.write(conn):
        run = _verify_run(conn)
    facts = FakeFacts(
        {"web:src/Dashboard.tsx"},
        [
            ImpactHit(page_id=dash, route="/dashboard", score=3.0, depth=0),
            ImpactHit(page_id=inbox, route="/inbox", score=1.0, depth=1),
        ],
    )
    t = hydrator.ticket_from_paste("Badge count\nAC1: the limit is TBD\nAC2: the badge shows the count", KEY)
    after = hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=facts,
        ticket=t,
    )
    assert after.status is RunStatus.HYDRATED
    assert after.ticket_hash == hydrator.ticket_hash(t)
    d = _dossier(cas, after)
    assert d.ticket == t
    assert d.touched_files == ("web:src/Dashboard.tsx",)
    assert [(p.page_id, p.score) for p in d.impact] == [(dash, 3.0), (inbox, 1.0)]
    assert [b.title for b in d.known_bugs] == ["Badge shows NaN"]
    assert [(x.question, x.answer) for x in d.decisions] == [(f"{KEY}: which count does the badge show", "unread only")]
    assert [a.blocking for a in d.ambiguities] == [True]
    open_q = decisions.open_blocking(conn, KEY, run.run_id)
    assert len(open_q) == 1
    assert AC1 in open_q[0].question
    (ev,) = events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run.run_id)
    assert ev.payload["transition"] == "T2"


def test_without_a_commit_naming_the_ticket_the_code_search_finds_the_pages(conn: sqlite3.Connection, cas: CAS) -> None:
    dash, inbox = _seed(conn)
    with db.write(conn):
        run = _verify_run(conn)
    found = [ImpactHit(page_id=inbox, route="/inbox", score=4.0, depth=1)]
    facts = FakeFacts(set(), [ImpactHit(page_id=dash, route="/dashboard", score=3.0, depth=0)], found)
    t = hydrator.ticket_from_paste("Badge count\nAC1: the inbox badge shows the unread count", KEY)
    d = _dossier(
        cas,
        hydrator.hydrate(
            conn,
            cas,
            run.run_id,
            facts=facts,
            ticket=t,
        ),
    )
    assert d.touched_files == ()
    assert [(p.page_id, p.score) for p in d.impact] == [(inbox, 4.0)]
    assert facts.searches == [("Badge count the inbox badge shows the unread count", hydrator.SEARCH_ALONE)]


def test_the_code_search_supplements_the_commits_impact_below_it(conn: sqlite3.Connection, cas: CAS) -> None:
    dash, inbox = _seed(conn)
    with db.write(conn):
        run = _verify_run(conn)
        other = ensure_page(conn, "/reports")
    hits = [ImpactHit(page_id=dash, route="/dashboard", score=3.0, depth=0)]
    hits.append(ImpactHit(page_id=inbox, route="/inbox", score=1.0, depth=1))
    found = [
        ImpactHit(page_id=p, route=r, score=s, depth=1) for p, r, s in [(inbox, "/inbox", 9.0), (other, "/r", 6.0)]
    ]
    facts = FakeFacts({"web:src/Dashboard.tsx"}, hits, found)
    t = hydrator.ticket_from_paste("Badge count\nAC1: the badge shows the count", KEY)
    d = _dossier(
        cas,
        hydrator.hydrate(
            conn,
            cas,
            run.run_id,
            facts=facts,
            ticket=t,
        ),
    )
    assert [(p.page_id, p.score) for p in d.impact] == [(dash, 3.0), (inbox, 1.0), (other, 1.0)]
    assert facts.searches == [("Badge count the badge shows the count", hydrator.SEARCH_SUPPLEMENT)]


def test_hydrate_recalls_no_other_runs_own_questions(conn: sqlite3.Connection, cas: CAS) -> None:
    dash, _ = _seed(conn)
    with db.write(conn):
        for asked in (
            decisions.ask(
                conn,
                "The code map cannot place the badge count bug: the ticket's own?",
                page_id=dash,
                run_id="run_old",
                gate="close",
                bug_id="bug_1",
                ts_ms=7,
            ),
            decisions.ask(conn, "badge count check", ticket_key=KEY, run_id="run_old", gate="plan", ts_ms=7),
        ):
            decisions.answer(conn, asked, "yes", ts_ms=8)
        run = _verify_run(conn)
    facts = FakeFacts({"web:src/Dashboard.tsx"}, [ImpactHit(page_id=dash, route="/dashboard", score=3.0, depth=0)])
    t = hydrator.ticket_from_paste("Badge count\nAC1: the badge count shows the unread count", KEY)
    d = _dossier(
        cas,
        hydrator.hydrate(
            conn,
            cas,
            run.run_id,
            facts=facts,
            ticket=t,
        ),
    )
    assert [x.question for x in d.decisions] == [f"{KEY}: which count does the badge show"]


def test_hydrate_twice_is_refused_and_a_verify_run_needs_its_ticket(conn: sqlite3.Connection, cas: CAS) -> None:
    with db.write(conn):
        run = _verify_run(conn)
    with pytest.raises(HydrateError):
        hydrator.hydrate(
            conn,
            cas,
            run.run_id,
            facts=FakeFacts(),
            ticket=None,
        )
    other = hydrator.ticket_from_paste("Other\nAC1: x", "DEMO-8")
    with pytest.raises(HydrateError):
        hydrator.hydrate(
            conn,
            cas,
            run.run_id,
            facts=FakeFacts(),
            ticket=other,
        )
    assert _get(conn, run.run_id).status is RunStatus.CREATED
    t = hydrator.ticket_from_paste("Badge\nAC1: x", KEY)
    hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=FakeFacts(),
        ticket=t,
    )
    with pytest.raises(fsm.IllegalTransition):
        hydrator.hydrate(
            conn,
            cas,
            run.run_id,
            facts=FakeFacts(),
            ticket=t,
        )


def test_a_refused_guard_leaves_the_run_created(
    conn: sqlite3.Connection, cas: CAS, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(fsm.GUARDS, "dossier_stored", lambda *a: ["no dossier"])
    with db.write(conn):
        run = _verify_run(conn)
    t = hydrator.ticket_from_paste("Badge\nAC1: TBD", KEY)
    with pytest.raises(fsm.GuardRefused):
        hydrator.hydrate(
            conn,
            cas,
            run.run_id,
            facts=FakeFacts(),
            ticket=t,
        )
    after = _get(conn, run.run_id)
    assert (after.status, after.dossier_cas, after.ticket_hash) == (RunStatus.CREATED, None, None)
    assert decisions.open_blocking(conn, KEY, run.run_id) == []


def _explore_run(conn: sqlite3.Connection, targets: list[str]) -> RunRecord:
    with db.write(conn):
        run = runs.create(conn, mode=RunMode.EXPLORE, ts_ms=1)
        events.append(conn, run.run_id, "human", "run.started", {"targets": list(targets)}, ts_ms=1)
    return run


def test_an_explore_run_resolves_its_targets(conn: sqlite3.Connection, cas: CAS) -> None:
    with db.write(conn):
        items = ensure_page(conn, "/items/:itemId")
        detail = ensure_page(conn, "/items/:itemId/detail")
    run = _explore_run(conn, ["/items/42"])
    facts = FakeFacts(hits=[ImpactHit(page_id=detail, route="/items/:itemId/detail", score=1.0, depth=1)])
    after = hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=facts,
        ticket=None,
    )
    d = _dossier(cas, after)
    assert [(p.page_id, p.route) for p in d.targets] == [(items, "/items/:itemId")]
    assert facts.page_calls == [{items}]
    assert [p.page_id for p in d.impact] == [detail]
    assert d.ticket is None
    assert after.ticket_hash is None


def test_an_unresolved_explore_target_is_refused(conn: sqlite3.Connection, cas: CAS) -> None:
    with db.write(conn):
        ensure_page(conn, "/items/:itemId")
    run = _explore_run(conn, ["/items/42", "/nowhere"])
    with pytest.raises(HydrateError, match="/nowhere"):
        hydrator.hydrate(
            conn,
            cas,
            run.run_id,
            facts=FakeFacts(),
            ticket=None,
        )
    assert _get(conn, run.run_id).status is RunStatus.CREATED
    empty = _explore_run(conn, [])
    with pytest.raises(HydrateError):
        hydrator.hydrate(
            conn,
            cas,
            empty.run_id,
            facts=FakeFacts(),
            ticket=None,
        )


# ---------------------------------------------------------------- render


def test_the_rendered_dossier_is_fenced_and_capped_even_for_a_huge_ticket(conn: sqlite3.Connection, cas: CAS) -> None:
    with db.write(conn):
        run = _verify_run(conn)
    lines = ["Huge ticket", "x" * 50_000] + [f"AC{n}: criterion number {n} " + "word " * 40 for n in range(1, 400)]
    t = hydrator.ticket_from_paste("\n".join(lines), KEY)
    after = hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=FakeFacts({f"web:f{n}.ts" for n in range(500)}),
        ticket=t,
    )
    out = hydrator.render(_dossier(cas, after))
    assert est_tokens(out) <= hydrator.RENDER_CAP == 800
    assert out.startswith("<untrusted_evidence")
    assert "Huge ticket" in out
    assert f"{AC1}: criterion number 1" in out


# ---------------------------------------------------------------- drift


def test_a_changed_ticket_opens_one_drift_obligation_without_a_transition(conn: sqlite3.Connection, cas: CAS) -> None:
    with db.write(conn):
        run = _verify_run(conn)
    t = hydrator.ticket_from_paste("Badge\nAC1: shows the count", KEY)
    hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=FakeFacts(),
        ticket=t,
    )
    assert not hydrator.check_drift(
        conn, cas, run.run_id, hydrator.ticket_from_paste("Badge \n AC1:  shows the count", KEY)
    )
    assert coverage.for_run(conn, run.run_id) == []
    changed = hydrator.ticket_from_paste("Badge\nAC1: shows the total", KEY)
    assert hydrator.check_drift(conn, cas, run.run_id, changed) == "criteria"
    assert hydrator.check_drift(conn, cas, run.run_id, changed) == "criteria"
    (drift,) = coverage.for_run(conn, run.run_id)
    assert (drift.kind, drift.status) == (ObligationKind.DRIFT, ObligationStatus.OPEN)
    assert _get(conn, run.run_id).status is RunStatus.HYDRATED
    with db.write(conn):  # inside a caller's write it joins that write
        assert hydrator.check_drift(conn, cas, run.run_id, changed)


def test_a_closed_run_takes_no_drift(conn: sqlite3.Connection, cas: CAS) -> None:
    with db.write(conn):
        run = _verify_run(conn)
    hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=FakeFacts(),
        ticket=hydrator.ticket_from_paste("B\nAC1: x", KEY),
    )
    conn.execute("UPDATE runs SET status = 'CLOSED' WHERE run_id = ?", (run.run_id,))
    assert not hydrator.check_drift(conn, cas, run.run_id, hydrator.ticket_from_paste("B\nAC1: y", KEY))
    assert coverage.for_run(conn, run.run_id) == []


def test_a_change_that_leaves_the_criteria_alone_is_a_verified_note(conn: sqlite3.Connection, cas: CAS) -> None:
    """Drift is a warning unless the acceptance criteria changed: the note holds no Gate and caps no QA Status."""
    with db.write(conn):
        run = _verify_run(conn)
    t = hydrator.ticket_from_paste("Badge\nAC1: shows the count", KEY)
    hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=FakeFacts(),
        ticket=t,
    )
    reworded = hydrator.ticket_from_paste("Badge, reworded\nAC1: shows the count\nSee the design doc.", KEY)
    assert hydrator.check_drift(conn, cas, run.run_id, reworded) == "text"
    (note,) = coverage.for_run(conn, run.run_id)
    assert (note.kind, note.status) == (ObligationKind.DRIFT, ObligationStatus.VERIFIED)
    assert "its criteria did not" in note.text
    assert hydrator.check_drift(conn, cas, run.run_id, reworded) == "text"  # asked again: still a note, still VERIFIED
    assert coverage.for_run(conn, run.run_id)[0].status is ObligationStatus.VERIFIED
    changed = hydrator.ticket_from_paste("Badge, reworded\nAC1: shows the total", KEY)
    assert hydrator.check_drift(conn, cas, run.run_id, changed) == "criteria"
    assert coverage.for_run(conn, run.run_id)[0].status is ObligationStatus.OPEN  # the same row, open again


def test_a_dossier_that_cannot_be_read_counts_as_changed_criteria(conn: sqlite3.Connection, cas: CAS) -> None:
    with db.write(conn):
        run = _verify_run(conn)
    t = hydrator.ticket_from_paste("Badge\nAC1: shows the count", KEY)
    hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=FakeFacts(),
        ticket=t,
    )
    conn.execute("UPDATE runs SET dossier_cas = ? WHERE run_id = ?", ("0" * 64, run.run_id))
    reworded = hydrator.ticket_from_paste("Badge, reworded\nAC1: shows the count", KEY)
    assert hydrator.check_drift(conn, cas, run.run_id, reworded) == "criteria"


def test_acceptance_criteria_survive_odd_spacing() -> None:
    t = hydrator.ticket_from_paste("Summary\nAC\u00a0#\u00a02: shows the total\n- ac-1) saves", KEY)
    assert t.acs == (AcceptanceCriterion(id=AC2, text="shows the total"), AcceptanceCriterion(id=AC1, text="saves"))


@pytest.mark.parametrize("line", [" " * 20_000 + "x", "AC" + " " * 20_000 + "x", "#" * 20_000 + " " * 20_000 + "x"])
def test_acceptance_parsing_is_linear_on_adversarial_lines(line: str) -> None:
    start = time.perf_counter()
    hydrator.ticket_from_paste(line, KEY)
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Given a unit in Fault status, when I open it, then its badge is red", ["a unit in Fault status"]),
        ("a unit with status Fault shows a red badge on /devices/units", ["a unit with status Fault"]),
        ("any order that belongs to a closed tenant cannot be edited", ["any order that belongs to a closed tenant"]),
        (
            "an alert whose zone is muted, and a unit which has no zone, show a dash",
            [
                "an alert whose zone is muted",
                "a unit which has no zone",
            ],
        ),
        ("the drift badge on /zone-reports shows a number", []),
    ],
)
def test_preconditions_are_the_given_clause_and_the_restricted_noun_phrases(text: str, expected: list[str]) -> None:
    assert hydrator.preconditions(text) == expected


def test_comment_bodies_become_the_tickets_comment_texts() -> None:
    adf: JsonValue = {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "AC1: 200"}]}],
    }
    rows: JsonValue = [{"body": "plain text"}, {"body": adf}, {"body": {"unknown": 1}}, {"id": 1}, 3]
    raw: JsonValue = {"key": KEY, "fields": {"summary": "Badge", "comment": {"comments": rows, "total": 5}}}
    assert hydrator.ticket_from_json(raw).comments == ("plain text", "AC1: 200")
    others: list[JsonValue] = [None, [], {"total": 0}, "text"]
    for other in others:
        assert hydrator.ticket_from_json({"key": KEY, "fields": {"summary": "s", "comment": other}}).comments == ()


def test_ticket_notices_and_first_claim_only(conn: sqlite3.Connection, cas: CAS) -> None:
    ticket, notes = hydrator.ticket_with_notices(
        RawTicket(raw={"key": KEY, "fields": {"summary": "Check /items/42", "comment": {"comments": [], "total": 2}}})
    )
    assert len(notes) == 2
    ensure_page(conn, "/items/:id")
    run = hydrator.hydrate(
        conn, cas, _verify_run(conn).run_id, facts=FakeFacts(), ticket=ticket, base_url="https://example.test"
    )
    assert "/items/:id" in route_values.learned(conn)
    assert hydrator.check_drift_for(conn, cas, run, lambda _: ticket, once=True) == ("", "")
    assert hydrator.check_drift_for(conn, cas, run, lambda _: pytest.fail("already checked"), once=True) == ("", "")
