"""T3: turn the Ticket dossier into run pages and coverage obligations; T15: re-plan after drift.

Each criterion is also its own step, on the page where its result is checked: its explorer may go anywhere to set up
the criterion's preconditions, and no page step resolves it. A page's priority is its impact score over the best one,
plus 1.0 when the ticket or the human names it (an acceptance criterion's page, a target, a --page route), plus the
page's risk. Every page owes an impacted_page obligation, every criterion one acceptance_criterion obligation, the Run
one backend_sweep, and a deep Run one dark_feature obligation per dark feature of its pages. The code map is asked
before the write opens."""

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from argus.core.enums import BudgetMode, ObligationKind, PageReason, RunMode, RunStatus
from argus.core.models import RunRecord, encode_json
from argus.core.sanitize import clean, mask
from argus.engine import decisions, fsm, hydrator, obligations, unverified
from argus.engine.hydrator import ACTOR, AcceptanceCriterion, Dossier, Ticket
from argus.engine.ports import CodeFacts
from argus.store import coverage, db, events, pages, research, route_values, run_pages, runs
from argus.store.cas import CAS

K = ObligationKind
OBLIGATION_DELETED = "obligation.deleted"
BACKEND_REF = "backend"
COMMENT_CAP = 200  # characters of a quoted comment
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
    screens: tuple[tuple[str, str, str, str], ...] = ()
    sweep_required: bool | None = True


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
    """A declared path in the criterion. Only use text hints without frontend source."""
    paths = {pages.resolve_page(conn, path.rstrip(".-")) for path in _PATH.findall(ac.text)}
    if conn.execute("SELECT 1 FROM repos WHERE role='frontend'").fetchone():
        if len(paths) != 1:
            return None
        target = paths.pop()
        return (
            target
            if conn.execute(
                """SELECT 1 FROM page_nodes JOIN code_nodes USING(node_id) JOIN repos USING(repo_id)
            WHERE page_id=? AND kind='route' AND role='frontend' AND head_sha IS NOT NULL""",
                (target,),
            ).fetchone()
            else None
        )
    if len(paths) == 1 and None not in paths:
        return paths.pop()
    words = _words(ac.text)
    rank = {p: i for i, p in enumerate(ranked)}
    best = max(table, key=lambda p: (len(words & table[p].words), -rank.get(p, len(rank)), -p), default=None)
    if best is not None and words & table[best].words:
        return best
    return ranked[0] if len(ranked) == 1 else None


def _concrete(
    conn: sqlite3.Connection, ac: AcceptanceCriterion, table: dict[int, _Page], assignments: list[tuple[str, str, str]]
) -> list[tuple[str, str, str]]:
    requested: dict[str, list[dict[str, str]]] = {}
    for path in _PATH.findall(ac.text):
        path = path.rstrip(".-")
        if ":" in path or mask(path) != path or not (pid := pages.resolve_page(conn, path)):
            continue
        route = table[pid].route
        if ":" in route:
            serving = research.serving(conn, route)
            pattern = (serving.prefix(route) if serving else "") + route
            requested.setdefault(route, []).append(
                route_values.values(pattern.partition("#")[0], path.partition("#")[0])
            )
    if not requested:
        return assignments
    if not assignments and not conn.execute("SELECT 1 FROM repos").fetchone():
        assignments = [(route, "", "{}") for route in requested]
    expanded: list[tuple[str, str, str]] = []
    for route, group, encoded in assignments:
        params = json.loads(encoded)
        matches = [v for v in requested.get(route, []) if not any(v[k] != params[k] for k in v.keys() & params)]
        expanded.extend(
            (route, group if not fields else "", json.dumps(params | fields, sort_keys=True))
            for fields in matches or [{}]
        )
    return list(dict.fromkeys(expanded))


def build(
    conn: sqlite3.Connection,
    run: RunRecord,
    dossier: Dossier,
    facts: CodeFacts,
    extra: Sequence[str],
    sweep: bool = True,
) -> Plan:
    """The Run's pages and obligations, computed outside any write. Raises PlanError when there is no page.
    `sweep` False ([grafana] sweep = false): no backend sweep obligation. `facts.criterion_hint`
    gives what the code says about an unsettled criterion: it is added to the criterion's reason, nothing else."""
    table = _page_table(conn)
    page_ids = {row.route: pid for pid, row in table.items()}
    approved = decisions.approved_pages(conn, run.run_id) if run.mode is RunMode.VERIFY else set()
    named: dict[int, PageReason] = {}
    targets = {t.target: t.page_id for t in dossier.targets if t.target}
    for route in extra:
        if (page_id := pages.resolve_page(conn, route)) is None:
            raise PlanError(f"no page for {route}; sync the map or fix the route")
        targets[pages.target_path(conn, route)] = page_id
        named[page_id] = PageReason.TARGET if run.mode is RunMode.EXPLORE else PageReason.TICKET
    named |= {t.page_id: PageReason.TARGET for t in dossier.targets}
    ranked = [h.page_id for h in dossier.impact]
    top = max((h.score for h in dossier.impact), default=0.0) or 1.0
    norm = {h.page_id: h.score / top for h in reversed(dossier.impact)}
    acs = dossier.ticket.acs if dossier.ticket else ()
    obligations: list[tuple[ObligationKind, str, str, int | None]] = []
    steps: list[tuple[str, int]] = []
    for target, pid in targets.items():
        if target != table[pid].route:
            if not re.fullmatch(r"/[\w./#?=&-]+", target) or target.startswith("//") or mask(target) != target:
                raise PlanError("Unsafe target path")
            ref = "target:" + target
            steps.append((ref, pid))
            obligations.append((K.IMPACTED_PAGE, ref, f"Check {target}", pid))
    # without --review a criterion whose blocking question nobody answered is not explored: there is nothing
    # settled to check it against. It is recorded UNVERIFIED at once, and the Run goes on to end BLOCKED. The
    # dossier names the questions: a re-plan builds this before it stores the ones its new ticket text raises.
    answered = {d.question for d in decisions.answered_for(conn, ticket_key=run.ticket_key)} if acs else set()
    asked = [] if run.review else [a.question for a in dossier.ambiguities if a.blocking and a.question not in answered]
    unsettled = {
        ac.id: unverified.NOT_SETTLED
        for ac in acs
        if decisions.criterion_question(run.ticket_key or "", ac.id, ac.text)
        in asked  # this text's question: an edit settles it
    }
    prior = {(o.ref, o.text): o for o in coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION, active=True)}
    existing = {(p.step, p.page_id) for p in run_pages.for_run(conn, run.run_id) if p.step}
    screens = []
    required = set(named) | set(ranked)
    pending = conn.execute("SELECT pending FROM investigation WHERE run_id=?", (run.run_id,)).fetchone()
    if pending and pending[0] and not pending[0].startswith("done:"):
        raise PlanError("Finish research before planning")
    for ac in acs:
        key = research.criterion(run.ticket_key, ac.id, ac.text)
        assignments = _concrete(conn, ac, table, research.screens(conn, key))
        unsupported = (
            pending
            and pending[0]
            and (
                not assignments
                or research.facts(conn, key, stale=True)
                or (research.needs_live(conn, key) and not any(k == "rule" for k, _, _ in research.facts(conn, key)))
            )
        )
        problem = unsettled.pop(ac.id, "")
        for route, group, params in assignments or [("", "", "{}")]:
            page_id = page_ids.get(route) if route else _ac_page(conn, ac, table, ranked or list(named))
            ref = f"{ac.id}@{page_id}" if len(assignments) > 1 else ac.id
            if params != "{}" and len(assignments) > 1:
                ref += "-" + research.scope(params)[:12]
            if route:
                screens.append((ref, ac.id, group, params))
            old = prior.get((ref, ac.text))
            if old and not route:
                page_id = old.page_id
            obligations.append((K.ACCEPTANCE_CRITERION, ref, ac.text, page_id))
            if page_id is None:
                unsettled[ref] = problem or "missing source-backed screen assignment"
                continue
            named.setdefault(page_id, PageReason.TICKET)
            if not group:
                required.add(page_id)
            if unsupported:
                unsettled[ref] = problem or "missing source-backed rule or screen"
            elif old and old.page_id == page_id:
                # Later decisions apply on the next Run.
                if (ref, page_id) in existing:
                    steps.append((ref, page_id))
            elif problem:
                its_id = re.compile(rf"(?i)\b{re.sub(r'\W', r'\\W?', ac.id)}\b")
                quoted = next((c for c in dossier.ticket.comments if its_id.search(c)), "") if dossier.ticket else ""
                said = facts.criterion_hint(page_id, ac.text) if not quoted else ""
                quote = f'{unverified.COMMENTED}"{mask(clean(" ".join(quoted.split())))[:COMMENT_CAP]}"'
                unsettled[ref] = problem + (quote if quoted else f"{unverified.HINTED}{said}" * bool(said))
                if quoted or said:
                    steps.append((ref, page_id))
            else:
                steps.append((ref, page_id))
    # Keep approved pages without turning an alternative into a separate requirement.
    if approved:
        required.update(
            o.page_id
            for o in coverage.for_run(conn, run.run_id, kind=K.IMPACTED_PAGE, active=True)
            if o.page_id in approved and o.page_id is not None
        )
    chosen = list(dict.fromkeys([*named, *ranked, *sorted(approved)]))
    if not chosen:
        raise PlanError(f"{run.run_id}: no page to check; name one with --page <route>")
    plan_pages = {
        p: (named.get(p, PageReason.IMPACT), norm.get(p, 0.0) + (1.0 if p in named else 0.0) + table[p].risk)
        for p in chosen
    }
    for p in chosen:
        if p not in required:
            continue
        route = table[p].route
        obligations.append((K.IMPACTED_PAGE, route, f"{route} works as it did before the change", p))
        if run.budget is BudgetMode.DEEP:
            for kind, names in sorted(facts.dark_features(p).items()):
                obligations += [(K.DARK_FEATURE, f"{route} {kind}:{n}", f"{kind} '{n}' on {route}", p) for n in names]
    obligations += [(K.BACKEND_SWEEP, BACKEND_REF, "No backend errors on the Run's traces", None)] * sweep
    backend = facts.sweep_required(run.ticket_key or "") if sweep and run.mode is RunMode.VERIFY else True
    return Plan(
        pages=plan_pages,
        obligations=obligations,
        steps=steps,
        unsettled=unsettled,
        screens=tuple(screens),
        sweep_required=backend,
    )


def _apply(conn: sqlite3.Connection, run_id: str, plan: Plan, *, replan: bool = False) -> list[str]:
    """The plan's pages, steps and obligations; on a re-plan, the refs of the criteria that left the ticket."""
    conn.execute("DELETE FROM screens WHERE run_id=?", (run_id,))
    conn.executemany("INSERT INTO screens VALUES(?,?,?,?,?)", [(run_id, *row) for row in plan.screens])
    if replan:
        obligations.invalidate_changed(conn, run_id)
    conn.execute("UPDATE investigation SET pending=NULL WHERE run_id=?", (run_id,))
    for page_id, (reason, priority) in plan.pages.items():
        run_pages.add(conn, run_id, page_id, reason, priority)
    for ref, page_id in plan.steps:  # each criterion its own step, at its page's (the ticket's) priority
        run_pages.add(
            conn,
            run_id,
            page_id,
            PageReason.TARGET if ref.startswith("target:") else PageReason.TICKET,
            plan.pages[page_id][1],
            step=ref,
        )
    dropped = obligations.planned(conn, run_id, plan.obligations, plan.unsettled, plan.steps, replan=replan)
    if fsm.require(conn, run_id).mode is RunMode.VERIFY:
        decisions.confirm_pages(conn, run_id)
        enabled = any(kind is K.BACKEND_SWEEP for kind, *_ in plan.obligations)
        if enabled or replan:
            decisions.confirm_sweep(conn, run_id, plan.sweep_required, enabled=enabled)
    return dropped


def plan(
    conn: sqlite3.Connection,
    cas: CAS,
    run_id: str,
    facts: CodeFacts,
    *,
    extra_routes: Sequence[str] = (),
    sweep: bool = True,
) -> RunRecord:
    """T3 then the plan Gate in one write: queue the pages, add the obligations, take T4, and T5 when the Gate
    has nothing to decide (6.4)."""
    run = fsm.require(conn, run_id, missing=PlanError)
    p = build(conn, run, hydrator.load(cas, run), facts, extra_routes, sweep)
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
    base_url: str = "",
    sweep: bool = True,
) -> RunRecord:
    """T15 then the plan Gate (as plan does) in one write, after drift: the dossier takes the fresh ticket and its
    ambiguities; an obligation whose text is unchanged keeps its
    state, a changed one reopens, an OPEN criterion that left the ticket is deleted (and logged), the drift
    obligation is VERIFIED, and the new ticket hash is stored. Pre-pass results stay: new pages get checked. A
    reopened criterion's step is re-queued here; with --review the human re-queues it at the close Gate."""
    run = fsm.require(conn, run_id, missing=PlanError)
    if ticket.key != run.ticket_key:
        raise PlanError(f"{run_id} is about {run.ticket_key}, not {ticket.key}")
    dossier = hydrator.discover(conn, run, facts, ticket)
    amb = dossier.ambiguities
    targets = [p.step[7:] for p in run_pages.for_run(conn, run_id) if p.step.startswith("target:")]
    p = build(conn, run, dossier, facts, targets, sweep)
    h = cas.put(encode_json(dossier))
    with db.write(conn):
        hydrator.learn_routes(conn, ticket, base_url, run_id)
        if (
            now := fsm.require(conn, run_id, missing=PlanError).status
        ) not in GATES:  # HYDRATED -> PLANNED is T3, not a re-plan
            raise PlanError(f"{run_id} is {now}; re-plan from a Gate")
        fsm.transition(conn, run_id, RunStatus.PLANNED, actor=ACTOR, payload={"cas": [h]})
        runs.set_fields(conn, run_id, {"dossier_cas": h, "ticket_hash": hydrator.ticket_hash(ticket)})
        hydrator.ask(conn, ticket.key, amb)
        previous = {(o.ref, o.text) for o in coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION, active=True)}
        unchanged = {
            ref for kind, ref, text, _ in p.obligations if kind is K.ACCEPTANCE_CRITERION and (ref, text) in previous
        }
        if sweep:
            obligations.exploration_resumed(conn, run_id)
        run_pages.drop_steps(
            conn, run_id, keep=[step for step in p.steps if step[0] in unchanged or step[0].startswith("target:")]
        )
        for ref in _apply(conn, run_id, p, replan=True):
            events.append(conn, run_id, ACTOR, OBLIGATION_DELETED, {"kind": K.ACCEPTANCE_CRITERION.value, "ref": ref})
        return fsm.advance(conn, run_id)
