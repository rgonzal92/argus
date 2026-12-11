"""Passive monitors (spec section 8.6), always on for a lease: uncaught errors and promise rejections, console
errors (a hydration warning becomes `hydration` instead), first-party HTTP responses of 400 or more, GraphQL
`errors[]`, calls slower than 3 s and failed requests, plus `scan` after an action for visible `NaN`, `undefined`,
`[object Object]`, raw translation keys and broken images in every frame.

A hit is new once per lease for its page, kind and `sig_key` (numbers, ids and query strings normalized away). A
new hit flushes the lease's flight recorder into the CAS and upserts a `signals` row on its page. `drain` returns
the hits since the previous drain. Requests the network layer aborted (the deny list) or failed on purpose (an
armed fault) are not the app's failures; the page's own reaction to a fault still is."""

import asyncio
import contextlib
import json
import re
import sqlite3
import time
from collections.abc import Coroutine, Iterable
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import ConsoleMessage, Error, Page, Request, Response, WebError

from argus.core.config import host_allowed
from argus.core.enums import SignalKind
from argus.core.fingerprint import ID_IN_TEXT, normalize_frame, normalize_route
from argus.core.models import MonitorHit
from argus.core.sanitize import clean, mask
from argus.integrations.audits import Finding, run_in_frames
from argus.integrations.browser_pool import Lease
from argus.integrations.netlayer import API_RESOURCE_TYPES, graphql_ops, origin_of
from argus.store import db
from argus.store.cas import CAS
from argus.store.pages import ensure_page, page_for_path
from argus.store.signals import record_signal
from argus.store.write_queue import WriteQueue

SLOW_MS = 3000
JSON_CAP = 256 * 1024  # bytes of a GraphQL response read for errors[]
MESSAGE_CAP = 300  # characters of a hit's message
KEY_CAP = 200  # characters of the message part of a sig_key
HTTP_RESOURCE_TYPES = API_RESOURCE_TYPES | {"document"}
# Aborted by the page (a navigation cancels its requests) or by argus's own deny list: not the app's failures.
OWN_ABORTS = ("net::ERR_ABORTED", "net::ERR_BLOCKED_BY_CLIENT")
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


def _call_key(method: str, url: str, operation: str) -> str:
    return " ".join(p for p in (method.upper(), normalize_route(urlsplit(url).path or "/"), operation) if p)


def _page_of(request: Request) -> Page | None:
    try:
        return request.frame.page
    except Error:  # a worker's request has no frame
        return None


def _operation(request: Request) -> str:
    parts = urlsplit(request.url)
    ops = graphql_ops(parts.path, request.post_data_buffer, parts.query)
    return ops[0][0] if ops else ""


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


def _graphql_error(body: bytes | None) -> str | None:
    """The first message of a GraphQL errors[] in a JSON body, else of an error inside its data; None when neither."""
    if not body or len(body) > JSON_CAP:
        return None
    try:
        doc = json.loads(body)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    errors = doc.get("errors")
    if not isinstance(errors, list) or not errors:
        return _data_error(doc.get("data"))
    first = errors[0]
    return str(first.get("message") or "") if isinstance(first, dict) else str(first)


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
    ) -> None:
        self.lease, self.conn, self.cas = lease, conn, cas
        self.run_id, self.build, self.slow_ms = run_id, build, slow_ms
        self.error = ""  # the last store, CAS or recorder error swallowed so the page never stalls
        self.writes = WriteQueue(conn)  # signals rows are queued: a store held elsewhere never stalls the page
        self._hits: list[MonitorHit] = []
        self._seen: set[tuple[str, SignalKind, str]] = set()
        self._pages: dict[str, int | None] = {}  # normalized route -> page; None: added on the first signal
        self._started: dict[Request, float] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    # -------------------------------------------------- public
    def drain(self) -> list[MonitorHit]:
        out, self._hits = self._hits, []
        return out

    async def settle(self) -> None:
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.writes.flush()

    async def scan(self, page: Page) -> list[MonitorHit]:
        """Look for bad visible text and broken images in every frame; returns the new hits (also drained)."""
        return await self.report(page, await run_in_frames(page, INVARIANTS_JS))

    async def report(self, page: Page, findings: Iterable[Finding]) -> list[MonitorHit]:
        """Record DOM findings (a scan's, or an audit's) as hits on the page, sharing one evidence flush."""
        url = page.url
        new: list[tuple[Finding, str | None]] = []
        for f in findings:
            fresh, route = self._claim(url, f.kind, f.sig_key)
            if fresh:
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

    # -------------------------------------------------- recording
    def _first_party(self, url: str) -> bool:
        netloc = urlsplit(url).netloc.rpartition("@")[2]
        cfg = self.lease.network.cfg
        return origin_of(url) in cfg.api_origins or any(host_allowed(e, netloc) for e in cfg.policy.staging_hosts)

    def _route(self, url: str) -> str | None:
        """The normalized route of a first-party URL (None otherwise), its page looked up once."""
        path = urlsplit(url).path or "/"
        route = normalize_route(path)
        if not self._first_party(url):
            return None
        if route not in self._pages:
            try:
                self._pages[route] = page_for_path(self.conn, path)
            except sqlite3.Error as e:
                self.error = f"{type(e).__name__}: {e}"
                return None
        return route

    def _claim(self, url: str, kind: SignalKind, sig_key: str) -> tuple[bool, str | None]:
        """Whether the hit is new on its page, and the page's route (None: the page gets no signals row)."""
        route = self._route(url)
        page_id = self._pages.get(route) if route else None
        key = (str(page_id) if page_id is not None else route or normalize_route(url), kind, sig_key)
        if key in self._seen:
            return False, route
        self._seen.add(key)
        return True, route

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
        if route is not None:
            found, build, run_id = self._pages.get(route), self.build, self.run_id

            def write(conn: sqlite3.Connection) -> None:
                page_id = found if found is not None else ensure_page(conn, route)
                record_signal(conn, page_id, kind, sig_key, sample=hit.message, build=build, run_id=run_id)

            self.writes.put(write)
        self._hits.append(hit)
        return hit

    def _hit(self, page: Page | None, kind: SignalKind, sig_key: str, message: str, frame_url: str = "") -> None:
        url = page.url if page is not None else ""
        fresh, route = self._claim(url, kind, sig_key)
        if not fresh:
            return

        async def record() -> None:
            evidence = await self._flush(page, f"{kind}: {message}")
            self._store(url, route, kind, sig_key, message, evidence, frame_url)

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
        page = msg.page
        where = msg.location.get("url", "") if msg.location else ""
        frame_url = where if page is not None and where != page.url else ""
        self._hit(page, console_kind(msg.text), normalize_message(msg.text), msg.text, frame_url)

    def _on_request(self, request: Request) -> None:
        if request.resource_type in API_RESOURCE_TYPES and self._first_party(request.url):
            self._started[request] = time.monotonic()

    def _on_finished(self, request: Request) -> None:
        start = self._started.pop(request, None)
        if start is None:
            return
        took = int((time.monotonic() - start) * 1000)
        if took >= self.slow_ms:
            key = _call_key(request.method, request.url, _operation(request))
            self._hit(_page_of(request), SignalKind.SLOW_CALL, key, f"{key} took {took} ms")

    def _on_failed(self, request: Request) -> None:
        self._started.pop(request, None)
        failure = request.failure or ""
        if not self._first_party(request.url) or any(a in failure for a in OWN_ABORTS):
            return
        if self.lease.network.faulted(request):
            return
        if mask(request.url) in {b.url for b in self.lease.network.blocks}:  # the network layer refused it
            return
        call = _call_key(request.method, request.url, _operation(request))
        self._hit(_page_of(request), SignalKind.HTTP_ERROR, f"failed {call} {failure}", f"{call} failed: {failure}")

    def _on_response(self, response: Response) -> None:
        request = response.request
        if request.resource_type not in HTTP_RESOURCE_TYPES or not self._first_party(request.url):
            return
        if self.lease.network.faulted(request):
            return
        operation = _operation(request)
        if operation and "json" in response.headers.get("content-type", ""):
            self._spawn(self._check_graphql(response, operation))
        elif response.status >= 400:
            self._http_error(response, operation)

    def _http_error(self, response: Response, operation: str) -> None:
        call = _call_key(response.request.method, response.url, operation)
        status = response.status
        self._hit(_page_of(response.request), SignalKind.HTTP_ERROR, f"{status} {call}", f"{call} -> {status}")

    async def _check_graphql(self, response: Response, operation: str) -> None:
        body, size = None, response.headers.get("content-length") or "0"
        if size.isdigit() and int(size) <= JSON_CAP:  # no header (chunked): read, then capped by _graphql_error
            with contextlib.suppress(Error):  # the page or context closed meanwhile
                body = await response.body()
        error = _graphql_error(body)
        if error is None:
            if response.status >= 400:
                self._http_error(response, operation)
            return
        call = _call_key(response.request.method, response.url, operation)
        key = f"{response.status} {call}: {normalize_message(error)}"
        message = f"{call} returned errors (HTTP {response.status}): {error}"
        self._hit(_page_of(response.request), SignalKind.GRAPHQL_ERROR, key, message)


def attach(
    lease: Lease,
    conn: sqlite3.Connection,
    cas: CAS,
    *,
    run_id: str | None = None,
    build: str | None = None,
    slow_ms: int = SLOW_MS,
) -> Monitor:
    """Start monitoring every page of the lease's context. Attach before the first navigation."""
    mon = Monitor(lease, conn, cas, run_id=run_id, build=build, slow_ms=slow_ms)
    ctx = lease.context
    ctx.on("weberror", mon._on_weberror)
    ctx.on("console", mon._on_console)
    ctx.on("request", mon._on_request)
    ctx.on("requestfinished", mon._on_finished)
    ctx.on("requestfailed", mon._on_failed)
    ctx.on("response", mon._on_response)
    return mon
