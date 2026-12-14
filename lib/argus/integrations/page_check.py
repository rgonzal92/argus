"""The pre-pass page check (spec 6.3) behind a seam. `check` decides what one page's check found: how the page is
reached (its macro, a link on the page above for a route part with no value, its URL), when it is not found, when
the sign-in expired, and what the result, findings and evidence are. `Browser` is what it asks of a browser;
`LeasePage` is the Playwright adapter on a fresh lease, and tests drive `check` with an in-memory one."""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, Page, Response

from argus.core.enums import MacroOp, PrepassResult
from argus.core.models import (
    BugObservation,
    MacroStep,
    MonitorHit,
    NavMacro,
    PageOutcome,
    PageTask,
    ReproPlan,
    RouteParams,
    ac_macro_id,
    matches_assertion,
)
from argus.integrations import audits, macros, monitors, probes, reach
from argus.integrations.browser_pool import Lease
from argus.integrations.locators import LocatorMiss, frame_root
from argus.integrations.netlayer import CallRecord, is_auth_call, is_staging, origin_of
from argus.store import navigation, pages, route_values
from argus.store.cas import CAS
from argus.store.write_queue import awrite

IDLE = {"quiet_ms": 300, "timeout_ms": 10_000}


class Browser(Protocol):
    """One fresh page, as the page check drives it."""

    async def open(self, url: str) -> str:
        """Load the URL and let the page settle: why it reads as not found, '' when it does not."""

    async def learn(self) -> list[str]:
        """Keep the route values the page is on and its links hold; its links."""

    async def replay(self, macro: NavMacro, *, settle: bool) -> tuple[bool, str]:
        """Replay a macro: whether it got through, and the error when not."""

    async def screenshot(self) -> bytes: ...

    def at_sign_in(self) -> bool:
        """Whether the page is a sign-in screen."""

    def on_target(self) -> bool: ...

    async def audit(self, shot: bytes) -> audits.DiffResult:
        """The visual baseline diff, DOM scan, layout and WCAG audit of the page."""

    async def findings(self, path: str | None) -> list[BugObservation]:
        """The pre-pass probes' findings: nav_resilience on `path` when given."""

    async def hits(self) -> Sequence[MonitorHit]:
        """The Monitor hits so far, each one's recording finished."""

    def calls(self) -> Sequence[CallRecord]:
        """The first-party calls the page made."""


async def check(
    conn: sqlite3.Connection, cas: CAS, browser: Browser, task: PageTask, *, base_url: str, route_params: RouteParams
) -> PageOutcome:
    """A route whose ':name' parts have no value is opened only by its macro: without one it is an error, never
    clean. A Section whose macro fails is an error, and skips nav_resilience."""
    macro = navigation.macro_by_name(conn, task.macro, task.run_id) if task.macro else None
    path, unset = route_values.resolve(conn, task.route, route_params, task.run_id)
    reached, up, section = False, route_values.above(conn, task.route), pages.is_section(conn, task.page_id)
    if section and not (
        macro
        and macro.target_page_id == task.page_id
        and not macro.writes
        and macro.steps
        and any(step.op is MacroOp.CLICK for step in macro.steps)
        and macro.assert_text
        and macro.assert_text.casefold() == task.route.partition("#")[2].replace("-", " ").casefold()
        and matches_assertion(macro.assert_text, macro.steps[-1].op, macro.steps[-1].value)
    ):
        return PageOutcome(
            PrepassResult.ERROR,
            error=f"Section needs a navigation macro and visible section marker ({task.macro or task.route})",
        )
    if macro is not None:
        reached, error = await browser.replay(macro, settle=True)
        if not reached and section:
            return PageOutcome(PrepassResult.ERROR, error=f"macro {macro.name} failed: {error}")
    if not reached and (instruction := route_values.entry_instruction(conn, task.route)):
        return PageOutcome(PrepassResult.ERROR, error=instruction)
    if up and not reach.declared(conn, up, task.run_id):
        up = None
    if not reached and unset and up is not None:  # a link on the page above may hold the values
        await browser.open(urljoin(base_url, up))
        await browser.learn()
        path, unset = route_values.resolve(conn, task.route, route_params, task.run_id)
    if not reached:
        if not unset and not reach.declared(conn, path, task.run_id, route_params):
            return PageOutcome(PrepassResult.ERROR, error="No current route declaration. Follow a link from the app.")
        if unset:  # never a made-up id: a page that loads for it would pass as this one
            names, where = ", ".join(f":{n}" for n in unset), f"no link on {up}" if up else "no page above"
            why = f"no value for {names}: no URL visited, {where} and no URL in the ticket names one"
            return PageOutcome(PrepassResult.ERROR, error=f"{why}; set it under [app.route_params]")
        if missing := await browser.open(urljoin(base_url, path)):
            return await _not_found(conn, cas, browser, task, path, f"{path} was not found ({missing})", up, base_url)
    await browser.learn()
    shot = await browser.screenshot()
    if browser.at_sign_in():
        why = "sign-in expired: the page ended on a sign-in screen"
        return PageOutcome(PrepassResult.ERROR, evidence_cas=(cas.put(shot),), error=why, auth_expired=True)
    if not reached and not section and not browser.on_target():
        return PageOutcome(
            PrepassResult.ERROR, evidence_cas=(cas.put(shot),), error=f"{path} redirected to another page"
        )
    look = await browser.audit(shot)
    passed = {
        ac_macro_id(name): found.steps[-1].value
        for name in task.ac_macros
        if (found := navigation.macro_by_name(conn, name, task.run_id))
        and found.target_page_id == task.page_id
        and found.steps
        and not found.writes
        and matches_assertion(found.assert_text, found.steps[-1].op, found.steps[-1].value)
        and (await browser.replay(found, settle=False))[0]
    }
    bad = await browser.findings(None if unset or section else path)
    hits, calls = tuple(await browser.hits()), browser.calls()
    failed = tuple(  # not one argus failed on purpose: a probe's fault is no finding of the page's
        (c.trace_id, f"{c.call_key} -> {c.status or c.error or 'failed'}")
        for c in calls
        if c.trace_id and not c.faulted and (c.status is None or c.status >= 400)
    )
    evidence = tuple(dict.fromkeys(c for h in hits for c in h.evidence_cas))
    return PageOutcome(
        PrepassResult.ANOMALY if hits else PrepassResult.CLEAN,
        hits,
        tuple(bad),
        ac_passed=passed,
        trace_ids=tuple(dict.fromkeys(c.trace_id for c in calls if c.trace_id)),
        evidence_cas=evidence + (look.image_cas,) * look.drifted,
        failed_calls=failed,
    )


async def _not_found(
    conn: sqlite3.Connection,
    cas: CAS,
    browser: Browser,
    task: PageTask,
    path: str,
    why: str,
    up: str | None,
    base_url: str,
) -> PageOutcome:
    """A planned URL the app says is not found: an error with the reason, never clean (its obligation stays open),
    the route's learned values forgotten, and the page reached through a link on the page above when one leads
    there, said in the error so the explorer starts from there."""
    shot = (cas.put(await browser.screenshot()),)
    async with awrite(conn):
        route_values.forget(conn, task.route, task.run_id, path)
    if up is None:
        return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; no page above to reach it from")
    await browser.open(urljoin(base_url, up))
    if (href := reach.by_link(task.route, await browser.learn())) is None:
        return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; no link to it on {up}")
    if not reach.declared(conn, href, task.run_id):
        return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; unconfirmed link")
    if again := await browser.open(href):
        return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; its link on {up} too ({again})")
    reached = f"{why}; reached through a link on {up}: {urlsplit(href).path}"
    return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=reached)


class LeasePage:
    """The Browser of a fresh lease, its Monitor attached: Playwright behind the page check's seam."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        lease: Lease,
        page: Page,
        mon: monitors.LeaseMonitor,
        task: PageTask,
        *,
        base_url: str,
        look_key: str,
    ) -> None:
        self.conn, self.lease, self.page, self.mon, self.task = conn, lease, page, mon, task
        self.requested = ""
        self.base_url, self.look_key = base_url, look_key

    async def open(self, url: str) -> str:
        response: Response | None = await self.page.goto(url)
        if not await self.lease.network.idle(**IDLE) and isinstance(self.lease, Lease) and self.lease.network.research:
            self.lease.network.lookup.fail("incomplete read")
        self.requested = reach.redirect(self.lease.network.cfg, self.base_url, url, self.page.url)
        return await reach.checked_missing(self.lease, self.page, response)

    async def learn(self) -> list[str]:
        return await reach.learn(self.conn, self.page, self.lease.network.cfg, self.task.run_id)

    async def replay(self, macro: NavMacro, *, settle: bool) -> tuple[bool, str]:
        t = self.task

        async def landed(requested: str) -> bool:
            if settle:
                await macros.settled(self.lease, quiet_ms=IDLE["quiet_ms"], timeout_ms=IDLE["timeout_ms"])

            self.requested = requested
            return (
                self.page is await self.lease.page()
                and not self.lease.network.incomplete
                and self.on_target("" if settle else ac_macro_id(macro.name))
            )

        done = await macros.replay(
            self.conn, self.lease, macro, base_url=self.base_url, build=t.build, run_id=t.run_id, landed=landed
        )
        return done.ok, done.error

    async def screenshot(self) -> bytes:
        return await audits.screenshot(self.page)

    def on_target(self, ref: str = "") -> bool:
        if "#" in self.task.route:
            return (
                origin_of(self.page.url) == origin_of(self.base_url)
                and pages.best_route(urlsplit(self.page.url).path, [self.task.route.partition("#")[0]]) is not None
            )
        actual = macros.page_id_of(self.conn, self.page)
        return reach.arrival(
            self.conn,
            self.lease.network.cfg,
            self.base_url,
            self.requested,
            self.page.url,
            actual,
            self.task.page_id,
        ) == self.task.page_id and route_values.on_screen(
            self.conn,
            self.task.route,
            self.task.run_id,
            ref,
            self.task.route
            if actual != self.task.page_id
            else pages.target_path(self.conn, self.page.url.partition("#")[0]),
            "shell",
        )

    def at_sign_in(self) -> bool:
        return is_auth_call(self.lease.network.cfg.policy, self.page.url)

    async def audit(self, shot: bytes) -> audits.DiffResult:
        return await self.mon.audit_page(self.page, self.task.page_id, shot, tenant=self.look_key)

    async def findings(self, path: str | None) -> list[BugObservation]:
        found: list[BugObservation] = []
        if path is not None:
            found += (await probes.nav_resilience(self.lease, base_url=self.base_url, route=path)).findings
        return found

    async def hits(self) -> Sequence[MonitorHit]:
        return await self.mon.collect()

    def calls(self) -> Sequence[CallRecord]:
        return list(self.lease.network.calls)


class ReproStepError(Exception):
    """A step could not be replayed."""


class ReproBrowser(Protocol):
    async def run_step(self, step: MacroStep) -> None: ...
    async def wait_texts(self, texts: Sequence[str]) -> bool: ...
    async def hits(self) -> Sequence[MonitorHit]: ...


def skip_replay(plan: ReproPlan) -> str | None:
    if not plan.steps:
        return plan.skip_reason
    if not (plan.expect_texts or plan.match_keys):
        return "nothing was recorded to look for (no --expect-text, no failed call's status or endpoint)"
    return None


async def reproduce(browser: ReproBrowser, plan: ReproPlan) -> tuple[bool | None, str, str | None]:
    if (skip := skip_replay(plan)) is not None:
        return None, skip, None
    for step in plan.steps:
        try:
            await browser.run_step(step)
        except ReproStepError as e:
            did = " ".join(x for x in (step.op.value, step.target, step.value) if x)
            return None, f"the step `{did}` failed: {macros.first_line(e)}", None
    try:
        shown = bool(plan.expect_texts) and await browser.wait_texts(plan.expect_texts)
        matched = [h for h in await browser.hits() if plan.matches_hit(h)]
    except ReproStepError as e:
        return None, str(e), None
    return (bool(matched) if plan.match_keys else shown), "", next((c for h in matched for c in h.evidence_cas), None)


@dataclass
class LeaseRepro:
    conn: sqlite3.Connection
    lease: Lease
    monitor: monitors.LeaseMonitor
    base_url: str
    plan: ReproPlan
    requested: str = ""
    destination: str = ""

    def matches(self, url: str) -> bool:
        actual = pages.page_for_path(self.conn, url)
        target = self.plan.page_id
        if self.plan.path and self.plan.path != urlsplit(url).path:
            return False
        if (
            self.requested
            and reach.arrival(self.conn, self.lease.network.cfg, self.base_url, self.requested, url, actual, target)
            == target
            and actual != target
        ):
            return True
        return (
            actual == target
            and is_staging(self.lease.network.cfg, url)
            and (not self.destination or self.destination == urlsplit(url).path)
        )

    async def run_step(self, step: MacroStep) -> None:
        try:
            source = await macros.run_step(
                self.conn,
                self.lease,
                step,
                base_url=self.base_url,
                fallback_page_id=self.plan.page_id,
                run_id=self.plan.run_id,
            )
            await macros.settled(
                self.lease, quiet_ms=300, check_error=bool(self.plan.match_keys) and step is self.plan.steps[-1]
            )
            if step.op is not MacroOp.WAIT:
                self.requested = (
                    reach.redirect(self.lease.network.cfg, self.base_url, source, (await self.lease.page()).url)
                    if source
                    else ""
                )
                if step.op is MacroOp.GOTO and not self.plan.path:
                    self.destination = (
                        urlsplit(step.target).path
                        if pages.page_for_path(self.conn, step.target) == self.plan.page_id
                        else ""
                    )
        except (LocatorMiss, Error, TimeoutError) as e:
            raise ReproStepError(macros.first_line(e)) from e

    async def wait_texts(self, texts: Sequence[str]) -> bool:
        page = await self.lease.page()
        try:
            for text in texts:
                if not matches_assertion(text, "wait", text):
                    raise ReproStepError("Unsafe or incomplete expected text")
                action = next((s for s in reversed(self.plan.steps) if s.target and s.op != MacroOp.GOTO), None)
                loc = (
                    navigation.get_locator(self.conn, self.plan.page_id, action.target, self.plan.run_id)
                    if action
                    else None
                )
                scope = frame_root(page, loc.frame_chain).locator("body") if loc and loc.frame_chain else None
                await macros.wait_for_text(page, text, 3000, exact=True, accepts=self.matches, scope=scope, bug=True)
        except TimeoutError:
            return False
        return True

    async def hits(self) -> Sequence[MonitorHit]:
        page = await self.lease.page()
        net = self.lease.network
        hits = [
            h
            for h in await self.monitor.collect(page)
            if (not h.url or self.matches(h.url)) and (not h.frame_url or self.matches(h.frame_url))
        ]
        if (
            (
                net.incomplete
                and (
                    net.pending_reads
                    or (net.lookup.agency and not net.lookup.proven)
                    or not self.plan.reproduced_error(net.lookup.failures, hits)
                )
            )
            or not self.matches(page.url)
            or origin_of(page.url) != origin_of(self.base_url)
            or is_auth_call(self.lease.network.cfg.policy, page.url)
        ):
            raise ReproStepError("Incomplete lookup or unexpected page")
        return hits
