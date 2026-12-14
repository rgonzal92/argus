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
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Sequence
from typing import Any, Literal
from urllib.parse import urlsplit

from playwright.async_api import ConsoleMessage, Error, Page, Request, Response, WebError

from argus.core.enums import SignalKind
from argus.core.fingerprint import ID_IN_TEXT, normalize_frame, normalize_route
from argus.core.models import JsonValue, MonitorHit, encode_json
from argus.core.sanitize import clean, mask, sensitive_key
from argus.integrations import audits
from argus.integrations.browser_pool import Lease, page_of
from argus.integrations.locators import LOCATOR_WCAG_PREFIX
from argus.integrations.netlayer import API_RESOURCE_TYPES, Shape, StoreSink, refused_host
from argus.store import db, events, observed, route_values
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
_UNLOAD = re.compile(
    r"(?:\[(?:Violation|Report Only)\] )?Permissions policy violation: unload is not allowed in this document\.?"
)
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
    if not isinstance(first, dict):
        return str(first)
    ext, path = first.get("extensions"), first.get("path")
    code = ext.get("code") if isinstance(ext, dict) else None
    fields = ".".join(str(x) for x in path if isinstance(x, str)) if isinstance(path, list) else ""
    return " ".join(str(x) for x in (code, fields, first.get("message")) if x)


def _graphql(body: bytes | None) -> tuple[JsonValue, str | None, str | None]:
    """Decode once for learning, error detection and response checks."""
    if not body or len(body) > JSON_CAP:
        return None, None, None
    try:
        doc = json.loads(body)
    except ValueError:
        return None, None, "invalid-json"
    replies = doc if isinstance(doc, list) else [doc]
    error = next((e for row in replies if (e := _graphql_error(row)) is not None), None)
    drift = any(isinstance(row, dict) and not row.keys() & {"data", "errors"} for row in replies)
    return doc, error, "missing-data" if drift else None


Fields = dict[str, JsonValue]
Finding = tuple[SignalKind, str, str]  # (kind, signal key, message)
DEPTH = 8
SEEN_CAP = 200  # records one reply batch may add to observed_entities


def records(doc: JsonValue, depth: int = 0, under: str = "") -> Iterator[tuple[str, Fields, str]]:
    """(id, flat scalar fields, the key it was kept under) of every object with a string or whole-number `id`, at
    any depth up to DEPTH."""
    inner: list[tuple[str, JsonValue]] = [(under, v) for v in doc] if isinstance(doc, list) else []
    if isinstance(doc, dict):
        rid = doc.get("id")
        if isinstance(rid, (str, int)) and not isinstance(rid, bool):
            yield str(rid), {k: v for k, v in doc.items() if k != "id" and not isinstance(v, (dict, list))}, under
        inner = list(doc.items())
    for key, value in inner if depth < DEPTH else ():
        yield from records(value, depth + 1, key)


def traits(fields: Fields) -> Fields:
    """The fields of a record worth keeping to find it again by a precondition's words ("a disabled rule", "a unit
    in Manual mode"): booleans and short one-word values. Never a name, free text, or a key that reads as secret."""
    return {
        k: v
        for k, v in fields.items()
        if not sensitive_key(k)
        and "name" not in k.lower()
        and (isinstance(v, bool) or (isinstance(v, str) and re.fullmatch(r"[A-Za-z][A-Za-z_-]{1,23}", v)))
    }


def _named(doc: JsonValue, depth: int = 0) -> Iterator[tuple[str, str, bool]]:
    """(key, value, is a record's id) of each scalar field, and of each key that holds a record or a list of them
    (the first one's id). Keys are compared without case, '_' and '-'."""
    for key, value in doc.items() if isinstance(doc, dict) and depth < DEPTH else ():
        first = value[0] if isinstance(value, list) and value else value
        rid = first.get("id") if isinstance(first, dict) else first
        if isinstance(rid, (str, int)) and not isinstance(rid, bool):
            yield re.sub(r"[_-]", "", key.lower()), str(rid), isinstance(first, dict)
        yield from _named(first, depth + 1)


def paths(routes: Iterable[str], doc: JsonValue) -> dict[str, str]:
    """route -> a real path, for each route with exactly one ':name' part that `doc` holds a value for: a field
    called as the name ('unitId' for ':unitId'; never a bare 'id', which any record has), else the id of a record
    kept under a key that ends as the segment before it does ('units' or 'adminUnits' for '/units/:id') or that
    the name is called after ('unit' for ':unitId'). A value that is not one plain path
    segment is no value. Nothing is made up: the id comes from the app's own reply."""
    scalars, listed, out = dict[str, str](), dict[str, str](), dict[str, str]()
    for key, value, record in _named(doc):
        (listed if record else scalars).setdefault(key, value)
    for route in routes:
        segs = route.split("/")
        at = [i for i, s in enumerate(segs) if s.startswith(":")]
        if len(at) != 1:
            continue
        name, before = (re.sub(r"[_-]", "", segs[i].lower().lstrip(":")) for i in (at[0], at[0] - 1))
        mine = (v for k, v in listed.items() if (before and k.endswith(before)) or k + "id" == name)
        found = (scalars.get(name) if name != "id" else None) or next(mine, None)
        if found and re.fullmatch(r"[\w.~-]+", found):
            out[route] = "/".join([*segs[: at[0]], found, *segs[at[0] + 1 :]])
    return out


class Watch:
    """One lease's memory of the records it read and the writes it sent."""

    def __init__(self, contract: Callable[[str, str, int], Sequence[str]] = lambda method, path, status: ()) -> None:
        self._contract = contract
        self._read: dict[str, Fields] = {}
        self._sent: dict[str, tuple[str, Fields]] = {}  # record id -> (the write's call, changed field -> old value)
        self.seen: dict[tuple[str, str], Fields] = {}  # (key, record id) -> traits, new since the Monitor took them

    def saw(
        self,
        method: str,
        path: str,
        call: str,
        write: bool,
        sent: JsonValue,
        got: JsonValue,
        *,
        request_path: str = "",
        status: int = 200,
    ) -> list[Finding]:
        """One 2xx exchange: `sent` is the request's JSON (None without one), `got` the reply's."""
        missing = [f for f in self._contract(method, path, status) if not isinstance(got, dict) or got.get(f) is None]
        out: list[Finding] = [
            (SignalKind.SCHEMA_DRIFT, f"{call}: no {f}", f"{call} answered 2xx without the required field {f}")
            for f in missing
        ]
        tail = (
            (request_path if write and request_path else path).rstrip("/").rsplit("/", 1)[-1]
        )  # a bare REST list is the records of the segment its URL ends on
        if write:
            for rid, fields, _ in list(records(sent)) or [(tail, sent if isinstance(sent, dict) else {}, "")]:
                before = self._read.get(rid, {})
                changed = {k: before[k] for k, v in fields.items() if k in before and before[k] != v}
                if changed and fields.keys() <= before.keys() | {"id"}:  # the same kind of record, not just the same id
                    self._sent[rid] = (call, changed)
            return out
        for rid, fields, under in records(got, under=tail):
            if under and (kept := traits(fields)) and len(self.seen) < SEEN_CAP:
                self.seen[under, rid] = kept
            sender, changed = self._sent.get(rid, ("", {}))
            shown = changed and changed.keys() <= fields.keys() and self._sent.pop(rid)  # else the read tells nothing
            if shown and all(fields[k] == old for k, old in changed.items()):
                names = ", ".join(sorted(changed))
                why = f"{sender} answered 2xx but did not save {names}"
                out.append((SignalKind.SILENT_WRITE, f"{sender}: {names}", why))
            self._read.setdefault(rid, {}).update(fields)
        return out


type Findings = Sequence[audits.Finding] | Callable[[], Awaitable[Sequence[audits.Finding]]]


async def _findings(source: Findings) -> Sequence[audits.Finding]:
    """Defer live checks until their turn so layout changes cannot affect earlier captures."""
    return await source() if callable(source) else source


class Monitor:
    """The monitors of one lease; made by `attach`. `drain` is the `Callable[[], list[MonitorHit]]` a session
    polls; `settle` waits for hits still being recorded (an evidence flush takes a screenshot)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        cas: CAS,
        *,
        sink: StoreSink | None = None,
        is_staging: Callable[[str], bool] = lambda _url: True,
        flush: Callable[[CAS, Page | None, str], Awaitable[tuple[str, ...]]] | None = None,
        run_id: str | None = None,
        build: str | None = None,
        slow_ms: int = SLOW_MS,
        contract: Callable[[str, str, int], Sequence[str]] = lambda method, path, status: (),
    ) -> None:
        self.conn, self.cas = conn, cas
        self._is_staging, self._capture = is_staging, flush
        self.run_id, self.build, self.slow_ms = run_id, build, slow_ms
        self.error = ""  # the last store, CAS or recorder error swallowed so the page never stalls
        sink = sink if sink is not None and sink.conn is conn else StoreSink(conn)
        self._sink, self.writes = sink, sink.writes
        self._hits: list[MonitorHit] = []
        self._seen: set[tuple[str, SignalKind, str]] = set()
        # page -> its IGNORED signals, (kind, key as made now) -> (stored key, IGNORED); read once per lease
        self._known: dict[int, dict[tuple[SignalKind, str], tuple[str, bool]]] = {}

        self.watch = Watch(contract)
        self._unset = route_values.unset(conn, run_id)  # ':name' routes with no value yet: an API reply may hold one
        self._pending: dict[
            tuple[Page | None, str], list[tuple[str | None, int | None, SignalKind, str, str, str]]
        ] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    # -------------------------------------------------- public
    def drain(self) -> list[MonitorHit]:
        out, self._hits = self._hits, []
        return out

    async def settle(self) -> None:
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.writes.flush()

    async def collect(self) -> list[MonitorHit]:
        await self.settle()
        return self.drain()

    async def audit_findings(
        self,
        url: str,
        page_id: int,
        shot: bytes,
        *,
        scan_findings: Findings,
        wcag_findings: Findings,
        layout_findings: Findings,
        flush_target: Page | None = None,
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
            frame_url=url,
            message=f"{look.ratio:.1%} differs from the baseline",
        )
        await self.observe_findings(url, await _findings(scan_findings), flush_target=flush_target)
        _, on = self._route(url)
        if on is None:
            on = page_id
            self._load_known(on)
        prior = {
            sig
            for (kind, sig), (stored, _) in self._known.get(on, {}).items()
            if kind is SignalKind.WCAG and not stored.startswith(LOCATOR_WCAG_PREFIX)
        }
        wcag = await _findings(wcag_findings)
        first = not looked and not prior
        self._record_baseline(url, [f for f in wcag if first or f.sig_key in prior])
        audited = [*await _findings(layout_findings), *[f for f in wcag if not first and f.sig_key not in prior]]
        await self.observe_findings(url, [drift, *audited] if look.drifted else audited, flush_target=flush_target)
        return look

    async def observe_findings(
        self, url: str, findings: Iterable[audits.Finding], *, flush_target: Page | None = None
    ) -> list[MonitorHit]:
        """Record DOM findings (a scan's, or an audit's) as hits on the page, sharing one evidence flush."""
        new: list[tuple[audits.Finding, str | None, int | None]] = []
        for f in findings:
            fresh, route, pid = self._claim(url, f.kind, f.sig_key)
            if fresh and not self._quiet(route, pid, f.kind, f.sig_key):
                new.append((f, route, pid))
        if not new:
            return []
        evidence = await self._flush(flush_target, f"{len(new)} finding(s), the first {new[0][0].kind}")
        return [
            self._store(
                url,
                route,
                pid,
                f.kind,
                f.sig_key,
                f"{f.rule}: {f.message} at {f.selector}",
                evidence,
                f.frame_url if f.frame_url != url else "",
            )
            for f, route, pid in new
        ]

    def _record_baseline(self, url: str, findings: Iterable[audits.Finding]) -> None:
        """Record DOM findings that are not news (first look or already stored) on their signals rows only."""
        for f in findings:
            fresh, route, pid = self._claim(url, f.kind, f.sig_key)
            if fresh and not self._quiet(route, pid, f.kind, f.sig_key):  # a row stored under an older key is refreshed
                key = (self._stored(pid, f.kind, f.sig_key) or (f.sig_key,))[0]
                self._record(route, pid, f.kind, key, _one_line(f"{f.rule}: {f.message} at {f.selector}"))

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
        if not self._is_staging(url):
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

    def _claim(self, url: str, kind: SignalKind, sig_key: str) -> tuple[bool, str | None, int | None]:
        """Whether the hit is new on its page, and the page's route (None: the page gets no signals row)."""
        route, page_id = self._route(url)
        key = (str(page_id) if page_id is not None else route or normalize_route(url), kind, sig_key)
        if key in self._seen:
            return False, route, page_id
        self._seen.add(key)
        return True, route, page_id

    def _quiet(self, route: str | None, pid: int | None, kind: SignalKind, sig_key: str) -> bool:
        """Whether a new hit matches an IGNORED signal of its page; if so, only that row is refreshed, under its
        stored key, so it stays IGNORED. Checked after `_claim`, so a recurrence in the lease writes nothing."""
        got = self._stored(pid, kind, sig_key)
        if got is not None and got[1]:
            self._record(route, pid, kind, got[0], None)
        return got is not None and got[1]

    def _stored(self, page_id: int | None, kind: SignalKind, sig_key: str) -> tuple[str, bool] | None:
        """The page's stored row for this key (a WCAG key matched as `wcag_key` makes it now): (its key, IGNORED)."""
        return self._known[page_id].get((kind, sig_key)) if page_id is not None else None

    async def _flush(self, page: Page | None, reason: str) -> tuple[str, ...]:
        try:
            return await self._capture(self.cas, page, reason) if self._capture else ()
        except (Error, OSError) as e:
            self.error = f"{type(e).__name__}: {e}"
            return ()

    def _store(
        self,
        url: str,
        route: str | None,
        pid: int | None,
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
        self._record(route, pid, kind, sig_key, hit.message)
        self._hits.append(hit)
        return hit

    def _record(self, route: str | None, found: int | None, kind: SignalKind, sig_key: str, sample: str | None) -> None:
        """Queue the upsert of the hit's signals row (none off first-party pages, where route is None)."""
        if route is None:
            return
        build, run_id = self.build, self.run_id

        def write(conn: sqlite3.Connection) -> None:
            page_id = found if found is not None else ensure_page(conn, route)
            record_signal(conn, page_id, kind, sig_key, sample=sample, build=build, run_id=run_id)

        self.writes.put(write)

    def observe_error(
        self,
        url: str,
        kind: SignalKind,
        sig_key: str,
        message: str,
        *,
        frame_url: str = "",
        flush_target: Page | None = None,
    ) -> None:
        page = flush_target
        fresh, route, pid = self._claim(url, kind, sig_key)
        if not fresh or self._quiet(route, pid, kind, sig_key):
            return

        # Playwright delivers a single console burst across separate event loop turns.
        key = (page, url)
        batch = self._pending.setdefault(key, [])
        batch.append((route, pid, kind, sig_key, message, frame_url))
        if len(batch) > 1:
            return

        def stop(*_: object) -> None:
            if self._pending.get(key) is batch:
                del self._pending[key]

        finish = self._track(page, url, stop)

        async def record() -> None:
            try:
                await asyncio.sleep(0.01)
                current = self._pending.get(key) is batch
            finally:
                stop()
                valid = finish()
            current = current and valid
            evidence = await self._flush(page if current else None, f"{kind}: {message}")
            for item_route, item_id, item_kind, sig, text, frame in batch:
                self._store(url, item_route, item_id, item_kind, sig, text, evidence, frame)

        self._spawn(record())

    def _track(self, page: Page | None, url: str, stop: Callable[..., None]) -> Callable[[], bool]:
        return lambda: True

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def observe_console(
        self, url: str, *, kind: str, text: str, frame_url: str = "", flush_target: Page | None = None
    ) -> None:
        if kind in ("warning", "error") and _UNLOAD.fullmatch(text.strip()):
            if self.run_id and self._is_staging(url):
                run_id = self.run_id
                self.writes.put(lambda c: events.record_info(c, run_id, "unload"))
            return
        if kind == "error" and not _NETWORK_CONSOLE.match(text):
            self.observe_error(
                url, console_kind(text), normalize_message(text), text, frame_url=frame_url, flush_target=flush_target
            )

    def _backend(self, reason: str) -> None:
        if run_id := self.run_id:
            self.writes.put(lambda c: events.backend(c, run_id, reason))

    def observe_failed_request(
        self,
        url: str,
        *,
        method: str,
        error_text: str,
        resource_type: str,
        call: str = "",
        relevant: bool = True,
        flush_target: Page | None = None,
    ) -> None:
        if any(a in error_text for a in OWN_ABORTS):
            return
        if relevant and resource_type in HTTP_RESOURCE_TYPES:
            self._backend("Backend request failed")
        call = call or f"{method} {normalize_route(urlsplit(url).path)}"
        self.observe_error(
            url,
            SignalKind.HTTP_ERROR,
            f"failed {call} {error_text}",
            f"{call} failed: {error_text}",
            flush_target=flush_target,
        )

    def observe_http(
        self,
        url: str,
        *,
        method: str,
        status: int,
        resource_type: str,
        elapsed_ms: int = 0,
        request_body: JsonValue = None,
        response_body: bytes | None = None,
        request_path: str = "",
        content_type: str = "",
        shape: Shape | None = None,
        flush_target: Page | None = None,
    ) -> None:
        if resource_type not in HTTP_RESOURCE_TYPES:
            return
        request_path = request_path or urlsplit(url).path
        if shape is None:
            op = request_body.get("operationName") if isinstance(request_body, dict) else None
            shape = Shape(
                method=method,
                path_pattern=normalize_route(request_path),
                operation=op if isinstance(op, str) else "",
                is_write=method not in ("GET", "HEAD") and not op,
                auth=False,
                first_party=True,
                sensitive=False,
            )
        call = shape.call_key
        if shape.backend_write:
            self._backend("Backend write observed")

        def hit(kind: SignalKind, key: str, message: str) -> None:
            if shape.backend and kind is not SignalKind.SLOW_CALL:
                self._backend("Backend response error")
            self.observe_error(url, kind, key, message, flush_target=flush_target)

        if elapsed_ms >= self.slow_ms and resource_type in API_RESOURCE_TYPES:
            hit(SignalKind.SLOW_CALL, call, f"{call} took {elapsed_ms} ms")
        body = response_body
        is_json = "json" in content_type.lower()
        if (shape.operation or shape.graphql) and (
            is_json or (status < 300 and not content_type.startswith(("text/event-stream", "multipart/")))
        ):
            doc, error, drift = _graphql(body)
            if not is_json:
                drift = "non-json" if body else None
            if error is not None:
                hit(
                    SignalKind.GRAPHQL_ERROR,
                    f"{status} {call}: {_one_line(error)[:KEY_CAP]}",
                    f"{call} returned errors (HTTP {status}): {error}",
                )
                return
            if drift and status < 300 and not shape.auth:
                hit(SignalKind.SCHEMA_DRIFT, f"{status} {call}: {drift}", f"{call} returned {drift} (HTTP {status})")
                return
            if body and len(body) <= JSON_CAP and is_json and status < 300 and not shape.auth:
                self._learn(url, shape, doc, request_body, request_path, status, flush_target)
        elif (
            status < 400
            and is_json
            and resource_type in API_RESOURCE_TYPES
            and not shape.auth
            and body
            and len(body) <= JSON_CAP
        ):
            with contextlib.suppress(ValueError):
                self._learn(url, shape, json.loads(body), request_body, request_path, status, flush_target)
        if status >= 400:
            hit(SignalKind.HTTP_ERROR, f"{status} {call}", f"{call} -> {status}")

    def _learn(
        self,
        url: str,
        shape: Shape,
        got: JsonValue,
        sent: JsonValue,
        request_path: str,
        status: int,
        flush_target: Page | None,
    ) -> None:
        if isinstance(self, LeaseMonitor):
            proof = self.lease.network.lookup
            if proof.agency and (not proof.proven or proof.failures["conflicting agency"]):
                return
        if status < 200 or status >= 300 or (isinstance(got, dict) and got.get("errors")):
            return
        call = shape.call_key
        for kind, key, message in self.watch.saw(
            shape.method,
            shape.path_pattern,
            call,
            shape.is_write,
            sent,
            got,
            request_path=request_path,
            status=status,
        ):
            if shape.backend:
                self._backend("Backend contract error")
            self.observe_error(url, kind, key, message, flush_target=flush_target)
        if rows := [(k, rid, encode_json(f).decode()) for (k, rid), f in self.watch.seen.items()]:
            if isinstance(self, LeaseMonitor) and self.lease.network.research and status != 206:
                for (entity, rid), fields in self.watch.seen.items():
                    self.lease.network.lookup.observed(entity, rid, fields)
            self.watch.seen.clear()
            self.writes.put(lambda conn: observed.record(conn, rows, self.run_id))
        # a bare REST list is the records of the segment its URL ends on
        new = {} if shape.is_write else paths(self._unset, {shape.path_pattern.rsplit("/", 1)[-1]: got})
        if new:
            self._unset = [r for r in self._unset if r not in new]
            self.writes.put(
                lambda conn: route_values.learn(conn, new.values(), "api", detail=call, run_id=self.run_id) and None
            )


class LeaseMonitor(Monitor):
    def __init__(
        self,
        lease: Lease,
        conn: sqlite3.Connection,
        cas: CAS,
        *,
        run_id: str | None,
        build: str | None,
        slow_ms: int,
        contract: Callable[[str, str, int], Sequence[str]],
    ) -> None:
        super().__init__(
            conn,
            cas,
            sink=lease.network.sink,
            is_staging=lease.network.is_staging,
            flush=lease.recorder.flush,
            run_id=run_id,
            build=build,
            slow_ms=slow_ms,
            contract=contract,
        )
        self.lease = lease
        self._started: dict[Request, float] = {}

    async def settle(self) -> None:
        # Pre-pass shares a network sink across Runs. Only this monitor knows which Run owns the count.
        if self.run_id and (count := self.lease.network.drain_telemetry()):
            run_id = self.run_id
            self.writes.put(lambda c: events.record_info(c, run_id, "telemetry", count))
        await super().settle()

    def _track(self, page: Page | None, url: str, stop: Callable[..., None]) -> Callable[[], bool]:
        if page is None:
            return lambda: False
        page.on("framenavigated", stop)

        def finish() -> bool:
            page.remove_listener("framenavigated", stop)
            return page.url == url

        return finish

    async def collect(self, page: Page | None = None) -> list[MonitorHit]:
        """Scan `page` (if given, suppressing Playwright Error on close), settle pending recordings, and drain hits."""
        if page is not None:
            with contextlib.suppress(Error):
                await self.scan(page)
        await self.settle()
        return self.drain()

    async def scan(self, page: Page) -> list[MonitorHit]:
        """Look for bad visible text and broken images in every frame; returns the new hits (also drained)."""
        return await self.observe_findings(page.url, await audits.run_in_frames(page, INVARIANTS_JS), flush_target=page)

    async def audit_page(
        self,
        page: Page,
        page_id: int,
        shot: bytes,
        *,
        viewport: Literal["1440x900", "390x844"] = "1440x900",
        tenant: str = "",
    ) -> audits.DiffResult:
        return await self.audit_findings(
            page.url,
            page_id,
            shot,
            scan_findings=lambda: audits.run_in_frames(page, INVARIANTS_JS),
            wcag_findings=lambda: audits.wcag(page),
            layout_findings=lambda: audits.layout(page),
            viewport=viewport,
            tenant=tenant,
            flush_target=page,
        )

    # -------------------------------------------------- events
    def _on_weberror(self, err: WebError) -> None:
        e, page = err.error, err.page
        top = next((ln.strip()[3:] for ln in (e.stack or "").splitlines() if ln.strip().startswith("at ")), "")
        name = e.name or "Error"
        key = f"{name}: {normalize_message(e.message)}" + (f" @ {normalize_frame(top)}" if top else "")
        where = err.location.get("url", "") if err.location else ""
        self.observe_error(
            page.url if page else "",
            SignalKind.JS_ERROR,
            key,
            f"{name}: {e.message}",
            frame_url=where if page and where != page.url else "",
            flush_target=page,
        )

    def _on_console(self, msg: ConsoleMessage) -> None:
        text = msg.text.strip().lower()
        echo = re.fullmatch(r"send to https?://([^/?#\s]+)\S* failed", text)
        if (refused_host(echo[1]) if echo else text) in self.lease.network.refused_hosts:
            return  # the page's complaint about a write argus refused: the refusal is already reported
        page = msg.page
        where = msg.location.get("url", "") if msg.location else ""
        frame_url = where if page is not None and where != page.url else ""
        self.observe_console(
            page.url if page else "", kind=msg.type, text=msg.text, frame_url=frame_url, flush_target=page
        )

    def _on_request(self, request: Request) -> None:
        if request.resource_type in API_RESOURCE_TYPES and self.lease.network.shape(request).staging:
            self._started[request] = time.monotonic()

    def _on_finished(self, request: Request) -> None:
        start = self._started.pop(request, None)
        if start is None or self.lease.network.faulted(request):
            return
        if (took := int((time.monotonic() - start) * 1000)) >= self.slow_ms:
            key = self.lease.network.shape(request).call_key
            page = page_of(request)
            self.observe_error(
                page.url if page else "", SignalKind.SLOW_CALL, key, f"{key} took {took} ms", flush_target=page
            )

    def _on_failed(self, request: Request) -> None:
        self._started.pop(request, None)
        failure, net = request.failure or "", self.lease.network
        if net.faulted(request) or net.blocked(request):
            return
        if not (shape := net.shape(request)).staging:
            return
        page = page_of(request)
        self.observe_failed_request(
            page.url if page else "",
            method=shape.method,
            error_text=failure,
            resource_type=request.resource_type,
            call=shape.call_key,
            relevant=shape.backend,
            flush_target=page,
        )

    def _on_response(self, response: Response) -> None:
        request, net = response.request, self.lease.network
        if (
            request.resource_type not in HTTP_RESOURCE_TYPES
            or net.faulted(request)
            or not (shape := net.shape(request)).staging
        ):
            return
        ctype = response.headers.get("content-type", "").lower()
        page = page_of(request)
        url = page.url if page else ""

        def report(body: bytes | None = None) -> None:
            sent = None
            if body:
                with contextlib.suppress(Error, ValueError):
                    sent = request.post_data_json if request.post_data else None
            self.observe_http(
                url,
                method=shape.method,
                status=response.status,
                resource_type=request.resource_type,
                request_path=urlsplit(request.url).path,
                request_body=sent,
                response_body=body,
                content_type=ctype,
                shape=shape,
                flush_target=page,
            )

        async def read() -> None:
            body = None
            with contextlib.suppress(Error, ValueError):
                body = await response.body()
            report(body)

        size = response.headers.get("content-length", "")
        if (shape.operation or shape.graphql) and (
            "json" in ctype or (response.status < 300 and not ctype.startswith(("text/event-stream", "multipart/")))
        ):
            if not size or (size.isdecimal() and int(size) <= JSON_CAP):
                self._spawn(read())
                return
        elif (
            response.status < 400
            and "json" in ctype
            and request.resource_type in API_RESOURCE_TYPES
            and not shape.auth
            and (
                response.headers.get("content-encoding", "identity").lower() != "identity"
                or not size.isdecimal()
                or int(size) <= JSON_CAP
            )
        ):
            self._spawn(read())
            return
        report()


def attach(
    lease: Lease,
    conn: sqlite3.Connection,
    cas: CAS,
    *,
    run_id: str | None = None,
    build: str | None = None,
    slow_ms: int = SLOW_MS,
    contract: Callable[[str, str, int], Sequence[str]] = lambda method, path, status: (),
) -> LeaseMonitor:
    """Start monitoring every page of the lease's context. Attach before the first navigation. `contract` gives
    the fields a REST call's 2xx reply must carry (method, path pattern)."""
    mon = LeaseMonitor(lease, conn, cas, run_id=run_id, build=build, slow_ms=slow_ms, contract=contract)
    ctx = lease.context
    ctx.on("weberror", mon._on_weberror)
    ctx.on("console", mon._on_console)
    ctx.on("request", mon._on_request)
    ctx.on("requestfinished", mon._on_finished)
    ctx.on("requestfailed", mon._on_failed)
    ctx.on("response", mon._on_response)
    return mon
