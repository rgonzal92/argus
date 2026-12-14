"""The Coverage ledger: the one writer of Coverage obligations. Each function here is something that happened to
a Run; it decides which obligations move, to what status, who resolved them and with what reason, so no caller
picks any of those. The SQL is store/coverage.py's, whose write functions nothing else in the lib may call
(tests/test_obligations.py checks it); readers keep calling `coverage.for_run`.

Sweep refresh can open a write when reporting. Other changes run inside the caller's write.
Only an OPEN obligation is ever resolved: a result for one that is
not OPEN changes nothing. A criterion the ticket left unsettled never ends VERIFIED or FAILED, whoever records it
(ADR 0005)."""

import sqlite3
from collections.abc import Collection, Iterable, Mapping, Sequence

from argus.core.enums import ObligationKind as K
from argus.core.enums import ObligationStatus as O
from argus.core.enums import ResolvedBy
from argus.core.models import JsonValue, Obligation, RunPage, Struct
from argus.engine import unverified
from argus.store import coverage, db, events, research, run_pages

Conn = sqlite3.Connection
_TICKET = "ticket"  # the ref of the drift obligation a changed ticket leaves; a Build seen late leaves `build <new>`
# obligation id -> (VERIFIED | FAILED, bug id, evidence CAS hash): what an explorer recorded for its step
Said = Mapping[int, tuple[O, str | None, str | None]]


class Explored(Struct, frozen=True):
    """What became of an explorer's record."""

    resolved: tuple[int, ...]  # the obligations that left OPEN now
    verified: tuple[int, ...]  # of those, the ones that ended VERIFIED
    unverified: dict[int, str]  # id -> why its record is UNVERIFIED: a VERIFIED that did not stand, no match, a hint
    retry: dict[int, str]  # id -> why a VERIFIED did not stand while the step has tries left: it stays OPEN


def planned(
    conn: Conn,
    run_id: str,
    owed: Sequence[tuple[K, str, str, int | None]],
    unsettled: Mapping[str, str],
    steps: Iterable[tuple[str, int]],
    *,
    replan: bool = False,
) -> list[str]:
    """A plan was applied: `owed` is its (kind, ref, text, page id) rows, `unsettled` the criteria the ticket left
    unsettled with the reason so far, `steps` the criteria that get a step of their own. An obligation whose text is
    unchanged keeps its state and its hint; a new text is OPEN again, with no hint. An unsettled criterion with a
    step keeps that reason as its hint and is explored against it; one without is UNVERIFIED from the start: nobody
    resolved it. On a re-plan a criterion that left the ticket is deleted (a VERIFIED one stays, as history) and the
    open drift obligations are VERIFIED: returns the refs deleted."""
    criteria = [ref for kind, ref, _, _ in owed if kind is K.ACCEPTANCE_CRITERION]
    dropped = coverage.delete_dropped(conn, run_id, K.ACCEPTANCE_CRITERION, keep=criteria) if replan else []
    stepped = {ref for ref, _ in steps}
    for kind, ref, text, page_id in owed:
        added = coverage.add(conn, run_id, kind, ref, text, page_id=page_id)
        if kind is K.ACCEPTANCE_CRITERION and ref in unsettled:
            if ref in stepped:  # a hint to check: explored, capped when recorded
                coverage.note(conn, added, unsettled[ref])
            else:  # nothing to check it against: UNVERIFIED from the start
                coverage.resolve(conn, added, O.UNVERIFIED, None, waiver_reason=unsettled[ref])
    for o in coverage.for_run(conn, run_id, status=O.OPEN, kind=K.DRIFT) if replan else ():
        coverage.resolve(conn, o.obligation_id, O.VERIFIED, ResolvedBy.COORDINATOR)
    return dropped


def _record(
    conn: Conn,
    o: Obligation,
    status: O,
    by: ResolvedBy,
    *,
    why: str | None = None,
    bug_id: str | None = None,
    evidence_cas: str | None = None,
    now: int | None = None,
) -> tuple[bool, str | None]:
    """Resolve `o` with what `by` recorded for it: `status`, or UNVERIFIED when `why` says why that does not stand.
    A criterion with a hint ends UNVERIFIED whoever records it and whatever they record: the ticket never settled
    it, so nothing decides it (ADR 0005). Its reason is the hint, then what was recorded, else why nothing was; the
    bug stays the explorer's finding and fails nothing. Returns (it was OPEN, its Unverified reason or None)."""
    if o.hint:
        why = unverified.recorded(o.hint, why if status is O.UNVERIFIED and why else status.value)
    digest = None
    if not why and status in (O.VERIFIED, O.FAILED) and o.kind is K.ACCEPTANCE_CRITERION:
        digest = research.basis(conn, o, {})
        if not digest:
            why = "source changed, trace rule again"
            if by is ResolvedBy.EXPLORER:
                raise ValueError(why + ". Keep this lease and repeat the check or use --done --missing")
    if why:
        status, bug_id = O.UNVERIFIED, None
    moved = coverage.resolve(
        conn, o.obligation_id, status, by, bug_id=bug_id, evidence_cas=evidence_cas, waiver_reason=why, ts_ms=now
    )
    if moved and digest:
        conn.execute("INSERT OR REPLACE INTO verification_basis VALUES(?,?)", (o.obligation_id, digest))
    return moved, why


def explored(
    conn: Conn,
    owed: Iterable[Obligation],
    said: Said,
    *,
    unsound: str = "",
    tries_left: bool = False,
    no_match: Collection[str] = (),
    missing: dict[int, str] | None = None,
    bug_id: str | None = None,
    now: int | None = None,
) -> Explored:
    """An explorer recorded `said` for obligations among `owed`, its step's. `unsound` is why a VERIFIED from this
    record does not stand ('' when it does): with `tries_left` such a one stays OPEN for the step's next try, else it
    is UNVERIFIED with that reason. A `no_match` criterion (by AC id) is UNVERIFIED. A criterion with a hint is
    UNVERIFIED whatever was recorded: its reason is the hint, then what was recorded. A FAILED with no bug of its
    own takes `bug_id`, the bug the explorer filed with the record."""
    mine = {o.obligation_id: o for o in owed}
    acs = {o.ref: o.obligation_id for o in mine.values() if o.kind is K.ACCEPTANCE_CRITERION}
    fell = (missing or {}) | {i: unsound for i, r in said.items() if r[0] is O.VERIFIED and unsound}
    retry, why = (fell, {}) if tries_left else ({}, fell)  # with tries left it is a slip: the step is tried again
    why |= {acs[ref]: "no matching item" for ref in no_match}
    resolved, verified, reasons = [], [], dict[int, str]()
    for i, (status, bug, evidence) in {**dict.fromkeys(why, (O.UNVERIFIED, None, None)), **said}.items():
        if i in retry:
            continue
        bug = bug or (bug_id if status is O.FAILED else None)
        by = ResolvedBy.EXPLORER
        moved, reason = _record(conn, mine[i], status, by, why=why.get(i), bug_id=bug, evidence_cas=evidence, now=now)
        reasons |= {i: reason} if reason else {}
        if moved:
            resolved.append(i)
            verified += [i] * (status is O.VERIFIED and not reason)
    return Explored(tuple(resolved), tuple(verified), reasons, retry)


def alternatives(conn: Conn, run_id: str, rows: list[Obligation] | None = None) -> set[str]:
    checks = rows if rows is not None else coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION, active=True)
    unresolved = {
        o.ref
        for o in checks
        if not o.archived and o.kind is K.ACCEPTANCE_CRITERION and o.status in (O.OPEN, O.UNVERIFIED)
    }
    verified = {o.ref for o in checks if not o.archived and o.kind is K.ACCEPTANCE_CRITERION and o.status is O.VERIFIED}
    return {
        ref
        for ref, winner in conn.execute(
            """
        SELECT s.ref,winner.ref FROM screens s JOIN screens winner USING(run_id,criterion,alternative)
        WHERE s.run_id=? AND s.alternative<>'' AND winner.ref<>s.ref""",
            (run_id,),
        )
        if winner in verified and ref in unresolved
    }


def prepass_checked(
    conn: Conn,
    run_id: str,
    page_id: int,
    *,
    clean: bool,
    passed: Mapping[str, str] | None = None,
    evidence_cas: str | None = None,
    now: int | None = None,
) -> dict[str, JsonValue]:
    """Credit a clean page only for a replay that actually verified a criterion on that page."""
    owed = [o for o in coverage.for_run(conn, run_id, status=O.OPEN, active=True) if o.page_id == page_id]
    checks: dict[str, JsonValue] = {}
    for o in owed:
        if o.kind is K.ACCEPTANCE_CRITERION and (text := (passed or {}).get(o.ref)):
            moved, why = _record(conn, o, O.VERIFIED, ResolvedBy.PREPASS, evidence_cas=evidence_cas, now=now)
            if moved and not why:
                checks[str(o.obligation_id)] = text[:300]
    if checks:
        for o in owed:
            if clean and o.kind is K.IMPACTED_PAGE and not o.ref.startswith("target:"):
                _record(conn, o, O.VERIFIED, ResolvedBy.PREPASS, evidence_cas=evidence_cas, now=now)
                checks[str(o.obligation_id)] = next(iter(checks.values()))
        satisfy_alternatives(conn, run_id)
    return checks


def by_step(conn: Conn, run_id: str, *, status: O | None = None) -> dict[tuple[int, str], list[Obligation]]:
    """A criterion belongs to its own step on this Page if present, otherwise to the Page step."""
    steps = {(p.page_id, p.step) for p in run_pages.for_run(conn, run_id) if p.step}
    grouped: dict[tuple[int, str], list[Obligation]] = {}
    for o in coverage.for_run(conn, run_id, status=status, active=True):
        if o.page_id is None:
            continue
        key = (o.page_id, o.ref)
        if key not in steps or (o.kind is not K.ACCEPTANCE_CRITERION and not o.ref.startswith("target:")):
            key = (o.page_id, "")
        grouped.setdefault(key, []).append(o)
    return grouped


def step_blocked(conn: Conn, page: RunPage, *, now: int | None = None) -> None:
    """Only blocking the Page step invalidates its clean Pre-pass result."""
    if not page.step:
        coverage.reopen_page_check(conn, page.run_id, page.page_id, ts_ms=now)


def _backend_reason(conn: Conn, run_id: str, oid: int) -> str:
    if conn.execute("SELECT 1 FROM fixtures_ledger WHERE run_id=?", (run_id,)).fetchone() or events.of_type(
        conn, "fixture.orphaned", run_id=run_id
    ):
        return "Test record used"
    if seen := events.of_type(conn, "backend.observed", run_id=run_id):
        return str(seen[0].payload["reason"])
    prior = conn.execute("SELECT digest FROM verification_basis WHERE obligation_id=?", (oid,)).fetchone()
    if prior and research.api_basis(conn, run_id) != prior[0]:
        return "API dependencies changed"
    return ""


def _reopen_sweep(conn: Conn, run_id: str, why: str | None) -> None:
    coverage.require_sweep(conn, run_id, why)
    events.append(conn, run_id, "coordinator", "sweep.reopened", {"reason": why or "Changes need review"})


def refresh_sweep(conn: Conn, run_id: str) -> bool:
    """Check delayed observations before reporting or closing, including after a restart."""
    row = conn.execute(
        """SELECT obligation_id FROM coverage_obligations o JOIN runs r USING(run_id)
        WHERE run_id=? AND kind='backend_sweep' AND o.status='N/A'
        AND r.status NOT IN ('CLOSED','REPORTED','ABORTED')""",
        (run_id,),
    ).fetchone()
    if not row or not (why := _backend_reason(conn, run_id, row[0])):
        return False
    if conn.in_transaction:
        _reopen_sweep(conn, run_id, why)
        return True
    with db.write(conn):
        return refresh_sweep(conn, run_id)


def disable_sweep(conn: Conn, run_id: str) -> None:
    """A replan with log checks disabled withdraws a pending check and retains earlier results."""
    conn.execute(
        "DELETE FROM coverage_obligations WHERE run_id=? AND kind='backend_sweep' AND status IN ('OPEN','N/A')",
        (run_id,),
    )


def plan_sweep(conn: Conn, run_id: str, required: bool | None, *, human: bool = False) -> bool:
    """True when the Run still needs a human answer. Positive evidence always wins."""
    (o,) = coverage.for_run(conn, run_id, kind=K.BACKEND_SWEEP)
    if o.sweep_reason or o.status not in (O.OPEN, O.NOT_APPLICABLE):
        return False
    reason = _backend_reason(conn, run_id, o.obligation_id)
    if required or reason:
        why = reason or ("Requested by the reviewer" if human else "Backend or API code involved")
        if o.status is O.NOT_APPLICABLE:
            _reopen_sweep(conn, run_id, why)
        else:
            coverage.require_sweep(conn, run_id, why)
        return False
    if o.status is O.NOT_APPLICABLE and (o.resolved_by is ResolvedBy.HUMAN or required is False):
        return False
    if o.status is O.NOT_APPLICABLE:
        _reopen_sweep(conn, run_id, None)
    conn.execute(
        "INSERT OR REPLACE INTO verification_basis VALUES(?,?)", (o.obligation_id, research.api_basis(conn, run_id))
    )
    if required is None:
        return True
    coverage.resolve(
        conn,
        o.obligation_id,
        O.NOT_APPLICABLE,
        ResolvedBy.HUMAN if human else ResolvedBy.COORDINATOR,
        waiver_reason="Reviewer confirmed no backend involvement" if human else "Only frontend stylesheets changed",
    )
    return False


def exploration_resumed(conn: Conn, run_id: str) -> None:
    coverage.reopen_clean_sweep(conn, run_id)


def swept(conn: Conn, run_id: str, outcome: O, *, why: str | None = None, bug_id: str | None = None) -> None:
    """The backend sweep ended VERIFIED, FAILED (with the bug it found) or UNVERIFIED (with why)."""
    for o in coverage.for_run(conn, run_id, status=O.OPEN, kind=K.BACKEND_SWEEP):
        coverage.resolve(conn, o.obligation_id, outcome, ResolvedBy.COORDINATOR, bug_id=bug_id, waiver_reason=why)


def bug_unplaced(conn: Conn, run_id: str, bug_id: str, page_id: int | None) -> None:
    """The code map cannot place a bug and nobody is asked: an UNVERIFIED obligation names it, so the Run cannot
    pass and does not fail on a guess."""
    added = coverage.add(conn, run_id, K.ANOMALY, f"bug {bug_id}", unverified.UNPLACED_TEXT, page_id=page_id)
    coverage.resolve(conn, added, O.UNVERIFIED, None, waiver_reason=unverified.UNPLACED)


def ticket_drifted(conn: Conn, run_id: str, text: str, *, criteria: bool) -> None:
    """The ticket changed since the Run was planned, once per changed text. Changed criteria leave the drift
    obligation OPEN, so the Run waits at its next Gate; any other change is VERIFIED at once, a note that waits
    for nothing."""
    added = coverage.add(conn, run_id, K.DRIFT, _TICKET, text)
    if not criteria:
        coverage.resolve(conn, added, O.VERIFIED, ResolvedBy.COORDINATOR)


def builds_mixed(conn: Conn, run_id: str, old: str, new: str | None, why: str = "") -> None:
    """Another Build than the Run's was seen after its pre-pass: a drift obligation left UNVERIFIED (one per Build),
    so the Run goes on but cannot pass on results from two Builds. Seen before: left as it is."""
    added = coverage.add(conn, run_id, K.DRIFT, f"build {new or 'unknown'}", f"the Build stays {old}")
    reason = unverified.build_moved(old, new) if new else f"Cannot confirm the manual Build. {why}"
    coverage.resolve(conn, added, O.UNVERIFIED, None, waiver_reason=reason)


def build_changed(conn: Conn, run_id: str, *, now: int | None = None) -> None:
    """The pre-pass starts over on a new Build: every obligation somebody resolved on the old one is OPEN again (a
    criterion explored for its hint still with that hint, and what the close Gate settled for want of an explorer
    too), and no result is from two Builds any more. Kept: a waiver, a drift obligation for the ticket, and what was
    UNVERIFIED from the start, which no Build settles."""
    coverage.reopen_for_build(conn, run_id, ts_ms=now)
    coverage.delete_dropped(conn, run_id, K.DRIFT, keep=[_TICKET])


def can_settle(o: Obligation) -> bool:
    return o.page_id is not None and o.kind not in (K.DRIFT, K.BACKEND_SWEEP)


def closing(conn: Conn, run_id: str) -> None:
    """The close Gate of a Run nobody reviews: each obligation still OPEN on a page (no explorer resolved it) is
    UNVERIFIED with that reason, a hinted criterion with its hint. Never the sweep and never drift: those still
    keep the Gate shut."""
    for o in coverage.for_run(conn, run_id, status=O.OPEN):
        if can_settle(o):
            why = o.hint or unverified.NOT_RESOLVED
            coverage.resolve(conn, o.obligation_id, O.UNVERIFIED, ResolvedBy.COORDINATOR, waiver_reason=why)


def approved(conn: Conn, run_id: str, actor: str) -> None:
    """A human approved the plan: going on past a changed ticket waives its open drift obligations."""
    for o in coverage.for_run(conn, run_id, status=O.OPEN, kind=K.DRIFT):
        coverage.resolve(conn, o.obligation_id, O.WAIVED, ResolvedBy.HUMAN, waiver_reason=f"{actor} approved")


def waive(conn: Conn, run_id: str, obligation_id: int, reason: str) -> bool:
    """A human waives one of the Run's OPEN obligations, with a reason. False when it is not one."""
    mine = any(o.obligation_id == obligation_id for o in coverage.for_run(conn, run_id, status=O.OPEN))
    return mine and coverage.resolve(conn, obligation_id, O.WAIVED, ResolvedBy.HUMAN, waiver_reason=reason)


def satisfy_alternatives(conn: Conn, run_id: str) -> None:
    for ref in alternatives(conn, run_id):
        conn.execute(
            """UPDATE run_pages SET status='CLEARED' WHERE run_id=? AND step=? AND status='QUEUED'""",
            (run_id, ref),
        )
        conn.execute(
            """UPDATE coverage_obligations SET status='UNVERIFIED',waiver_reason='alternative verified'
            WHERE run_id=? AND ref=? AND kind='acceptance_criterion' AND status='OPEN'
            AND NOT EXISTS(SELECT 1 FROM run_pages WHERE run_id=? AND step=? AND status='CLAIMED')""",
            (run_id, ref, run_id, ref),
        )


def amend(conn: Conn, oid: int, reason: str, now: int) -> None:
    conn.execute(
        "UPDATE coverage_obligations SET waiver_reason=?,updated_ms=? WHERE obligation_id=?", (reason, now, oid)
    )


def invalidate_changed(conn: Conn, rid: str) -> None:
    cache: dict[tuple[str, str], str] = {}
    saved = dict(
        conn.execute(
            """SELECT obligation_id,digest FROM verification_basis
        JOIN coverage_obligations USING(obligation_id) WHERE run_id=?""",
            (rid,),
        )
    )
    for o in coverage.for_run(conn, rid, kind=K.ACCEPTANCE_CRITERION, active=True):
        if (
            o.status in (O.VERIFIED, O.FAILED)
            and o.obligation_id in saved
            and research.basis(conn, o, cache) != saved[o.obligation_id]
        ):
            conn.execute(
                """UPDATE coverage_obligations SET status='UNVERIFIED',waiver_reason='source or Build changed',
            bug_id=NULL WHERE obligation_id=?""",
                (o.obligation_id,),
            )
