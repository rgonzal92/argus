"""`map explain`'s text (docs/EXPLAIN_SKILL_SPEC.md): the packet as compact sections with file:line anchors, in at
most 1,000 estimated tokens. Warnings come first. The body (ticket and Jira text, test titles, bug and signal text,
code names) is scrubbed and fenced as untrusted evidence; each section shows a few rows and says `+N more`, fewer
while the whole is over the cap. The last line parks a question for the developers. The fence's nonce is the
packet's hash, so the same packet prints the same text, through the daemon or without it."""

from pathlib import Path

import msgspec

from argus.codemap.explain import GROUP_OF, GROUPS, ExplainPacket, Node, PageInfo
from argus.core.fingerprint import content_hash
from argus.core.models import Locator
from argus.core.sanitize import cap, clean, est_tokens, fence, mask

MAX_TOKENS = 1_000
LINE = 160  # characters of one row
PART = 72  # characters of a question, an answer or a signal key within a row
TEXT = 600  # characters of the ticket's description at full size
ROWS = {  # rows of each section at full size
    "files": 5,
    "pages": 3,
    "nav_steps": 8,
    "locators": 5,
    "chain": 4,  # per group
    "constraints": 8,
    "dark": 5,
    "tests": 5,
    "bugs": 5,
    "signals": 4,
    "settled": 4,
    "open_questions": 4,
    "jira": 5,
}
SCALES = (1.0, 0.6, 0.4, 0.2, 0.0)  # tried in turn until the text fits; 0 leaves one row per section
FENCE_TOKENS = 30  # the two fence tags


def _one(text: str, most: int = LINE) -> str:
    """One scrubbed line of at most `most` characters: line breaks become spaces."""
    flat = " ".join(s.strip() for s in mask(clean(text)).splitlines() if s.strip())
    return flat if len(flat) <= most else flat[: most - 3] + "..."


def _anchor(n: Node) -> str:
    return f"{n.repo}:{n.rel_path}:{n.line}"


def _page(p: PageInfo) -> str:
    parts = [f"section {p.section_path} of {p.host_route}"] if p.section_path else []
    parts += [f"frame {p.frame_chain}"] if p.frame_chain else []
    parts += [f"risk {p.risk:.3f}", *([f"build {p.last_build}"] if p.last_build else [])]
    return f"{p.route}  {', '.join(parts)}"


def _locator(loc: Locator, regressed: bool) -> str:
    parts = (("test_id", loc.test_id), ("role", loc.aria_role), ("name", loc.aria_name), ("css", loc.stable_selector))
    anchors = " ".join(f"{k}={v!r}" for k, v in parts if v)
    return f"{loc.intent}: {anchors}" + (" [a11y regressed]" if regressed else "")


def _rows(title: str, rows: list[str], most: int, more: int = 0) -> list[str]:
    """A heading and up to `most` rows; `more` rows were already left out at gather time."""
    if not rows:
        return []
    left = len(rows) - min(most, len(rows)) + more
    return [f"{title}:", *(f"  {_one(r)}" for r in rows[:most]), *([f"  +{left} more"] if left else [])]


def _chain(p: ExplainPacket, most: int) -> list[str]:
    out = []
    for g, group in enumerate(GROUPS):
        nodes = [n for n in p.chain if GROUP_OF[n.kind] == g]
        left = len(nodes) - min(most, len(nodes)) + p.dropped.get(f"chain:{group}", 0)
        out += [f"{n.kind} {n.name}  {_anchor(n)}" for n in nodes[:most]] + ([f"+{left} more {group}"] if left else [])
    return out


def _roots(p: ExplainPacket, base: Path | None) -> list[str]:
    """Where each repo of an anchor is: relative to the workspace when it is inside it."""
    rel = {k: Path(v).relative_to(base) if base and Path(v).is_relative_to(base) else v for k, v in p.roots.items()}
    return [f"repo roots: {', '.join(f'{k}={v}' for k, v in rel.items())}"] if rel else []


def _body(p: ExplainPacket, scale: float, base: Path | None = None) -> list[str]:
    n = {k: max(1, round(v * scale)) for k, v in ROWS.items()}
    d = p.dropped.get
    out = []
    if p.summary or p.description:
        out += ["ticket:", f"  summary: {_one(p.summary)}"]
        out += [f"  description: {_one(p.description, max(LINE, int(TEXT * scale)))}"] if p.description else []
    out += _rows("changed files", p.files, n["files"], d("files", 0))
    out += _rows("pages", [_page(x) for x in p.pages], n["pages"], d("pages", 0))
    steps = [f"{i}. {s}" for i, s in enumerate(p.nav_steps, 1)]
    out += _rows(f"how to get there (verified macro {p.macro})", steps, n["nav_steps"], d("nav_steps", 0))
    out += _rows("locators (key intents)", [_locator(*x) for x in p.locators], n["locators"], d("locators", 0))
    out += _roots(p, base)
    chain = _chain(p, n["chain"])
    out += _rows("code chain (component > store > operation/api > handler/service > validator)", chain, len(chain))
    rules = [
        f"{c.node.name}{'.' + c.field if c.field else ''} {c.rule}{' ' + c.value if c.value else ''}  {_anchor(c.node)}"
        for c in p.constraints
    ]
    out += _rows("constraints", rules, n["constraints"], d("constraints", 0))
    out += _rows("dark features", [f"{x.kind} {x.name}  {_anchor(x)}" for x in p.dark], n["dark"], d("dark", 0))
    tests = [f"{t.title}  {t.repo}:{t.rel_path}:{t.line}" for t in p.tests]
    out += _rows("e2e tests", tests, n["tests"], d("tests", 0))
    found = [f"{b.bug_id} {b.status} {b.severity} {b.route}: {b.title}" for b in p.bugs]
    out += _rows("Bugs (confirmed/filed/regressed)", found, n["bugs"], d("bugs", 0))
    sigs = [f"{s.status} {s.kind} {_one(s.sig_key, PART)} (seen in {s.seen_runs} runs, {s.route})" for s in p.signals]
    out += _rows("Ambient staging signals (not feature bugs)", sigs, n["signals"], d("signals", 0))
    settled = [f"#{x.decision_id} {_one(x.question, PART)} -> {_one(x.answer or '', PART)}" for x in p.settled]
    out += _rows("Settled decisions", settled, n["settled"], d("settled", 0))
    asked = [
        f"#{x.decision_id} {_one(x.question, PART)}"
        + (f" (assumed: {_one(x.assumption, PART)})" if x.assumption else "")
        for x in p.open_questions
    ]
    out += _rows("Open parked questions", asked, n["open_questions"], d("open_questions", 0))
    return out + _rows("Jira history", [f"{k} [{s}] {t}" for k, t, s in p.jira], n["jira"], d("jira", 0))


def _hint(p: ExplainPacket) -> str:
    ticket = f" --ticket {p.target}" if p.mode == "ticket" else ""
    page = " --page '{}'".format(p.pages[0].route.replace("'", "'\\''")) if p.pages else ""
    return f'next: argus run plan --ask "<question>"{ticket}{page}'


def _join(head: list[str], body: list[str], tail: str, nonce: str) -> str:
    return "\n".join([*head, *([fence("\n".join(body), nonce)] if body else []), tail]) + "\n"


def render(p: ExplainPacket, base: Path | None = None) -> str:
    """The packet as text of at most MAX_TOKENS estimated tokens (module docstring); `base`, the workspace folder,
    shortens the repo roots."""
    nonce = content_hash(msgspec.json.encode(p))[:12]
    head = [f"[WARN] {_one(w)}" for w in p.warnings] + [f"explain {_one(p.target)} ({p.mode})"]
    tail = _hint(p)
    for scale in SCALES:
        text = _join(head, _body(p, scale, base), tail, nonce)
        if est_tokens(text) <= MAX_TOKENS:
            return text
    room = MAX_TOKENS - est_tokens("\n".join([*head, tail])) - FENCE_TOKENS
    return _join(head, cap("\n".join(_body(p, 0.0, base)), room).splitlines(), tail, nonce)
