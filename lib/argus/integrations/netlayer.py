"""The network layer (spec section 8.4), applied to every browser context by route interception.

`check` is pure and is shared by the route handler and by direct requests: a URL the browser could read differently
is refused, then the deny list (routes, GraphQL operation names anywhere in the request, HTTP method and path
globs), then staging-only writes, with the sign-in hosts taking writes only while signing in. A write, or a call
given a traceparent, is sent by the layer without following redirects; a redirect's target must pass `check` before
it is followed. A write's next hop is sent by the layer, checked, up to five; the browser follows a redirect that
makes a read itself, and any further redirect of that read unchecked. A direct read follows up to five, each
checked, and Chromium checks redirected streams before each hop when read rules apply. On first-party API origins
(`app.api_origins`; unset, every origin on a staging host) the layer also adds a `traceparent` when a request has
none (an existing one is never replaced), records the trace id with the response's correlation headers, classifies
each call and upserts its shape into `api_calls`, keeps the last bearer header per origin in memory only, and can
fail an armed call with a 500, a 429 or a timeout, marking it `faulted` so monitors do not take it for the app's
error. Nothing else rewrites a request or a response. Research WebSockets use a separate message guard.
In the `auth login` window,
when argus learns the sign-in hosts (`app.auth_hosts` unset), a write refused only for leaving the staging hosts
goes out when it is the page's own navigation (a form the human submits) or goes to the host the page is on; its
host is kept, to learn (`_excused`)."""

import asyncio
import contextlib
import re
import sqlite3
import time
import weakref
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import parse_qs, unquote, unquote_plus, urljoin, urlsplit

import msgspec
from playwright.async_api import APIResponse, BrowserContext, Error, Page, Request, Response, Route, WebSocketRoute
from playwright.async_api import TimeoutError as FetchTimeout

from argus.core import traceparent
from argus.core.config import GuardPolicy, Redirect, WorkspaceConfig, ambiguous_url, host_allowed
from argus.core.fingerprint import normalize_route
from argus.core.models import ApiCall, RouteParams, encode_json
from argus.core.sanitize import mask, mask_json
from argus.integrations import lookup
from argus.store import db, events
from argus.store.cas import CAS
from argus.store.pages import page_for_path
from argus.store.signals import upsert_api_call
from argus.store.write_queue import WriteQueue

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CORRELATION_HEADERS = ("traceparent", "x-request-id", "x-correlation-id")
_OWN_HEADERS = ("authorization", "traceparent")  # dropped on a redirect to another origin
_MAX_HOPS = 5  # redirects the layer follows itself, each checked
API_RESOURCE_TYPES = frozenset({"fetch", "xhr"})  # what counts as an API call on a first-party API origin
FaultKind = Literal[500, 429, "timeout"]
_FAULT_BODY = '{"errors":[{"message":"argus: injected fault"}]}'
_OP_DEF = re.compile(r"\b(query|mutation|subscription)[\s,]+([_A-Za-z]\w*)")
_GQL_TEXT = re.compile(r"\s*(?:query|mutation|subscription|\{)")
_COMMENT = re.compile(r"#[^\n\r]*")
_AUTH_SEGMENT = re.compile(
    r"(?i)(?:log|sign)-?(?:in|out)(?:-oidc)?|authori[sz]e|authenticate|oauth2?|auth|sso|saml2?|mfa|otp|2fa"
    r"|[\w-]*(?:tokens?|passwords?|credentials?)"
)
_AUTH_OPERATION = re.compile(r"(?i)(?:(?:log|sign)-?(?:in|out)|authenticate)\w*")
# Inside any single \w+ operation name. Not a bare 'session' or 'token': ListSessions and TokenizeText are domain calls.
_AUTH_WORDS: tuple[str, ...] = ("password", "credential", "refreshtoken", "accesstoken", "idtoken", "authtoken")
_AUTH_WORDS += ("revoketoken", "authsession", "loginsession")
_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def refused_host(entry: str) -> str:
    return entry.lower().removesuffix(":443").removesuffix(":80")


class Block(msgspec.Struct, frozen=True, kw_only=True):
    """Why a request was refused. `rule` is the policy section, `entry` the deny entry or host that matched."""

    rule: str  # url, deny.routes, deny.graphql_operations, deny.http, staging_hosts, auth_hosts or netlayer.error
    entry: str
    method: str
    url: str  # masked
    resource: str = ""  # the request's resource type, 'document' for a navigation or form submission; '' direct
    telemetry: bool = False

    def __str__(self) -> str:
        why = " (writes only while signing in)" if self.rule == "auth_hosts" else ""
        return f"blocked by {self.rule} {self.entry!r}{why}: {self.method} {self.url}"


class Blocked(Exception):
    """A direct request the network layer refused."""

    def __init__(self, block: Block) -> None:
        super().__init__(str(block))
        self.block = block


class NetConfig(msgspec.Struct, frozen=True, kw_only=True):
    policy: GuardPolicy
    redirects: tuple[Redirect, ...] = ()
    route_params: RouteParams = {}
    api_origins: frozenset[str] | None = frozenset()  # normalized with origin_of; None: every staging host's origin
    mutations: frozenset[str] = frozenset()  # GraphQL mutation names from the code map (store.pages.mutation_names)
    signing_in: bool = False
    learn: bool = False  # the `auth login` window, learning the sign-in hosts: see Net._excused
    ignore_noise: tuple[str, ...] = ()  # [app] ignore_noise
    telemetry_hosts: tuple[str, ...] = ()

    def telemetry(self, block: Block) -> bool:
        return block.rule == "staging_hosts" and any(host_allowed(h, block.entry) for h in self.telemetry_hosts)


def net_config(
    ws: WorkspaceConfig, policy: GuardPolicy, mutations: frozenset[str] = frozenset(), learned: Sequence[str] = ()
) -> NetConfig:
    """`learned`: the sign-in hosts `auth login` recorded, added to the policy's only when app.auth_hosts is unset."""
    origins = None if ws.app.api_origins is None else frozenset(origin_of(o) for o in ws.app.api_origins)
    if ws.app.auth_hosts is None and learned:
        policy = msgspec.structs.replace(policy, auth_hosts=tuple(dict.fromkeys((*policy.auth_hosts, *learned))))
    ws.app.check_telemetry((*policy.staging_hosts, *policy.auth_hosts))
    return NetConfig(
        policy=policy,
        redirects=ws.app.expected_redirects,
        route_params=ws.app.route_params,
        api_origins=origins,
        mutations=mutations,
        ignore_noise=ws.app.ignore_noise,
        telemetry_hosts=ws.app.telemetry_hosts,
    )


def first_party(cfg: NetConfig, url: str) -> bool:
    """A first-party API origin's URL: one of app.api_origins, or with none set, any http(s) origin on a staging host
    (never a wider site guess: that could take in production)."""
    if cfg.api_origins is not None:
        return origin_of(url) in cfg.api_origins
    netloc = urlsplit(url).netloc.rpartition("@")[2]
    return bool(origin_of(url)) and any(host_allowed(e, netloc) for e in cfg.policy.staging_hosts)


def is_noise(cfg: NetConfig, method: str, url: str) -> bool:
    """A call no page waits on: a HEAD (a connectivity poll), an OpenTelemetry trace export, or an [app] ignore_noise
    entry. It is still checked and blocked like any other; it only does not hold up idle() or enter the call log."""
    path, method = urlsplit(url).path, method.upper()
    if method == "HEAD" or path.rstrip("/").endswith("/v1/traces"):
        return True
    for entry in cfg.ignore_noise:
        verb, _, glob = entry.rpartition(" ")
        if verb.upper() in ("", "*", method) and _glob(glob).fullmatch(path):
            return True
    return False


def origin_of(url: str) -> str:
    """'scheme://host:port' with the default port made explicit, or '' for a URL without a host."""
    parts = urlsplit(url)
    try:
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return ""
    host = parts.hostname or ""
    if not host or port is None:
        return ""
    return f"{parts.scheme}://{f'[{host}]' if ':' in host else host}:{port}"


@lru_cache(maxsize=512)
def _glob(pattern: str) -> re.Pattern[str]:
    """'*' matches any run of characters, '/' included; nothing else is special. Case is ignored, as many servers do."""
    return re.compile(".*".join(re.escape(p) for p in pattern.split("*")), re.I)


def graphql_ops(path: str, body: bytes | None, query: str) -> list[tuple[str, bool]]:
    """(operation name, is a mutation by its text) for the selected operation in each GraphQL request.
    A request is GraphQL when its JSON body (or its query string) has
    `operationName`, or `query` text that reads as a GraphQL document, or its path ends in 'graphql'."""
    docs: list[object] = []
    if body and body.lstrip()[:1] in (b"{", b"["):
        try:
            parsed = msgspec.json.decode(body)
        except msgspec.DecodeError:
            return []
        docs = parsed if isinstance(parsed, list) else [parsed]
    elif query:
        qs = parse_qs(query)
        if "query" in qs or "operationName" in qs:
            docs = [{"query": qs.get("query", [""])[0], "operationName": qs.get("operationName", [""])[0]}]
    out: list[tuple[str, bool]] = []
    for d in docs:
        if not isinstance(d, dict):
            continue
        raw_text, raw_name = d.get("query"), d.get("operationName")
        text = _COMMENT.sub("", raw_text) if isinstance(raw_text, str) else ""
        name = raw_name if isinstance(raw_name, str) else ""
        if not (name or _GQL_TEXT.match(text) or (text and path.rstrip("/").endswith("graphql"))):
            continue
        defs = {n: kind == "mutation" for kind, n in _OP_DEF.findall(text)}
        selected = name or next(iter(defs), "")
        out.append((selected, defs.get(selected, text.lstrip().startswith("mutation"))))
    return out


def check(policy: GuardPolicy, method: str, url: str, body: bytes | None, *, signing_in: bool) -> Block | None:
    """The first rule a request breaks, or None when it may go out."""
    m = method.upper()
    parts = urlsplit(url)
    path = parts.path or "/"
    netloc = parts.netloc.rpartition("@")[2]

    def block(rule: str, entry: str) -> Block:
        return Block(rule=rule, entry=entry, method=m, url=mask(url))

    if ambiguous_url(url):
        return block("url", "ambiguous")
    raw_paths = (path, unquote(path))  # '/api/%63ommands' is '/api/commands' to the server; collapse '//' too
    paths = tuple(dict.fromkeys(p for raw in raw_paths for p in (raw, re.sub(r"/+", "/", raw))))
    for pattern in policy.deny.routes:
        if any(_glob(pattern).fullmatch(p) for p in paths):
            return block("deny.routes", pattern)
    if policy.deny.graphql_operations:  # fail closed: the name as a token anywhere, whatever the encoding
        text = unquote_plus((body or b"").decode(errors="replace") + "\n" + parts.query)
        text = _JSON_ESCAPE.sub(lambda e: chr(int(e[1], 16)), text)
        for op in policy.deny.graphql_operations:
            if re.search(rf"(?<![_0-9A-Za-z]){re.escape(op)}(?![_0-9A-Za-z])", text):
                return block("deny.graphql_operations", op)
    for h in policy.deny.http:
        if h.method in ("*", m) and any(_glob(h.path).fullmatch(p) for p in paths):
            return block("deny.http", f"{h.method} {h.path}")
    if m in READ_METHODS:
        return None
    if any(host_allowed(e, netloc) for e in policy.staging_hosts):
        return None
    if any(host_allowed(e, netloc) for e in policy.auth_hosts):
        return None if signing_in else block("auth_hosts", netloc)
    return block("staging_hosts", netloc)


class Shape(msgspec.Struct, frozen=True, kw_only=True):
    """How a call is classified. `sensitive` calls (first-party writes that are not sign-in, session or token
    calls) supply write probes."""

    method: str
    path_pattern: str
    operation: str
    is_write: bool
    auth: bool
    first_party: bool
    sensitive: bool
    staging: bool = False
    noise: bool = False
    graphql: bool = False
    application_ops: tuple[bool, ...] = ()  # write flag for each non-auth operation in a GraphQL batch

    @property
    def backend(self) -> bool:
        return self.first_party and not self.noise and (not self.auth or bool(self.application_ops))

    @property
    def backend_write(self) -> bool:
        return self.backend and (any(self.application_ops) if self.auth else self.is_write)

    @property
    def call_key(self) -> str:
        return f"{self.method} {self.path_pattern}" + (f" {self.operation}" if self.operation else "")


def is_auth_call(policy: GuardPolicy, url: str, operation: str = "") -> bool:
    """A sign-in, password or token call: to a sign-in host, with such a path segment, or such an operation name."""
    parts = urlsplit(url)
    netloc = parts.netloc.rpartition("@")[2]
    return (
        any(host_allowed(e, netloc) for e in policy.auth_hosts)
        or any(_AUTH_SEGMENT.fullmatch(s) for s in parts.path.split("/") if s)
        or bool(operation and _AUTH_OPERATION.fullmatch(operation))
        or bool(operation and re.fullmatch(r"\w+", operation) and any(w in operation.lower() for w in _AUTH_WORDS))
    )


def is_staging(cfg: NetConfig, url: str) -> bool:
    netloc = urlsplit(url).netloc.rpartition("@")[2]
    return first_party(cfg, url) or any(host_allowed(e, netloc) for e in cfg.policy.staging_hosts)


def classify(cfg: NetConfig, method: str, url: str, body: bytes | None) -> Shape:
    m = method.upper()
    parts = urlsplit(url)
    ops = graphql_ops(parts.path, body, parts.query)
    operation = ops[0][0] if ops else ""
    writes = [name in cfg.mutations or write for name, write in ops]
    is_write = any(writes) if ops else m not in READ_METHODS
    auth_ops = [is_auth_call(cfg.policy, url, name) for name, _ in ops]
    auth = any(auth_ops) if ops else is_auth_call(cfg.policy, url)
    own = first_party(cfg, url)
    netloc = parts.netloc.rpartition("@")[2]
    staging = own or any(host_allowed(e, netloc) for e in cfg.policy.staging_hosts)
    return Shape(
        method=m,
        path_pattern=normalize_route(parts.path or "/"),
        operation=operation,
        is_write=is_write,
        auth=auth,
        first_party=own,
        sensitive=own and is_write and not auth and len(ops) <= 1,
        application_ops=tuple(w for w, a in zip(writes, auth_ops, strict=True) if not a) if len(ops) > 1 else (),
        graphql=bool(ops),
        staging=staging,
        noise=is_noise(cfg, m, url),
    )


# ---------------------------------------------------------------- where the layer reports


class StoreSink:
    """Where call shapes and refusals go. Upserts `api_calls` (with a masked request sample in the CAS for sensitive
    calls, when a CAS is given) and appends a `net.blocked` run event for each refusal when a run is set. The writes
    are queued (WriteQueue), so a store another process holds never stalls a page; `flush` waits for them."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        cas: CAS | None = None,
        run_id: str | None = None,
        actor: str = "daemon",
        build: str | None = None,
    ) -> None:
        self.conn, self.cas, self.run_id, self.actor, self.build = conn, cas, run_id, actor, build
        self._pages: dict[str, int] = {}  # normalized route -> known page
        self._traces: set[tuple[int | None, str]] = set()
        self.writes = WriteQueue(conn)

    def page_id(self, page_url: str) -> int | None:
        path = urlsplit(page_url).path or "/"
        if (route := normalize_route(path)) not in self._pages:
            found = page_for_path(self.conn, path)
            if found is None:
                return None
            self._pages[route] = found
        return self._pages[route]

    def record_call(self, call: ApiCall, sample: bytes | None) -> None:
        request_cas = self.cas.put(sample) if self.cas is not None and sample is not None else None
        call = msgspec.structs.replace(call, request_cas=request_cas, last_build=self.build)
        self.writes.put(lambda conn: upsert_api_call(conn, call))

    def record_block(self, block: Block, page_id: int | None) -> None:
        if (run_id := self.run_id) is None:
            return
        payload = {"rule": block.rule, "entry": block.entry, "method": block.method, "url": block.url}
        self.writes.put(lambda c: events.append(c, run_id, self.actor, "net.blocked", dict(payload), page_id=page_id))

    def record_trace(self, trace_id: str, page_id: int | None) -> None:
        if (run_id := self.run_id) is None or not trace_id or (page_id, trace_id) in self._traces:
            return
        self._traces.add((page_id, trace_id))
        self.writes.put(
            lambda c: events.append(c, run_id, self.actor, "net.trace", {}, page_id=page_id, trace_id=trace_id)
        )

    async def flush(self) -> None:
        await self.writes.flush()


# ---------------------------------------------------------------- the per-context layer


class CallRecord(msgspec.Struct, frozen=True, kw_only=True):
    """One first-party API call (or direct request) as it finished."""

    ts_ms: int
    method: str
    url: str  # masked
    status: int | None  # None when the request failed
    duration_ms: int
    trace_id: str | None  # the request's own trace id, or the one argus added
    injected: bool  # argus added the traceparent
    correlation: dict[str, str]  # the response's correlation headers
    operation: str = ""
    is_write: bool = False
    sensitive: bool = False
    error: str = ""
    faulted: bool = False  # argus failed it on purpose (arm_fault)
    call_key: str = ""  # 'METHOD /path/:pattern [operation]': the call without its ids


@dataclass(eq=False)
class Fault:
    """An armed fault. `match` is a GraphQL operation name or 'METHOD /path-glob' ('*' for any method)."""

    match: str
    kind: FaultKind
    times: int
    hits: int = 0

    def matches(self, shape: Shape, path: str) -> bool:
        method, sep, glob = self.match.partition(" ")
        if sep and glob.startswith("/"):
            return method in ("*", shape.method) and bool(_glob(glob).fullmatch(path))
        return shape.operation == self.match


@dataclass(eq=False)
class _Pending:
    start: float
    shape: Shape
    trace_id: str | None
    injected: bool
    page_url: str
    sample: bytes | None
    faulted: bool = False


def read_only(cfg: NetConfig, method: str, url: str, body: bytes | None) -> bool:
    return not check(cfg.policy, method, url, body, signing_in=False) and lookup.allowed(
        method, url, body, first_party(cfg, url), cfg.mutations
    )


class Net:
    """The network layer of one context; made by `install`."""

    def __init__(self, ctx: BrowserContext, cfg: NetConfig, sink: StoreSink | None = None) -> None:
        self.research, self.lookup = False, lookup.Lookup()
        self.ctx, self.cfg, self.sink = ctx, cfg, sink
        self.blocks: deque[Block] = deque(maxlen=200)
        self.telemetry_count = 0
        # Hosts a write was refused to for not being a staging host (a page's telemetry, its feature flags), lower
        # case and without a default port. Kept for the lease's life: a console error about one may come late.
        self.refused_hosts: set[str] = set()
        self.calls: deque[CallRecord] = deque(maxlen=500)
        self.bearer: dict[str, str] = {}  # origin -> last Authorization header; kept only in the vault
        self.learned: set[str] = set()  # sign-in hosts _excused let a write reach (cfg.learn only)
        self._faults: list[Fault] = []
        self._protected: weakref.WeakSet[Page] = weakref.WeakSet()
        self._inflight: set[Request] = set()
        self._pending: dict[Request, _Pending] = {}
        self._faulted: weakref.WeakSet[Request] = weakref.WeakSet()
        self._blocked: weakref.WeakSet[Request] = weakref.WeakSet()
        self._shapes: weakref.WeakKeyDictionary[Request, Shape] = weakref.WeakKeyDictionary()
        self._allowed_writes, self._last_activity = 0, time.monotonic()
        self.sink_error = ""  # the last error writing to the sink, if any

    def _next_hop(
        self,
        resp: APIResponse,
        method: str,
        url: str,
        body: bytes | None,
        origin: str,
        headers: dict[str, str] | None,
        base_headers: dict[str, str],
    ) -> tuple[str, str, bytes | None, dict[str, str] | None] | None:
        """If `resp` is a 3xx with Location, return (how, next_url, next_body, next_headers) after stripping own
        headers across origins; None otherwise."""
        location = resp.headers.get("location") if 300 <= resp.status < 400 else None
        if not location:
            return None
        nxt = urljoin(url, location)
        to_get = (resp.status == 303 and method != "HEAD") or (resp.status in (301, 302) and method == "POST")
        how, data = ("GET", None) if to_get else (method, body)
        if origin_of(nxt) != origin:
            headers = {k: v for k, v in (base_headers if headers is None else headers).items() if k not in _OWN_HEADERS}
        return how, nxt, data, headers

    # -------------------------------------------------- route handler
    async def _protect_streams(self, page: Page) -> None:
        """Enable interception before the document can start a stream. Playwright routes only the first hop."""
        if page in self._protected:
            return
        try:
            session = await self.ctx.new_cdp_session(page)

            async def paused(event: dict[str, Any]) -> None:
                params = {"requestId": event["requestId"]}
                request = event["request"]
                with contextlib.suppress(Error):  # page closed during interception
                    if "redirectedRequestId" in event and request["method"] in READ_METHODS:
                        block = self._check(request["method"], request["url"], None)
                        if block:
                            resource = event["resourceType"].lower()
                            # Chromium reports EventSource as XHR at the request pause.
                            if resource == "xhr" and request["headers"].get("Accept") == "text/event-stream":
                                resource = "eventsource"
                            self._record_block(msgspec.structs.replace(block, resource=resource), None)
                            await session.send("Fetch.failRequest", {**params, "errorReason": "BlockedByClient"})
                            return
                    await session.send("Fetch.continueRequest", params)

            session.on("Fetch.requestPaused", paused)
            session.on("close", lambda _: self._protected.discard(page))
            patterns = [{"resourceType": kind} for kind in ("EventSource", "Fetch", "XHR", "Document")]
            await session.send("Fetch.enable", {"patterns": patterns})
        except Error:
            return  # keep the bounded route.fetch check
        page.on("framenavigated", lambda _: self.lookup.invalidate_records())
        self._protected.add(page)

    def _protected_stream(self, request: Request) -> bool:
        with contextlib.suppress(Error):
            frame = request.frame
            return frame == frame.page.main_frame and frame.page in self._protected
        return False

    async def _route(self, route: Route, request: Request) -> None:
        try:
            await self._handle(route, request)
        except Exception as e:  # sending failed, or the page went away; fail closed when the layer itself did
            if not isinstance(e, Error):
                block = Block(
                    rule="netlayer.error", entry=type(e).__name__, method=request.method, url=mask(request.url)
                )
                self._record_block(block, request)
            with contextlib.suppress(Error):
                await route.abort("failed")

    def _check(self, method: str, url: str, body: bytes | None) -> Block | None:
        block = check(self.cfg.policy, method, url, body, signing_in=self.cfg.signing_in)
        if self.research and not block and is_noise(self.cfg, method, url) and method != "HEAD":
            return Block(rule="research", entry="background", method=method, url="[masked]")
        if (
            not block
            and self.research
            and not lookup.allowed(method.upper(), url, body, first_party(self.cfg, url), self.cfg.mutations)
        ):
            return Block(rule="research", entry="read only", method=method, url="[masked]")
        return block

    async def socket(self, ws: WebSocketRoute) -> None:
        if not self.research:
            ws.connect_to_server()
            return
        url = "http" + ws.url[2:]
        await self.lookup.socket(
            ws,
            self.cfg.mutations,
            lambda data: (
                not first_party(self.cfg, url)
                or check(self.cfg.policy, "GET", url, data, signing_in=False)
                or check(self.cfg.policy, "POST", url, data, signing_in=False)
            ),
        )

    async def _handle(self, route: Route, request: Request) -> None:
        method, url, body = request.method.upper(), request.url, request.post_data_buffer
        if self.lookup.agency and request.resource_type == "document":
            self.lookup.proven = False
            self.lookup.streams.clear()
        block = self._check(method, url, body)
        if block is not None and not self._excused(block, request):
            self._record_block(block, request)
            await route.abort("blockedbyclient")
            return
        origin = origin_of(url)
        headers = None  # set when a traceparent is added
        if first_party(self.cfg, url) and request.resource_type in API_RESOURCE_TYPES:
            shape = self.shape(request)
            if auth := request.headers.get("authorization"):
                self.bearer[origin] = auth
            own = request.headers.get("traceparent")
            tp = traceparent.parse(own) if own is not None else traceparent.new()
            sample = (
                encode_json(
                    {
                        "method": shape.method,
                        "url": mask(url),
                        "body": mask_json(body.decode(errors="replace")) if body else None,
                    }
                )
                if shape.sensitive
                else None
            )
            pending = _Pending(
                time.monotonic(), shape, tp.trace_id if tp else None, own is None, _page_url(request), sample
            )
            if not shape.noise:  # a poll or a trace export: kept out of the call log
                self._pending[request] = pending
            fault = next((f for f in self._faults if f.hits < f.times and f.matches(shape, urlsplit(url).path)), None)
            if fault is not None:
                fault.hits += 1
                pending.faulted = True
                self._faulted.add(request)
                if fault.kind == "timeout":
                    await route.abort("timedout")
                else:
                    await route.fulfill(
                        status=fault.kind,
                        content_type="application/json",
                        body=_FAULT_BODY,
                        headers={"retry-after": "1"} if fault.kind == 429 else None,
                    )
                return
            if own is None and tp is not None:
                headers = {**request.headers, "traceparent": tp.header()}
        deny = self.cfg.policy.deny
        read_deny = self.research or bool(
            deny.routes or deny.graphql_operations or any(h.method in ("*", method) for h in deny.http)
        )
        stream = method in READ_METHODS and "text/event-stream" in request.headers.get("accept", "").lower()
        if read_deny and request.resource_type == "document":
            with contextlib.suppress(Error):
                await self._protect_streams(request.frame.page)
        protected = (
            stream
            and method == "GET"
            and request.resource_type in ("eventsource", "fetch", "xhr")
            and self._protected_stream(request)
        )
        if protected or (method in READ_METHODS and not read_deny and (headers is None or stream)):
            await route.continue_()  # a stream: route.fetch() would wait for a body that never ends
            return
        # Sent from here, without following redirects: the browser would send headers set by continue_() on to any
        # redirect target, and only the first URL of a request reaches this handler. A redirect's target is checked
        # first, with the method and body the browser would carry. The browser follows a redirect that makes a read
        # itself; a write's next hop is sent from here too (up to _MAX_HOPS), as the browser would send any later
        # hop unchecked, and the last answer goes to the browser as the first URL's (`url` moves along the hops).
        for _ in range(_MAX_HOPS):
            try:  # a stream's body never ends: wait for a redirect only so long
                resp = await route.fetch(
                    url=url,
                    method=method,
                    headers=headers,
                    post_data=body,
                    max_redirects=0,
                    timeout=2_000 if stream else 0,
                )
            except FetchTimeout:
                self._record_block(
                    Block(rule="redirect.timeout", entry="unverified destination", method=method, url=mask(url)),
                    request,
                )
                await route.abort("blockedbyclient")
                return
            try:
                if (hop := self._next_hop(resp, method, url, body, origin, headers, request.headers)) is not None:
                    how, nxt, data, next_headers = hop
                    block = self._check(how, nxt, data)
                    if block is not None and not self._excused(block, request):
                        self._record_block(block, request)
                        await route.abort("blockedbyclient")
                        return
                    # Without Chromium interception, never hand an unchecked stream redirect back to the browser.
                    if stream and origin_of(nxt) != origin:
                        self._record_block(
                            Block(rule="redirect.unverified", entry="cross-origin stream", method=how, url=mask(nxt)),
                            request,
                        )
                        await route.abort("blockedbyclient")
                        return
                    if self.research and request.resource_type == "document" and not self._protected_stream(request):
                        self.lookup.fail("unprotected redirect")
                        await route.abort()
                        return
                    if stream or how not in READ_METHODS or (self.research and request.resource_type != "document"):
                        url, headers, method, body = nxt, next_headers, how, data
                        continue
                    await route.fulfill(response=resp, headers={**resp.headers, "location": nxt})
                    return
                if (
                    (self.research or self.lookup.agency)
                    and first_party(self.cfg, url)
                    and request.resource_type in API_RESOURCE_TYPES
                    and method not in ("OPTIONS", "HEAD")
                    and not is_noise(self.cfg, method, url)
                ):
                    await self.observe(method, url, body, resp, headers or request.headers)
                await route.fulfill(response=resp)
                return
            finally:  # the browser holds the body until it is disposed
                with contextlib.suppress(Error):
                    await resp.dispose()
        raise ValueError(f"a request redirected more than {_MAX_HOPS} times")  # aborted and recorded by _route

    async def observe(
        self, method: str, url: str, body: bytes | None, resp: APIResponse, headers: dict[str, str]
    ) -> None:
        path = urlsplit(url).path
        raw = (
            await resp.body()
            if path.rstrip("/").lower().endswith("/graphql") or (self.lookup.agency and self.lookup.agency.path == path)
            else b""
        )
        self.lookup.observe(method, url, body, resp.status, raw, headers)

    def _excused(self, block: Block, request: Request) -> bool:
        """In the `auth login` window only (cfg.learn), a write refused for nothing but leaving the staging hosts goes
        out when it is the page's own navigation (a form the human submits, and its redirects) or goes to the host the
        page is on (an identity provider's own sign-in calls). The deny rules ran first and still bind; a background
        write to any other host (telemetry) stays refused. The host is kept in `learned`."""
        if not (self.cfg.learn and block.rule == "staging_hosts") or self.cfg.telemetry(block):
            return False
        try:
            main = request.frame.page.main_frame
            ok = (request.is_navigation_request() and request.frame == main) or block.entry == urlsplit(main.url).netloc
        except Error:  # a service worker's request has no frame: not the page's
            return False
        if ok:
            self.learned.add(refused_host(block.entry))
        return ok

    def _record_block(self, block: Block, request: Request | None) -> None:
        if request is not None:
            self._blocked.add(request)
            block = msgspec.structs.replace(block, resource=_resource(request))
        if block.rule == "staging_hosts":
            self.refused_hosts.add(refused_host(block.entry))
            if (
                block.method == "POST"
                and self.cfg.telemetry(block)
                and block.resource in ("fetch", "xhr", "ping", "other")
                and request is not None
                and not self.shape(request).auth
                and not is_auth_call(self.cfg.policy, block.url)
            ):
                block = msgspec.structs.replace(block, telemetry=True)
                self.telemetry_count += 1
        if self.research and (
            request is None
            or (first_party(self.cfg, request.url) and not is_noise(self.cfg, request.method, request.url))
        ):
            write = block.method not in READ_METHODS
            if request and write:
                write = not lookup.allowed(request.method, request.url, request.post_data_buffer, True, frozenset())
            self.lookup.fail("blocked write" if write else "blocked read")
        self.blocks.append(block)
        if self.sink is not None:
            sink = self.sink
            self._to_sink(lambda: sink.record_block(block, sink.page_id(_page_url(request)) if request else None))

    def _to_sink(self, write: Callable[[], None]) -> None:
        """A sink that fails (a page lookup, the CAS) must not reach the page: the error is kept for the caller."""
        try:
            write()
        except (sqlite3.Error, OSError) as e:
            self.sink_error = f"{type(e).__name__}: {e}"

    # -------------------------------------------------- events
    def _on_request(self, request: Request) -> None:
        """A request idle() waits for: not noise, and not one the route handler is about to block."""
        shape = self.shape(request)
        if shape.noise or check(
            self.cfg.policy, shape.method, request.url, request.post_data_buffer, signing_in=self.cfg.signing_in
        ):
            return
        if shape.is_write:
            self._allowed_writes += 1
        self._inflight.add(request)
        self._last_activity = time.monotonic()

    def _on_done(self, request: Request) -> None:
        if request in self._inflight:
            self._inflight.discard(request)
            self._last_activity = time.monotonic()
        pending = self._pending.pop(request, None)
        if pending is not None and request.failure is not None:
            if self.research:
                self.lookup.fail("read failed")
            self._finish(pending, request.url, None, {}, request.failure)

    def _on_response(self, response: Response) -> None:
        if (
            response.request in self._inflight
            and response.status == 200
            and response.headers.get("content-type", "").partition(";")[0].strip().lower() == "text/event-stream"
        ):
            self._inflight.discard(response.request)
            self._last_activity = time.monotonic()
        pending = self._pending.get(response.request)
        if pending is None:
            return
        self._pending.pop(response.request)
        corr = {h: response.headers[h] for h in CORRELATION_HEADERS if h in response.headers}
        self._finish(pending, response.url, response.status, corr, "")

    def _append_call(
        self,
        s: Shape,
        url: str,
        status: int | None,
        start: float,
        trace_id: str | None,
        injected: bool,
        corr: dict[str, str],
        error: str = "",
        faulted: bool = False,
    ) -> None:
        """Log one finished call (a page's or a direct request's) in `calls`."""
        self.calls.append(
            CallRecord(
                ts_ms=db.now_ms(),
                method=s.method,
                url=mask(url),
                status=status,
                duration_ms=int((time.monotonic() - start) * 1000),
                trace_id=trace_id,
                injected=injected,
                correlation=corr,
                operation=s.operation,
                is_write=s.is_write,
                sensitive=s.sensitive,
                error=error,
                faulted=faulted,
                call_key=s.call_key,
            )
        )

    def _finish(self, p: _Pending, url: str, status: int | None, corr: dict[str, str], error: str) -> None:
        self._append_call(p.shape, url, status, p.start, p.trace_id, p.injected, corr, error, p.faulted)
        if self.sink is not None:
            sink = self.sink
            self._to_sink(lambda: _record_call(sink, p, status))

    # -------------------------------------------------- public
    def shape(self, request: Request) -> Shape:
        """Cached classification of `request` under `self.cfg`, computed at most once per Request identity."""
        if (found := self._shapes.get(request)) is None:
            found = classify(self.cfg, request.method, request.url, request.post_data_buffer)
            self._shapes[request] = found
        return found

    def is_staging(self, url: str) -> bool:
        """Whether `url` targets a Staging host or first-party API origin under `self.cfg`."""
        return is_staging(self.cfg, url)

    @property
    def allowed_writes(self) -> int:
        """Monotonic count of allowed, non-noise write requests issued in this Lease's context."""
        return self._allowed_writes

    @property
    def incomplete(self) -> bool:
        return (
            self.pending_reads
            or bool(self.lookup.pages)
            or any(self.lookup.failures.values())
            or bool(self.lookup.agency and not self.lookup.proven)
        )

    @property
    def pending_reads(self) -> bool:
        return bool(self._inflight)

    def drain_telemetry(self) -> int:
        count, self.telemetry_count = self.telemetry_count, 0
        return count

    def drain_blocks(self) -> list[Block]:
        out = list(self.blocks)
        self.blocks.clear()
        return out

    def blocked(self, request: Request) -> bool:
        """Whether this network layer refused or failed-closed this exact `request`."""
        return request in self._blocked

    def faulted(self, request: Request) -> bool:
        """Whether argus failed this request on purpose (an armed fault), so its error is not the app's."""
        return request in self._faulted

    async def flush(self) -> None:
        """Wait for the sink's queued writes."""
        if self.sink is not None:
            await self.sink.flush()

    def arm_fault(self, match: str, kind: FaultKind, *, times: int = 1) -> Fault:
        """Fail the next `times` matching calls on a first-party API origin; no other request is ever touched."""
        if kind not in (500, 429, "timeout"):
            raise ValueError(f"fault kind {kind!r} is not 500, 429 or 'timeout'")
        fault = Fault(match, kind, times)
        self._faults.append(fault)
        return fault

    def disarm(self) -> None:
        self._faults.clear()

    async def idle(self, quiet_ms: int = 500, timeout_ms: int = 10_000) -> bool:
        """True once no request has been in flight for `quiet_ms`, counted from the call at the earliest (a request
        an action is about to start may not have reached the route yet); False at the timeout."""
        start = time.monotonic()
        deadline = start + timeout_ms / 1000
        while True:
            self._inflight = {r for r in self._inflight if not _page_closed(r)}
            now = time.monotonic()
            if not self._inflight and now - max(self._last_activity, start) >= quiet_ms / 1000:
                return True
            if now >= deadline:
                return False
            await asyncio.sleep(min(quiet_ms, 50) / 1000)

    async def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        max_redirects: int | None = None,
        timeout_ms: float = 10_000,
    ) -> APIResponse:
        """A direct call with the context's cookies, under the same rules as the page's own requests. On a
        first-party API origin it carries a traceparent and, unless one is given, the origin's last bearer header.
        A write never follows a redirect, whose target the rules could not check before it is sent. A read follows
        up to _MAX_HOPS (`max_redirects` when fewer), each target checked as the first URL is, without the
        authorization and traceparent headers once a hop leaves the first URL's origin. Raises Blocked."""
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        origin = origin_of(url)
        shape = classify(self.cfg, method, url, body)
        tp = None
        if first_party(self.cfg, url):
            if "traceparent" not in hdrs:
                tp = traceparent.new()
                hdrs["traceparent"] = tp.header()
            if "authorization" not in hdrs and origin in self.bearer:
                hdrs["authorization"] = self.bearer[origin]
        own = traceparent.parse(hdrs["traceparent"]) if "traceparent" in hdrs and tp is None else None
        start = time.monotonic()
        hops = (
            min(_MAX_HOPS if max_redirects is None else max_redirects, _MAX_HOPS) if shape.method in READ_METHODS else 0
        )
        target = url
        for hop in range(hops + 1):
            block = self._check(method, target, body)
            if block is not None:
                self._record_block(block, None)
                raise Blocked(block)
            resp = await self.ctx.request.fetch(
                target, method=shape.method, headers=hdrs, data=body, max_redirects=0, timeout=timeout_ms
            )
            if hop == hops or (nxt := self._next_hop(resp, shape.method, target, body, origin, hdrs, hdrs)) is None:
                break
            _, target, _, next_hdrs = nxt
            hdrs = next_hdrs if next_hdrs is not None else hdrs
            await resp.dispose()
        if self.research and first_party(self.cfg, target):
            await self.observe(shape.method, target, body, resp, hdrs)
        corr = {h: resp.headers[h] for h in CORRELATION_HEADERS if h in resp.headers}
        trace = tp or own
        self._append_call(shape, url, resp.status, start, trace.trace_id if trace else None, tp is not None, corr)
        if self.sink is not None and trace is not None:
            sink, tid = self.sink, trace.trace_id
            self._to_sink(lambda: sink.record_trace(tid, None))
        return resp


def _record_call(sink: StoreSink, p: _Pending, status: int | None) -> None:
    page_id = sink.page_id(p.page_url)
    if p.trace_id:
        sink.record_trace(p.trace_id, page_id)
    if page_id is not None:
        s = p.shape
        call = ApiCall(
            page_id=page_id,
            method=s.method,
            path_pattern=s.path_pattern,
            operation=s.operation,
            is_write=s.is_write,
            sensitive=s.sensitive,
            last_status=status,
        )
        sink.record_call(call, p.sample)


def _page_url(request: Request) -> str:
    try:
        return request.frame.page.url
    except Error:  # a request with no frame, e.g. from a worker
        return ""


def _resource(request: Request) -> str:
    """'document' for a navigation (a form submission is one), else the request's resource type."""
    try:
        return "document" if request.is_navigation_request() else request.resource_type
    except Error:
        return request.resource_type


def _page_closed(request: Request) -> bool:
    try:
        return request.frame.page.is_closed()
    except Error:
        return False


async def install(ctx: BrowserContext, cfg: NetConfig, sink: StoreSink | None = None) -> Net:
    """Apply the network layer to a context before any page opens in it."""
    net = Net(ctx, cfg, sink)
    ctx.on("request", net._on_request)
    ctx.on("response", net._on_response)
    ctx.on("requestfinished", net._on_done)
    ctx.on("requestfailed", net._on_done)
    await ctx.route_web_socket("**/*", net.socket)
    await ctx.route("**/*", net._route)
    return net
