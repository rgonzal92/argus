"""Navigation macros (spec section 8.5): replay a stored list of `{op, target, value}` steps, and harvest the
steps a session took since its last goto into a new, unverified macro.

Replay waits after each step on the network layer's own idle signal (`Net.idle`), never Playwright's
`networkidle`, finds each intent through `locators.resolve` (healing as needed), and books the outcome with
`record_replay`: a clean replay verifies the macro for the build, a failed one unverifies it; a macro that writes
is replayed only by a write probe. Harvest never keeps a password field's value or any step the masker would change."""

import asyncio
import contextlib
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, Frame, Page
from playwright.async_api import Locator as Target

from argus.core.enums import MacroOp
from argus.core.models import JsonValue, MacroStep, NavMacro
from argus.core.sanitize import mask
from argus.integrations.browser_pool import Lease
from argus.integrations.locators import TEST_ID, LocatorMiss, resolve
from argus.integrations.netlayer import is_staging
from argus.integrations.reach import declared, redirect
from argus.store import events, route_values
from argus.store.navigation import record_replay, save_macro
from argus.store.pages import page_for_path, route
from argus.store.write_queue import awrite

REPLAY_QUIET_MS = 50  # a replay step counts as settled after this long without a request in flight
STEP_TIMEOUT_MS = 5_000
_POLL_S = 0.05


@dataclass(frozen=True)
class Taken:
    """A step a session took. `secret` marks a fill of a password field."""

    step: MacroStep
    ts_ms: int
    secret: bool = False


@dataclass(frozen=True)
class Replay:
    ok: bool
    steps_done: int
    error: str = ""
    requested: str = ""


def first_line(e: BaseException) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0]


async def act(target: Target, op: MacroOp, value: str, timeout_ms: float = STEP_TIMEOUT_MS) -> None:
    """Perform a click, fill or select on one element."""
    if op is MacroOp.CLICK:
        await target.click(timeout=timeout_ms)
    elif op is MacroOp.FILL:
        await target.fill(value, timeout=timeout_ms)
    elif op is MacroOp.SELECT:
        await target.select_option(value, timeout=timeout_ms)
    else:
        raise ValueError(f"{op} does not act on an element")


RENDERED = r"""el => {
    const ids = new Set();
    for(let node=el; node; node=node.parentElement) {
        for(const id of [node.dataset.id,node.dataset.itemid,node.dataset.recordId,
            node.origin===location.origin && node.pathname]) if(id) ids.add(id);
    }
    const overlay = el.closest('dialog,[role="dialog"],[role="alertdialog"],[popover]');
    const label = overlay && (overlay.getAttribute("aria-label") ||
        overlay.querySelector('h1,h2,h3,[role="heading"]')?.innerText || overlay.innerText);
    const visible = node => node.checkVisibility({opacityProperty:true,visibilityProperty:true})
        && !node.closest('[hidden],[inert],[aria-hidden="true"]')
        && !/rgba\(.*?, 0\)$/.test(getComputedStyle(node).color);
    const rendered = visible(el) && [...el.querySelectorAll('*')].every(n=>!n.textContent.trim() || visible(n));
    const field = el.closest('[data-testid],[aria-label],[id]');
    const names = field ? [field.dataset.testid,field.getAttribute("aria-label"),field.id].filter(Boolean) : [];
    return [label, [...ids], rendered ? el.innerText.trim().replace(/\s+/g, " ") : "", names];
}"""

_ELIGIBLE = (
    """(elements, [text, section]) => elements.flatMap((el,i)=>{
    const [overlay,ids,value]=("""
    + RENDERED
    + """)(el);
    if (value!==text) return [];
    if (!section) return [i];
    if (el.closest('details[open],dialog[open],[role="dialog"][aria-modal="true"]')) return [i];
    for(const control of document.querySelectorAll('[aria-controls]')){
        const target=document.getElementById(control.getAttribute('aria-controls'));
        if(target?.contains(el) && target.checkVisibility({opacityProperty:true,visibilityProperty:true})
           && control.matches('[aria-expanded=true],[aria-selected=true]')) return [i];
    }
    return [];
})"""
)


async def wait_for_text(
    page: Page,
    text: str,
    timeout_ms: float = STEP_TIMEOUT_MS,
    *,
    exact: bool = False,
    section: bool = False,
    bug: bool = False,
    accepts: Callable[[str], bool] | None = None,
    scope: Target | None = None,
) -> tuple[Frame, Target]:
    """Require a unique exact rendered result across eligible frames."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        found: list[tuple[Frame, Target]] = []
        for frame in page.frames[:1] if scope or (exact and accepts and not section and not bug) else page.frames:
            if accepts and not scope and not accepts(frame.url):
                continue
            with contextlib.suppress(Error):
                matches = (scope or frame).get_by_text(text, exact=exact)
                if scope:
                    matches = matches.or_(scope.filter(has_text=re.compile("^" + re.escape(text) + "$")))
                matches = matches.filter(visible=True)
                if not (count := await matches.count()):
                    continue
                if not exact:
                    return frame, matches.first
                for i in range(count):
                    candidate = matches.nth(i) if i else matches.first
                    if await candidate.evaluate(
                        "(el,args)=>(" + _ELIGIBLE + ")([el],args).length", [text, section], timeout=timeout_ms or 1
                    ):
                        found.append((frame, candidate))
        if len(found) == 1:
            if scope:
                owner = await (await found[0][1].element_handle(timeout=timeout_ms)).owner_frame()
                if not owner or (accepts and not accepts(owner.url)):
                    raise TimeoutError("Wait for the exact rendered text on the target screen")
                return owner, found[0][1]
            return found[0]
        if time.monotonic() >= deadline:
            if scope:
                if await scope.count() != 1 or not await scope.is_visible():
                    raise TimeoutError(
                        "Scope is missing, hidden or ambiguous. Take a new snapshot and choose one visible record."
                    )
                if found:
                    raise TimeoutError(f"{len(found)} exact matches in this scope. Choose a more specific element.")
                raise TimeoutError(
                    "No exact visible match in this scope. Check the text and the selected row in a new snapshot."
                )
            raise TimeoutError(f"Wait for the exact rendered text {text!r} in one visible location")
        await asyncio.sleep(_POLL_S)


def page_id_of(conn: sqlite3.Connection, page: Page) -> int | None:
    """The stored page the browser is on, by its URL path; None off the app (about:blank, data: URLs)."""
    return page_for_path(conn, page.url) if page.url.startswith(("http://", "https://")) else None


def path_of(page: Page) -> str:
    """The URL path the browser is on, or its whole URL off the app (about:blank, data: URLs), cut to 200 chars."""
    return (urlsplit(page.url).path if page.url.startswith(("http://", "https://")) else page.url)[:200]


async def settled(lease: Lease, *, check_error: bool = False, **timing: int) -> None:
    idle = await lease.network.idle(**timing)
    if isinstance(lease, Lease):
        if lease.tenant_matches and not await lease.tenant_matches():
            raise LocatorMiss("QA agency unconfirmed")
        if lease.network.research and (not idle or (lease.network.incomplete and not check_error)):
            raise LocatorMiss("Incomplete lookup")


async def run_step(
    conn: sqlite3.Connection,
    lease: Lease,
    step: MacroStep,
    *,
    base_url: str,
    fallback_page_id: int,
    build: str | None = None,
    run_id: str | None = None,
    actor: str = "daemon",
    timeout_ms: float = STEP_TIMEOUT_MS,
    accepts: Callable[[str], bool] | None = None,
) -> str:
    """Return the requested URL for the caller to check once this step settles."""
    page = await lease.page()
    if step.op is MacroOp.GOTO:
        if not declared(
            conn, step.target, run_id, lease.network.cfg.route_params if isinstance(lease, Lease) else None
        ):
            raise LocatorMiss(route_values.entry_instruction(conn, step.target) or "No current route declaration")
        url = urljoin(base_url, step.target)
        await page.goto(url, timeout=timeout_ms)
        return url if isinstance(lease, Lease) else ""
    if step.op is MacroOp.PRESS:
        await page.keyboard.press(step.value)
    elif step.op is MacroOp.WAIT:
        if step.value == "idle":
            await settled(lease, timeout_ms=int(timeout_ms))
        else:
            scoped = None
            if step.target:
                hit = await resolve(conn, page, fallback_page_id, step.target, build=build, run_id=run_id, actor=actor)
                if hit.healed or hit.anchor != TEST_ID:
                    raise LocatorMiss("Scoped waits require a fresh check")
                scoped = hit.target
            await wait_for_text(
                page,
                step.value,
                timeout_ms,
                scope=scoped,
                exact=bool(scoped or accepts) or (isinstance(lease, Lease) and lease.network.research),
                accepts=accepts,
                section=bool(accepts and "#" in (route(conn, fallback_page_id) or "")),
            )
    else:
        page_id = page_id_of(conn, page) or fallback_page_id
        found = await resolve(conn, page, page_id, step.target, build=build, run_id=run_id, actor=actor)
        await act(found.target, step.op, step.value, timeout_ms)
    return ""


async def replay(
    conn: sqlite3.Connection,
    lease: Lease,
    macro: NavMacro,
    *,
    base_url: str,
    build: str | None = None,
    run_id: str | None = None,
    actor: str = "daemon",
    quiet_ms: int = REPLAY_QUIET_MS,
    timeout_ms: float = STEP_TIMEOUT_MS,
    allow_writes: bool = False,
    landed: Callable[[str], Awaitable[bool]] | None = None,
) -> Replay:
    """Run the macro's steps in the lease's page, stopping at the first that fails, and book the outcome. A macro
    that writes is refused, unbooked, unless `allow_writes`: only a write probe, inside `watch_creates`, sets it."""
    if macro.writes and not allow_writes:
        return Replay(False, 0, f"macro {macro.name!r} writes; only a write probe replays it")

    def matches(url: str) -> bool:
        host = (route(conn, macro.target_page_id) or "").partition("#")[0]
        return is_staging(lease.network.cfg, url) and (
            route(conn, page_for_path(conn, url) or -1) == host
            or bool(
                requested and urlsplit(requested).path == host and redirect(lease.network.cfg, base_url, requested, url)
            )
        )

    done, error, requested = 0, "", ""
    try:
        for step in macro.steps:
            source = await run_step(
                conn,
                lease,
                step,
                base_url=base_url,
                fallback_page_id=macro.target_page_id,
                build=build,
                run_id=run_id,
                actor=actor,
                timeout_ms=timeout_ms,
                accepts=matches if landed and step == macro.steps[-1] and macro.assert_text else None,
            )
            await settled(lease, quiet_ms=quiet_ms, timeout_ms=int(timeout_ms))
            if step.op is not MacroOp.WAIT:
                requested = redirect(lease.network.cfg, base_url, source, (await lease.page()).url) if source else ""
            done += 1
        if landed and not await landed(requested):
            error = "macro ended on another page"
    except (LocatorMiss, Error, TimeoutError) as e:
        error = mask(first_line(e))
    ok = done == len(macro.steps) and not error
    async with awrite(conn):
        record_replay(conn, macro.name, ok, build)
        if run_id is not None:
            payload: dict[str, JsonValue] = {"name": macro.name, "ok": ok, "steps_done": done, "error": error}
            events.append(conn, run_id, actor, "macro.replayed", payload, page_id=macro.target_page_id)
    return Replay(ok, done, error, requested)


async def harvest(
    conn: sqlite3.Connection,
    taken: Sequence[Taken],
    *,
    writes: bool,
    name: str,
    target_page_id: int,
    source_run: str | None = None,
    assert_text: str | None = None,
) -> NavMacro | None:
    """Store the steps since the last goto as an unverified macro; None when none are left. A password fill or
    a step the masker would change is left out. `writes`: a write call went out since that goto."""
    start = max((i for i, t in enumerate(taken) if t.step.op is MacroOp.GOTO), default=0)
    steps = tuple(
        t.step
        for t in taken[start:]
        if not t.secret and mask(t.step.value) == t.step.value and mask(t.step.target) == t.step.target
    )
    if not steps:  # none, or every one left out: an empty macro would replay as a pass on about:blank
        return None
    macro = NavMacro(name=name, target_page_id=target_page_id, steps=steps, writes=writes, assert_text=assert_text)
    async with awrite(conn):
        save_macro(conn, macro, source_run=source_run)
    return macro
