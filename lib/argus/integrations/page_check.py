"""The pre-pass page check (spec 6.3) behind a seam. `check` decides what one page's check found: how the page is
reached (its macro, a link on the page above for a route part with no value, its URL), when it is not found, when
the sign-in expired, and what the result, findings and evidence are. `Browser` is what it asks of a browser;
`LeasePage` is the Playwright adapter on a fresh lease, and tests drive `check` with an in-memory one."""

import sqlite3
from collections.abc import Sequence
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Page, Response

from argus.core.config import ANON
from argus.core.enums import PrepassResult
from argus.core.models import (
    BugObservation,
    MonitorHit,
    NavMacro,
    PageOutcome,
    PageTask,
    RouteParams,
    ac_macro_id,
    sample_path,
)
from argus.integrations import audits, env_seed, macros, monitors, probes, reach
from argus.integrations.browser_pool import Lease
from argus.integrations.netlayer import CallRecord, is_auth_call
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

    async def audit(self, shot: bytes) -> audits.DiffResult:
        """The visual baseline diff, DOM scan, layout and WCAG audit of the page."""

    async def findings(self, path: str | None) -> list[BugObservation]:
        """The pre-pass probes' findings: auth_matrix, and nav_resilience on `path` when given."""

    async def hits(self) -> Sequence[MonitorHit]:
        """The Monitor hits so far, each one's recording finished."""

    def calls(self) -> Sequence[CallRecord]:
        """The first-party calls the page made."""


async def check(
    conn: sqlite3.Connection, cas: CAS, browser: Browser, task: PageTask, *, base_url: str, route_params: RouteParams
) -> PageOutcome:
    """A route whose ':name' parts have no value is opened only by its macro: without one it is an error, never
    clean. A Section whose macro fails is an error, and skips nav_resilience."""
    macro = navigation.macro_by_name(conn, task.macro) if task.macro else None
    path, unset = sample_path(task.route, route_values.known(conn, route_params))
    reached, up, section = False, route_values.above(conn, task.route), pages.is_section(conn, task.page_id)
    if macro is not None:
        reached, error = await browser.replay(macro, settle=True)
        if not reached and section:
            return PageOutcome(PrepassResult.ERROR, error=f"macro {macro.name} failed: {error}")
    if not reached and unset and up is not None:  # a link on the page above may hold the values
        await browser.open(urljoin(base_url, up))
        await browser.learn()
        path, unset = sample_path(task.route, route_values.known(conn, route_params))
    if not reached:
        if unset:  # never a made-up id: a page that loads for it would pass as this one
            names, where = ", ".join(f":{n}" for n in unset), f"no link on {up}" if up else "no page above"
            why = f"no value for {names}: no URL visited, {where} and no URL in the ticket names one"
            return PageOutcome(PrepassResult.ERROR, error=f"{why}; set it under [app.route_params]")
        if missing := await browser.open(urljoin(base_url, path)):
            return await _not_found(conn, cas, browser, task, f"{path} was not found ({missing})", up, base_url)
    await browser.learn()
    shot = await browser.screenshot()
    if task.persona != ANON and browser.at_sign_in():
        why = f"{task.persona}'s sign-in expired: the page ended on a sign-in screen"
        return PageOutcome(PrepassResult.ERROR, evidence_cas=(cas.put(shot),), error=why, auth_expired=True)
    look = await browser.audit(shot)
    passed = [
        ac_macro_id(name)
        for name in task.ac_macros
        if (found := navigation.macro_by_name(conn, name))
        and (await browser.replay(found, settle=False))[0]
        and found.target_page_id == task.page_id
        and found.assert_text
        and found.assert_text != "idle"
        and found.steps
        and found.steps[-1].op == "wait"
        and found.steps[-1].value == found.assert_text
    ]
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
        ac_passed=tuple(passed),
        trace_ids=tuple(dict.fromkeys(c.trace_id for c in calls if c.trace_id)),
        evidence_cas=evidence + (look.image_cas,) * look.drifted,
        failed_calls=failed,
    )


async def _not_found(
    conn: sqlite3.Connection, cas: CAS, browser: Browser, task: PageTask, why: str, up: str | None, base_url: str
) -> PageOutcome:
    """A planned URL the app says is not found: an error with the reason, never clean (its obligation stays open),
    the route's learned values forgotten, and the page reached through a link on the page above when one leads
    there, said in the error so the explorer starts from there."""
    shot = (cas.put(await browser.screenshot()),)
    async with awrite(conn):
        route_values.forget(conn, task.route)
    if up is None:
        return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; no page above to reach it from")
    await browser.open(urljoin(base_url, up))
    if (href := reach.by_link(task.route, await browser.learn())) is None:
        return PageOutcome(PrepassResult.ERROR, evidence_cas=shot, error=f"{why}; no link to it on {up}")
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
        mon: monitors.Monitor,
        task: PageTask,
        *,
        base_url: str,
        writes: env_seed.WriteEnv,
        oracles: probes.Oracles,
        look_key: str,
    ) -> None:
        self.conn, self.lease, self.page, self.mon, self.task = conn, lease, page, mon, task
        self.base_url, self.writes, self.oracles, self.look_key = base_url, writes, oracles, look_key

    async def open(self, url: str) -> str:
        response: Response | None = await self.page.goto(url)
        await self.lease.network.idle(**IDLE)
        return await reach.not_found(self.page, response)

    async def learn(self) -> list[str]:
        return await reach.learn(self.conn, self.page, self.lease.network.cfg, persona=self.task.persona)

    async def replay(self, macro: NavMacro, *, settle: bool) -> tuple[bool, str]:
        t = self.task
        done = await macros.replay(self.conn, self.lease, macro, base_url=self.base_url, build=t.build, run_id=t.run_id)
        if settle:
            await self.lease.network.idle(**IDLE)
        if done.ok and not settle and macro.assert_text and macros.page_id_of(self.conn, self.page) != t.page_id:
            return False, "assertion ended on another page"
        return done.ok, done.error

    async def screenshot(self) -> bytes:
        return await audits.screenshot(self.page)

    def at_sign_in(self) -> bool:
        return is_auth_call(self.lease.network.cfg.policy, self.page.url)

    async def audit(self, shot: bytes) -> audits.DiffResult:
        return await self.mon.audit_page(self.page, self.task.page_id, shot, tenant=self.look_key)

    async def findings(self, path: str | None) -> list[BugObservation]:
        found: list[BugObservation] = []
        if path is not None:
            found += (await probes.nav_resilience(self.lease, base_url=self.base_url, route=path)).findings
        found += (
            await probes.auth_matrix(self.writes, self.lease, oracles=self.oracles, page_id=self.task.page_id)
        ).findings
        return found

    async def hits(self) -> Sequence[MonitorHit]:
        return await self.mon.collect()

    def calls(self) -> Sequence[CallRecord]:
        return list(self.lease.network.calls)
