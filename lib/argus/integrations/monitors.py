"""Passive monitors (spec section 8.6), always on for a lease: uncaught errors and promise rejections, console
errors (a hydration warning becomes `hydration` instead), first-party HTTP responses of 400 or more, GraphQL
`errors[]`, a 2xx GraphQL answer that breaks the contract (`schema_drift`: not JSON, invalid JSON, or neither data
nor errors), calls slower than 3 s and failed requests, plus `scan` after an action for visible `NaN`,
`undefined`, `[object Object]`, raw translation keys and broken images in every frame.

A hit is new once per lease for its page, kind and `sig_key` (numbers, ids and query strings normalized away). A
new hit flushes the lease's flight recorder into the CAS and upserts a `signals` row on its page; one matching an
IGNORED signal only refreshes that row. `drain` returns the hits since the previous drain. Requests the network
layer aborted (the deny list) or failed on purpose (an armed fault) are not the app's failures; the page's own
reaction to a fault still is."""

import asyncio
import contextlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Coroutine, Iterable, Sequence
from typing import Any, Literal
from urllib.parse import urlsplit

from playwright.async_api import ConsoleMessage, Error, Page, Request, Response, WebError

from argus.core.enums import SignalKind
from argus.core.fingerprint import ID_IN_TEXT, normalize_frame, normalize_route
from argus.core.models import JsonValue, MonitorHit, encode_json
from argus.core.sanitize import clean, mask
from argus.integrations import audits, watch
from argus.integrations.browser_pool import Lease, page_of
from argus.integrations.locators import LOCATOR_WCAG_PREFIX
from argus.integrations.netlayer import API_RESOURCE_TYPES, Shape, StoreSink
from argus.store import db, observed, route_values
from argus.store.cas import CAS
from argus.store.pages import ensure_page
from argus.store.signals import has_baseline, known_keys, record_signal

SLOW_MS = 3000
JSON_CAP = 256 * 1024  # bytes of a GraphQL response read for errors[]
MESSAGE_CAP = 300  # characters of a hit's message
KEY_CAP = 200  # characters of the message part of a sig_key
HTTP_RESOURCE_TYPES = API_RESOURCE_TYPES | {"document"}
# Aborted by the page (a navigation cancels its requests); refusals by argus are suppressed via net.blocked(request).
OWN_ABORTS = ("net::ERR_ABORTED",)
_HYDRATION = re.compile(
    r"(?i)hydrat|did not match\. server|server[- ]rendered (?:html|text)|does not match (?:the )?server"
)
_NETWORK_CONSOLE = re.compile(r"Failed to load resource\b")  # the browser's echo of a failed request
_URL = re.compile(r"\bhttps?://[^\s'\")]+")
_NUMBER = re.compile(r"\d+")

INVARIANTS_JS = r"""
const SKIP = 'script,style,noscript,template,textarea,code,pre,[contenteditable]';
const BAD = [['NaN', /(^|[^\w.])NaN(?!\w)/], ['undefined', /(^|[^\w.])undefined(?!\w)/],
  ['object-object', /\[object Object\]/]];
const KEY = /^[a-z][a-zA-Z0-9_]*(\.[a-zA-Z0-9_]+){2,}$/;  // three or more dotted segments, nothing else
const NOT_KEY = /\.(com|net|org|io|dev|app|html?|m?js|json|css|png|jpe?g|svg|gif|txt|pdf|md|py|tsx?)$/;
if (document.body) {
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const el = n.parentElement, t = n.data.trim();
    if (!t || !el || el.closest(SKIP) || !visible(el)) continue;
    const snippet = t.replace(/\s+/g, ' ').slice(0, 80);
    for (const [rule, re] of BAD) if (re.test(t)) add('bad_text', rule, el, `visible text "${snippet}"`);
    if (KEY.test(t) && !NOT_KEY.test(t)) add('bad_text', 'i18n-key', el, `raw translation key "${snippet}"`);
  }
  for (const img of document.images)
    if (img.complete && img.naturalWidth === 0 && img.getAttribute('src') && visible(img))
      add('broken_image', 'broken-image', img, `image failed to load: ${img.currentSrc || img.src}`);
}
return out;
"""


def normalize_message(text: str) -> str:
    """One masked line with URLs reduced to their route, and every UUID, hex id and number replaced by '#'."""
    line = " ".join(mask(clean(text)).split())
    line = _URL.sub(lambda m: normalize_route(m.group(0)), line)
    return _NUMBER.sub("#", ID_IN_TEXT.sub("#", line))[:KEY_CAP]


def console_kind(text: str) -> SignalKind:
    return SignalKind.HYDRATION if _HYDRATION.search(text) else SignalKind.CONSOLE_ERROR


def _one_line(text: str) -> str:
    return " ".join(mask(clean(text)).split())[:MESSAGE_CAP]


def _data_error(obj: object, depth: int = 0) -> str | None:
    """An error a 200 answer carries inside its data: a field's own errors[], or an RFC 7807 problem object (a
    status of 400 or more, or a type named ...Error, ...ProblemDetails or ...Failure, with its text). Looks four
    levels deep and at twenty items of a list, so a large grid answer costs next to nothing."""
    if depth > 4 or not isinstance(obj, dict | list):
        return None
    if isinstance(obj, list):
        return next((e for x in obj[:20] if (e := _data_error(x, depth + 1))), None)
    if isinstance(errors := obj.get("errors"), list) and errors:
        first = errors[0]
        return str(
            first.get("detail") or first.get("message") or first.get("title") or first
            if isinstance(first, dict)
            else first
        )
    status, kind = obj.get("status"), obj.get("__typename")
    text = obj.get("detail") or obj.get("message") or obj.get("title")
    typed = isinstance(kind, str) and kind.endswith(("Error", "ProblemDetails", "Failure"))
    if text and (typed or (isinstance(status, int) and not isinstance(status, bool) and status >= 400)):
        return f"{kind if typed else status}: {text}"
    return next((e for v in obj.values() if (e := _data_error(v, depth + 1))), None)


def _graphql_error(doc: JsonValue) -> str | None:
    if not isinstance(doc, dict):
        return None
    errors = doc.get("errors")
    if not isinstance(errors, list) or not errors:
        return _data_error(doc.get("data"))
    first = errors[0]
    return str(first.get("message") or "") if isinstance(first, dict) else str(first)


def _graphql(body: bytes | None) -> tuple[JsonValue, str | None, str | None]:
    """Decode once for learning, error detection and response checks."""
    if not body or len(body) > JSON_CAP:
        return None, None, None
    try:
        doc = json.loads(body)
    except ValueError:
        return None, None, "invalid-json"
    drift = "missing-data" if isinstance(doc, dict) and not doc.keys() & {"data", "errors"} else None
    return doc, _graphql_error(doc), drift


class Monitor:
    """The monitors of one lease; made by `attach`. `drain` is the `Callable[[], list[MonitorHit]]` a session
    polls; `settle` waits for hits still being recorded (an evidence flush takes a screenshot)."""

    def __init__(
        self,
        lease: Lease,
        conn: sqlite3.Connection,
        cas: CAS,
        *,
        run_id: str | None = None,
        build: str | None = None,
        slow_ms: int = SLOW_MS,
        contract: Callable[[str, str, int], Sequence[str]] = lambda method, path, status: (),
    ) -> None:
        self.lease, self.conn, self.cas = lease, conn, cas
        self.run_id, self.build, self.slow_ms = run_id, build, slow_ms
        self.error = ""  # the last store, CAS or recorder error swallowed so the page never stalls
        sink = s if (s := lease.network.sink) is not None and s.conn is conn else StoreSink(conn)
        self._sink, self.writes = sink, sink.writes
        self._hits: list[MonitorHit] = []
        self._seen: set[tuple[str, SignalKind, str]] = set()
        # page -> its IGNORED signals, (kind, key as made now) -> (stored key, IGNORED); read once per lease
        self._known: dict[int, dict[tuple[SignalKind, str], tuple[str, bool]]] = {}
        self._started: dict[Request, float] = {}
        self.watch = watch.Watch(contract)
        self._unset = route_values.unset(conn)  # ':name' routes with no value yet: an API reply may hold one
        self._pending: dict[tuple[Page | None, str], list[tuple[str | None, SignalKind, str, str, str]]] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    # -------------------------------------------------- public
    def drain(self) -> list[MonitorHit]:
        out, self._hits = self._hits, []
        return out

    async def settle(self) -> None:
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.writes.flush()

    async def collect(self, page: Page | None = None) -> list[MonitorHit]:
        """Scan `page` (if given, suppressing Playwright Error on close), settle pending recordings, and drain hits."""
        if page is not None:
            with contextlib.suppress(Error):
                await self.scan(page)
        await self.settle()
        return self.drain()

    async def scan(self, page: Page) -> list[MonitorHit]:
        """Look for bad visible text and broken images in every frame; returns the new hits (also drained)."""
        return await self._report(page, await audits.run_in_frames(page, INVARIANTS_JS))

    async def audit_page(
        self,
        page: Page,
        page_id: int,
        shot: bytes,
        *,
        viewport: Literal["1440x900", "390x844"] = "1440x900",
        tenant: str = "",
    ) -> audits.DiffResult:
        """Full Pre-pass Page audit: visual baseline diff, DOM scan, layout, and first-look WCAG baselining."""
        looked = has_baseline(self.conn, page_id)
        look = await audits.perceptual_diff(
            self.conn, self.cas, page_id, viewport, shot, tenant=tenant, build=self.build
        )
        drift = audits.Finding(
            kind=SignalKind.VISUAL_DRIFT,
            rule="baseline",
            selector="",
            frame_url=page.url,
            message=f"{look.ratio:.1%} differs from the baseline",
        )
        await self.scan(page)
        _, on = self._route(page.url)
        if on is None:
            on = page_id
            self._load_known(on)
        prior = {
            sig
            for (kind, sig), (stored, _) in self._known.get(on, {}).items()
            if kind is SignalKind.WCAG and not stored.startswith(LOCATOR_WCAG_PREFIX)
        }
        wcag = await audits.wcag(page)
        first = not looked and not prior
        self._record_baseline(page.url, [f for f in wcag if first or f.sig_key in prior])
        audited = [*await audits.layout(page), *[f for f in wcag if not first and f.sig_key not in prior]]
        await self._report(page, [drift, *audited] if look.drifted else audited)
        return look

    async def _report(self, page: Page, findings: Iterable[audits.Finding]) -> list[MonitorHit]:
        """Record DOM findings (a scan's, or an audit's) as hits on the page, sharing one evidence flush."""
        url = page.url
        new: list[tuple[audits.Finding, str | None]] = []
        for f in findings:
            fresh, route = self._claim(url, f.kind, f.sig_key)
            if fresh and not self._quiet(route, f.kind, f.sig_key):
                new.append((f, route))
        if not new:
            return []
        evidence = await self._flush(page, f"{len(new)} finding(s), the first {new[0][0].kind}")
        return [
            self._store(
                url,
                route,
                f.kind,
                f.sig_key,
                f"{f.rule}: {f.message} at {f.selector}",
                evidence,
                f.frame_url if f.frame_url != url else "",
            )
            for f, route in new
        ]

    def _record_baseline(self, url: str, findings: Iterable[audits.Finding]) -> None:
        """Record DOM findings that are not news (first look or already stored) on their signals rows only."""
        for f in findings:
            fresh, route = self._claim(url, f.kind, f.sig_key)
            if fresh and not self._quiet(route, f.kind, f.sig_key):  # a row stored under an older key is refreshed
                key = (self._stored(route, f.kind, f.sig_key) or (f.sig_key,))[0]
                self._record(route, f.kind, key, _one_line(f"{f.rule}: {f.message} at {f.selector}"))

    # -------------------------------------------------- recording
    def _load_known(self, page_id: int) -> None:
        if page_id not in self._known:
            ignored = known_keys(self.conn, page_id, statuses=["IGNORED"])
            self._known[page_id] = {
                (k, audits.wcag_key(s) if k is SignalKind.WCAG else s): (s, (k, s) in ignored)
                for k, s in sorted(known_keys(self.conn, page_id), key=lambda r: (r in ignored, r))
            }

    def _route(self, url: str) -> tuple[str | None, int | None]:
        """(normalized route, page_id) for a Staging URL, caching route lookups in `_sink` and IGNORED keys once."""
        if not self.lease.network.is_staging(url):
            return None, None
        route = normalize_route(urlsplit(url).path or "/")
        try:
            page_id = self._sink.page_id(url)
            if page_id is not None:
                self._load_known(page_id)
        except sqlite3.Error as e:
            self.error = f"{type(e).__name__}: {e}"
            return None, None
        return route, page_id

    def _claim(self, url: str, kind: SignalKind, sig_key: str) -> tuple[bool, str | None]:
        """Whether the hit is new on its page, and the page's route (None: the page gets no signals row)."""
        route, page_id = self._route(url)
        key = (str(page_id) if page_id is not None else route or normalize_route(url), kind, sig_key)
        if key in self._seen:
            return False, route
        self._seen.add(key)
        return True, route

    def _quiet(self, route: str | None, kind: SignalKind, sig_key: str) -> bool:
        """Whether a new hit matches an IGNORED signal of its page; if so, only that row is refreshed, under its
        stored key, so it stays IGNORED. Checked after `_claim`, so a recurrence in the lease writes nothing."""
        got = self._stored(route, kind, sig_key)
        if got is not None and got[1]:
            self._record(route, kind, got[0], None)
        return got is not None and got[1]

    def _stored(self, route: str | None, kind: SignalKind, sig_key: str) -> tuple[str, bool] | None:
        """The page's stored row for this key (a WCAG key matched as `wcag_key` makes it now): (its key, IGNORED)."""
        page_id = self._sink._pages.get(route) if route else None
        return self._known[page_id].get((kind, sig_key)) if page_id is not None else None

    async def _flush(self, page: Page | None, reason: str) -> tuple[str, ...]:
        try:
            return await self.lease.recorder.flush(self.cas, page, reason)
        except (Error, OSError) as e:
            self.error = f"{type(e).__name__}: {e}"
            return ()

    def _store(
        self,
        url: str,
        route: str | None,
        kind: SignalKind,
        sig_key: str,
        message: str,
        evidence: tuple[str, ...],
        frame_url: str = "",
    ) -> MonitorHit:
        hit = MonitorHit(
            kind=kind,
            sig_key=sig_key,
            message=_one_line(message),
            url=mask(url),
            ts_ms=db.now_ms(),
            frame_url=mask(frame_url),
            evidence_cas=evidence,
        )
        self._record(route, kind, sig_key, hit.message)
        self._hits.append(hit)
        return hit

    def _record(self, route: str | None, kind: SignalKind, sig_key: str, sample: str | None) -> None:
        """Queue the upsert of the hit's signals row (none off first-party pages, where route is None)."""
        if route is None:
            return
        found, build, run_id = self._sink._pages.get(route), self.build, self.run_id

        def write(conn: sqlite3.Connection) -> None:
            page_id = found if found is not None else ensure_page(conn, route)
            record_signal(conn, page_id, kind, sig_key, sample=sample, build=build, run_id=run_id)

        self.writes.put(write)

    def _hit(self, page: Page | None, kind: SignalKind, sig_key: str, message: str, frame_url: str = "") -> None:
        url = page.url if page is not None else ""
        fresh, route = self._claim(url, kind, sig_key)
        if not fresh or self._quiet(route, kind, sig_key):
            return

        # Playwright delivers a single console burst across separate event loop turns.
        key = (page, url)
        batch = self._pending.setdefault(key, [])
        batch.append((route, kind, sig_key, message, frame_url))
        if len(batch) > 1:
            return

        def stop(*_: object) -> None:
            if self._pending.get(key) is batch:
                del self._pending[key]

        if page is not None:
            page.on("framenavigated", stop)

        async def record() -> None:
            try:
                await asyncio.sleep(0.01)
                current = self._pending.get(key) is batch and page is not None and page.url == url
            finally:
                stop()
                if page is not None:
                    page.remove_listener("framenavigated", stop)
            evidence = await self._flush(page if current else None, f"{kind}: {message}")
            for item_route, item_kind, sig, text, frame in batch:
                self._store(url, item_route, item_kind, sig, text, evidence, frame)

        self._spawn(record())

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -------------------------------------------------- events
    def _on_weberror(self, err: WebError) -> None:
        e, page = err.error, err.page
        top = next((ln.strip()[3:] for ln in (e.stack or "").splitlines() if ln.strip().startswith("at ")), "")
        name = e.name or "Error"
        key = f"{name}: {normalize_message(e.message)}" + (f" @ {normalize_frame(top)}" if top else "")
        where = err.location.get("url", "") if err.location else ""
        self._hit(page, SignalKind.JS_ERROR, key, f"{name}: {e.message}", where if page and where != page.url else "")

    def _on_console(self, msg: ConsoleMessage) -> None:
        if msg.type != "error" or _NETWORK_CONSOLE.match(msg.text):
            return
        if any(host in msg.text.lower() for host in self.lease.network.refused_hosts):
            return  # the page's complaint about a write argus refused: the refusal is already reported
        page = msg.page
        where = msg.location.get("url", "") if msg.location else ""
        frame_url = where if page is not None and where != page.url else ""
        self._hit(page, console_kind(msg.text), normalize_message(msg.text), msg.text, frame_url)

    def _on_request(self, request: Request) -> None:
        if request.resource_type in API_RESOURCE_TYPES and self.lease.network.shape(request).staging:
            self._started[request] = time.monotonic()

    def _on_finished(self, request: Request) -> None:
        start = self._started.pop(request, None)
        if start is None or self.lease.network.faulted(request):
            return
        if (took := int((time.monotonic() - start) * 1000)) >= self.slow_ms:
            key = self.lease.network.shape(request).call_key
            self._hit(page_of(request), SignalKind.SLOW_CALL, key, f"{key} took {took} ms")

    def _on_failed(self, request: Request) -> None:
        self._started.pop(request, None)
        failure, net = request.failure or "", self.lease.network
        if net.faulted(request) or net.blocked(request) or any(a in failure for a in OWN_ABORTS):
            return
        if not (shape := net.shape(request)).staging:
            return
        call = shape.call_key
        self._hit(page_of(request), SignalKind.HTTP_ERROR, f"failed {call} {failure}", f"{call} failed: {failure}")

    def _on_response(self, response: Response) -> None:
        request, net = response.request, self.lease.network
        if (
            request.resource_type not in HTTP_RESOURCE_TYPES
            or net.faulted(request)
            or not (shape := net.shape(request)).staging
        ):
            return
        ctype = response.headers.get("content-type", "").lower()
        # a 2xx non-JSON answer is drift unless it streams (a subscription's events, @defer's parts)
        streams = ctype.startswith(("text/event-stream", "multipart/"))
        if shape.operation and ("json" in ctype or (response.status < 300 and not streams)):
            self._spawn(self._check_graphql(response, shape, "json" in ctype))
        elif response.status >= 400:
            self._http_error(response, shape)
        elif "json" in ctype and request.resource_type in API_RESOURCE_TYPES and not shape.auth:
            self._spawn(self._learn_rest(response, shape))

    async def _learn_rest(self, response: Response, shape: Shape) -> None:
        size = response.headers.get("content-length", "")
        if (
            response.headers.get("content-encoding", "identity").lower() == "identity"
            and size.isdecimal()
            and int(size) > JSON_CAP
        ):
            return
        with contextlib.suppress(Error, ValueError):
            body = await response.body()
            if len(body) <= JSON_CAP:
                self._learn(response, shape, json.loads(body))

    def _learn(self, response: Response, shape: Shape, got: JsonValue) -> None:
        with contextlib.suppress(Error, ValueError):
            sent = response.request.post_data_json if response.request.post_data else None
            call = shape.call_key
            for kind, key, message in self.watch.saw(
                shape.method,
                shape.path_pattern,
                call,
                shape.is_write,
                sent,
                got,
                request_path=urlsplit(response.request.url).path,
                status=response.status,
            ):
                self._hit(page_of(response.request), kind, key, message)
            if rows := [(k, rid, encode_json(f).decode()) for (k, rid), f in self.watch.seen.items()]:
                self.watch.seen.clear()
                self.writes.put(lambda conn: observed.record(conn, rows))
            # a bare REST list is the records of the segment its URL ends on
            new = {} if shape.is_write else watch.paths(self._unset, {shape.path_pattern.rsplit("/", 1)[-1]: got})
            if new:
                self._unset = [r for r in self._unset if r not in new]
                self.writes.put(lambda conn: route_values.learn(conn, new.values(), "api", detail=call) and None)

    def _http_error(self, response: Response, shape: Shape) -> None:
        call, status = shape.call_key, response.status
        self._hit(page_of(response.request), SignalKind.HTTP_ERROR, f"{status} {call}", f"{call} -> {status}")

    async def _check_graphql(self, response: Response, shape: Shape, is_json: bool) -> None:
        body, size = None, response.headers.get("content-length") or "0"
        if size.isdigit() and int(size) <= JSON_CAP:  # no header (chunked): read, then capped by _graphql_error
            with contextlib.suppress(Error):  # the page or context closed meanwhile
                body = await response.body()
        status, call = response.status, shape.call_key
        doc, error, drift = _graphql(body)
        if not is_json:
            drift = "non-json" if body else None
        if error is not None:
            key, message = f"{status} {call}: {normalize_message(error)}", f"{call} returned errors (HTTP {status})"
            self._hit(page_of(response.request), SignalKind.GRAPHQL_ERROR, key, f"{message}: {error}")
        elif status >= 400:
            self._http_error(response, shape)
        elif drift and status < 300 and not shape.auth:
            key, message = f"{status} {call}: {drift}", f"{call} returned {drift} (HTTP {status})"
            self._hit(page_of(response.request), SignalKind.SCHEMA_DRIFT, key, message)
        elif body and len(body) <= JSON_CAP and is_json and status < 300 and not shape.auth:
            self._learn(response, shape, doc)


def attach(
    lease: Lease,
    conn: sqlite3.Connection,
    cas: CAS,
    *,
    run_id: str | None = None,
    build: str | None = None,
    slow_ms: int = SLOW_MS,
    contract: Callable[[str, str, int], Sequence[str]] = lambda method, path, status: (),
) -> Monitor:
    """Start monitoring every page of the lease's context. Attach before the first navigation. `contract` gives
    the fields a REST call's 2xx reply must carry (method, path pattern)."""
    mon = Monitor(lease, conn, cas, run_id=run_id, build=build, slow_ms=slow_ms, contract=contract)
    ctx = lease.context
    ctx.on("weberror", mon._on_weberror)
    ctx.on("console", mon._on_console)
    ctx.on("request", mon._on_request)
    ctx.on("requestfinished", mon._on_finished)
    ctx.on("requestfailed", mon._on_failed)
    ctx.on("response", mon._on_response)
    return mon
