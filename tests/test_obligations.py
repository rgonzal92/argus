"""The Coverage ledger (engine/obligations.py), tested at its interface: each function is something that happened
to a Run, and a test reads what the Run then owes. One static test: nothing else in the lib writes an obligation."""

import ast
import inspect
import re
import sqlite3
from pathlib import Path

import pytest

from argus.core.enums import ObligationKind as K
from argus.core.enums import ObligationStatus as O
from argus.core.enums import PageReason, ResolvedBy, RunMode
from argus.core.models import Obligation
from argus.engine import obligations, unverified
from argus.store import coverage, run_pages, runs
from argus.store.pages import ensure_page

LIB = Path(__file__).resolve().parents[1] / "lib" / "argus"
AC1, AC2, AC3, AC4 = (f"AC-{n}" for n in (1, 2, 3, 4))
HINT = f"{unverified.NOT_SETTLED}{unverified.HINTED}Limit: max 200 (V)"
BY = ResolvedBy


@pytest.fixture
def run_id(conn: sqlite3.Connection) -> str:
    return runs.create(conn, mode=RunMode.VERIFY, ticket_key="DEMO-7", ts_ms=1).run_id


def _criteria(refs: tuple[str, ...], page: int | None = None) -> list[tuple[K, str, str, int | None]]:
    return [(K.ACCEPTANCE_CRITERION, ref, f"{ref} holds", page) for ref in refs]


def _plan(conn: sqlite3.Connection, run_id: str, *refs: str, page: int | None = None) -> list[int]:
    """Plan these criteria, each settled by the ticket; their obligation ids."""
    obligations.planned(conn, run_id, _criteria(refs, page), {}, [])
    return [_owed(conn, run_id)[ref].obligation_id for ref in refs]


def _owed(conn: sqlite3.Connection, run_id: str) -> dict[str, Obligation]:
    return {o.ref: o for o in coverage.for_run(conn, run_id)}


def _statuses(conn: sqlite3.Connection, run_id: str, *refs: str) -> list[O]:
    return [_owed(conn, run_id)[ref].status for ref in refs]


# ---------------------------------------------------------------- planned


def test_a_plan_leaves_its_obligations_open_and_an_unsettled_criterion_by_whether_it_has_a_step(
    conn: sqlite3.Connection, run_id: str
) -> None:
    page = ensure_page(conn, "/units")
    owed = [*_criteria((AC1, AC2, AC3), page), (K.BACKEND_SWEEP, "backend", "no backend errors", None)]
    unsettled = {AC2: HINT, AC3: unverified.NOT_SETTLED}
    assert obligations.planned(conn, run_id, owed, unsettled, [(AC1, page), (AC2, page)]) == []
    got = _owed(conn, run_id)
    assert [got[r].status for r in (AC1, AC2, AC3, "backend")] == [O.OPEN, O.OPEN, O.UNVERIFIED, O.OPEN]
    assert (got[AC2].hint, got[AC2].waiver_reason) == (HINT, None)  # explored against its hint
    assert got[AC3].resolved_by is None  # UNVERIFIED from the start: nobody resolved it
    assert got[AC3].waiver_reason == unverified.NOT_SETTLED and got[AC3].page_id == page  # nothing to check it against


def test_planning_again_keeps_what_an_unchanged_text_ended_as_and_owes_a_new_text_again(
    conn: sqlite3.Connection, run_id: str
) -> None:
    a, b = _plan(conn, run_id, AC1, AC2)
    obligations.explored(
        conn, coverage.for_run(conn, run_id), {a: (O.VERIFIED, None, None), b: (O.FAILED, "bug_1", None)}
    )
    owed = [(K.ACCEPTANCE_CRITERION, AC1, f"{AC1} holds", None), (K.ACCEPTANCE_CRITERION, AC2, "a new text", None)]
    obligations.planned(conn, run_id, owed, {}, [])
    got = _owed(conn, run_id)
    assert (got[AC1].status, got[AC1].resolved_by) == (O.VERIFIED, BY.EXPLORER)
    assert (got[AC2].text, got[AC2].status, got[AC2].bug_id, got[AC2].resolved_by) == ("a new text", O.OPEN, None, None)


def test_a_hint_stays_with_an_unchanged_text_and_goes_with_a_changed_one(conn: sqlite3.Connection, run_id: str) -> None:
    page = ensure_page(conn, "/units")
    obligations.planned(conn, run_id, _criteria((AC1, AC2), page), {AC1: HINT, AC2: HINT}, [(AC1, page), (AC2, page)])
    # a Decision settled both since, and the ticket's text of the second one changed
    owed = [(K.ACCEPTANCE_CRITERION, AC1, f"{AC1} holds", page), (K.ACCEPTANCE_CRITERION, AC2, "a new text", page)]
    obligations.planned(conn, run_id, owed, {}, [(AC1, page), (AC2, page)], replan=True)
    got = _owed(conn, run_id)
    assert (got[AC1].status, got[AC1].hint) == (O.OPEN, HINT)  # its answer counts from the next Run (ADR 0005)
    assert (got[AC2].status, got[AC2].hint) == (O.OPEN, None)


def test_a_replan_deletes_the_criteria_that_left_the_ticket_and_verifies_open_drift(
    conn: sqlite3.Connection, run_id: str
) -> None:
    a, _, _ = _plan(conn, run_id, AC1, AC2, AC3)
    obligations.explored(conn, coverage.for_run(conn, run_id), {a: (O.VERIFIED, None, None)})
    obligations.ticket_drifted(conn, run_id, "the criteria changed", criteria=True)
    assert obligations.planned(conn, run_id, _criteria((AC3,)), {}, [], replan=True) == [AC2]
    got = _owed(conn, run_id)
    assert sorted(got) == [
        AC1,
        AC3,
        "ticket",
    ]  # the first one left the ticket too, but stays as history: it was VERIFIED
    assert (got["ticket"].status, got["ticket"].resolved_by) == (O.VERIFIED, BY.COORDINATOR)


def test_a_first_plan_deletes_nothing_and_leaves_drift_open(conn: sqlite3.Connection, run_id: str) -> None:
    _plan(conn, run_id, AC1, AC2)
    obligations.ticket_drifted(conn, run_id, "the criteria changed", criteria=True)
    assert obligations.planned(conn, run_id, _criteria((AC1,)), {}, []) == []
    assert _statuses(conn, run_id, AC1, AC2, "ticket") == [O.OPEN, O.OPEN, O.OPEN]


# ---------------------------------------------------------------- explored


def test_an_explorers_record_resolves_what_it_names_and_a_failure_takes_the_bug_it_filed(
    conn: sqlite3.Connection, run_id: str
) -> None:
    a, b, c = _plan(conn, run_id, AC1, AC2, AC3)
    said = {b: (O.FAILED, None, None), a: (O.VERIFIED, None, "ab" * 32), c: (O.FAILED, "bug_2", None)}
    got = obligations.explored(conn, coverage.for_run(conn, run_id), said, bug_id="bug_1", now=7)
    assert (got.resolved, got.verified, got.unverified, got.retry) == ((b, a, c), (a,), {}, {})
    rows = _owed(conn, run_id)
    assert (rows[AC1].status, rows[AC1].resolved_by, rows[AC1].evidence_cas, rows[AC1].updated_ms) == (
        O.VERIFIED,
        BY.EXPLORER,
        "ab" * 32,
        7,
    )
    assert [(rows[r].status, rows[r].bug_id) for r in (AC2, AC3)] == [(O.FAILED, "bug_1"), (O.FAILED, "bug_2")]
    assert rows[AC1].bug_id is None  # the bug belongs to what failed
    again = obligations.explored(conn, coverage.for_run(conn, run_id), {a: (O.FAILED, None, None)}, no_match=[AC2])
    assert again.resolved == () and _statuses(conn, run_id, AC1, AC2) == [O.VERIFIED, O.FAILED]  # not OPEN: no change
    assert again.unverified == {b: "no matching item"}  # the record is still told why it does not count


def test_a_verified_that_does_not_stand_is_left_for_the_next_try_or_ends_unverified(
    conn: sqlite3.Connection, run_id: str
) -> None:
    a, b = _plan(conn, run_id, AC1, AC2)
    owed, said = coverage.for_run(conn, run_id), {a: (O.VERIFIED, None, None), b: (O.FAILED, "bug_2", None)}
    first = obligations.explored(conn, owed, said, unsound="the browser ended on /other", tries_left=True)
    assert (first.resolved, first.verified, first.unverified) == ((b,), (), {})  # a FAILED stands as recorded
    assert first.retry == {a: "the browser ended on /other"} and _statuses(conn, run_id, AC1) == [O.OPEN]
    last = obligations.explored(conn, owed, {a: (O.VERIFIED, None, "ab" * 32)}, unsound="no step checked anything")
    assert (last.resolved, last.verified, last.unverified, last.retry) == (
        (a,),
        (),
        {a: "no step checked anything"},
        {},
    )
    row = _owed(conn, run_id)[AC1]
    assert (row.status, row.resolved_by, row.waiver_reason) == (O.UNVERIFIED, BY.EXPLORER, "no step checked anything")
    assert row.evidence_cas == "ab" * 32  # what it showed is kept


def test_a_criterion_with_no_matching_item_ends_unverified(conn: sqlite3.Connection, run_id: str) -> None:
    a, _ = _plan(conn, run_id, AC1, AC2)
    got = obligations.explored(conn, coverage.for_run(conn, run_id), {}, no_match=[AC1])
    assert (got.resolved, got.unverified) == ((a,), {a: "no matching item"})
    assert _statuses(conn, run_id, AC1, AC2) == [O.UNVERIFIED, O.OPEN]


@pytest.mark.parametrize("recorded", [O.VERIFIED, O.FAILED])
def test_a_hinted_criterion_ends_unverified_whatever_its_explorer_records(
    conn: sqlite3.Connection, run_id: str, recorded: O
) -> None:
    page = ensure_page(conn, "/units")
    obligations.planned(conn, run_id, _criteria((AC1,), page), {AC1: HINT}, [(AC1, page)])
    (owed,) = coverage.for_run(conn, run_id)
    got = obligations.explored(conn, [owed], {owed.obligation_id: (recorded, None, None)}, bug_id="bug_1")
    why = unverified.recorded(HINT, recorded.value)
    assert (got.resolved, got.verified, got.unverified) == ((owed.obligation_id,), (), {owed.obligation_id: why})
    row = _owed(conn, run_id)[AC1]
    assert (row.status, row.bug_id, row.waiver_reason) == (O.UNVERIFIED, None, why)  # its bug does not fail the Run


def test_a_hinted_criterion_keeps_its_hint_through_a_retry_and_a_no_match(
    conn: sqlite3.Connection, run_id: str
) -> None:
    page = ensure_page(conn, "/units")
    obligations.planned(conn, run_id, _criteria((AC1,), page), {AC1: HINT}, [(AC1, page)])
    owed = coverage.for_run(conn, run_id)
    a = owed[0].obligation_id
    first = obligations.explored(conn, owed, {a: (O.VERIFIED, None, None)}, unsound="off the page", tries_left=True)
    assert (first.resolved, first.unverified, first.retry) == ((), {}, {a: "off the page"})
    last = obligations.explored(conn, coverage.for_run(conn, run_id), {}, no_match=[AC1])
    assert last.unverified == {a: unverified.recorded(HINT, "no matching item")}


def test_a_hinted_criterions_reason_says_what_was_recorded_before_why_it_does_not_stand(
    conn: sqlite3.Connection, run_id: str
) -> None:
    page = ensure_page(conn, "/units")
    obligations.planned(conn, run_id, _criteria((AC1,), page), {AC1: HINT}, [(AC1, page)])
    owed = coverage.for_run(conn, run_id)
    a = owed[0].obligation_id
    got = obligations.explored(conn, owed, {a: (O.VERIFIED, None, "ab" * 32)}, unsound="off the page")
    assert (got.resolved, got.verified, got.unverified) == ((a,), (), {a: unverified.recorded(HINT, "VERIFIED")})
    assert _owed(conn, run_id)[AC1].evidence_cas == "ab" * 32


# ---------------------------------------------------------------- the pre-pass and a blocked page


def _two_pages(conn: sqlite3.Connection, run_id: str) -> tuple[int, int]:
    units, other = ensure_page(conn, "/units"), ensure_page(conn, "/other")
    pages = [(K.IMPACTED_PAGE, "/units", "/units works", units), (K.IMPACTED_PAGE, "/other", "/other works", other)]
    obligations.planned(conn, run_id, [*pages, *_criteria((AC1, AC2), units)], {}, [])
    return units, other


def test_the_prepass_verifies_a_clean_pages_obligation_and_each_criterion_whose_macro_passed(
    conn: sqlite3.Connection, run_id: str
) -> None:
    units, other = _two_pages(conn, run_id)
    obligations.prepass_checked(conn, run_id, units, clean=True, passed={AC1: "Saved"}, evidence_cas="cd" * 32, now=5)
    assert _statuses(conn, run_id, "/units", "/other", AC1, AC2) == [O.VERIFIED, O.OPEN, O.VERIFIED, O.OPEN]
    row = _owed(conn, run_id)[AC1]
    assert (row.resolved_by, row.evidence_cas, row.updated_ms) == (BY.PREPASS, "cd" * 32, 5)
    obligations.prepass_checked(conn, run_id, other, clean=False, passed={AC2: "Ready"})  # a page with an anomaly
    assert _statuses(conn, run_id, "/other", AC2) == [O.OPEN, O.OPEN]
    obligations.prepass_checked(conn, run_id, units, clean=False, passed={AC2: "Ready"})
    assert _statuses(conn, run_id, "/other", AC2) == [O.OPEN, O.VERIFIED]


def test_a_hinted_criterion_ends_unverified_when_its_macro_passes_in_the_prepass(
    conn: sqlite3.Connection, run_id: str
) -> None:
    """However its macro came to be kept, nothing settled the criterion in this Run (ADR 0005): the pre-pass's
    record is capped like an explorer's."""
    page = ensure_page(conn, "/units")
    obligations.planned(conn, run_id, _criteria((AC1, AC2), page), {AC1: HINT}, [(AC1, page), (AC2, page)])
    obligations.prepass_checked(
        conn, run_id, page, clean=True, passed={AC1: "Saved", AC2: "Ready"}, evidence_cas="cd" * 32
    )
    got = _owed(conn, run_id)
    assert (got[AC1].status, got[AC1].resolved_by) == (O.UNVERIFIED, BY.PREPASS)
    assert (got[AC1].waiver_reason, got[AC1].evidence_cas) == (unverified.recorded(HINT, "VERIFIED"), "cd" * 32)
    assert (got[AC2].status, got[AC2].waiver_reason) == (O.VERIFIED, None)


def test_a_blocked_page_owes_its_page_check_again_unless_an_explorer_verified_it(
    conn: sqlite3.Connection, run_id: str
) -> None:
    units, other = _two_pages(conn, run_id)
    obligations.prepass_checked(conn, run_id, units, clean=True, passed={AC1: "Saved"})
    mine = _owed(conn, run_id)["/other"]
    obligations.explored(conn, [mine], {mine.obligation_id: (O.VERIFIED, None, None)})
    for pid in (units, other):
        run_pages.add(conn, run_id, pid, PageReason.TICKET, 1)
    for page in run_pages.for_run(conn, run_id):
        obligations.step_blocked(conn, page, now=9)
    got = _owed(conn, run_id)
    assert (got["/units"].status, got["/units"].resolved_by, got["/units"].updated_ms) == (O.OPEN, None, 9)
    assert (got["/other"].status, got["/other"].resolved_by) == (O.VERIFIED, BY.EXPLORER)


# ---------------------------------------------------------------- the sweep, an unplaced bug, drift


def test_the_sweeps_outcome_lands_on_the_open_sweep_obligation(conn: sqlite3.Connection, run_id: str) -> None:
    obligations.planned(conn, run_id, [(K.BACKEND_SWEEP, "backend", "no backend errors", None)], {}, [])
    _plan(conn, run_id, AC1)
    obligations.swept(conn, run_id, O.UNVERIFIED, why=unverified.NO_LOG_SOURCE)
    got = _owed(conn, run_id)
    assert (got["backend"].status, got["backend"].resolved_by, got["backend"].waiver_reason) == (
        O.UNVERIFIED,
        BY.COORDINATOR,
        unverified.NO_LOG_SOURCE,
    )
    assert got[AC1].status is O.OPEN
    obligations.swept(conn, run_id, O.FAILED, bug_id="bug_1")  # recorded once: a second outcome changes nothing
    assert _statuses(conn, run_id, "backend") == [O.UNVERIFIED]


def test_a_sweep_that_found_a_bug_fails_its_obligation_with_it(conn: sqlite3.Connection, run_id: str) -> None:
    obligations.planned(conn, run_id, [(K.BACKEND_SWEEP, "backend", "no backend errors", None)], {}, [])
    obligations.swept(conn, run_id, O.FAILED, bug_id="bug_1")
    row = _owed(conn, run_id)["backend"]
    assert (row.status, row.bug_id, row.waiver_reason) == (O.FAILED, "bug_1", None)


def test_an_unplaced_bug_leaves_an_unverified_obligation_that_names_it(conn: sqlite3.Connection, run_id: str) -> None:
    page = ensure_page(conn, "/units")
    obligations.bug_unplaced(conn, run_id, "bug_9", page)
    (o,) = coverage.for_run(conn, run_id)
    assert (o.kind, o.ref, o.text, o.page_id) == (K.ANOMALY, "bug bug_9", unverified.UNPLACED_TEXT, page)
    assert (o.status, o.resolved_by, o.waiver_reason) == (O.UNVERIFIED, None, unverified.UNPLACED)


def test_changed_criteria_leave_drift_open_and_any_other_change_a_verified_note(
    conn: sqlite3.Connection, run_id: str
) -> None:
    obligations.ticket_drifted(conn, run_id, "changed since planned (abc)", criteria=True)
    (o,) = coverage.for_run(conn, run_id)
    assert (o.kind, o.ref, o.status) == (K.DRIFT, "ticket", O.OPEN)
    obligations.ticket_drifted(conn, run_id, "changed since planned (def); its criteria did not", criteria=False)
    (o,) = coverage.for_run(conn, run_id)  # one obligation for the ticket, with its newest text
    assert (o.text, o.status, o.resolved_by) == (
        "changed since planned (def); its criteria did not",
        O.VERIFIED,
        BY.COORDINATOR,
    )


def test_a_build_seen_after_the_prepass_leaves_one_unverified_drift_obligation(
    conn: sqlite3.Connection, run_id: str
) -> None:
    obligations.builds_mixed(conn, run_id, "a", "b")
    obligations.builds_mixed(conn, run_id, "a", "b")  # seen again: left as it is
    (o,) = coverage.for_run(conn, run_id)
    assert (o.kind, o.ref, o.text) == (K.DRIFT, "build b", "the Build stays a")
    assert (o.status, o.resolved_by, o.waiver_reason) == (O.UNVERIFIED, None, unverified.build_moved("a", "b"))


# ---------------------------------------------------------------- a Build change, the close Gate, a human


def test_a_build_change_owes_again_what_the_old_build_decided(conn: sqlite3.Connection, run_id: str) -> None:
    page = ensure_page(conn, "/units")
    owed = [
        *_criteria((AC1, AC2, AC3, AC4), page),
        (K.IMPACTED_PAGE, "/units", "/units works", page),
        (K.BACKEND_SWEEP, "backend", "no backend errors", None),
    ]
    obligations.planned(conn, run_id, owed, {AC2: HINT, AC3: unverified.NOT_SETTLED}, [(AC2, page)])
    obligations.prepass_checked(conn, run_id, page, clean=True, passed={AC1: "Saved"})
    ids = {ref: o.obligation_id for ref, o in _owed(conn, run_id).items()}
    said = {ids[AC2]: (O.VERIFIED, None, None), ids[AC4]: (O.FAILED, "bug_1", None)}
    obligations.explored(conn, coverage.for_run(conn, run_id), said)
    obligations.swept(conn, run_id, O.UNVERIFIED, why=unverified.NO_LOG_SOURCE)
    obligations.ticket_drifted(conn, run_id, "the text changed", criteria=False)
    obligations.builds_mixed(conn, run_id, "a", "b")
    obligations.build_changed(conn, run_id, now=9)
    got = _owed(conn, run_id)
    assert sorted(got) == sorted([AC1, AC2, AC3, AC4, "/units", "backend", "ticket"])  # no `build b` any more
    assert [got[r].status for r in (AC1, AC2, AC4, "/units", "backend")] == [O.OPEN] * 5
    assert (got[AC4].bug_id, got[AC4].resolved_by, got[AC4].updated_ms) == (None, None, 9)
    assert (got[AC2].hint, got[AC2].waiver_reason) == (HINT, None)  # the ticket is as unsettled on the new Build
    assert (got[AC3].status, got[AC3].waiver_reason) == (O.UNVERIFIED, unverified.NOT_SETTLED)  # no Build settles it
    assert got["ticket"].status is O.VERIFIED  # it records a ticket change, which a new Build does not undo


def test_a_build_change_owes_again_what_the_close_gate_settled(conn: sqlite3.Connection, run_id: str) -> None:
    """The Gate settled them because nobody explored them on the old Build; the new Build is explored afresh."""
    page = ensure_page(conn, "/units")
    owed = [*_criteria((AC1, AC2, AC3), page), (K.IMPACTED_PAGE, "/units", "/units works", page)]
    obligations.planned(conn, run_id, owed, {AC2: HINT, AC3: unverified.NOT_SETTLED}, [(AC1, page), (AC2, page)])
    obligations.closing(conn, run_id)
    assert _statuses(conn, run_id, AC1, AC2, AC3, "/units") == [O.UNVERIFIED] * 4
    obligations.build_changed(conn, run_id, now=9)
    got = _owed(conn, run_id)
    assert [got[r].status for r in (AC1, AC2, AC3, "/units")] == [O.OPEN, O.OPEN, O.UNVERIFIED, O.OPEN]
    assert (got[AC1].waiver_reason, got[AC2].waiver_reason, got[AC2].hint) == (None, None, HINT)
    said = {got[AC1].obligation_id: (O.VERIFIED, None, None), got[AC2].obligation_id: (O.VERIFIED, None, None)}
    obligations.explored(conn, [got[AC1], got[AC2]], said)  # the next explorer's record lands
    assert _statuses(conn, run_id, AC1, AC2) == [O.VERIFIED, O.UNVERIFIED]


def test_a_build_change_keeps_a_waiver(conn: sqlite3.Connection, run_id: str) -> None:
    (a,) = _plan(conn, run_id, AC1)
    assert obligations.waive(conn, run_id, a, "out of scope")
    obligations.build_changed(conn, run_id)
    row = _owed(conn, run_id)[AC1]
    assert (row.status, row.waiver_reason) == (O.WAIVED, "out of scope")


def test_closing_settles_what_is_still_open_on_a_page_and_leaves_the_sweep_and_drift(
    conn: sqlite3.Connection, run_id: str
) -> None:
    page = ensure_page(conn, "/units")
    owed = [*_criteria((AC1, AC2, AC3), page), (K.BACKEND_SWEEP, "backend", "no backend errors", None)]
    obligations.planned(conn, run_id, owed, {AC2: HINT}, [(AC2, page)])
    (c,) = (o for o in coverage.for_run(conn, run_id) if o.ref == AC3)
    obligations.explored(conn, [c], {c.obligation_id: (O.VERIFIED, None, None)})
    obligations.ticket_drifted(conn, run_id, "the criteria changed", criteria=True)
    obligations.closing(conn, run_id)
    got = _owed(conn, run_id)
    assert [got[r].status for r in (AC1, AC2, AC3, "backend", "ticket")] == [
        O.UNVERIFIED,
        O.UNVERIFIED,
        O.VERIFIED,
        O.OPEN,
        O.OPEN,
    ]
    assert (got[AC1].waiver_reason, got[AC2].waiver_reason) == (unverified.NOT_RESOLVED, HINT)
    assert (got[AC1].resolved_by, got[AC2].hint) == (BY.COORDINATOR, HINT)


def test_a_human_waives_an_open_obligation_of_the_run_and_no_other(conn: sqlite3.Connection, run_id: str) -> None:
    a, b = _plan(conn, run_id, AC1, AC2)
    obligations.explored(conn, coverage.for_run(conn, run_id), {b: (O.VERIFIED, None, None)})
    other = runs.create(conn, mode=RunMode.VERIFY, ticket_key="DEMO-7", ts_ms=2).run_id
    (theirs,) = _plan(conn, other, AC1)
    assert obligations.waive(conn, run_id, a, "out of scope")
    assert not obligations.waive(conn, run_id, b, "too late")  # not OPEN
    assert not obligations.waive(conn, run_id, theirs, "not this Run's")
    row = _owed(conn, run_id)[AC1]
    assert (row.status, row.resolved_by, row.waiver_reason) == (O.WAIVED, BY.HUMAN, "out of scope")
    assert _statuses(conn, run_id, AC2) == [O.VERIFIED] and _statuses(conn, other, AC1) == [O.OPEN]


def test_approving_the_plan_waives_open_drift_and_nothing_else(conn: sqlite3.Connection, run_id: str) -> None:
    _plan(conn, run_id, AC1)
    obligations.ticket_drifted(conn, run_id, "the criteria changed", criteria=True)
    obligations.approved(conn, run_id, "human")
    got = _owed(conn, run_id)
    assert (got["ticket"].status, got["ticket"].resolved_by, got["ticket"].waiver_reason) == (
        O.WAIVED,
        BY.HUMAN,
        "human approved",
    )
    assert got[AC1].status is O.OPEN


# ---------------------------------------------------------------- one writer

READS = {"for_run"}
WRITES = {
    name
    for name, f in vars(coverage).items()
    if inspect.isfunction(f) and f.__module__ == coverage.__name__ and not name.startswith("_")
} - READS
_SQL_WRITE = re.compile(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+coverage_obligations\b", re.IGNORECASE)


def _obligation_writes(source: str) -> list[str]:
    """Where a source writes an obligation: a call of one of store/coverage.py's write functions (through the
    module, under any name it is imported as, or imported by name), or SQL that writes the table."""
    tree = ast.parse(source)
    froms = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    modules = {a.asname or a.name for n in froms if n.module == "argus.store" for a in n.names if a.name == "coverage"}
    found = [
        f"{n.lineno}: {n.value.id}.{n.attr}"
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and n.attr in WRITES and isinstance(n.value, ast.Name) and n.value.id in modules
    ]
    found += [
        f"{n.lineno}: import {a.name}"
        for n in froms
        if n.module == "argus.store.coverage"
        for a in n.names
        if a.name in WRITES
    ]
    found += [
        f"{n.lineno}: SQL"
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and _SQL_WRITE.search(n.value)
    ]
    return sorted(found)


def test_only_the_ledger_writes_obligations() -> None:
    # shortcut: sees the names above only; a write through getattr or a re-export is not seen.
    own = {LIB / "engine" / "obligations.py", LIB / "store" / "coverage.py", LIB / "store" / "db.py"}  # db: migrations
    found = {
        str(p.relative_to(LIB)): hits
        for p in sorted(LIB.rglob("*.py"))
        if p not in own and (hits := _obligation_writes(p.read_text(encoding="utf-8")))
    }
    assert found == {}, f"an obligation is written through engine/obligations.py: {found}"
    assert {"add", "resolve", "note", "delete_dropped"} <= WRITES  # the check knows the store's write functions


def test_the_check_sees_a_write_outside_the_ledger() -> None:
    src = (
        "from argus.store import coverage as cov, runs\n"
        "from argus.store.coverage import for_run, resolve\n"
        "cov.add(conn, run_id, kind, ref, text)\n"
        "cov.for_run(conn, run_id)\n"
        "conn.execute('UPDATE coverage_obligations SET status = ?')\n"
        "conn.execute('SELECT status FROM coverage_obligations')\n"
    )
    assert _obligation_writes(src) == ["2: import resolve", "3: cov.add", "5: SQL"]
