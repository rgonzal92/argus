"""Explorer leases on the run-page queue (spec 6.6). Each command is one BEGIN IMMEDIATE: a claim first
re-queues expired leases in every Run, then honours max_explorers (global) and lean's one explorer per Run,
takes T8 on the Run's first claim, and claims the highest-priority QUEUED page. A page claimed twice without a
result is BLOCKED; its obligations stay OPEN for the close Gate. A VERIFIED that does not stand, with tries left,
sends the step back to QUEUED with its obligations OPEN."""

import re
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from typing import Literal

import msgspec

from argus.core.config import GrafanaConfig
from argus.core.enums import BudgetMode, ObligationKind, ObligationStatus, PageQueueStatus, ResolvedBy, RunStatus
from argus.core.models import BugObservation, JsonValue, Obligation, RouteParams, RunPage, Struct
from argus.core.sanitize import mask
from argus.engine import dispatcher, fsm, hydrator, triage, unverified
from argus.engine.ports import BROWSER_STEP, EXPECT_OP, PAGE_RECORDED, CodeFacts, ac_macro_name
from argus.store import coverage, db, events, pages, route_values, run_pages, runs
from argus.store.db import now_ms

LEASE_TTL_MS = run_pages.LEASE_TTL_MS
MAX_EXPLORERS = fsm.MAX_EXPLORERS
MAX_ATTEMPTS = 2  # claims without a result before a page is BLOCKED
CLAIMED, EXPIRED, RECORDED, RELEASED = "lease.claimed", "lease.expired", PAGE_RECORDED, fsm.RELEASED_EVENT
_CLAIMABLE = (RunStatus.DISPATCHED, RunStatus.EXPLORING)

Q, BLOCKED = PageQueueStatus.QUEUED, PageQueueStatus.BLOCKED
# The browser steps that check something: what a goto or a snapshot alone never does.
CHECK_OPS = frozenset({"click", "fill", "select", "press", "wait", "eval", EXPECT_OP})
EVIDENCE_CHARS = 300
# where the lease's browser session is: (the stored page or None off the map, its URL path)
Reached = tuple[int | None, str]
# obligation id -> (VERIFIED | FAILED, bug id, evidence CAS hash)
Resolutions = Mapping[int, tuple[ObligationStatus, str | None, str | None]]


class Claim(Struct, frozen=True):
    lease_id: str
    page_id: int
    route: str
    expires_ms: int
    brief: str


class Finding(Struct, frozen=True):
    """A failed check an explorer records with its page. Pass `facts=` to record_page to compute own_change from the
    Code map before the write, or set own_change directly in tests; expect_text is what bug reverify waits for;
    trace_id is the failed call's trace, which the pre-close sweep then looks up in the backend logs."""

    obs: BugObservation
    own_change: bool | None = None
    expect_text: str = ""
    trace_id: str | None = None


class Recorded(Struct, frozen=True):
    page: RunPage
    bug_id: str | None  # the finding's bug, which each FAILED resolution without a bug of its own takes
    ac_macros: tuple[str, ...]  # ac_macro_name of each criterion verified now: the lease's steps are stored as these
    own_change: bool | None = None  # whether the finding's bug was placed on the ticket's own change
    # obligation id -> why it was recorded UNVERIFIED: a VERIFIED that did not stand, or a criterion with no match
    downgraded: dict[int, str] = msgspec.field(default_factory=dict)
    # obligation id -> why a VERIFIED did not stand while the step had tries left: left OPEN, the step QUEUED again
    retried: dict[int, str] = msgspec.field(default_factory=dict)


class StaleLease(Exception):
    """The lease expired, was released or finished, or never existed: its holder may not record a result."""


def _explorer(lease_id: str) -> str:
    return f"explorer:{lease_id}"


def _block(conn: sqlite3.Connection, p: RunPage, now: int) -> None:
    """A step out of attempts is BLOCKED; a page step's clean pre-pass load no longer stands for the page."""
    run_pages.set_status_many(conn, p.run_id, {p.page_id: BLOCKED}, step=p.step)
    if not p.step:
        coverage.reopen_page_check(conn, p.run_id, p.page_id, ts_ms=now)


def _expire(conn: sqlite3.Connection, now: int) -> None:
    """Re-queue every expired lease; a page out of attempts is BLOCKED instead (and the obligation its pre-pass
    verified is owed again, as wherever a page ends BLOCKED). Logs lease.expired for each, then
    advances each Run that lost a lease: a BLOCKED last page may end its exploring (T10)."""
    expired = run_pages.expire(conn, now)
    for p in expired:
        to = BLOCKED if p.attempts >= MAX_ATTEMPTS else Q
        if to is BLOCKED:
            _block(conn, p, now)
        payload: dict[str, JsonValue] = {"lease_id": p.lease_id, "attempts": p.attempts, "to": to.value}
        events.append(conn, p.run_id, "daemon", EXPIRED, payload, page_id=p.page_id, ts_ms=now)
    for run_id in dict.fromkeys(p.run_id for p in expired):
        fsm.advance(conn, run_id)


def claim(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    max_explorers: int = MAX_EXPLORERS,
    now: int | None = None,
    ttl_ms: int = LEASE_TTL_MS,
    service_label: str | None = None,
    grafana: GrafanaConfig | None = None,
    route_params: RouteParams | None = None,
) -> Claim | None:
    """Claim the Run's highest-priority QUEUED page and return the lease with its brief. None when the Run is
    not dispatched, nothing is QUEUED, max_explorers leases are live across all Runs, or a lean Run already
    holds one. Raises LookupError for an unknown Run."""
    now = now or now_ms()
    with db.write(conn):
        _expire(conn, now)
        run = runs.get(conn, run_id)
        if run is None:
            raise LookupError(f"no run {run_id}")
        if run.status not in _CLAIMABLE:
            return None
        live = run_pages.live_leases(conn, now)
        if len(live) >= max_explorers:
            return None
        if run.budget is BudgetMode.LEAN and any(p.run_id == run_id for p in live):
            return None
        if run.status is RunStatus.DISPATCHED:
            if not run_pages.for_run(conn, run_id, status=Q):
                return None
            run = fsm.transition(conn, run_id, RunStatus.EXPLORING, actor="coordinator", ts_ms=now)
        page = run_pages.claim_next(conn, run_id, now=now, ttl_ms=ttl_ms)
        if page is None or page.lease_id is None or page.lease_expires_ms is None:
            return None
        payload: dict[str, JsonValue] = {
            "lease_id": page.lease_id,
            "attempts": page.attempts,
            "expires_ms": page.lease_expires_ms,
        }
        events.append(conn, run_id, "coordinator", CLAIMED, payload, page_id=page.page_id, ts_ms=now)
        text = dispatcher.brief(
            conn,
            run,
            page,
            cap=dispatcher.BRIEF_CAP[run.budget],
            service_label=service_label,
            grafana=grafana,
            route_params=route_params,
        )
        return Claim(
            lease_id=page.lease_id, page_id=page.page_id, route=page.route, expires_ms=page.lease_expires_ms, brief=text
        )


def heartbeat(conn: sqlite3.Connection, lease_id: str, *, now: int | None = None, ttl_ms: int = LEASE_TTL_MS) -> bool:
    """Push a live lease's expiry to now + ttl_ms (every browser command does). False when the lease is not live,
    including one that expired before any claim re-queued it, or one of a terminal Run. Logs nothing."""
    now = now or now_ms()
    with db.write(conn):
        return run_pages.live_lease(conn, lease_id, now) is not None and run_pages.heartbeat(
            conn, lease_id, now=now, ttl_ms=ttl_ms
        )


def brief_again(
    conn: sqlite3.Connection,
    lease_id: str,
    *,
    service_label: str | None = None,
    grafana: GrafanaConfig | None = None,
    route_params: RouteParams | None = None,
    now: int | None = None,
) -> str:
    """A live lease's brief, built again from the store as it is now (so it shows route values set since the
    claim): nobody has to release a lease, and spend a try, to read its brief twice. StaleLease when not live."""
    with db.write(conn):  # the brief books its tokens
        page = run_pages.live_lease(conn, lease_id, now or now_ms())
        run = runs.get(conn, page.run_id) if page else None
        if page is None or run is None:
            raise StaleLease(f"lease {lease_id} is not live")
        cap = dispatcher.BRIEF_CAP[run.budget]
        return dispatcher.brief(
            conn, run, page, cap=cap, service_label=service_label, grafana=grafana, route_params=route_params
        )


def release(conn: sqlite3.Connection, lease_id: str, *, reason: str, now: int | None = None) -> PageQueueStatus | None:
    """Give a lease back without a result (the SubagentStop hook): the page returns to QUEUED, or is BLOCKED when
    it has been claimed MAX_ATTEMPTS times, then the Run advances (T10 when that was its last page). Returns the
    page's new status; None when the lease is not held."""
    now = now or now_ms()
    with db.write(conn):
        page = run_pages.release(conn, lease_id)
        if page is None:
            return None
        to = BLOCKED if page.attempts >= MAX_ATTEMPTS else Q
        if to is BLOCKED:
            _block(conn, page, now)
        payload: dict[str, JsonValue] = {
            "lease_id": lease_id,
            "attempts": page.attempts,
            "to": to.value,
            "reason": reason,
        }
        events.append(conn, page.run_id, _explorer(lease_id), RELEASED, payload, page_id=page.page_id, ts_ms=now)
        fsm.advance(conn, page.run_id)
        return to


def _doubt(conn: sqlite3.Connection, page: RunPage, lease_id: str, reached: Reached | None, checked: str) -> str:
    """Why a VERIFIED from this lease does not stand ('' when it does): the browser did not end on the leased page
    (`reached`; with no session, the page of the lease's last step), it took no step that checks anything, or the
    explorer did not say what it checked."""
    steps = [e for e in events.of_type(conn, BROWSER_STEP, run_id=page.run_id) if e.payload.get("lease_id") == lease_id]
    pid, path = reached or (steps[-1].page_id if steps else None, "")
    if pid != page.page_id:
        where = (pages.route(conn, pid) if pid else None) or (f"{path} (not a mapped page)" if path else "no page")
        return f"reached {where}, leased {page.route}"
    if not any(e.payload.get("op") in CHECK_OPS for e in steps):
        return "no interaction or assertion recorded"
    return "" if checked.strip() else "no check recorded (--checked)"


def _acs(owed: Iterable[Obligation], refs: Iterable[str]) -> dict[str, int]:
    """The step's criteria by AC id; ValueError for an id the step does not owe."""
    acs = {o.ref: o.obligation_id for o in owed if o.kind is ObligationKind.ACCEPTANCE_CRITERION}
    if bad := sorted(set(refs) - set(acs)):
        raise ValueError(f"{bad[0]} is not a criterion of this step; it owes {', '.join(acs) or 'none'}")
    return acs


def _need_data(
    mine: Mapping[int, Obligation], res: Resolutions, data: Mapping[str, tuple[str, str]], bare: Collection[str]
) -> None:
    """A criterion is not verified without the item used and how it was found, or the explorer's word that it needs
    no particular data (`bare`), which a criterion whose text states preconditions cannot take."""
    for o in (o for o in mine.values() if o.kind is ObligationKind.ACCEPTANCE_CRITERION):
        pre, verified = "; ".join(hydrator.preconditions(o.text)), res.get(o.obligation_id, (None,))[0]
        if pre and o.ref in bare:
            raise ValueError(f"{o.ref} has preconditions ({pre}): not --no-preconditions; give --data {o.ref}=<item>")
        if verified is ObligationStatus.VERIFIED and o.ref not in bare and not all(data.get(o.ref, ("", ""))):
            raise ValueError(
                f"{o.ref}{f' has preconditions ({pre})' if pre else ''}: give --data {o.ref}=<item id or path> and"
                f' --found-by {o.ref}="<list or filter used>"'
                + f", or --no-preconditions {o.ref} when it needs no particular data" * (not pre)
                + f", or --no-match {o.ref} when nothing matched"
            )


def record_page(
    conn: sqlite3.Connection,
    lease_id: str,
    *,
    outcome: Literal["done", "blocked"],
    resolutions: Resolutions,
    finding: Finding | None = None,
    facts: CodeFacts | None = None,
    result_cas: str | None = None,
    reason: str = "",
    checked: str = "",
    reached: Reached | None = None,
    data: Mapping[str, tuple[str, str]] | None = None,
    no_match: Collection[str] = (),
    no_preconditions: Collection[str] = (),
    now: int | None = None,
) -> Recorded:
    """An explorer's result, in one write: when `facts` is given, computes the finding's own_change from the Code map
    before opening the write; then files the finding, resolves the leased page's obligations, finishes the page DONE
    or BLOCKED, logs page.recorded, and advances the FSM. A VERIFIED stands only when the browser ended on the leased
    page (`reached`: the session's stored page, None off the map, and URL path; None with no session: the page of the
    lease's last step), after a
    step that checks something, with `checked` saying what was asserted; else it is recorded UNVERIFIED, with why, or,
    on a done step with tries left, left OPEN while the step goes back to QUEUED and its next brief gives the why.
    A criterion is verified only with the `data` used ({AC id: (item, how it was found)}), which is stored and its
    path learned as a `discovered` route value, or when listed in `no_preconditions` (refused for one whose text
    states preconditions); a `no_match` criterion is UNVERIFIED."""
    now = now or now_ms()
    own, via = (finding.own_change if finding is not None else None), None
    if finding is not None and facts is not None:
        live = run_pages.live_lease(conn, lease_id, now)
        if live is None:
            raise StaleLease(f"lease {lease_id} is not live")
        own, via = triage.own_change(conn, live.run_id, live.page_id, finding.obs, facts)
    with db.write(conn):
        page = run_pages.live_lease(conn, lease_id, now)
        if page is None:
            raise StaleLease(f"lease {lease_id} is not live")
        mine = {o.obligation_id: o for o in dispatcher.owed(conn, page)}
        if bad := sorted(set(resolutions) - set(mine)):
            raise ValueError(f"{bad[0]} is not an obligation of {page.run_id} on page {page.route}")
        found, actor = None, _explorer(lease_id)
        doubt, data = _doubt(conn, page, lease_id, reached, checked), data or {}
        acs = _acs(mine.values(), [*no_match, *data, *no_preconditions])
        _need_data(mine, resolutions, data, no_preconditions)
        doubted = {i: doubt for i, r in resolutions.items() if r[0] is ObligationStatus.VERIFIED and doubt}
        # with tries left, a doubted VERIFIED is a slip: left OPEN, the step is queued again
        retried, downgraded = ({**doubted}, {}) if outcome == "done" and page.attempts < MAX_ATTEMPTS else ({}, doubted)
        downgraded |= {acs[ref]: "no matching item" for ref in no_match}
        # a criterion the ticket left unsettled, explored for its hint: what was found is reported, never a verdict
        said = downgraded | {i: r[0].value for i, r in resolutions.items()}  # what it recorded, else why none stands
        downgraded |= {
            i: unverified.recorded(hint, found)
            for i, found in said.items()
            if mine[i].kind is ObligationKind.ACCEPTANCE_CRITERION
            and (hint := mine[i].waiver_reason)
            and i not in retried
        }
        resolutions = {
            i: (ObligationStatus.UNVERIFIED, None, r[2]) if i in downgraded else r
            for i, r in {**dict.fromkeys(downgraded, (ObligationStatus.UNVERIFIED, None, None)), **resolutions}.items()
            if i not in retried
        }
        for ref, (item, how) in data.items():  # so a later step can open the item the explorer found
            path = item if item.startswith(("/", "http")) else re.sub(r":\w+", item, page.route, count=1)
            route_values.learn(conn, [path] if ":" not in path else [], "discovered", detail=f"{ref}: {how}", now=now)
        if finding is not None:
            if finding.expect_text:  # bug reverify replays the lease's steps; the last one waits for this text
                step: dict[str, JsonValue] = {"lease_id": lease_id, "op": EXPECT_OP, "target": ""}
                step["value"] = mask(finding.expect_text)
                events.append(conn, page.run_id, actor, BROWSER_STEP, step, page_id=page.page_id, ts_ms=now)
            found = triage.observe(
                conn,
                page.run_id,
                finding.obs,
                own_change=own,
                via=via,
                page_id=page.page_id,
                trace_id=finding.trace_id,
                actor=actor,
            )
        resolved = []
        for oid, (status, bug_id, evidence_cas) in resolutions.items():
            bug_id = bug_id or (found if status is ObligationStatus.FAILED else None)
            if coverage.resolve(
                conn,
                oid,
                status,
                ResolvedBy.EXPLORER,
                bug_id=bug_id,
                evidence_cas=evidence_cas,
                waiver_reason=downgraded.get(oid),  # the Unverified reason, stored with it
                ts_ms=now,
            ):
                resolved.append(oid)
        done = (
            run_pages.release(conn, lease_id)
            if retried
            else run_pages.finish(
                conn, lease_id, BLOCKED if outcome == "blocked" else PageQueueStatus.DONE, result_cas=result_cas
            )
        )
        if done is None:
            raise StaleLease(f"lease {lease_id} is not held")
        if outcome == "blocked":  # the clean pre-pass load does not stand for a page its explorer could not test
            coverage.reopen_page_check(conn, page.run_id, page.page_id, ts_ms=now)
        payload: dict[str, JsonValue] = {
            "lease_id": lease_id,
            "step": page.step,
            "outcome": outcome,
            "resolved": resolved,
            "result_cas": result_cas,
            "reason": mask(reason[:EVIDENCE_CHARS]),  # for --blocked: the step that failed
            "unverified": {str(i): why for i, why in downgraded.items()},
            "retry": {str(i): why for i, why in retried.items()},
            "data": {
                r: {"item": mask(i[:EVIDENCE_CHARS]), "found_by": mask(h[:EVIDENCE_CHARS])}
                for r, (i, h) in data.items()
            },
            "no_preconditions": sorted(no_preconditions),
            "checked": {
                str(i): mask(checked[:EVIDENCE_CHARS])[:EVIDENCE_CHARS]
                for i in resolved
                if resolutions[i][0] is ObligationStatus.VERIFIED
            },
        }
        events.append(conn, page.run_id, actor, RECORDED, payload, page_id=page.page_id, ts_ms=now)
        fsm.advance(conn, page.run_id)
        run, ac = runs.get(conn, page.run_id), ObligationKind.ACCEPTANCE_CRITERION
        key = run.ticket_key if run else None
        verified = [mine[i] for i in resolved if mine[i].kind is ac and resolutions[i][0] is ObligationStatus.VERIFIED]
        macros = tuple(ac_macro_name(key, o.ref, o.text) for o in verified if key)
        return Recorded(done, found, macros, own_change=own, downgraded=downgraded, retried=retried)
