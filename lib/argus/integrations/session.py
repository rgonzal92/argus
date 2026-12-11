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

import contextlib
import sqlite3
from collections.abc import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, Page, Request
from playwright.async_api import Locator as Target

from argus.core.enums import MacroOp
from argus.core.models import Locator, MacroStep, MonitorHit, NavMacro, encode_json
from argus.core.sanitize import MASK
from argus.integrations.browser_pool import Lease
from argus.integrations.locators import REF, LocatorMiss, Resolved, anchors_from_ref, claim, resolve
from argus.integrations.macros import Taken, act, first_line, harvest, page_id_of, replay, wait_for_text
from argus.integrations.netlayer import check, classify, origin_of
from argus.integrations.snapshot import MAX_TOKENS, diff, render, snapshot
from argus.store import db
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.navigation import macro_for_page, save_locator
from argus.store.pages import resolve_page

Drain = Callable[[], list[MonitorHit]]  # the monitor hits since the last call
Settle = Callable[[], Awaitable[None]]  # finish pending monitor flushes before draining or closing
Scan = Callable[[Page], Awaitable[object]]  # look the page over for defects; what it finds comes out of the drain
ProbeRunner = Callable[["Session", str, str | None], Awaitable[str]]  # (session, name, form) -> rendered findings
Found = tuple[Target, Resolved | None, Locator | None]  # an element, its resolved intent, or the anchors of its ref
SETTLE_QUIET_MS = 100  # an action counts as settled after this long without a request in flight
ACTION_TIMEOUT_MS = 5_000
CHANGE_TOKENS = 400
MAX_NOTE_LINES = 12
_MASKED_INPUT_JS = "el => el.type === 'password' || (el.autocomplete || '').includes('password')"


class SessionError(Exception):
    """A command that could not run: an unknown ref or intent, a failed action, an unknown probe."""


class Session:
    def __init__(
        self,
        lease: Lease,
        conn: sqlite3.Connection,
        cas: CAS,
        *,
        base_url: str,
        run_id: str | None = None,
        build: str | None = None,
        actor: str = "explorer",
        drain: Drain | None = None,
        settle: Settle | None = None,
        scan: Scan | None = None,
        run_probe: ProbeRunner | None = None,
        timeout_ms: int = ACTION_TIMEOUT_MS,
    ) -> None:
        self.lease, self.conn, self.cas, self.base_url = lease, conn, cas, base_url
        self.run_id, self.build, self.actor = run_id, build, actor
        self.drain, self.settle, self.scan = drain, settle, scan
        self.run_probe, self.timeout_ms = run_probe, timeout_ms
        self.steps: list[Taken] = []  # since the last goto
        self.last_step: MacroStep | None = None  # step recorded by the latest command (secrets masked); None if none
        self.page_id: int | None = None  # the stored page the browser was on at the last output
        self._shown = ""  # the latest full snapshot the model saw: change reports compare against it
        self._scoped = ""  # the latest scoped snapshot, for the role and name of its refs
        self._wrote = False  # a write call went out since the last goto; the call log may have dropped it since
        lease.context.on("request", self._on_request)

    def _on_request(self, req: Request) -> None:
        cfg, call = self.lease.network.cfg, (req.method, req.url, req.post_data_buffer)
        # a request the network layer refuses never leaves the browser, so it wrote nothing
        self._wrote |= classify(cfg, *call).is_write and check(cfg.policy, *call, signing_in=cfg.signing_in) is None

    # ---------------------------------------------------------------- commands
    async def goto(self, target: str) -> str:
        """Open a route (replaying the page's verified macro when one leads there and never writes) or a URL."""
        self.last_step = None
        page = await self.lease.page()
        url = urljoin(self.base_url, target)
        started, notes, self._wrote = now_ms(), [], False
        macro = self._macro_for(target) if target.startswith("/") else None
        steps = [MacroStep(op=MacroOp.GOTO, target=self._relative(url))]
        try:
            if macro is not None:
                r = await replay(
                    self.conn, self.lease, macro, base_url=self.base_url, build=self.build, run_id=self.run_id
                )
                if r.ok:
                    notes.append(f"replayed macro {macro.name}")
                    steps = list(macro.steps)
                else:
                    notes.append(f"macro {macro.name} failed after {r.steps_done} steps ({r.error}); opened the route")
                    await page.goto(url, timeout=self.timeout_ms)
            else:
                await page.goto(url, timeout=self.timeout_ms)
        except Error as e:
            notes.append(f"goto failed: {first_line(e)}")
        self.steps = [Taken(step, started) for step in steps]
        self.last_step = MacroStep(op=MacroOp.GOTO, target=target)
        await self.lease.network.idle(SETTLE_QUIET_MS, self.timeout_ms)
        return await self._output(page, await self._full(page), notes)

    async def snapshot(self, scope: str | None = None, depth: int | None = None) -> str:
        """The page, or the subtree of one element (ref or intent), with refs. A scoped or shallow snapshot
        replaces the refs of the frames it covers."""
        self.last_step = None
        page = await self.lease.page()
        if scope is None and depth is None:
            return await self._output(page, await self._full(page), [])
        target = (await self._target(page, scope, offer=False))[0] if scope is not None else None
        try:
            self._scoped = await snapshot(page, target, depth)
        except Error as e:
            raise SessionError(f"snapshot: {first_line(e)}") from None
        return await self._output(page, self._scoped, [])

    async def click(self, element: str) -> str:
        return await self._act(MacroOp.CLICK, element)

    async def fill(self, element: str, text: str) -> str:
        return await self._act(MacroOp.FILL, element, text)

    async def select(self, element: str, option: str) -> str:
        return await self._act(MacroOp.SELECT, element, option)

    async def press(self, key: str) -> str:
        self.last_step = None
        page = await self.lease.page()
        before, started = self._shown or await self._full(page), now_ms()
        try:
            await page.keyboard.press(key)
        except Error as e:
            raise SessionError(f"press {key}: {first_line(e)}") from None
        step = MacroStep(op=MacroOp.PRESS, value=key)
        self.steps.append(Taken(step, started))
        self.last_step = step
        return await self._changes(page, before, [])

    async def wait(self, what: str) -> str:
        """Wait for visible text in any frame, or for the network to settle ('idle'); then a snapshot."""
        self.last_step = None
        page = await self.lease.page()
        started, notes = now_ms(), []
        if what == "idle":
            if not await self.lease.network.idle(timeout_ms=self.timeout_ms):
                notes.append(f"the network did not settle within {self.timeout_ms} ms")
        else:
            try:
                await wait_for_text(page, what, self.timeout_ms)
            except TimeoutError as e:
                raise SessionError(str(e)) from None
        step = MacroStep(op=MacroOp.WAIT, value=what)
        self.steps.append(Taken(step, started))
        self.last_step = step
        return await self._output(page, await self._full(page), notes)

    async def eval(self, expression: str) -> str:
        """Evaluate a JavaScript expression in the page; its JSON value, capped."""
        self.last_step = None
        page = await self.lease.page()
        try:
            value = await page.evaluate(expression)
        except Error as e:
            raise SessionError(f"eval: {first_line(e)}") from None
        try:
            body = encode_json(value).decode()
        except TypeError:
            body = repr(value)
        return await self._output(page, body, [])

    async def screenshot(self, scope: str | None = None) -> str:
        """Store a screenshot of the page, or of one element, in the CAS; the output names its hash."""
        self.last_step = None
        page = await self.lease.page()
        target = (await self._target(page, scope, offer=False))[0] if scope is not None else None
        try:
            data = await (target.screenshot(timeout=self.timeout_ms) if target else page.screenshot())
        except Error as e:
            raise SessionError(f"screenshot: {first_line(e)}") from None
        return await self._output(page, f"evidence {self.cas.put(data)}", [])

    async def probe(self, name: str, form: str | None = None) -> str:
        self.last_step = None
        if self.run_probe is None:
            raise SessionError(f"unknown probe {name!r}; registered: none")
        body = await self.run_probe(self, name, form)
        return await self._output(await self.lease.page(), body, [])

    def harvest(self, name: str, *, source_run: str | None = None) -> NavMacro | None:
        """Store the steps since the last goto as an unverified macro for the current page."""
        if self.page_id is None:
            return None
        pid, wrote = self.page_id, self._wrote
        return harvest(self.conn, self.steps, writes=wrote, name=name, target_page_id=pid, source_run=source_run)

    # ---------------------------------------------------------------- plumbing
    def _macro_for(self, route: str) -> NavMacro | None:
        """The page's verified macro that never writes, when it opens this very route (or the route is the page's
        pattern)."""
        page_id = resolve_page(self.conn, route)
        macro = macro_for_page(self.conn, page_id, verified_only=True) if page_id is not None else None
        if macro is None or macro.writes or not macro.steps:
            return None
        first = macro.steps[0]
        host = route.partition("#")[0]
        return macro if ":" in route or (first.op is MacroOp.GOTO and first.target == host) else None

    def _relative(self, url: str) -> str:
        if origin_of(url) != origin_of(self.base_url):
            return url
        parts = urlsplit(url)
        return parts.path + (f"?{parts.query}" if parts.query else "")

    async def _full(self, page: Page) -> str:
        try:
            self._shown = await snapshot(page)
        except Error:  # the page navigated under the snapshot: wait for the new document once
            await page.wait_for_load_state(timeout=self.timeout_ms)
            self._shown = await snapshot(page)
        return self._shown

    async def _target(self, page: Page, element: str, offer: bool = True) -> Found:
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
            text = f"{self._scoped}\n{self._shown}"  # the scoped snapshot is the later one: its refs win
            offered = await anchors_from_ref(page, page_id, element, text) if offer and page_id is not None else None
            return target, None, offered
        if page_id is None:
            raise SessionError(f"intent {element!r}: this page is not a stored page; name the element by ref")
        try:
            found_intent = await resolve(
                self.conn, page, page_id, element, build=self.build, run_id=self.run_id, actor=self.actor
            )
        except LocatorMiss as e:
            raise SessionError(str(e)) from None
        return found_intent.target, found_intent, None

    async def _act(self, op: MacroOp, element: str, value: str = "") -> str:
        self.last_step = None
        page = await self.lease.page()
        before = self._shown or await self._full(page)
        target, found, offered = await self._target(page, element)
        secret = False
        if op is MacroOp.FILL:
            try:
                secret = bool(await target.evaluate(_MASKED_INPUT_JS))
            except Error:
                secret = True  # unknown: treat as a password
        started = now_ms()
        try:
            await act(target, op, value, self.timeout_ms)
        except Error as e:
            raise SessionError(f"{op} {element}: {first_line(e)}") from None
        notes: list[str] = []
        intent: str | None = element
        with db.write(self.conn):
            if found is not None:  # the intent worked: confirm its locator on this build
                save_locator(self.conn, found.stored, self.build)
                if found.healed:
                    regressed = "; its role and name no longer match (a11y regression)" if found.a11y_regressed else ""
                    notes.append(f'healed intent "{element}": matched by {found.anchor}{regressed}')
            elif offered is not None:
                offered = claim(self.conn, offered)
                save_locator(self.conn, offered, self.build)
                notes.append(f'intent "{offered.intent}" saved from ref {element}')
                intent = offered.intent
            else:
                notes.append(f"ref {element} was not saved as an intent (no unique anchor or no stored page)")
                intent = None
        if intent is not None:
            self.steps.append(Taken(MacroStep(op=op, target=intent, value=value), started, secret))
        shown = MASK if op is MacroOp.FILL and (intent is None or secret) else value
        self.last_step = MacroStep(op=op, target=intent or element, value=shown)
        return await self._changes(page, before, notes)

    async def _changes(self, page: Page, before: str, notes: list[str]) -> str:
        """What changed since `before`; snapshot() has masked every password value."""
        await self.lease.network.idle(SETTLE_QUIET_MS, self.timeout_ms)
        return await self._output(page, diff(before, await self._full(page)), notes, CHANGE_TOKENS)

    async def _output(self, page: Page, body: str, notes: list[str], max_tokens: int = MAX_TOKENS) -> str:
        if self.scan is not None:
            with contextlib.suppress(Error):  # the page closed meanwhile: the command still gets its output
                await self.scan(page)
        if self.settle is not None:
            await self.settle()
        self.page_id = page_id_of(self.conn, page)
        lines = [
            f"monitor {h.kind}: {h.message}" + (f" (in {h.frame_url})" if h.frame_url else "")
            for h in (self.drain() if self.drain is not None else [])
        ]
        lines += [str(b) for b in self.lease.network.drain_blocks()]
        if len(lines) > MAX_NOTE_LINES:
            lines = [*lines[:MAX_NOTE_LINES], f"... and {len(lines) - MAX_NOTE_LINES} more"]
        return render(
            self.conn, body, notes=[*lines, *notes], max_tokens=max_tokens, run_id=self.run_id, page_id=self.page_id
        )
