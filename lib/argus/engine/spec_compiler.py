"""`run compile-spec` (roadmap 3.F), 0 tokens: navigation macros become a Playwright `.spec.ts` and a pytest file on
Playwright's async API; the API calls seen on the macros' pages become cURL commands and a HAR 1.2 log. An intent
becomes its cached locator's first anchor (test id, role and name, CSS, component) inside its frameLocator chain; a
wait becomes expect(...).toBeVisible(). Bodies come from the masked CAS samples and are masked again; no header but
Content-Type, and no cookie, is ever written. The pytest emitter (`_pytest_file`) is the first cut of spec 13."""

import json
import re
import shlex
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import NamedTuple
from urllib.parse import parse_qsl, urljoin, urlsplit

from argus.core.enums import MacroOp
from argus.core.models import FRAME_SEP, ApiCall, JsonValue, Locator, NavMacro, Struct
from argus.core.sanitize import mask, mask_json
from argus.engine.ports import ac_macro_prefix
from argus.store import runs
from argus.store.cas import CAS
from argus.store.navigation import get_locator, macro_by_name, macro_names
from argus.store.pages import page_for_path
from argus.store.signals import calls_for_page

_q = json.dumps  # a JSON string is a valid TypeScript and Python string literal
TS, PY = 0, 1  # the columns of the templates below
# A frame hop, then each anchor ({0}, {1}: its arguments), then each step ({t}: the target, {v}: the value, {m}: the
# message for an intent without a cached locator), as (TypeScript, Python).
_FRAME = (".frameLocator({0})", ".frame_locator({0})")
_ANCHORS = {
    "test_id": (".getByTestId({0})", ".get_by_test_id({0})"),
    "role": (".getByRole({0}, {{ name: {1}, exact: true }})", ".get_by_role({0}, name={1}, exact=True)"),
    "css": (".locator({0})", ".locator({0})"),
    "text": (".getByText({0}).first()", ".get_by_text({0}).first"),
}
_STEPS = {
    "goto": ("await page.goto({v});", "await page.goto({v})"),
    "click": ("await {t}.click();", "await {t}.click()"),
    "fill": ("await {t}.fill({v});", "await {t}.fill({v})"),
    "select": ("await {t}.selectOption({v});", "await {t}.select_option({v})"),
    "press": ("await page.keyboard.press({v});", "await page.keyboard.press({v})"),
    "visible": ("await expect({t}).toBeVisible();", "await expect({t}).to_be_visible()"),
    "idle": ('await page.waitForLoadState("networkidle");', 'await page.wait_for_load_state("networkidle")'),
    "missing": ("throw new Error({m});", "raise LookupError({m})"),
}
_Target = tuple[tuple[str, ...], str, tuple[str, ...]]  # frame chain, anchor, its arguments


class Bundle(Struct, frozen=True):
    playwright: str  # one .spec.ts
    curl: str  # one command per API call, each under a '# METHOD path -> status' line
    har: dict[str, JsonValue]  # HAR 1.2
    pytest: str | None = None  # None when there is no test to emit


class _Step(NamedTuple):
    op: str  # a key of _STEPS
    target: _Target | None = None
    value: str = ""


def compile(
    conn: sqlite3.Connection, cas: CAS, *, base_url: str, run_id: str | None = None, macros: Sequence[str] = ()
) -> Bundle:
    """Compile the named macros, plus those a Run recorded (its harvests, and its ticket's AC macros)."""
    names = list(dict.fromkeys([*macros, *(_run_macros(conn, run_id) if run_id else [])]))
    tests, pages = [], []
    for name in names:
        macro = macro_by_name(conn, name)
        if macro is None:
            raise LookupError(f"no macro named {name!r}")
        steps, seen = _steps(conn, macro, base_url)
        tests.append((name, steps))
        pages += [p for p in seen if p not in pages]
    calls = [(c, _sample(cas, c)) for p in pages for c in calls_for_page(conn, p)]
    entries: list[JsonValue] = [_har_entry(c, sample, base_url) for c, sample in calls]
    return Bundle(
        playwright=_playwright_file(tests),
        pytest=_pytest_file(tests) if tests else None,
        curl="\n".join(_curl(c, sample, base_url) for c, sample in calls),
        har={"log": {"version": "1.2", "creator": {"name": "argus", "version": "2"}, "entries": entries}},
    )


def _run_macros(conn: sqlite3.Connection, run_id: str) -> list[str]:
    run = runs.get(conn, run_id)
    if run is None:
        raise LookupError(f"no run {run_id}")
    prefix = ac_macro_prefix(run.ticket_key) if run.ticket_key else None
    return macro_names(conn, source_run=run_id, prefix=prefix)


def _steps(conn: sqlite3.Connection, macro: NavMacro, base_url: str) -> tuple[list[_Step], list[int]]:
    """The macro's steps, each intent resolved on the page the browser is on then (as macros.run_step does), and
    the pages it visits."""
    page_id, pages, out = macro.target_page_id, [macro.target_page_id], []
    for step in macro.steps:
        value = mask(step.value)
        if step.op is MacroOp.GOTO:
            url = urljoin(base_url, step.target)
            page_id = page_for_path(conn, urlsplit(url).path) or macro.target_page_id
            pages += [page_id] if page_id not in pages else []
            out.append(_Step("goto", value=mask(url)))
        elif step.op is MacroOp.PRESS:
            out.append(_Step("press", value=value))
        elif step.op is MacroOp.WAIT and not step.target:
            out.append(_Step("idle") if value == "idle" else _Step("visible", ((), "text", (value,))))
        else:
            loc = get_locator(conn, page_id, step.target) or get_locator(conn, macro.target_page_id, step.target)
            target = _target(loc) if loc else None
            op = "visible" if step.op is MacroOp.WAIT else step.op.value
            out.append(_Step(op, target, value) if target else _Step("missing", value=step.target))
    return out, pages


def _target(loc: Locator) -> _Target | None:
    frames = tuple(f for f in loc.frame_chain.split(FRAME_SEP) if f)
    if loc.test_id:
        return frames, "test_id", (loc.test_id,)
    if loc.aria_role and loc.aria_name:
        return frames, "role", (loc.aria_role, loc.aria_name)
    if loc.stable_selector:
        return frames, "css", (loc.stable_selector,)
    if loc.component_ref:
        return frames, "css", (f"[data-component={_q(loc.component_ref)}]",)
    return None


def _render(lang: int, s: _Step) -> str:
    t = ""
    if s.target:
        frames, anchor, args = s.target
        t = "page" + "".join(_FRAME[lang].format(_q(f)) for f in frames) + _ANCHORS[anchor][lang].format(*map(_q, args))
    return _STEPS[s.op][lang].format(t=t, v=_q(s.value), m=_q(f"no cached locator for intent {_q(s.value)}"))


def _playwright_file(tests: list[tuple[str, list[_Step]]]) -> str:
    out = ['import { expect, test } from "@playwright/test";']
    for name, steps in tests:
        out += ["", f"test({_q(name)}, async ({{ page }}) => {{", *(f"  {_render(TS, s)}" for s in steps), "});"]
    return "\n".join(out) + "\n"


def _pytest_file(tests: list[tuple[str, list[_Step]]]) -> str:
    """The pytest target: one async test per macro (a repeated function name gets _2, _3 ...)."""
    out = [
        '"""Generated by argus on Playwright\'s async API; `page` is pytest-playwright-asyncio\'s fixture."""',
        "",
        "import pytest",
        "from playwright.async_api import Page, expect",
    ]
    used: set[str] = set()
    for name, steps in tests:
        fn = base = "test_" + (re.sub(r"\W+", "_", name.lower()).strip("_") or "macro")
        n = 1
        while fn in used:  # 'a-b' and 'a b' are two macros with one function name
            n += 1
            fn = f"{base}_{n}"
        used.add(fn)
        out += ["", "", "@pytest.mark.asyncio", f"async def {fn}(page: Page) -> None:"]
        out += [f"    {_render(PY, s)}" for s in steps] or ["    pass"]
    return "\n".join(out) + "\n"


def _sample(cas: CAS, call: ApiCall) -> dict[str, JsonValue]:
    """The call's recorded request (method, url, body), or {} without one."""
    try:
        doc = json.loads(cas.get(call.request_cas)) if call.request_cas else {}
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _request(call: ApiCall, sample: dict[str, JsonValue], base_url: str) -> tuple[str, str | None, str]:
    """URL, body and body MIME type, masked. A sample's headers are never read."""
    url, body = sample.get("url"), sample.get("body")
    body = mask_json(body) if isinstance(body, str) and body else None
    mime = "application/json" if body and body.lstrip()[:1] in ("{", "[") else "application/x-www-form-urlencoded"
    return mask(url) if isinstance(url, str) else urljoin(base_url, call.path_pattern), body, mime


def _curl(call: ApiCall, sample: dict[str, JsonValue], base_url: str) -> str:
    url, body, mime = _request(call, sample, base_url)
    cmd = f"curl -X {call.method} {shlex.quote(url)}"
    if body is not None:
        cmd += f" -H {shlex.quote(f'Content-Type: {mime}')} --data-raw {shlex.quote(body)}"
    return f"# {call.method} {call.path_pattern} -> {call.last_status or '?'}\n{cmd}"


def _har_entry(call: ApiCall, sample: dict[str, JsonValue], base_url: str) -> dict[str, JsonValue]:
    url, body, mime = _request(call, sample, base_url)
    started = datetime.fromtimestamp(call.last_seen_ms / 1000, UTC).isoformat(timespec="milliseconds")
    query = [{"name": k, "value": v} for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True)]
    request: dict[str, JsonValue] = {"method": call.method, "url": url, "httpVersion": "HTTP/1.1", "cookies": []}
    request |= {"headers": [], "queryString": query, "headersSize": -1, "bodySize": 0}
    if body is not None:
        request |= {"headers": [{"name": "Content-Type", "value": mime}], "bodySize": len(body.encode())}
        request["postData"] = {"mimeType": mime, "text": body}
    response: dict[str, JsonValue] = {"status": call.last_status or 0, "statusText": "", "httpVersion": "HTTP/1.1"}
    response |= {"cookies": [], "headers": [], "content": {"size": -1, "mimeType": ""}, "redirectURL": ""}
    response |= {"headersSize": -1, "bodySize": -1}
    timings = {"send": 0, "wait": 0, "receive": 0}
    head: dict[str, JsonValue] = {"startedDateTime": started.replace("+00:00", "Z"), "time": 0, "cache": {}}
    return head | {"request": request, "response": response, "timings": timings}
