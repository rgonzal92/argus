"""The network layer (spec section 8.4), applied to every browser context by route interception.

`check` is pure and is shared by the route handler and by direct requests: the deny list (routes, GraphQL
operations, HTTP method and path globs), then staging-only writes, with the sign-in hosts taking writes only while
signing in. On first-party API origins (`app.api_origins`) the layer also adds a `traceparent` when a request has
none (an existing one is never replaced), records the trace id with the response's correlation headers, classifies
each call and upserts its shape into `api_calls`, keeps the last bearer header per origin in memory only, and can
fail an armed call with a 500, a 429 or a timeout, marking it `faulted` so monitors do not take it for the app's
error. Nothing else rewrites a request or a response. WebSocket traffic is not covered."""

import asyncio
import contextlib
import json
import re
import sqlite3
import time
import weakref
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal, Protocol
from urllib.parse import parse_qs, urlsplit

import msgspec
from playwright.async_api import APIResponse, BrowserContext, Error, Request, Response, Route

from argus.core import traceparent
from argus.core.config import GuardPolicy, WorkspaceConfig, host_allowed
from argus.core.fingerprint import normalize_route
from argus.core.models import ApiCall, encode_json
from argus.core.sanitize import mask
from argus.store import db, events
from argus.store.cas import CAS
from argus.store.pages import page_for_path
from argus.store.signals import upsert_api_call

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CORRELATION_HEADERS = ("traceparent", "x-request-id", "x-correlation-id")
API_RESOURCE_TYPES = frozenset({"fetch", "xhr"})  # what counts as an API call on a first-party API origin
FaultKind = Literal[500, 429, "timeout"]
_FAULT_BODY = '{"errors":[{"message":"argus: injected fault"}]}'
_OP_DEF = re.compile(r"\b(query|mutation|subscription)\s+([_A-Za-z]\w*)")
_GQL_TEXT = re.compile(r"\s*(?:query|mutation|subscription|\{)")
_COMMENT = re.compile(r"#[^\n\r]*")
_AUTH_SEGMENT = re.compile(
    r"(?i)log-?in|log-?out|sign-?in|sign-?out|authori[sz]e|oauth2?|auth|sso|saml2?|sessions?|[\w-]*tokens?"
)
_AUTH_OPERATION = re.compile(r"(?i)(?:log|sign)-?(?:in|out)\w*|authenticate\w*|\w*token\w*|\w*session\w*")


class Block(msgspec.Struct, frozen=True, kw_only=True):
    """Why a request was refused. `rule` is the policy section, `entry` the deny entry or host that matched."""

    rule: str  # deny.routes, deny.graphql_operations, deny.http, staging_hosts, auth_hosts or netlayer.error
    entry: str
    method: str
    url: str  # masked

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
    api_origins: frozenset[str] = frozenset()  # normalized with origin_of
    mutations: frozenset[str] = frozenset()  # GraphQL mutation names from the code map (store.pages.mutation_names)
    signing_in: bool = False


def net_config(ws: WorkspaceConfig, policy: GuardPolicy, mutations: frozenset[str] = frozenset()) -> NetConfig:
    return NetConfig(
        policy=policy, api_origins=frozenset(origin_of(o) for o in ws.app.api_origins), mutations=mutations
    )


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
    """'*' matches any run of characters, '/' included; nothing else is special."""
    return re.compile(".*".join(re.escape(p) for p in pattern.split("*")))


def graphql_ops(path: str, body: bytes | None, query: str) -> list[tuple[str, bool]]:
    """(operation name, is a mutation by its text) for each operation a GraphQL request names, the selected one
    first; [] when the request is not GraphQL. A request is GraphQL when its JSON body (or its query string) has
    `operationName`, or `query` text that reads as a GraphQL document, or its path ends in 'graphql'."""
    docs: list[object] = []
    if body and body.lstrip()[:1] in (b"{", b"["):
        try:
            parsed = json.loads(body)
        except ValueError:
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
        out += [(n, m) for n, m in defs.items() if n != selected]
    return out


def check(policy: GuardPolicy, method: str, url: str, body: bytes | None, *, signing_in: bool) -> Block | None:
    """The first rule a request breaks, or None when it may go out."""
    m = method.upper()
    parts = urlsplit(url)
    path = parts.path or "/"
    netloc = parts.netloc.rpartition("@")[2]

    def block(rule: str, entry: str) -> Block:
        return Block(rule=rule, entry=entry, method=m, url=mask(url))

    for pattern in policy.deny.routes:
        if _glob(pattern).fullmatch(path):
            return block("deny.routes", pattern)
    if policy.deny.graphql_operations:
        names = {n for n, _ in graphql_ops(path, body, parts.query)}
        for op in policy.deny.graphql_operations:
            if op in names:
                return block("deny.graphql_operations", op)
    for h in policy.deny.http:
        if h.method in ("*", m) and _glob(h.path).fullmatch(path):
            return block("deny.http", f"{h.method} {h.path}")
    if m in READ_METHODS:
        return None
    if any(host_allowed(e, netloc) for e in policy.auth_hosts):
        return None if signing_in else block("auth_hosts", netloc)
    if not any(host_allowed(e, netloc) for e in policy.staging_hosts):
        return block("staging_hosts", netloc)
    return None


class Shape(msgspec.Struct, frozen=True, kw_only=True):
    """How a call is classified. `sensitive` calls (first-party writes that are not sign-in, session or token
    calls) are the ones probe_auth_matrix replays."""

    method: str
    path_pattern: str
    operation: str
    is_write: bool
    auth: bool
    first_party: bool
    sensitive: bool


def is_auth_call(policy: GuardPolicy, url: str, operation: str = "") -> bool:
    """A sign-in, session or token call: to a sign-in host, with such a path segment, or such an operation name."""
    parts = urlsplit(url)
    netloc = parts.netloc.rpartition("@")[2]
    return (
        any(host_allowed(e, netloc) for e in policy.auth_hosts)
        or any(_AUTH_SEGMENT.fullmatch(s) for s in parts.path.split("/") if s)
        or bool(operation and _AUTH_OPERATION.fullmatch(operation))
    )


def classify(cfg: NetConfig, method: str, url: str, body: bytes | None) -> Shape:
    m = method.upper()
    parts = urlsplit(url)
    ops = graphql_ops(parts.path, body, parts.query)
    operation = ops[0][0] if ops else ""
    is_write = (operation in cfg.mutations or ops[0][1]) if ops else m not in READ_METHODS
    auth = is_auth_call(cfg.policy, url, operation)
    first_party = origin_of(url) in cfg.api_origins
    return Shape(
        method=m,
        path_pattern=normalize_route(parts.path or "/"),
        operation=operation,
        is_write=is_write,
        auth=auth,
        first_party=first_party,
        sensitive=first_party and is_write and not auth,
    )


# ---------------------------------------------------------------- where the layer reports


class Sink(Protocol):
    """Where call shapes and refusals go. StoreSink writes them to the store."""

    def page_id(self, page_url: str) -> int | None: ...

    def record_call(self, call: ApiCall, sample: bytes | None) -> None: ...

    def record_block(self, block: Block, page_id: int | None) -> None: ...


class StoreSink:
    """Upserts `api_calls` (with a masked request sample in the CAS for sensitive calls, when a CAS is given) and
    appends a `net.blocked` run event for each refusal when a run is set."""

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
        self._pages: dict[str, int] = {}

    def page_id(self, page_url: str) -> int | None:
        path = urlsplit(page_url).path or "/"
        if path not in self._pages:
            found = page_for_path(self.conn, path)
            if found is None:
                return None
            self._pages[path] = found
        return self._pages[path]

    def record_call(self, call: ApiCall, sample: bytes | None) -> None:
        request_cas = self.cas.put(sample) if self.cas is not None and sample is not None else None
        with db.write(self.conn):
            upsert_api_call(self.conn, msgspec.structs.replace(call, request_cas=request_cas, last_build=self.build))

    def record_block(self, block: Block, page_id: int | None) -> None:
        if self.run_id is None:
            return
        payload = {"rule": block.rule, "entry": block.entry, "method": block.method, "url": block.url}
        with db.write(self.conn):
            events.append(self.conn, self.run_id, self.actor, "net.blocked", dict(payload), page_id=page_id)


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


class Net:
    """The network layer of one context; made by `install`."""

    def __init__(self, ctx: BrowserContext, cfg: NetConfig, sink: Sink | None) -> None:
        self.ctx, self.cfg, self.sink = ctx, cfg, sink
        self.blocks: deque[Block] = deque(maxlen=200)
        self.calls: deque[CallRecord] = deque(maxlen=500)
        self._bearer: dict[str, str] = {}  # origin -> last Authorization header; memory only
        self._faults: list[Fault] = []
        self._inflight: set[Request] = set()
        self._pending: dict[Request, _Pending] = {}
        self._faulted: weakref.WeakSet[Request] = weakref.WeakSet()
        self._last_activity = time.monotonic()
        self.sink_error = ""  # the last error writing to the sink, if any

    # -------------------------------------------------- route handler
    async def _route(self, route: Route, request: Request) -> None:
        try:
            await self._handle(route, request)
        except Error:  # the page or context went away while the request was held
            return
        except Exception as e:  # fail closed: a request the layer could not judge does not go out
            self._record_block(
                Block(rule="netlayer.error", entry=type(e).__name__, method=request.method, url=mask(request.url)),
                request,
            )
            with contextlib.suppress(Error):
                await route.abort("failed")

    async def _handle(self, route: Route, request: Request) -> None:
        method, url, body = request.method, request.url, request.post_data_buffer
        block = check(self.cfg.policy, method, url, body, signing_in=self.cfg.signing_in)
        if block is not None:
            self._record_block(block, request)
            await route.abort("blockedbyclient")
            return
        origin = origin_of(url)
        if origin not in self.cfg.api_origins or request.resource_type not in API_RESOURCE_TYPES:
            await route.continue_()
            return
        shape = classify(self.cfg, method, url, body)
        headers = request.headers
        if auth := headers.get("authorization"):
            self._bearer[origin] = auth
        own = headers.get("traceparent")
        tp = traceparent.parse(own) if own is not None else traceparent.new()
        sample = (
            encode_json(
                {
                    "method": shape.method,
                    "url": mask(url),
                    "body": mask(body.decode(errors="replace")) if body else None,
                }
            )
            if shape.sensitive
            else None
        )
        pending = _Pending(
            time.monotonic(), shape, tp.trace_id if tp else None, own is None, _page_url(request), sample
        )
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
            await route.continue_(headers={**headers, "traceparent": tp.header()})
        else:
            await route.continue_()

    def _record_block(self, block: Block, request: Request | None) -> None:
        self.blocks.append(block)
        if self.sink is not None:
            sink = self.sink
            self._to_sink(lambda: sink.record_block(block, sink.page_id(_page_url(request)) if request else None))

    def _to_sink(self, write: Callable[[], None]) -> None:
        """A store that cannot be written must not stall the page: the error is kept for the caller instead."""
        try:
            write()
        except (sqlite3.Error, OSError) as e:
            self.sink_error = f"{type(e).__name__}: {e}"

    # -------------------------------------------------- events
    def _on_request(self, request: Request) -> None:
        self._inflight.add(request)
        self._last_activity = time.monotonic()

    def _on_done(self, request: Request) -> None:
        self._inflight.discard(request)
        self._last_activity = time.monotonic()
        pending = self._pending.pop(request, None)
        if pending is not None and request.failure is not None:
            self._finish(pending, request.url, None, {}, request.failure)

    def _on_response(self, response: Response) -> None:
        pending = self._pending.get(response.request)
        if pending is None:
            return
        self._pending.pop(response.request)
        corr = {h: response.headers[h] for h in CORRELATION_HEADERS if h in response.headers}
        self._finish(pending, response.url, response.status, corr, "")

    def _finish(self, p: _Pending, url: str, status: int | None, corr: dict[str, str], error: str) -> None:
        s = p.shape
        self.calls.append(
            CallRecord(
                ts_ms=db.now_ms(),
                method=s.method,
                url=mask(url),
                status=status,
                duration_ms=int((time.monotonic() - p.start) * 1000),
                trace_id=p.trace_id,
                injected=p.injected,
                correlation=corr,
                operation=s.operation,
                is_write=s.is_write,
                sensitive=s.sensitive,
                error=error,
                faulted=p.faulted,
            )
        )
        if self.sink is not None:
            sink = self.sink
            self._to_sink(lambda: _record_call(sink, p, status))

    # -------------------------------------------------- public
    def drain_blocks(self) -> list[Block]:
        out = list(self.blocks)
        self.blocks.clear()
        return out

    def trace_ids(self) -> list[str]:
        """Trace ids of the calls seen so far, oldest first, without repeats."""
        return list(dict.fromkeys(c.trace_id for c in self.calls if c.trace_id))

    def faulted(self, request: Request) -> bool:
        """Whether argus failed this request on purpose (an armed fault), so its error is not the app's."""
        return request in self._faulted

    def has_bearer(self, origin: str) -> bool:
        return origin_of(origin) in self._bearer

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
        """True once no request has been in flight for `quiet_ms`; False at the timeout."""
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            self._inflight = {r for r in self._inflight if not _page_closed(r)}
            now = time.monotonic()
            if not self._inflight and now - self._last_activity >= quiet_ms / 1000:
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
        A write never follows a redirect, whose target the rules could not check. Raises Blocked."""
        block = check(self.cfg.policy, method, url, body, signing_in=self.cfg.signing_in)
        if block is not None:
            self._record_block(block, None)
            raise Blocked(block)
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        origin = origin_of(url)
        shape = classify(self.cfg, method, url, body)
        tp = None
        if origin in self.cfg.api_origins:
            if "traceparent" not in hdrs:
                tp = traceparent.new()
                hdrs["traceparent"] = tp.header()
            if "authorization" not in hdrs and origin in self._bearer:
                hdrs["authorization"] = self._bearer[origin]
        own = traceparent.parse(hdrs["traceparent"]) if "traceparent" in hdrs and tp is None else None
        start = time.monotonic()
        if shape.method not in READ_METHODS:
            max_redirects = 0
        resp = await self.ctx.request.fetch(
            url, method=shape.method, headers=hdrs, data=body, max_redirects=max_redirects, timeout=timeout_ms
        )
        corr = {h: resp.headers[h] for h in CORRELATION_HEADERS if h in resp.headers}
        trace = tp or own
        self.calls.append(
            CallRecord(
                ts_ms=db.now_ms(),
                method=shape.method,
                url=mask(url),
                status=resp.status,
                duration_ms=int((time.monotonic() - start) * 1000),
                trace_id=trace.trace_id if trace else None,
                injected=tp is not None,
                correlation=corr,
                operation=shape.operation,
                is_write=shape.is_write,
                sensitive=shape.sensitive,
            )
        )
        return resp


def _record_call(sink: Sink, p: _Pending, status: int | None) -> None:
    page_id = sink.page_id(p.page_url)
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


def _page_closed(request: Request) -> bool:
    try:
        return request.frame.page.is_closed()
    except Error:
        return False


async def install(ctx: BrowserContext, cfg: NetConfig, sink: Sink | None = None) -> Net:
    """Apply the network layer to a context before any page opens in it."""
    net = Net(ctx, cfg, sink)
    ctx.on("request", net._on_request)
    ctx.on("response", net._on_response)
    ctx.on("requestfinished", net._on_done)
    ctx.on("requestfailed", net._on_done)
    await ctx.route("**/*", net._route)
    return net
