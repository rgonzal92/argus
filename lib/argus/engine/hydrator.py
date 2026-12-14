"""T2: read the ticket (acli JSON or pasted text), find its acceptance criteria and ambiguities, and store the
Ticket dossier in the CAS. An EXPLORE Run has no ticket; each of its targets must resolve to a page.
runs.ticket_hash is what drift is checked against (spec 6.7). The code map is asked before the write opens."""

import re
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import NamedTuple

import msgspec

from argus.core.enums import BugStatus, RunMode, RunStatus
from argus.core.fingerprint import content_hash
from argus.core.models import Bug, Decision, JsonValue, PartialHistory, RawTicket, RunRecord, Struct, encode_json
from argus.core.sanitize import est_tokens, fence, for_model
from argus.engine import decisions, fsm, obligations
from argus.engine.ports import CodeFacts
from argus.store import bugs, db, events, pages, research, route_values, runs
from argus.store.cas import CAS

ACTOR = "coordinator"
RENDER_CAP = 800

SEARCH_ALONE, SEARCH_SUPPLEMENT = 10, 3  # code-search pages: without a commit's impact, and added to one
_FENCE_TOKENS = est_tokens(fence("")) + 1
_LIVE_BUGS = (BugStatus.SUSPECTED, BugStatus.CONFIRMED, BugStatus.FILED, BugStatus.REGRESSED)
_CLOSED = (RunStatus.CLOSED, RunStatus.REPORTED, RunStatus.ABORTED)  # QA Status is fixed: drift no longer matters
_AC_DEF = re.compile(
    r"^\s*(?:[-*]\s*)?(?:AC|acceptance\s+criteri(?:on|a))\s*(?:[-#]\s*)?(\d+)\s*[:.)-]\s*(\S.*)$", re.I
)
_AC_HEADING = re.compile(r"^\s*(?:#+\s*)?acceptance\s+criteri(?:a|on)s?\b\W*$", re.I)
_LIST_ITEM = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(\S.*)$")
_UNSETTLED = re.compile(r"\bTB[DC]\b|\?", re.I)
_URL_QUERY = re.compile(r"(?:https?://|\B/)[^\s?]+\?[^\s?]+")  # a '?' in a URL or /path?query settles nothing
_VAGUE = re.compile(
    r"\b(quickly|fast|slow(?:ly)?|appropriate(?:ly)?|properly|correctly|user[- ]friendly|intuitive|reasonabl[ey]"
    r"|as expected|etc|easy|easily|seamless(?:ly)?|nicer?|better|clean(?:ly)?)\b",
    re.I,
)
_ROLE = re.compile(r"\bas an? ([a-z][\w-]*)(?:\s+user)?,?\s+I\b", re.I)
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")
_STOP = frozenset({"the", "and", "for", "with", "that", "this", "when", "then", "should", "page", "user", "from"})
_GIVEN = re.compile(r"\bgiven\s+(.+?)\s*(?=[,;]|\.(?:\s|$)|\b(?:when|then)\b|$)", re.I)
_RESTRICTED = re.compile(  # 'a|an|any <noun> that|which|with|whose|belonging to <clause>', up to the clause's end
    r"\b(?:an?|any)\s+(?:[\w-]+\s+){0,3}?(?:that|which|with|whose|belonging\s+to)\s+.+?"
    r"(?=\s*(?:[,;]|\.(?:\s|$)|$|\b(?:when|then|shows?|displays?|lists|appears?|opens|can|cannot|should|must|will)\b))",
    re.I,
)
_ADF_BLOCKS = frozenset({"paragraph", "heading", "blockquote", "rule", "panel", "mediaSingle"})
_ADF_ATTR = {"inlineCard": "url", "mention": "text", "status": "text", "date": "timestamp"}  # inline nodes: no content


class HydrateError(Exception):
    pass


class AcceptanceCriterion(Struct, frozen=True):
    id: str  # 'AC-<n>'
    text: str


class Ticket(Struct, frozen=True):
    key: str
    summary: str
    description: str = ""
    acs: tuple[AcceptanceCriterion, ...] = ()
    acs_inferred: bool = False  # the ticket states none: the summary stands in as the one criterion
    details: tuple[tuple[str, str], ...] = ()  # (role, text) of the other [jira.fields] roles it has, e.g. 'build'
    comments: tuple[str, ...] = ()  # comment texts: a hint for an unsettled criterion, never part of the ticket hash


class Ambiguity(NamedTuple):
    question: str
    blocking: bool
    assumption: str | None


class PageRef(Struct, frozen=True):
    page_id: int
    route: str
    score: float = 0.0
    target: str = ""


class Dossier(Struct, frozen=True):
    run_id: str
    mode: RunMode
    ticket: Ticket | None = None
    targets: tuple[PageRef, ...] = ()
    research_notes: tuple[str, ...] = ()
    missing_history: bool = False
    history_note: str = ""
    touched_files: tuple[str, ...] = ()
    impact: tuple[PageRef, ...] = ()  # best first: the commits' impact, then what the code search adds
    known_bugs: tuple[Bug, ...] = ()
    decisions: tuple[Decision, ...] = ()  # answered ones
    ambiguities: tuple[Ambiguity, ...] = ()


def _norm(text: str) -> str:
    return " ".join(text.split())


def flatten_adf(node: JsonValue) -> str:
    """Atlassian Document Format to plain text: one line per block, '- ' before each list or checklist item ('1. '
    in an ordered list), ' | ' between table cells, code fenced; a card is its URL, a status '[TEXT]', a date ISO."""
    if isinstance(node, str | list):
        return node if isinstance(node, str) else "".join(flatten_adf(n) for n in node)
    if not isinstance(node, dict):
        return ""
    kind, content = node.get("type"), node.get("content", [])
    if kind in ("text", "hardBreak"):
        return str(node.get("text", "")) if kind == "text" else "\n"
    if isinstance(kind, str) and kind in _ADF_ATTR:
        attrs = node.get("attrs")
        value = str(attrs.get(_ADF_ATTR[kind]) or "") if isinstance(attrs, dict) else ""
        if kind == "date" and value.isdigit():  # epoch milliseconds; a date out of range stays as written
            try:
                return datetime.fromtimestamp(int(value) / 1000, UTC).date().isoformat()
            except (ValueError, OverflowError, OSError):
                return value
        return f"[{value}]" if kind == "status" and value else value
    if kind == "orderedList" and isinstance(content, list):
        return "".join(f"{i}. {flatten_adf(c)[2:]}" for i, c in enumerate(content, 1))
    if kind == "tableRow" and isinstance(content, list):
        return " | ".join(" ".join(flatten_adf(c).split()) for c in content) + "\n"
    inner = flatten_adf(content)
    if kind in ("listItem", "taskItem"):
        return "- " + inner.strip() + "\n"
    if kind == "codeBlock":
        return f"```\n{inner.strip(chr(10))}\n```\n" if inner.strip() else ""
    return inner.rstrip("\n") + "\n" if kind in _ADF_BLOCKS else inner


def _found(text: str) -> list[tuple[int, str]]:
    """(number or 0, text) of each criterion: the lines that define one ('AC1: ...', '- AC 2) ...'); failing
    those, the list under an 'Acceptance criteria' heading."""
    lines = text.splitlines()
    found = [(int(m[1]), _norm(m[2])) for line in lines if (m := _AC_DEF.match(line))]
    start = next((i for i, line in enumerate(lines) if _AC_HEADING.match(line)), None)
    for line in lines[start + 1 :] if start is not None and not found else []:
        if m := _LIST_ITEM.match(line):
            found.append((0, _norm(m[1])))
        elif line.strip() or found:
            break
    return found


def _numbered(found: Sequence[tuple[int, str]]) -> tuple[AcceptanceCriterion, ...]:
    """A number already taken (or none) gets the next free one."""
    taken = []
    used: set[int] = set()
    free = 1
    for n, _ in found:
        while free in used:
            free += 1
        chosen = n if n >= 1 and n not in used else free
        used.add(chosen)
        taken.append(chosen)
    return tuple(AcceptanceCriterion(id=f"AC-{n}", text=body) for n, (_, body) in zip(taken, found, strict=True))


def field_text(value: JsonValue) -> str:
    """A Jira field's value as text: ADF flattened, an option, version or user by its value or name, a list
    joined with ', '; nothing for an empty or unknown shape."""
    if isinstance(value, list):
        return ", ".join(t for v in value if (t := field_text(v)))
    if isinstance(value, dict):
        if value.get("type") == "doc":
            return flatten_adf(value).strip()
        return next((str(value[k]).strip() for k in ("value", "name", "displayName") if value.get(k)), "")
    return "" if value is None or isinstance(value, bool) else str(value).strip()


def _field_criteria(text: str) -> list[tuple[int, str]]:
    """The criteria of a field that holds only criteria: its definitions or heading list, else each list item or
    non-blank line."""
    lines = [line for line in text.splitlines() if line.strip() and not _AC_HEADING.match(line)]
    return _found(text) or [(0, _norm(m[1] if (m := _LIST_ITEM.match(line)) else line)) for line in lines]


def _ticket(
    key: str, summary: str, description: str, criteria: str = "", details: tuple[tuple[str, str], ...] = ()
) -> Ticket:
    """Criteria from the mapped field first, then the description's less those the field already states (case
    aside). Without a criteria field, exactly the description's, as before [jira.fields]."""
    summary, description = _norm(summary), description.strip()
    if not key or not summary:
        raise HydrateError("a ticket needs a key and a summary")
    first = _field_criteria(criteria)
    stated = {body.casefold() for _, body in first}
    if acs := _numbered([*first, *(c for c in _found(description) if c[1].casefold() not in stated)]):
        return Ticket(key=key, summary=summary, description=description, acs=acs, details=details)
    only = (AcceptanceCriterion(id=f"AC-{len(acs) + 1}", text=summary),)
    return Ticket(key=key, summary=summary, description=description, acs=only, acs_inferred=True, details=details)


def ticket_from_json(raw: JsonValue | RawTicket, fields: Mapping[str, str] | None = None) -> Ticket:
    """A ticket from the issue JSON `acli jira workitem view` prints (or a `RawTicket` carrying `[jira.fields]`).
    An error body is refused. `fields` is [jira.fields] (role -> field id): the acceptance_criteria field's criteria
    join the description's, and the other mapped roles are kept as the ticket's details. The `comment` field's
    bodies (Jira's `{"comments": [{"body": ...}]}`) become the ticket's comments; any other shape gives none."""
    if isinstance(raw, RawTicket):
        fields = raw.fields if fields is None else fields
        raw = raw.raw
    got = raw.get("fields") if isinstance(raw, dict) else None
    if not isinstance(raw, dict) or not isinstance(got, dict) or not isinstance(raw.get("key"), str):
        raise HydrateError("not a Jira issue: expected a key and fields")
    summary, text = got.get("summary"), {r: field_text(got.get(f)) for r, f in (fields or {}).items()}
    criteria, description = text.pop("acceptance_criteria", ""), flatten_adf(got.get("description"))
    details = tuple((r, t) for r, t in text.items() if t)
    ticket = _ticket(raw["key"], summary if isinstance(summary, str) else "", description, criteria, details)
    said = got.get("comment")
    rows = said.get("comments") if isinstance(said, dict) else None
    bodies = [r.get("body") for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    return msgspec.structs.replace(ticket, comments=tuple(t for b in bodies if (t := field_text(b))))


def ticket_from_paste(text: str, key: str) -> Ticket:
    """A pasted ticket: its first non-blank line is the summary, the rest the description."""
    lines = text.strip().splitlines()
    return _ticket(key, lines[0] if lines else "", "\n".join(lines[1:]))


def preconditions(ac_text: str) -> list[str]:
    """What must hold before a criterion can be checked, as its text states it: a 'Given ...' clause, and each noun
    phrase with a restricting clause ('a unit with status Fault'). A heuristic: empty when none is stated, and the
    brief always carries the whole criterion as the goal."""
    given = [(m.start(1), m.end(1), m[1]) for m in _GIVEN.finditer(ac_text)]
    nouns = [(m.start(), m.end(), m[0]) for m in _RESTRICTED.finditer(ac_text)]
    nouns = [n for n in nouns if not any(a <= n[0] < b for a, b, _ in given)]
    return list(dict.fromkeys(t.strip() for _, _, t in given + nouns))


def ticket_hash(ticket: Ticket) -> str:
    """BLAKE3 of the summary, description, criteria and details with whitespace collapsed (no details: the hash
    a ticket had before [jira.fields] existed)."""
    parts = [ticket.summary, ticket.description, *(f"{a.id} {a.text}" for a in ticket.acs)]
    parts += [f"{role} {text}" for role, text in ticket.details]
    return content_hash("\n".join(_norm(p) for p in parts).encode())


def ambiguities(ticket: Ticket) -> list[Ambiguity]:
    """TBD or a question mark in a criterion blocks; a vague word or a role in the Ticket does not, and comes
    with the assumption the Run makes meanwhile."""
    k = ticket.key
    none = Ambiguity(f"{k} states no acceptance criteria", False, f"The summary is the criterion: {ticket.summary}")
    out = [none] if ticket.acs_inferred else []
    as_whom = "Checked with one signed-in account. Access for other accounts was not tested."
    for ac in ticket.acs:
        if _UNSETTLED.search(_URL_QUERY.sub("", ac.text)):
            out.append(Ambiguity(decisions.criterion_question(k, ac.id, ac.text), True, None))
        elif m := _VAGUE.search(ac.text):
            q = f"{k} {ac.id} says '{m[1]}', which is vague: {ac.text}"
            out.append(Ambiguity(q, False, f"'{m[1]}' means no worse than the page behaves today"))
        roles = sorted({r.lower() for r in _ROLE.findall(ac.text)})
        out += [
            Ambiguity(f"{k} {ac.id} names the role '{r}'. Its permissions are not confirmed", False, as_whom)
            for r in roles
        ]
    return out


def ask(conn: sqlite3.Connection, ticket_key: str | None, amb: Sequence[Ambiguity]) -> None:
    """Record the ambiguities as the ticket's open questions, inside the caller's write."""
    for a in amb:
        decisions.ask_ticket(conn, ticket_key, a.question, assumption=a.assumption, blocking=a.blocking)


def _targets(conn: sqlite3.Connection, run_id: str) -> tuple[PageRef, ...]:
    started = events.of_type(conn, fsm.STARTED_EVENT, run_id=run_id)  # its targets: an EXPLORE Run's routes
    raw = started[-1].payload.get("targets") if started else None
    if not isinstance(raw, list) or not raw:
        raise HydrateError(f"{run_id}: an EXPLORE run needs target pages (run.started names none)")
    ids = {t: pages.resolve_page(conn, t) for t in map(str, raw)}
    if missing := [t for t, p in ids.items() if p is None]:
        raise HydrateError(f"{run_id}: no page for target(s) {', '.join(missing)}; sync the map or fix the route")
    return tuple(
        dict.fromkeys(
            PageRef(page_id=p, route=pages.route(conn, p) or "", target=pages.target_path(conn, t))
            for t, p in ids.items()
            if p is not None
        )
    )


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _STOP


def _answered(conn: sqlite3.Connection, run: RunRecord, t: Ticket | None, ids: Collection[int]) -> list[Decision]:
    """Answered Decisions about the ticket or its pages, or sharing three words with the ticket's text; never another
    Run's own question (an env failure, a Build change, an unplaced bug), whose answer held for that Run only."""
    words = _words(" ".join([t.summary, *(a.text for a in t.acs)])) if t else set()
    found = decisions.answered_for(conn, tenant=run.tenant)
    return [
        d for d in found if (t and d.ticket_key == t.key) or d.page_id in ids or len(words & _words(d.question)) > 2
    ]


def _impact(facts: CodeFacts, ticket: Ticket, touched: Sequence[str]) -> list[PageRef]:
    """The pages the ticket's commits reach, then the code search over its summary and criteria: alone when the
    commits reach none, else up to SEARCH_SUPPLEMENT more pages scaled to score no higher than the weakest one."""
    refs = [PageRef(page_id=h.page_id, route=h.route, score=h.score) for h in facts.impact_of_files(touched)]
    text, seen = " ".join([ticket.summary, *(a.text for a in ticket.acs)]), {r.page_id for r in refs}
    found = [
        h for h in facts.search_code(text, limit=SEARCH_SUPPLEMENT if refs else SEARCH_ALONE) if h.page_id not in seen
    ]
    top = max((h.score for h in found), default=0.0) or 1.0
    scale = min(1.0, min(r.score for r in refs) / top) if refs else 1.0
    return refs + [PageRef(page_id=h.page_id, route=h.route, score=round(h.score * scale, 4)) for h in found]


def discover(conn: sqlite3.Connection, run: RunRecord, facts: CodeFacts, ticket: Ticket | None) -> Dossier:
    targets: tuple[PageRef, ...] = ()
    run_id = run.run_id
    files: set[str] | None = set()
    if run.mode is RunMode.VERIFY:
        if ticket is None or ticket.key != run.ticket_key:
            raise HydrateError(f"{run_id} needs ticket {run.ticket_key}, read through acli or pasted")
        files = facts.touched_files(ticket.key)
        touched = tuple(sorted(files or ()))
        impact, amb = tuple(_impact(facts, ticket, touched)), tuple(ambiguities(ticket))
    else:
        targets, touched, amb, ticket = _targets(conn, run_id), (), (), None
        hits = facts.impact_of_pages([t.page_id for t in targets])
        impact = tuple(PageRef(page_id=h.page_id, route=h.route, score=h.score) for h in hits)
    page_ids = {p.page_id for p in (*targets, *impact)}
    known = tuple(bugs.for_pages(conn, page_ids, statuses=_LIVE_BUGS)[:20])
    d = Dossier(run_id=run_id, mode=run.mode, ticket=ticket, targets=targets, touched_files=touched, impact=impact)
    return msgspec.structs.replace(
        d,
        missing_history=files is None or isinstance(files, PartialHistory),
        history_note=pages.map_coverage(conn, files) if ticket and files is not None else "",
        research_notes=(
            *research.notes(conn, ""),
            *(
                f"{a.id} {n}"
                for a in (ticket.acs if ticket else ())
                for n in research.notes(conn, research.criterion(run.ticket_key, a.id, a.text))
            ),
        ),
        known_bugs=known,
        decisions=tuple(_answered(conn, run, ticket, page_ids)),
        ambiguities=amb,
    )


def learn_routes(conn: sqlite3.Connection, ticket: Ticket | None, base_url: str, run_id: str | None = None) -> None:
    """Route values from the URLs on base_url's origin and the paths the ticket names (store/route_values)."""
    if ticket is not None and base_url:
        text = "\n".join(
            [ticket.summary, ticket.description, *(a.text for a in ticket.acs), *(t for _, t in ticket.details)]
        )
        route_values.learn_text(conn, text, base_url, detail=f"named in {ticket.key}", run_id=run_id)


def hydrate(
    conn: sqlite3.Connection, cas: CAS, run_id: str, *, facts: CodeFacts, ticket: Ticket | None, base_url: str = ""
) -> RunRecord:
    """T2. Builds the dossier, stores it, sets dossier_cas and ticket_hash, asks the ticket's ambiguities and
    moves the Run to HYDRATED, all in one write. Raises HydrateError (nothing written) or an FsmError."""
    run = runs.get(conn, run_id)
    if run is None:
        raise HydrateError(f"no run {run_id}")
    d = discover(conn, run, facts, ticket)
    ticket, amb = d.ticket, d.ambiguities
    h = cas.put(encode_json(d))
    with db.write(conn):
        learn_routes(conn, ticket, base_url, run_id)
        runs.set_fields(conn, run_id, {"dossier_cas": h, "ticket_hash": ticket_hash(ticket) if ticket else None})
        ask(conn, run.ticket_key, amb)
        return fsm.transition(conn, run_id, RunStatus.HYDRATED, actor=ACTOR, payload={"cas": [h]})


def load(cas: CAS, run: RunRecord) -> Dossier:
    if run.dossier_cas is None:
        raise HydrateError(f"{run.run_id} has no dossier; run plan hydrate first")
    return msgspec.json.decode(cas.get(run.dossier_cas), type=Dossier)


def render(dossier: Dossier) -> str:
    """The dossier as fenced evidence for a model, at most RENDER_CAP tokens, most important lines first."""
    t, d = dossier.ticket, dossier
    lines = [f"Ticket {t.key}: {t.summary}", "Acceptance criteria:"] if t else []
    if d.history_note or d.missing_history:
        lines.insert(0, d.history_note or "Git history unavailable. Impact based on code search only.")
    lines += [f"  {a.id}: {a.text}" for a in t.acs] if t else []
    lines.extend(dossier.research_notes)
    lines += [f"Targets: {', '.join(p.target or p.route for p in d.targets)}"] if d.targets else []
    lines += [
        f"{'Blocking' if a.blocking else 'Assumed'}: {a.question} -> {a.assumption or 'ask'}" for a in d.ambiguities
    ]
    lines += [f"Decision: {x.question} -> {x.answer}" for x in d.decisions]
    lines += [f"Known bug {b.bug_id} [{b.status}] {b.title}" for b in d.known_bugs]
    lines += [f"Impacted pages: {', '.join(f'{p.route} ({p.score:g})' for p in d.impact)}"] if d.impact else []
    lines += [f"Touched files ({len(d.touched_files)}): {', '.join(d.touched_files)}"] if d.touched_files else []
    for role, text in t.details if t else ():
        label, body = role.replace("_", " ").capitalize(), text[:1000].splitlines()
        lines += [f"{label}: {body[0]}"] if len(body) == 1 else [f"{label}:", *(f"  {b}" for b in body)]
    lines += ["Description:", *t.description[:1500].splitlines()] if t and t.description else []
    return for_model("\n".join(line[:240] for line in lines), RENDER_CAP - _FENCE_TOKENS)


def check_drift(conn: sqlite3.Connection, cas: CAS, run_id: str, ticket: Ticket) -> str:
    """'' when a fresh read of the ticket matches runs.ticket_hash, or the Run is CLOSED, REPORTED or ABORTED. Else
    a 'drift' obligation is recorded (once per changed text) and the answer says what changed: 'criteria' leaves it
    OPEN, so the Run waits at its next Gate; 'text' (the criteria are unchanged) resolves it VERIFIED at once, a note
    that holds no Gate. A dossier that cannot be read counts as 'criteria'. Joins the caller's write if one is open.
    Never transitions."""
    run = runs.get(conn, run_id)
    if run is None:
        raise HydrateError(f"no run {run_id}")
    if run.status in _CLOSED or run.ticket_hash in (None, now := ticket_hash(ticket)):
        return ""
    try:
        before = load(cas, run).ticket
    except (HydrateError, OSError, ValueError):  # ValueError: a corrupt blob or a dossier that does not decode
        before = None
    what = "text" if before is not None and before.acs == ticket.acs else "criteria"
    text = f"{ticket.key} changed since planned ({now[:12]})" + ("; its criteria did not" if what == "text" else "")
    with nullcontext(conn) if conn.in_transaction else db.write(conn):
        obligations.ticket_drifted(conn, run_id, text, criteria=what == "criteria")
    return what


def ticket_with_notices(reply: RawTicket) -> tuple[Ticket, list[str]]:
    ticket = ticket_from_json(reply)
    notices: list[str] = []
    fields = reply.raw.get("fields") if isinstance(reply.raw, dict) else None
    if isinstance(fields, dict):
        if any(k not in fields for k in ("summary", "description", *reply.fields.values())):
            notices.append("Jira omitted requested ticket fields. Check the field mapping.")
        comment = fields.get("comment")
        rows = comment.get("comments") if isinstance(comment, dict) else None
        if (
            not isinstance(rows, list)
            or len(rows) != len(ticket.comments)
            or (isinstance(comment, dict) and isinstance(total := comment.get("total"), int) and total > len(rows))
        ):
            notices.append("Jira comments may be incomplete. Check the ticket before relying on hints.")
    return ticket, notices


DRIFT_CHECKED = "drift.checked"


def check_drift_for(
    conn: sqlite3.Connection, cas: CAS, run: RunRecord, fetch_ticket: Callable[[str], Ticket], *, once: bool = False
) -> tuple[str, str]:
    if once and events.of_type(conn, DRIFT_CHECKED, run_id=run.run_id):
        return "", ""
    kind = error = ""
    if run.ticket_key and run.ticket_hash and run.status not in _CLOSED:
        try:
            ticket = fetch_ticket(run.ticket_key)
        except HydrateError as e:
            error = f"drift not checked: {e}"
        else:
            kind = check_drift(conn, cas, run.run_id, ticket)
    if once:
        with db.write(conn):
            events.append(conn, run.run_id, fsm.COORDINATOR, DRIFT_CHECKED, {})
    return kind, error
