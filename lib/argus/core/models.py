"""Structs that cross layer boundaries."""

import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal

import msgspec

from argus.core.enums import (
    BudgetMode,
    BugStatus,
    DraftAction,
    DraftStatus,
    FixtureStatus,
    MacroOp,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PageReason,
    PrepassResult,
    QAStatus,
    ResolvedBy,
    RunMode,
    RunStatus,
    Severity,
    SignalKind,
    TokenKind,
)
from argus.core.fingerprint import content_hash, scope
from argus.core.sanitize import MASK, mask

# msgspec cannot decode recursive aliases, so nesting below the first level is Any.
JsonValue = str | int | float | bool | None | list[Any] | dict[str, Any]
encode_json = msgspec.json.Encoder().encode
decode_json_object = msgspec.json.Decoder(dict[str, JsonValue]).decode


class Struct(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    pass


class PartialHistory(set[str]):
    """A match is evidence. A miss in an unreadable repository is inconclusive."""

    def __init__(self, files: Iterable[str] | None, unavailable: tuple[str, ...]) -> None:
        super().__init__(files or ())
        self.failed = files is None
        self.unavailable = unavailable

    def warning(self) -> str:
        status = "Git history unavailable" if self.failed else "Partial Git history"
        return status + ". Unavailable repositories: " + ", ".join(self.unavailable)


class Event(Struct, frozen=True):
    seq: int
    run_id: str
    actor: str
    event_type: str
    payload: dict[str, JsonValue]
    ts_ms: int
    page_id: int | None = None
    trace_id: str | None = None


class TokenTotals(Struct, frozen=True):
    kind: TokenKind
    entries: int
    est_tokens: int


class BugObservation(Struct, frozen=True):
    """What a monitor or explorer saw, before it is matched to a known bug."""

    title: str
    symptom: str
    severity: Severity
    route_pattern: str = ""
    http_status: int | None = None
    error_class: str | None = None
    top_frame: str | None = None
    endpoint: str | None = None


class BugHit(Struct, frozen=True):
    bug_id: str
    title: str
    status: BugStatus
    score: float
    tier: int  # 1 exact fingerprint, 2 full-text fusion, 3 after the MinHash rerank


FRAME_SEP = " >>> "  # joins the iframe selectors of a frame_chain, outermost first


class Locator(Struct, frozen=True):
    page_id: int
    intent: str
    frame_chain: str = ""
    test_id: str | None = None
    aria_role: str | None = None
    aria_name: str | None = None
    stable_selector: str | None = None
    component_ref: str | None = None


class MacroStep(Struct, frozen=True):
    op: MacroOp
    target: str = ""  # an intent, or a route for goto
    value: str = ""  # never a secret


class NavMacro(Struct, frozen=True):
    name: str
    target_page_id: int
    steps: tuple[MacroStep, ...]
    writes: bool = False
    assert_text: str | None = None


class Fixture(Struct, frozen=True):
    run_id: str
    kind: str
    remote_id: str
    teardown_op: str
    teardown_args: dict[str, JsonValue]
    tenant: str | None = None
    fixture_id: int = 0
    status: FixtureStatus = FixtureStatus.LIVE


class ApprovalToken(Struct, frozen=True):
    token_id: str
    draft_id: str
    action: DraftAction
    target_key: str
    payload_sha256: str
    expires_ms: int


Viewport = Literal["1440x900", "390x844"]


class ApiCall(Struct, frozen=True):
    """A request shape seen on a page; scrubbed of credentials. `sensitive` ones can supply write probes."""

    page_id: int
    method: str
    path_pattern: str
    is_write: bool
    operation: str = ""  # GraphQL operation name
    sensitive: bool = False
    request_cas: str | None = None
    last_status: int | None = None
    last_build: str | None = None
    last_seen_ms: int = 0  # 0: now, when upserted
    call_id: int = 0


class MonitorHit(Struct, frozen=True):
    """One passive monitor or audit hit. `sig_key` is what makes two hits the same Signal."""

    kind: SignalKind
    sig_key: str
    message: str  # masked, one line
    url: str
    ts_ms: int
    frame_url: str = ""  # set when the hit came from an iframe
    evidence_cas: tuple[str, ...] = ()  # recorder flush, screenshot


class ProbeResult(Struct, frozen=True):
    probe: str
    ran: bool
    reason: str = ""  # why it did not run, or a one-line summary
    findings: tuple[BugObservation, ...] = ()
    created_ids: tuple[str, ...] = ()  # remote ids of records it created; each one is in fixtures_ledger


class Draft(Struct, frozen=True):
    """A staged Jira write (spec section 7). `payload_sha256` is what an approval token must carry."""

    draft_id: str
    action: DraftAction
    target_key: str  # project key for create_bug, ticket key for comment
    payload: dict[str, JsonValue]
    payload_sha256: str
    created_ms: int
    status: DraftStatus = DraftStatus.STAGED
    run_id: str | None = None
    bug_id: str | None = None
    result_key: str | None = None
    published_ms: int | None = None


class RunRecord(Struct, frozen=True):
    """A row of `runs`; the integer rowid is left out."""

    run_id: str
    mode: RunMode
    status: RunStatus
    budget: BudgetMode
    review: bool
    created_ms: int
    updated_ms: int
    ticket_key: str | None = None
    ticket_hash: str | None = None
    tenant: str | None = None
    build: str | None = None
    qa_status: QAStatus | None = None
    dossier_cas: str | None = None
    abort_reason: str | None = None
    prepass_started_ms: int | None = None
    historical: bool = False
    closed_ms: int | None = None


class RunPage(Struct, frozen=True):
    """A row of `run_pages`, plus the page's route pattern."""

    run_id: str
    page_id: int
    route: str
    reason: PageReason
    priority: float
    status: PageQueueStatus
    step: str = ""  # '' a page step; else the acceptance criterion (AC id) this step checks
    attempts: int = 0
    abandonments: int = 0
    prepass: PrepassResult | None = None
    lease_id: str | None = None
    lease_expires_ms: int | None = None
    result_cas: str | None = None


class Obligation(Struct, frozen=True):
    """A row of `coverage_obligations`."""

    obligation_id: int
    run_id: str
    kind: ObligationKind
    ref: str
    text: str
    status: ObligationStatus
    updated_ms: int
    page_id: int | None = None
    resolved_by: ResolvedBy | None = None
    bug_id: str | None = None
    evidence_cas: str | None = None
    waiver_reason: str | None = None  # why it is UNVERIFIED, WAIVED or N/A
    sweep_reason: str | None = None  # why this Run requires a backend log check
    archived: bool = False
    hint: str | None = None  # on a criterion the ticket left unsettled: what it is explored against (GLOSSARY: Hint)


class Decision(Struct, frozen=True):
    """A row of `decisions`. No answer yet: an open ambiguity. Run-scoped rows carry `run_id` and `gate`."""

    decision_id: int
    question: str
    blocking: bool
    asked_ms: int
    page_id: int | None = None
    ticket_key: str | None = None
    tenant: str | None = None
    assumption: str | None = None
    answer: str | None = None
    answered_ms: int | None = None
    run_id: str | None = None
    gate: Literal["plan", "close"] | None = None
    bug_id: str | None = None


class Bug(Struct, frozen=True):
    """A row of `bugs`, without the rowid and the MinHash signature."""

    bug_id: str
    fingerprint: str
    page_id: int
    title: str
    symptom: str
    severity: Severity
    status: BugStatus
    strikes: int
    first_seen_ms: int
    last_seen_ms: int
    http_status: int | None = None
    error_class: str | None = None
    top_frame: str | None = None
    endpoint: str | None = None
    jira_key: str | None = None
    first_build: str | None = None
    last_build: str | None = None
    fixed_build: str | None = None
    regressed_count: int = 0


class Sighting(Struct, frozen=True):
    """A row of `bug_sightings`, plus the bug's current status."""

    bug_id: str
    run_id: str
    strike: int
    own_change: bool
    bug_status: BugStatus
    ts_ms: int
    build: str | None = None
    tenant: str | None = None
    trace_id: str | None = None
    evidence_cas: str | None = None


class GrafanaSource(Struct, frozen=True, kw_only=True):
    """A Loki or Tempo datasource stored from the Grafana MCP server's datasource list."""

    kind: str  # 'loki' or 'tempo'
    datasource_uid: str
    label_keys: tuple[str, ...] = ()
    service_label: str  # the label that carries the service name
    cached_ms: int = 0


class DoctorCheck(Struct, frozen=True):
    """One `admin doctor` check outcome."""

    name: str
    status: Literal["PASS", "WARN", "FAIL"]
    detail: str


class TicketSummary(Struct, frozen=True):
    """One Jira ticket returned by a read-only search."""

    key: str
    summary: str
    status: str
    done: bool = False  # its status category is Done


class RawTicket(Struct, frozen=True):
    """A Jira ticket JSON reply paired with the [jira.fields] map used to fetch it."""

    raw: JsonValue
    fields: dict[str, str] = {}


BROWSER_STEP = "browser.step"  # one browser command an explorer ran; bug reverify replays them
BROWSER_EVIDENCE = "browser.evidence"  # {lease_id, cas}: what an explorer captured, so gc keeps it with the Run
EXPECT_OP = "expect"  # a browser.step whose value is text that showed a bug: bug reverify waits for it
NET_TRACE = "net.trace"  # a trace id the pre-pass saw on a page; the backend sweep queries by it
ENV_WARNING = "env.warning"  # the pre-pass went on despite an env check warning (an unknown Build, say)


def ticket_result(goal: str, text: str | None) -> bool:
    if re.search(r"\b(?:not|never|without|except|no longer)\b", goal, re.I):
        return False
    goal = goal.removesuffix(" in real time")
    goal = re.split(r"\b(?:shows?|displays?|renders?|then)\s+", goal, flags=re.I)[-1]
    goal = re.sub(r"^(?:a|an|the)\s+", "", goal.strip(), flags=re.I).rstrip(".").strip("\"'“”")
    if not text:
        return False
    return goal == text or goal == text + " chip" or goal == text + " badge"


def matches_assertion(text: str | None, op: object, value: object, expected: str = "") -> bool:
    """A reusable check ends with the same visible, safe text at recording and replay."""
    return bool(
        text
        and text.strip()
        and text != "idle"
        and (not expected or expected == text)
        and not re.fullmatch(r"(?i)(loading[.… ]*|please wait[.… ]*|[-.… ]+)", text.strip())
        and MASK not in text
        and mask(text) == text
        and op == "wait"
        and value == text
    )


def missing_settings(settings: set[str], rule: str, prior: list[Event], record: str, per_record: set[str]) -> str:
    """Bind each named input to a scoped, exact wait before the result. The latest observation wins."""
    seen: dict[str, str] = {}
    for step in prior:
        p = step.payload
        if p.get("op") in ("fill", "select", "press"):
            seen.clear()
        value = str(p.get("value") or "")
        if (
            p.get("target")
            and p.get("frame")
            and matches_assertion(value, p.get("op"), value)
            and (m := re.fullmatch(r"([^:=|]+?)\s*[:=]\s*(.+)", value))
        ):
            records, fields = p.get("records"), p.get("fields")
            bound = (records == [record] and bool(record)) if m[1] in per_record else not records
            control = isinstance(fields, list) and scope(m[1]) in fields
            seen[m[1]] = m[2] if bound and control else ""
    claimed = {k.strip(): v.strip() for part in rule.split("|") for k, sep, v in [part.partition("=")] if sep}
    if rule and len(claimed) != len(rule.split("|")):
        return "conflicting setting claims"
    missing = sorted(k for k in settings | claimed.keys() if not claimed.get(k) or seen.get(k) != claimed[k])
    return (
        "missing scoped setting wait for " + (", ".join(missing) or "name=value")
        if missing or (not claimed and settings)
        else ""
    )


def best_route(path: str, patterns: Iterable[str]) -> str | None:
    """The route pattern a visited path is on: segment by segment, a ':param' taking any one segment, the most
    literal segments winning (ties by earliest literal). Splat routes ('*') are containers, skipped."""
    segs = [s for s in path.split("/") if s]
    best: tuple[int, tuple[bool, ...], str | None] | None = None
    for pattern in patterns:
        pat = [s for s in pattern.split("/") if s]
        if "*" in pattern or len(pat) != len(segs):
            continue
        if any(p != s and not p.startswith(":") for p, s in zip(pat, segs, strict=True)):
            continue
        literal = tuple(not p.startswith(":") for p in pat)
        if best is None or (sum(literal), literal) > best[:2]:
            best = (sum(literal), literal, pattern)
        elif (sum(literal), literal) == best[:2] and pattern != best[2]:
            best = (sum(literal), literal, None)
    return best[2] if best else None


def mount_prefix(mount: str, route: str) -> str:
    prefix = mount.rstrip("/")
    return "" if route == prefix or route.startswith(prefix + "/") else prefix


def ac_macro_prefix(ticket_key: str) -> str:
    """What the names of every macro recorded for the ticket's acceptance criteria start with."""
    return f"ac:{ticket_key}:"


def ac_macro_name(ticket_key: str, ac_id: str, text: str) -> str:
    """Macro name for an acceptance criterion, 'ac:<ticket>:<AC id>:<hash of its text>'."""
    return f"{ac_macro_prefix(ticket_key)}{ac_id}:{content_hash(text.encode())[:8]}"


def ac_macro_id(name: str) -> str:
    """Acceptance criterion id extracted from an `ac_macro_name`."""
    return name.rsplit(":", 2)[1]


RouteParams = Mapping[str, str | Mapping[str, str]]  # [app] route_params: by name, and by route pattern then name


def sample_path(route: str, params: RouteParams) -> tuple[str, tuple[str, ...]]:
    """A path the browser can load for a route pattern, and the names of its ':name' parts that `params` gives no
    value (those stay as written, so the path is not one to open): '/items/:id' with {'id': '7'} is
    ('/items/7', ()). The route's own table in `params` comes before a value by name alone."""
    known = {k: v for k, v in params.items() if isinstance(v, str)}
    known |= dict(own) if isinstance(own := params.get(route), Mapping) else {}
    path = re.sub(r":(\w+)", lambda m: known.get(m[1], m[0]), route)
    return path, tuple(dict.fromkeys(n for n in re.findall(r":(\w+)", route) if n not in known))


class ReproPlan(Struct, frozen=True):
    """Typed reproduction plan for `bug reverify`, built by `engine/triage` and executed by `BrowserRuntime`."""

    run_id: str
    bug_id: str
    build: str | None
    page_id: int
    steps: tuple[MacroStep, ...] = ()
    expect_texts: tuple[str, ...] = ()
    match_keys: tuple[str, ...] = ()
    skip_reason: str = ""  # why a browser cannot check it; set where `steps` is empty
    path: str = ""  # actual target of a recorded sighting, including record and tab

    graphql: str = ""

    def matches_hit(self, hit: MonitorHit) -> bool:
        if hit.kind is SignalKind.GRAPHQL_ERROR:
            return bool(
                self.path
                and self.graphql
                and self.graphql == mask(hit.sig_key)
                and self.match_keys
                and all(k in hit.sig_key.partition(": ")[0].split() for k in self.match_keys)
            )
        if any(k.startswith("/") or re.fullmatch(r"[1-5]\d\d", k) for k in self.match_keys):
            return (
                not self.graphql
                and hit.kind is SignalKind.HTTP_ERROR
                and all(k in hit.sig_key.split() for k in self.match_keys)
            )
        return bool(
            not self.graphql and self.match_keys and all(k in f"{hit.sig_key} {hit.message}" for k in self.match_keys)
        )

    def reproduced_error(self, failures: Mapping[str, int], hits: list[MonitorHit]) -> bool:
        """A single completed GraphQL error can itself be the bug. It can never prove a text assertion."""
        return (
            not self.expect_texts
            and failures == {"GraphQL response error": 1}
            and any(h.kind is SignalKind.GRAPHQL_ERROR and self.matches_hit(h) for h in hits)
        )


class PageTask(Struct, frozen=True):
    """One run page for the pre-pass check."""

    run_id: str
    page_id: int
    route: str
    build: str | None
    tenant: str | None = None
    macro: str | None = None
    ac_macros: tuple[str, ...] = ()


class PageOutcome(Struct, frozen=True):
    """What the pre-pass check found on one page."""

    result: PrepassResult
    hits: tuple[MonitorHit, ...] = ()
    findings: tuple[BugObservation, ...] = ()
    ac_passed: dict[str, str] = {}  # criterion ref to exact text matched on replay
    trace_ids: tuple[str, ...] = ()
    evidence_cas: tuple[str, ...] = ()
    error: str = ""
    auth_expired: bool = False
    failed_calls: tuple[tuple[str, str], ...] = ()  # (trace id, 'METHOD /path -> status') of each call that failed


class EnvReport(Struct, frozen=True):
    """`env check`: deployed Build and service health."""

    build: str | None
    healthy: bool
    detail: str = ""
    warning: str = ""
    no_reply: bool = False  # unhealthy because a request got no reply, not because the app answered badly
    signed_out: bool = False  # a request with the session was sent to sign-in: a refresh may save it
    build_error: str = ""  # safe for recovery instructions, without URLs or response text
