"""The `browser` command handlers (spec section 8.3), transport-neutral: the daemon maps each command onto a method
of a Session bound to the command's lease, and passes the returned text to the model.

An element is named by a ref from the latest snapshot (`page.get_by_ref`) or by an intent from the locator cache.
A command that works on an intent confirms its locator; a ref that works is turned into anchors and offered back as
a new intent, so the step can be replayed. Actions answer with what changed in the page structure since the model
last saw it; goto, snapshot and wait answer with a snapshot. Every output lists, first, the monitor hits since the
previous command (from the `drain` callable the session was given, after its `scan` looked the page over) and the
network layer's refusals, and goes through `snapshot.render`. The steps since the last goto, and whether a write
call went out since, are kept for `harvest`; goto never replays a macro that writes.

Probes are run through the `run_probe` callback passed to `Session`; with none given, `probe` says so."""

import json
import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, Frame, Page, Response
from playwright.async_api import Locator as Target

from argus.core.enums import MacroOp
from argus.core.models import Locator, MacroStep, MonitorHit, NavMacro, Struct, encode_json
from argus.core.sanitize import MASK, mask
from argus.integrations.browser_pool import Lease
from argus.integrations.locators import REF, LocatorMiss, Resolved, anchors_from_ref, claim, resolve
from argus.integrations.macros import (
    RENDERED as RENDERED,
)
from argus.integrations.macros import (
    Replay,
    Taken,
    act,
    first_line,
    harvest,
    page_id_of,
    path_of,
    replay,
    wait_for_text,
)
from argus.integrations.netlayer import Block, is_staging, origin_of
from argus.integrations.reach import arrival, checked_missing, declared, learn, redirect
from argus.integrations.snapshot import diff, render, snapshot
from argus.store import research, route_values
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.navigation import macro_for_page, save_locator
from argus.store.pages import resolve_page, target_path
from argus.store.write_queue import awrite


class PageMonitor(Protocol):
    """Seam between Session and Monitor: collect hits after each command and settle when the Lease drops."""

    async def collect(self, page: Page | None = None) -> Sequence[MonitorHit]: ...
    async def settle(self) -> None: ...


ProbeRunner = Callable[["Session", str, str | None], Awaitable[str]]  # (session, name, form) -> rendered findings
Found = tuple[Target, Resolved | None, Locator | None]  # an element, its resolved intent, or the anchors of its ref
SETTLE_QUIET_MS = 100  # an action counts as settled after this long without a request in flight
ACTION_TIMEOUT_MS = 5_000
CHANGE_TOKENS = 400
MAX_NOTE_LINES = 12
MAX_BATCH = 20
BATCH_OPS = {  # op: (takes a target, takes a value), as a BROWSER_STEP records them
    "goto": (True, False),
    "click": (True, False),
    "fill": (True, True),
    "select": (True, True),
    "press": (False, True),
    "wait": (False, True),
}
_MASKED_INPUT_JS = "el => el.type === 'password' || (el.autocomplete || '').includes('password')"


def batch_steps(raw: bytes) -> list[tuple[str, str, str]]:
    """A `browser batch`'s steps: a JSON list of 1 to MAX_BATCH {"op", "target", "value"} objects, where each op of
    BATCH_OPS has the fields it takes. Raises ValueError, naming the first bad step, before any step runs."""
    try:
        items = json.loads(raw or b"null")
    except ValueError:
        raise ValueError("browser batch: standard input is not JSON") from None
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
        raise ValueError(f'browser batch: give a JSON list of 1 to {MAX_BATCH} {{"op", "target", "value"}} steps')
    steps = []
    for i, item in enumerate(items, 1):
        op = item.get("op") if isinstance(item, dict) else None
        if op not in BATCH_OPS:
            raise ValueError(f"browser batch: step {i}: op is one of {', '.join(BATCH_OPS)}")
        fields = [f for f, takes in zip(("target", "value"), BATCH_OPS[op], strict=True) if takes]
        if op == "wait" and "target" in item:
            fields.append("target")
        blank_ok = {"value"} if op == "fill" else set()  # a fill may clear its field
        if set(item) != {"op", *fields} or not all(
            isinstance(item[f], str) and (item[f] or f in blank_ok) for f in fields
        ):
            raise ValueError(f"browser batch: step {i} ({op}) takes {' and '.join(fields)}, each a non-empty string")
        steps.append((op, item.get("target", ""), item.get("value", "")))
    return steps


class SessionError(Exception):
    """A command that could not run: an unknown ref or intent, a failed action, an unknown probe."""


Collected = tuple[Sequence[MonitorHit], int | None, str]


class ActResult(Struct, frozen=True):
    value: str
    secret: bool = False
    stored_intent: str | None = None
    offered: Locator | None = None
    healed: str | None = None
    a11y_regressed: bool = False


class Browser(Protocol):
    async def open(self, url: str) -> None: ...
    async def missing(self) -> str: ...
    async def replay(self, macro: NavMacro) -> Replay: ...
    async def press(self, key: str) -> None: ...
    async def wait_text(self, what: str) -> None: ...
    async def screenshot(self, scope: str | None = None, *, refs: str = "") -> bytes: ...
    async def snapshot(self, scope: str | None = None, depth: int | None = None, *, refs: str = "") -> str: ...
    async def eval(self, expression: str, scope: str | None = None, *, refs: str = "") -> object: ...
    async def act(self, op: MacroOp, element: str, value: str, *, refs: str = "") -> ActResult: ...
    async def settle(self, quiet_ms: int | None = SETTLE_QUIET_MS, *, reuse: bool = False) -> bool: ...
    async def collect(self) -> Collected: ...
    def allowed_writes(self) -> int: ...
    def drain_blocks(self) -> Sequence[Block]: ...


@contextmanager
def _errors(operation: str = "") -> Iterator[None]:
    try:
        yield
    except (Error, TimeoutError, LocatorMiss) as e:
        raise SessionError(operation + first_line(e)) from None


@dataclass
class LeaseBrowser:
    """Playwright operations for one Session on its current page."""

    lease: Lease
    conn: sqlite3.Connection
    base_url: str
    run_id: str | None
    build: str | None
    actor: str
    monitor: PageMonitor | None
    timeout_ms: int = ACTION_TIMEOUT_MS
    _response: Response | None = None
    frame_url: str = ""
    mode: str = ""
    fields: tuple[str, ...] = ()
    records: tuple[str, ...] = ()
    live: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    proof: tuple[Page, Frame, str, str, Target, object] | None = None
    requested: str = ""
    _settled_page: Page | None = None

    async def snapshot(self, scope: str | None = None, depth: int | None = None, *, refs: str = "") -> str:
        with _errors("snapshot: "):
            page = await self.lease.page()
            target = (await self.resolve(page, scope, refs, False))[0] if scope is not None else None
            return await self._snapshot(page, target, depth)

    async def _snapshot(self, page: Page, target: Target | None, depth: int | None) -> str:
        try:
            return await snapshot(page, target, depth)
        except Error:  # the page navigated under the snapshot: wait for the new document once
            if target is not None or depth is not None:
                raise
            await page.wait_for_load_state(timeout=self.timeout_ms)
            return await snapshot(page, target, depth)

    async def resolve(self, page: Page, element: str, text: str, offer: bool) -> Found:
        """The element, and either the resolved intent or (when `offer`) the anchors offered for a ref."""
        page_id = page_id_of(self.conn, page)
        if REF.fullmatch(element):
            target = page.get_by_ref(element)
            try:
                found = await target.count() == 1
            except Error:
                found = False
            if not found:
                raise SessionError(f"ref {element} is not in the latest snapshot; take a new snapshot")
            offered = (
                await anchors_from_ref(page, page_id, element, text)
                if offer and (page_id is not None or text)
                else None
            )
            return target, None, offered
        if page_id is None:
            raise SessionError(f"intent {element!r}: this page is not a stored page; name the element by ref")
        try:
            found_intent = await resolve(
                self.conn,
                page,
                page_id,
                element,
                build=self.build,
                run_id=self.run_id,
                actor=self.actor,
            )
        except LocatorMiss as e:
            raise SessionError(str(e)) from None
        return found_intent.target, found_intent, None

    async def act(self, op: MacroOp, element: str, value: str, *, refs: str = "") -> ActResult:
        with _errors():
            page = await self.lease.page()
            target, found, offered = await self.resolve(page, element, refs, True)
            if isinstance(self.lease, Lease):
                frame = await (await target.element_handle(timeout=self.timeout_ms)).owner_frame()
                self.frame_url = frame.url if frame else page.url
            self.requested = ""
            if op in (MacroOp.SELECT, MacroOp.FILL) and isinstance(self.lease, Lease):
                self.lease.network.lookup.traits.clear()
            safe, secret = await self._perform(target, op, element, value)
        if found is None:
            return ActResult(value=safe, secret=secret, offered=offered)
        async with awrite(self.conn):
            save_locator(self.conn, found.stored, self.build, run_id=self.run_id)
        return ActResult(
            value=safe,
            secret=secret,
            stored_intent=element,
            healed=found.anchor if found.healed else None,
            a11y_regressed=found.a11y_regressed,
        )

    async def _perform(self, target: Target, op: MacroOp, element: str, value: str) -> tuple[str, bool]:
        secret = False
        if op is MacroOp.FILL:
            try:
                secret = bool(await target.evaluate(_MASKED_INPUT_JS))
            except Error:
                secret = True  # unknown: treat as a password
        try:
            await act(target, op, value, self.timeout_ms)
        except Error as e:
            why = "secret input failed" if secret else first_line(e)
            raise SessionError(f"{op} {element}: {why}") from None
        return (MASK if secret else value), secret

    async def settle(self, quiet_ms: int | None = SETTLE_QUIET_MS, *, reuse: bool = False) -> bool:
        with _errors():
            page = await self.lease.page()
            if reuse and page is self._settled_page:
                return True
            net = self.lease.network
            settled = (
                await net.idle(timeout_ms=self.timeout_ms)
                if quiet_ms is None
                else await net.idle(quiet_ms, self.timeout_ms)
            )
            self._settled_page = page if settled else None
            return settled

    async def collect(self) -> Collected:
        with _errors():
            page = await self.lease.page()
            hits = await self.monitor.collect(page) if self.monitor is not None else ()
            pid, path = page_id_of(self.conn, page), path_of(page)
            leased = self.conn.execute(
                "SELECT page_id FROM run_pages WHERE lease_id=?", (str(self.lease.lease_id),)
            ).fetchone()
            if isinstance(self.lease, Lease) and self.lease.tenant_matches and not await self.lease.tenant_matches():
                raise SessionError("QA agency unconfirmed")
            pid = arrival(
                self.conn,
                self.lease.network.cfg,
                self.base_url,
                self.requested,
                page.url,
                pid,
                leased[0] if leased else None,
            )
            await learn(self.conn, page, self.lease.network.cfg, self.run_id)
            return hits, pid, path

    async def open(self, url: str) -> None:
        self._response, self.requested = None, ""
        if not declared(self.conn, url, self.run_id, self.lease.network.cfg.route_params):
            raise SessionError(
                route_values.entry_instruction(self.conn, url)
                or "No current route declaration. Follow a link from the app."
            )
        with _errors():
            self._response = await (await self.lease.page()).goto(url, timeout=self.timeout_ms)

            if self.lease.network.cfg.redirects:
                await self.settle()
            self.requested = redirect(self.lease.network.cfg, self.base_url, url, (await self.lease.page()).url)

    async def missing(self) -> str:
        with _errors():
            return await checked_missing(self.lease, await self.lease.page(), self._response)

    async def replay(self, macro: NavMacro) -> Replay:
        self._response, self.requested = None, ""
        with _errors():
            done = await replay(
                self.conn, self.lease, macro, base_url=self.base_url, build=self.build, run_id=self.run_id
            )
            self.requested = done.requested
            return done

    async def press(self, key: str) -> None:
        self.requested = ""
        with _errors(f"press {key}: "):
            await (await self.lease.page()).keyboard.press(key)

    async def wait_text(self, what: str) -> None:
        with _errors():
            await wait_for_text(await self.lease.page(), what, self.timeout_ms)

    async def assertion(self, what: str, scope: str | None, refs: str) -> None:
        page = await self.lease.page()
        with _errors():
            target = (await self.resolve(page, scope, refs, False))[0] if scope else None
            if not await self.lease.network.idle(timeout_ms=self.timeout_ms):
                self.lease.network.lookup.fail("incomplete read")
                raise SessionError("Reads are still pending")
            frame, match = await wait_for_text(page, what, self.timeout_ms, exact=True, scope=target)
            if not is_staging(self.lease.network.cfg, frame.url):
                raise SessionError("Unconfirmed assertion origin")
            overlay, identity, rendered, *fields = snapshot = await match.evaluate(RENDERED)
            if rendered != what:
                raise SessionError("Wait for the exact rendered text")
            self.proof, self.frame_url = (page, frame, page.url, frame.url, match, snapshot), frame.url
            self.mode = (
                "overlay:" + research.scope(overlay.strip())
                if overlay
                else "frame"
                if frame is not page.main_frame
                else "popup"
                if page is not self.lease.context.pages[0]
                else "shell"
            )
            if self.mode == "shell" and fields and await match.evaluate("el => !!el.closest('[data-module]')"):
                self.mode = "module"
            self.fields = tuple(research.scope(v) for v in fields[0]) if fields else ()
            self.records = tuple(research.scope(v) for v in identity) if target else ()
            self.required = route_values.live_keys(self.conn, frame.url) if self.records else ()
            self.live = tuple(self.lease.network.lookup.live(self.records, fresh=True, required=self.required))
            self.lease.network.lookup.used.update(self.live)

    async def eval(self, expression: str, scope: str | None = None, *, refs: str = "") -> object:
        with _errors("eval: "):
            page = await self.lease.page()
            where: Page | Frame = page
            if scope is not None:
                target = (await self.resolve(page, scope, refs, False))[0]
                handle = await target.element_handle(timeout=self.timeout_ms)
                where = (await handle.content_frame()) or (await handle.owner_frame()) or page
            return await where.evaluate(expression)

    async def screenshot(self, scope: str | None = None, *, refs: str = "") -> bytes:
        with _errors("screenshot: "):
            page = await self.lease.page()
            if scope is None:
                return await page.screenshot()
            target = (await self.resolve(page, scope, refs, False))[0]
            return await target.screenshot(timeout=self.timeout_ms)

    def allowed_writes(self) -> int:
        return self.lease.network.allowed_writes

    def drain_blocks(self) -> Sequence[Block]:
        return self.lease.network.drain_blocks()


class Session:
    def __init__(
        self,
        browser: Browser,
        conn: sqlite3.Connection,
        cas: CAS,
        *,
        base_url: str,
        run_id: str | None = None,
        build: str | None = None,
        actor: str = "explorer",
        run_probe: ProbeRunner | None = None,
        timeout_ms: int = ACTION_TIMEOUT_MS,
    ) -> None:
        self.browser, self.conn, self.cas, self.base_url = browser, conn, cas, base_url
        self.run_id, self.build, self.actor = run_id, build, actor
        self.run_probe, self.timeout_ms = run_probe, timeout_ms
        self.steps: list[Taken] = []  # since the last goto
        self.locations: list[tuple[int | None, str, str, tuple[str, ...], list[str], str, tuple[str, ...]]] = []
        self.last_steps: list[MacroStep] = []  # the steps the latest command took (secrets masked)
        self.evidence: list[str] = []  # CAS hashes captured since the runtime last took them: screenshots, hits
        self.session_id, self._settled = secrets.token_hex(12), False
        self._quiet: list[str] | None = None  # in a batch: where a step's notes go instead of an output
        self.page_id: int | None = None  # the stored page the browser was on at the last output
        self.path = ""  # and its URL path: a page the store does not know is still somewhere
        self._shown = self._scoped = ""  # full and scoped snapshots
        self._told: set[str] = set()  # hosts whose refused writes an output has named
        self._write_mark = browser.allowed_writes()  # allowed writes since the last goto

    # ---------------------------------------------------------------- commands
    async def goto(self, target: str) -> str:
        """Open a route (replaying the page's verified macro when one leads there and never writes) or a URL."""
        self.last_steps = []
        url = urljoin(self.base_url, target)
        started, notes, self._write_mark = now_ms(), [], self.browser.allowed_writes()
        macro = self._macro_for(target) if target.startswith("/") else None
        steps = [MacroStep(op=MacroOp.GOTO, target=self._relative(url))]
        try:
            if macro is not None:
                r = await self.browser.replay(macro)
                if r.ok:
                    notes.append(f"replayed macro {macro.name}")
                    steps = list(macro.steps)
                else:
                    notes.append(f"macro {macro.name} failed after {r.steps_done} steps ({r.error}); opened the route")
                    await self.browser.open(url)
            else:
                await self.browser.open(url)
        except SessionError as e:
            if self._quiet is not None:  # in a batch: a failed goto stops it, before a step acts on the old page
                raise SessionError(f"goto {target}: {first_line(e)}") from None
            notes.append(f"goto failed: {first_line(e)}")
        self.steps = [Taken(step, started) for step in steps]
        self.last_steps = [MacroStep(op=MacroOp.GOTO, target=self._relative(url) if "?" in target else target)]
        if await self.browser.settle() and self._quiet is not None:
            self._settled = True
        if why := await self.browser.missing():
            notes.append(
                f"{target} reads as not found ({why}): reach the page through the app's links and test it there"
            )
        return await self._output(await self._snap(), notes)

    async def snapshot(self, scope: str | None = None, depth: int | None = None) -> str:
        """The page, or the subtree of one element (ref or intent), with refs. A scoped or shallow snapshot
        replaces the refs of the frames it covers."""
        self.last_steps = []
        if scope is None and depth is None:
            return await self._output(await self._full(), [])
        self._scoped = await self.browser.snapshot(scope, depth, refs=self._refs())
        return await self._output(self._scoped, [])

    async def click(self, element: str) -> str:
        return await self._act(MacroOp.CLICK, element)

    async def fill(self, element: str, text: str) -> str:
        return await self._act(MacroOp.FILL, element, text)

    async def select(self, element: str, option: str) -> str:
        return await self._act(MacroOp.SELECT, element, option)

    async def press(self, key: str) -> str:
        self.last_steps = []
        before, started = self._shown or await self._full(), now_ms()
        await self.browser.press(key)
        step = MacroStep(op=MacroOp.PRESS, value=key)
        self.steps.append(Taken(step, started))
        self.last_steps = [step]
        return await self._changes(before, [])

    async def wait(self, what: str, scope: str | None = None) -> str:
        """Wait for visible text in any frame, or for the network to settle ('idle'); then a snapshot."""
        self.last_steps = []
        started, notes = now_ms(), []
        if isinstance(driver := self.browser, LeaseBrowser):
            driver.proof, driver.live, driver.records, driver.frame_url, driver.mode = None, (), (), "", ""
        if what == "idle":
            if not await self.browser.settle(quiet_ms=None):
                if isinstance(self.browser, LeaseBrowser) and self.browser.lease.network.research:
                    self.browser.lease.network.lookup.fail("incomplete read")
                notes.append(f"the network did not settle within {self.timeout_ms} ms")
        elif isinstance(self.browser, LeaseBrowser) and (scope or self.browser.lease.network.research):
            await self.browser.assertion(what, scope, self._refs())
        else:
            await self.browser.wait_text(what)
        step = MacroStep(op=MacroOp.WAIT, value=mask(what), target=scope or "")
        self.steps.append(Taken(step, started, secret=step.value != what))
        self.last_steps = [step]
        return await self._output(await self._snap(), notes)

    async def batch(self, steps: list[tuple[str, str, str]]) -> str:
        """Run (op, target, value) steps of BATCH_OPS in order, with one output at the end instead of one per step: a
        snapshot after a goto or wait, else what changed. It stops at the first step that fails and says which; the
        steps before it count as taken."""
        before, taken, notes = self._shown or await self._full(), list[MacroStep](), list[str]()
        done, self._quiet = 0, notes
        try:
            for op, target, value in steps:
                self._settled = False
                args = [a for a, takes in zip((target, value), BATCH_OPS[op], strict=True) if takes]
                try:
                    if op == "wait" and target:
                        args.append(target)
                    await getattr(self, op)(*args)  # goto, click, fill, select, press or wait
                except SessionError as e:
                    if isinstance(self.browser, LeaseBrowser):
                        self.browser.proof = None
                    notes.append(f"batch stopped at step {done + 1} of {len(steps)} ({op}): {first_line(e)}")
                    break
                taken += self.last_steps
                done += 1
        finally:  # a batch cut short (its time limit) still records the steps it took
            self._quiet, self.last_steps = None, taken
        notes.insert(0, f"batch: {done} of {len(steps)} steps ran")
        await self.browser.settle(reuse=done == len(steps) and self._settled)
        if done < len(steps) or any(op in ("goto", "wait") for op, _, _ in steps[:done]):
            return await self._output(await self._full(), notes)
        return await self._output(diff(before, await self._full()), notes, CHANGE_TOKENS)

    async def eval(self, expression: str, scope: str | None = None) -> str:
        """Evaluate a JavaScript expression; its JSON value, capped. In the page's own document, or with a scope
        in the frame the element names: the document inside an iframe, or the one that holds any other element."""
        self.last_steps = []
        value = await self.browser.eval(expression, scope, refs=self._refs())
        try:
            body = encode_json(value).decode()
        except TypeError:
            body = repr(value)
        return await self._output(body, [], cut_note=False)

    async def screenshot(self, scope: str | None = None) -> str:
        """Store a screenshot of the page, or of one element, in the CAS; the output names its hash."""
        self.last_steps = []
        data = await self.browser.screenshot(scope, refs=self._refs())
        self.evidence.append(blob := self.cas.put(data))
        return await self._output(f"evidence {blob}", [], cut_note=False)

    async def probe(self, name: str, form: str | None = None) -> str:
        self.last_steps = []
        if self.run_probe is None:
            raise SessionError(f"unknown probe {name!r}; registered: none")
        body = await self.run_probe(self, name, form)
        return await self._output(body, [], cut_note=False)

    async def harvest(
        self, name: str, *, source_run: str | None = None, assert_text: str | None = None
    ) -> NavMacro | None:
        """Store the steps since the last goto as an unverified macro for the current page."""
        if self.page_id is None:
            return None
        pid, wrote = self.page_id, self.browser.allowed_writes() > self._write_mark
        return await harvest(
            self.conn,
            self.steps,
            writes=wrote,
            name=name,
            target_page_id=pid,
            source_run=source_run,
            assert_text=assert_text,
        )

    # ---------------------------------------------------------------- plumbing
    def _macro_for(self, route: str) -> NavMacro | None:
        """The page's verified macro that never writes, when it opens this very route (or the route is the page's
        pattern)."""
        page_id = resolve_page(self.conn, route)
        macro = (
            macro_for_page(self.conn, page_id, verified_only=True, run_id=self.run_id) if page_id is not None else None
        )
        if macro is None or macro.writes or not macro.steps:
            return None
        first = macro.steps[0]
        host = route.partition("#")[0]
        return macro if ":" in route or (first.op is MacroOp.GOTO and first.target == host) else None

    def _relative(self, url: str) -> str:
        if origin_of(url) != origin_of(self.base_url):
            return url
        return target_path(self.conn, url.partition("#")[0])

    async def _snap(self) -> str:
        """The full snapshot, or none in a batch: only its last output shows the page."""
        return "" if self._quiet is not None else await self._full()

    async def _full(self) -> str:
        self._scoped = ""  # its refs may name other elements now (a new page numbers from e1 again)
        self._shown = await self.browser.snapshot()
        return self._shown

    def _refs(self) -> str:
        return f"{self._scoped}\n{self._shown}"

    async def _act(self, op: MacroOp, element: str, value: str = "") -> str:
        self.last_steps = []
        before = self._shown or await self._full()
        started = now_ms()
        result = await self.browser.act(op, element, value, refs=self._refs())
        safe, secret, intent = result.value, result.secret, result.stored_intent
        notes: list[str] = []
        if intent is not None:
            if result.healed:
                regressed = "; its role and name no longer match (a11y regression)" if result.a11y_regressed else ""
                notes.append(f'healed intent "{element}": matched by {result.healed}{regressed}')
        elif result.offered is not None:
            async with awrite(self.conn):
                offered = claim(self.conn, result.offered)
                save_locator(self.conn, offered, self.build, run_id=self.run_id)
            intent = offered.intent
            notes.append(f'intent "{intent}" saved from ref {element}')
        else:
            notes.append(f"ref {element} was not saved as an intent (no unique anchor or no stored page)")
        if intent is not None:
            self.steps.append(Taken(MacroStep(op=op, target=intent, value=safe), started, secret))
        shown = MASK if op is MacroOp.FILL and intent is None else safe
        self.last_steps = [MacroStep(op=op, target=intent or element, value=shown)]
        return await self._changes(before, notes)

    async def _changes(self, before: str, notes: list[str]) -> str:
        """What changed since `before`; snapshot() has masked every password value."""
        settled = await self.browser.settle()
        if self._quiet is not None:  # in a batch: no snapshot until its end
            self._settled = settled
            return await self._output("", notes)
        return await self._output(diff(before, await self._full()), notes, CHANGE_TOKENS)

    async def _output(self, body: str, notes: list[str], max_tokens: int | None = None, cut_note: bool = True) -> str:
        if (
            isinstance(driver := self.browser, LeaseBrowser)
            and self.last_steps
            and (self._quiet is not None or not self.locations)
        ):
            page = await driver.lease.page()
            path = path_of(page)
            frame = target_path(self.conn, (driver.frame_url or page.url).partition("#")[0])
            pid = resolve_page(self.conn, frame) if frame != path else page_id_of(self.conn, page)
            self.locations.append((pid, path, frame, driver.records, list(driver.live), driver.mode, driver.fields))
            driver.frame_url, driver.records, driver.fields = "", (), ()
            if self.last_steps[-1].op != MacroOp.WAIT or self.last_steps[-1].value == "idle":
                driver.proof, driver.live = None, ()
            if driver.lease.tenant_matches and not await driver.lease.tenant_matches():
                driver.lease.network.lookup.fail("unconfirmed agency")
                raise SessionError("QA agency unconfirmed")
        if self._quiet is not None:  # in a batch: the notes wait for its one output
            self._quiet += notes
            return ""
        hits, self.page_id, self.path = await self.browser.collect()
        if self.locations and self.last_steps and self.last_steps[-1].op == MacroOp.WAIT:
            frame_pid, path, frame, *_ = self.locations[-1]
            if frame != path:
                self.page_id = frame_pid
        self.graphql = [
            mask(h.sig_key)
            for h in hits
            if h.kind == "graphql_error" and urlsplit(h.frame_url or h.url).path == self.path
        ]
        self.evidence += [c for h in hits for c in h.evidence_cas]
        lines = [f"monitor {h.kind}: {h.message}" + (f" (in {h.frame_url})" if h.frame_url else "") for h in hits]
        for b in self.browser.drain_blocks():  # a deny rule's block every time; a host that is no staging
            if b.telemetry:
                if "telemetry:" + b.entry not in self._told:
                    lines.append(f"Info: reviewed telemetry to {b.entry} was blocked.")
                    self._told.add("telemetry:" + b.entry)
                continue
            if b.rule != "staging_hosts":  # host once, since a page's telemetry retries on every command
                lines.append(str(b))
            elif b.entry not in self._told:
                self._told.add(b.entry)
                lines.append(f"{b} (more writes to this host are refused without a line)")
        if len(lines) > MAX_NOTE_LINES:
            lines = [*lines[:MAX_NOTE_LINES], f"... and {len(lines) - MAX_NOTE_LINES} more"]
        return render(
            self.conn,
            body,
            notes=[*lines, *notes],
            max_tokens=max_tokens,
            run_id=self.run_id,
            page_id=self.page_id,
            cut_note=cut_note,
        )
