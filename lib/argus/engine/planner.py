"""T3: turn the Ticket dossier into run pages and coverage obligations; T15: re-plan after drift.

Each criterion is also its own step, on the page where its result is checked: its explorer may go anywhere to set up
the criterion's preconditions, and no page step resolves it. A page's priority is its impact score over the best one,
plus 1.0 when the ticket or the human names it (an acceptance criterion's page, a target, a --page route), plus the
page's risk. Every page owes an impacted_page obligation, every criterion one acceptance_criterion obligation, the Run
one backend_sweep, and a deep Run one dark_feature obligation per dark feature of its pages. The code map is asked
before the write opens."""

import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import NamedTuple

import msgspec

from argus.core.enums import BudgetMode, ObligationKind, ObligationStatus, PageReason, ResolvedBy, RunMode, RunStatus
from argus.core.models import RunRecord, encode_json
from argus.core.sanitize import clean, mask
from argus.engine import fsm, hydrator, unverified
from argus.engine.hydrator import ACTOR, UNSETTLED, AcceptanceCriterion, Dossier, Ticket
from argus.engine.ports import CodeFacts
from argus.store import coverage, db, decisions, events, pages, run_pages, runs
from argus.store.cas import CAS

K = ObligationKind
OBLIGATION_DELETED = "obligation.deleted"
BACKEND_REF = "backend"
COMMENT_CAP = 200  # characters of a quoted comment
Hint = Callable[[int, str], str]  # (page, criterion text) -> what the code says about it, or ''


def _no_hint(page_id: int, text: str) -> str:
    return ""


GATES = (RunStatus.AWAITING_PLAN_APPROVAL, RunStatus.AWAITING_CLOSE_DECISION)
_PATH = re.compile(r"(?<![\w/])/[\w:/#.-]*")
_WORD = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_STOP = frozenset({"the", "and", "for", "with", "that", "this", "when", "then", "should", "page", "user", "from"})


class PlanError(Exception):
    pass


class Plan(NamedTuple):
    pages: dict[int, tuple[PageReason, float]]  # page id -> reason, priority
    obligations: list[tuple[ObligationKind, str, str, int | None]]  # kind, ref, text, page id
    steps: list[tuple[str, int]]  # a criterion's own step: AC id, the page it is checked on
    # why, by criterion, for each one with an open question and no --review: one with a hint gets a step whose
    # result leases.record_page caps at UNVERIFIED; the rest are recorded UNVERIFIED at plan time
    unsettled: Mapping[str, str] = {}


class _Page(NamedTuple):
    route: str
    words: frozenset[str]
    risk: float


def _words(text: str) -> frozenset[str]:
    """Lower-case words of three letters or more, camelCase split, a plural 's' dropped."""
    words = (w.lower() for w in _WORD.findall(text) if not w.isdigit())
    return frozenset(w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if len(w) > 2) - _STOP


def _page_table(conn: sqlite3.Connection) -> dict[int, _Page]:
    rows = pages.listing(conn)
    return {p: _Page(route, _words(re.sub(r":\w+", " ", route) + " " + title), risk) for p, route, title, risk in rows}


def _ac_page(
    conn: sqlite3.Connection, ac: AcceptanceCriterion, table: dict[int, _Page], ranked: Sequence[int]
) -> int | None:
    """A route in the criterion's text; else the page sharing most words with it (planned pages first on a tie);
    else the top impact hit."""
    for path in _PATH.findall(ac.text):
        if (found := pages.resolve_page(conn, path.rstrip(".-"))) is not None:
            return found
    words = _words(ac.text)
    rank = {p: i for i, p in enumerate(ranked)}
    best = max(table, key=lambda p: (len(words & table[p].words), -rank.get(p, len(rank)), -p), default=None)
    if best is not None and words & table[best].words:
        return best
    return ranked[0] if ranked else None


def build(
    conn: sqlite3.Connection,
    run: RunRecord,
    dossier: Dossier,
    facts: CodeFacts,
    extra: Sequence[str],
    sweep: bool = True,
    hint: Hint = _no_hint,
) -> Plan:
    """The Run's pages and obligations, computed outside any write. Raises PlanError when there is no page.
    `sweep` False ([grafana] sweep = false): no backend sweep obligation, so nothing waits for logs. `hint`
    gives what the code says about an unsettled criterion: it is added to the criterion's reason, nothing else."""
    table = _page_table(conn)
    named: dict[int, PageReason] = {}
    for route in extra:
        if (page_id := pages.resolve_page(conn, route)) is None:
            raise PlanError(f"no page for {route}; sync the map or fix the route")
        named[page_id] = PageReason.TARGET if run.mode is RunMode.EXPLORE else PageReason.TICKET
    named |= {t.page_id: PageReason.TARGET for t in dossier.targets}
    ranked = [h.page_id for h in dossier.impact]
    top = max((h.score for h in dossier.impact), default=0.0) or 1.0
    norm = {h.page_id: h.score / top for h in reversed(dossier.impact)}
    acs = dossier.ticket.acs if dossier.ticket else ()
    obligations: list[tuple[ObligationKind, str, str, int | None]] = []
    steps: list[tuple[str, int]] = []
    # without --review a criterion whose blocking question nobody answered is not explored: there is nothing
    # settled to check it against. It is recorded UNVERIFIED at once, and the Run goes on to end BLOCKED. The
    # dossier names the questions: a re-plan builds this before it stores the ones its new ticket text raises.
    answered = {d.question for d in decisions.answered_for(conn, ticket_key=run.ticket_key)} if acs else set()
    asked = [] if run.review else [a.question for a in dossier.ambiguities if a.blocking and a.question not in answered]
    unsettled = {
        ac.id: unverified.NOT_SETTLED
        for ac in acs
        if f"{run.ticket_key} {ac.id} {UNSETTLED}: {ac.text}" in asked  # this text's question: an edit settles it
    }
    for ac in acs:
        page_id = _ac_page(conn, ac, table, ranked or list(named))
        obligations.append((K.ACCEPTANCE_CRITERION, ac.id, ac.text, page_id))
        if page_id is not None:
            named.setdefault(page_id, PageReason.TICKET)
            steps += [(ac.id, page_id)] if ac.id not in unsettled else []
        if ac.id in unsettled:  # a comment that names the criterion comes before what the code says
            its_id = re.compile(rf"(?i)\b{re.sub(r'\W', r'\\W?', ac.id)}\b")
            quoted = next((c for c in dossier.ticket.comments if its_id.search(c)), "") if dossier.ticket else ""
            said = hint(page_id, ac.text) if page_id is not None and not quoted else ""
            quote = f'{unverified.COMMENTED}"{mask(clean(" ".join(quoted.split())))[:COMMENT_CAP]}"'
            unsettled[ac.id] += quote if quoted else f"{unverified.HINTED}{said}" * bool(said)
            steps += [(ac.id, page_id)] if page_id is not None and (quoted or said) else []  # explored, then capped
    chosen = list(dict.fromkeys([*named, *ranked]))
    if not chosen:
        raise PlanError(f"{run.run_id}: no page to check; name one with --page <route>")
    plan_pages = {
        p: (named.get(p, PageReason.IMPACT), norm.get(p, 0.0) + (1.0 if p in named else 0.0) + table[p].risk)
        for p in chosen
    }
    for p in chosen:
        route = table[p].route
        obligations.append((K.IMPACTED_PAGE, route, f"{route} works as it did before the change", p))
        if run.budget is BudgetMode.DEEP:
            for kind, names in sorted(facts.dark_features(p).items()):
                obligations += [(K.DARK_FEATURE, f"{route} {kind}:{n}", f"{kind} '{n}' on {route}", p) for n in names]
    obligations += [(K.BACKEND_SWEEP, BACKEND_REF, "No backend errors on the Run's traces", None)] * sweep
    return Plan(pages=plan_pages, obligations=obligations, steps=steps, unsettled=unsettled)


def _apply(conn: sqlite3.Connection, run_id: str, plan: Plan) -> None:
    for page_id, (reason, priority) in plan.pages.items():
        run_pages.add(conn, run_id, page_id, reason, priority)
    for ref, page_id in plan.steps:  # each criterion its own step, at its page's (the ticket's) priority
        run_pages.add(conn, run_id, page_id, PageReason.TICKET, plan.pages[page_id][1], step=ref)
    for kind, ref, text, on_page in plan.obligations:
        added = coverage.add(conn, run_id, kind, ref, text, page_id=on_page)
        if kind is K.ACCEPTANCE_CRITERION and ref in plan.unsettled:
            if any(step == ref for step, _ in plan.steps):  # a hint to check: explored, capped when recorded
                coverage.note(conn, added, plan.unsettled[ref])
            else:
                coverage.resolve(
                    conn, added, ObligationStatus.UNVERIFIED, ResolvedBy.COORDINATOR, waiver_reason=plan.unsettled[ref]
                )


def _run(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    run = runs.get(conn, run_id)
    if run is None:
        raise PlanError(f"no run {run_id}")
    return run


def plan(
    conn: sqlite3.Connection,
    cas: CAS,
    run_id: str,
    facts: CodeFacts,
    *,
    extra_routes: Sequence[str] = (),
    sweep: bool = True,
    hint: Hint = _no_hint,
) -> RunRecord:
    """T3 then the plan Gate in one write: queue the pages, add the obligations, take T4, and T5 when the Gate
    has nothing to decide (6.4)."""
    run = _run(conn, run_id)
    p = build(conn, run, hydrator.load(cas, run), facts, extra_routes, sweep, hint)
    with db.write(conn):
        _apply(conn, run_id, p)
        body = {"pages": len(p.pages), "obligations": len(p.obligations)}
        fsm.transition(conn, run_id, RunStatus.PLANNED, actor=ACTOR, payload=body)
        return fsm.advance(conn, run_id)


def replan(
    conn: sqlite3.Connection,
    cas: CAS,
    run_id: str,
    facts: CodeFacts,
    ticket: Ticket,
    *,
    personas: Sequence[str],
    sweep: bool = True,
    hint: Hint = _no_hint,
) -> RunRecord:
    """T15 then the plan Gate (as plan does) in one write, after drift: the dossier takes the fresh ticket and its
    ambiguities, found against `personas` as hydrate's were; an obligation whose text is unchanged keeps its
    state, a changed one reopens, an OPEN criterion that left the ticket is deleted (and logged), the drift
    obligation is VERIFIED, and the new ticket hash is stored. Pre-pass results stay: new pages get checked. A
    reopened criterion's step is re-queued here; with --review the human re-queues it at the close Gate."""
    run = _run(conn, run_id)
    if ticket.key != run.ticket_key:
        raise PlanError(f"{run_id} is about {run.ticket_key}, not {ticket.key}")
    amb = tuple(hydrator.ambiguities(ticket, personas))
    dossier = msgspec.structs.replace(hydrator.load(cas, run), ticket=ticket, ambiguities=amb)
    p = build(conn, run, dossier, facts, (), sweep, hint)
    h = cas.put(encode_json(dossier))
    with db.write(conn):
        if (now := _run(conn, run_id).status) not in GATES:  # HYDRATED -> PLANNED is T3, not a re-plan
            raise PlanError(f"{run_id} is {now}; re-plan from a Gate")
        fsm.transition(conn, run_id, RunStatus.PLANNED, actor=ACTOR, payload={"cas": [h]})
        runs.set_fields(conn, run_id, {"dossier_cas": h, "ticket_hash": hydrator.ticket_hash(ticket)})
        hydrator.ask(conn, ticket.key, amb)
        for ref in coverage.delete_dropped(conn, run_id, K.ACCEPTANCE_CRITERION, keep=[a.id for a in ticket.acs]):
            events.append(conn, run_id, ACTOR, OBLIGATION_DELETED, {"kind": K.ACCEPTANCE_CRITERION.value, "ref": ref})
        _apply(conn, run_id, p)
        run_pages.drop_steps(conn, run_id, keep=p.steps)
        if not run.review:  # nobody re-queues at the close Gate: a criterion left OPEN here is explored again
            owed = coverage.for_run(conn, run_id, status=ObligationStatus.OPEN, kind=K.ACCEPTANCE_CRITERION)
            run_pages.requeue(conn, run_id, [(o.page_id, o.ref) for o in owed if o.page_id is not None])
        for o in coverage.for_run(conn, run_id, status=ObligationStatus.OPEN, kind=K.DRIFT):
            coverage.resolve(conn, o.obligation_id, ObligationStatus.VERIFIED, ResolvedBy.COORDINATOR)
        return fsm.advance(conn, run_id)
