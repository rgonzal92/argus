"""The flight recorder (spec section 8.4): a 15-second ring of requests, responses and console lines per browser
context, flushed to the CAS with a screenshot when a monitor fires. Headers, URLs and text are masked; credential
headers are never kept. A JSON body is kept only for a first-party call, only up to 2 KB, and never for a sign-in,
session or token call, whose headers and query string are dropped as well (D2)."""

import contextlib
from collections import deque

from playwright.async_api import BrowserContext, ConsoleMessage, Error, Page, Request

from argus.core.models import JsonValue, encode_json
from argus.core.sanitize import MASK, mask, mask_json
from argus.integrations.netlayer import API_RESOURCE_TYPES, NetConfig, classify
from argus.store.cas import CAS
from argus.store.db import now_ms

WINDOW_MS = 15_000
BODY_CAP = 2048  # bytes
MAX_ENTRIES = 2000
TEXT_CAP = 1000  # characters of one console line
SECRET_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "x-auth-token", "x-csrf-token"}
)

Entry = dict[str, JsonValue]


def _headers(headers: dict[str, str]) -> dict[str, str]:
    return {k: MASK if k.lower() in SECRET_HEADERS else mask(v) for k, v in headers.items()}


def _url(url: str, auth: bool) -> str:
    base, sep, _ = url.partition("?")
    return mask(base + (f"?{MASK}" if sep else "")) if auth else mask(url)


def _json_body(data: bytes | None, content_type: str) -> str | None:
    if not data or len(data) > BODY_CAP or "json" not in content_type.lower():
        return None
    return mask_json(data.decode(errors="replace"))


class Recorder:
    """Attach to a context before its pages open; `flush` when a monitor fires."""

    def __init__(self, cfg: NetConfig, window_ms: int = WINDOW_MS) -> None:
        self.cfg, self.window_ms = cfg, window_ms
        self._ring: deque[tuple[int, Entry]] = deque(maxlen=MAX_ENTRIES)

    def attach(self, ctx: BrowserContext) -> "Recorder":
        ctx.on("request", self._on_request)
        ctx.on("requestfinished", self._on_finished)
        ctx.on("requestfailed", self._on_failed)
        ctx.on("console", self._on_console)
        return self

    def _add(self, entry: Entry) -> None:
        self._ring.append((now_ms(), entry))

    def entries(self) -> list[Entry]:
        """What happened in the last window, oldest first."""
        cutoff = now_ms() - self.window_ms
        while self._ring and self._ring[0][0] < cutoff:
            self._ring.popleft()
        return [{"t": t, **e} for t, e in self._ring]

    def _on_request(self, request: Request) -> None:
        shape = classify(self.cfg, request.method, request.url, request.post_data_buffer)
        entry: Entry = {"kind": "request", "method": shape.method, "type": request.resource_type}
        entry["url"] = _url(request.url, shape.auth)
        if not shape.auth and request.resource_type in API_RESOURCE_TYPES:
            entry["headers"] = _headers(request.headers)
            if shape.first_party:
                entry["body"] = _json_body(request.post_data_buffer, request.headers.get("content-type", ""))
        self._add(entry)

    async def _on_finished(self, request: Request) -> None:
        shape = classify(self.cfg, request.method, request.url, request.post_data_buffer)
        try:
            response = await request.response()
        except Error:  # the context closed meanwhile
            return
        if response is None:
            return
        entry: Entry = {"kind": "response", "status": response.status, "url": _url(request.url, shape.auth)}
        if not shape.auth and request.resource_type in API_RESOURCE_TYPES:
            entry["headers"] = _headers(response.headers)
            ctype = response.headers.get("content-type", "")
            size = response.headers.get("content-length", "")  # none when chunked: read, then capped
            if shape.first_party and "json" in ctype.lower() and not (size.isdigit() and int(size) > BODY_CAP):
                with contextlib.suppress(Error):  # a redirect has no body; a closed page keeps none
                    entry["body"] = _json_body(await response.body(), ctype)
        self._add(entry)

    def _on_failed(self, request: Request) -> None:
        shape = classify(self.cfg, request.method, request.url, request.post_data_buffer)
        self._add({"kind": "failed", "url": _url(request.url, shape.auth), "error": request.failure or ""})

    def _on_console(self, message: ConsoleMessage) -> None:
        where = message.location.get("url", "") if message.location else ""
        self._add({"kind": "console", "type": message.type, "text": mask(message.text)[:TEXT_CAP], "url": mask(where)})

    async def flush(self, cas: CAS, page: Page | None, reason: str) -> tuple[str, ...]:
        """Store the ring as JSON, and a screenshot when the page is still open; returns their CAS hashes."""
        doc = {"reason": mask(reason), "window_ms": self.window_ms, "flushed_ms": now_ms(), "entries": self.entries()}
        out = [cas.put(encode_json(doc))]
        if page is not None and not page.is_closed():
            with contextlib.suppress(Error):  # the page closed meanwhile
                out.append(cas.put(await page.screenshot(type="png")))
        return tuple(out)
