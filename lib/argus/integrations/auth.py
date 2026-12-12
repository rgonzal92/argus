"""Persona sign-in, live sign-in status inspection and Warm profile lifecycle (spec section 8.1)."""

import asyncio
import contextlib
import json
import math
import secrets
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol, cast
from urllib.parse import urljoin, urlsplit

from playwright.async_api import BrowserContext, Cookie, Error, Page, Response, StorageState
from playwright.async_api import TimeoutError as PlaywrightTimeout

from argus.core.auth import (
    CHECK_FAILED,
    SIGNED_IN,
    SIGNED_OUT,
    AuthCheck,
    AuthVerdict,
    LoginResult,
    PersonaAuthStatus,
    PersonaState,
    RefusedSummary,
    SessionSummary,
    classify_refused,
    session_text,
    summarize_cookies,
    summarize_storage,
)
from argus.core.config import ANON, SYSTEM_CLOCK, AuthConfig, Clock, GuardPolicy, WorkspaceSettings
from argus.core.jsondoc import MISSING, parse_json, raw_at
from argus.core.sanitize import mask
from argus.integrations.browser_pool import Lease, Pool, ProfileError, Stored, split_state
from argus.integrations.macros import first_line
from argus.integrations.netlayer import (
    API_RESOURCE_TYPES,
    Block,
    Blocked,
    Net,
    NetConfig,
    is_auth_call,
    is_staging,
    origin_of,
)
from argus.integrations.vault import Vault, VaultError

POLL_S = 1.0  # how often sign-in reads cookies while the person signs in
CANDIDATES = 5  # GETs seen during sign-in that suggest_check tries, at most
LOGIN_TIMEOUT_S = 600.0
MAX_LEARNED = 8  # sign-in hosts one login may add
CHECK_S = 10  # a sign-in check waits this long for an answer
KEEP_ALIVE_S = 600.0

SaveState = Callable[[str, StorageState], None]
WaitForHuman = Callable[[Page], Awaitable[None]]
Log = Callable[[str], None]

ANCHOR = (
    "<!doctype html><title>argus sign-in</title><p>argus: sign in in the other window, then close that window when"
    " the app has loaded. This one closes by itself.</p>"
)


class SignInWaiter(Protocol):
    @property
    def headless(self) -> bool: ...
    async def wait(self, page: Page, policy: GuardPolicy) -> None: ...


class AuthError(Exception):
    pass


class AuthInProgress(AuthError):
    def __init__(self, persona: str) -> None:
        super().__init__(f"auth login {persona}: a sign-in is already in progress")
        self.persona = persona


class AuthRefused(AuthError):
    def __init__(self, reason: str, *, refused: RefusedSummary | None = None) -> None:
        super().__init__(reason)
        self.reason, self.refused = reason, refused or RefusedSummary()


class PersonaNotSignedIn(AuthError):
    def __init__(self, persona: str) -> None:
        super().__init__(f"persona {persona} is not signed in")
        self.persona = persona


class WindowSignIn:
    """Production waiter: opens a headed window, waits until closed within timeout_s, refuses early/blank close."""

    def __init__(self, *, timeout_s: float = LOGIN_TIMEOUT_S, headless: bool = False) -> None:
        self._timeout_s, self._headless = timeout_s, headless

    @property
    def headless(self) -> bool:
        return self._headless

    async def wait(self, page: Page, policy: GuardPolicy) -> None:
        closed = asyncio.Event()
        page.on("close", lambda _: closed.set())
        page.context.on("close", lambda _: closed.set())
        if page.is_closed():
            closed.set()
        try:
            async with asyncio.timeout(self._timeout_s):
                await closed.wait()
        except TimeoutError:
            raise AuthRefused(f"the sign-in window was not closed within {self._timeout_s:g} s") from None
        shown = page.url
        if urlsplit(shown).scheme not in ("http", "https") or is_auth_call(policy, shown):
            raise AuthRefused("the sign-in window was closed before signing in")


def summarize(state: StorageState) -> SessionSummary:
    return summarize_storage(state.get("cookies", []), state.get("origins", []))


def _holds(body: bytes, expect: str) -> bool:
    """A JSON object holds a value at the dotted key; any other body holds the text."""
    if isinstance(doc := parse_json(body), dict):
        return (got := raw_at(doc, expect)) is not MISSING and got is not None
    return expect in body.decode(errors="replace")


def verdict(
    policy: GuardPolicy, auth: AuthConfig, origin: str, status: int, location: str, body: bytes
) -> tuple[AuthVerdict, str]:
    """Read one check reply: 2xx matching check_expect is signed in; auth redirect is signed out."""
    if 200 <= status < 300:
        if not auth.check_expect or _holds(body, auth.check_expect):
            return SIGNED_IN, f"HTTP {status}"
        return CHECK_FAILED, f"{status} without {auth.check_expect!r}"
    if 300 <= status < 400 and location and is_auth_call(policy, urljoin(origin.rstrip("/") + "/", location)):
        return SIGNED_OUT, f"HTTP {status} to sign-in"
    return CHECK_FAILED, str(status)


async def check_sign_in(lease: Lease, auth: AuthConfig) -> list[AuthCheck]:
    """Each origin's verdict through the lease's network layer: [auth] check_path when set, else a page load."""
    if auth.check_path:
        return await _checks(lease.network, auth)
    page = await lease.context.new_page()
    try:
        out = []
        for origin in auth.origins:
            try:
                await page.goto(origin, timeout=CHECK_S * 1000)
                await lease.network.idle(quiet_ms=500, timeout_ms=CHECK_S * 1000)
            except Error as e:
                out.append(AuthCheck(origin=origin, status=None, verdict=CHECK_FAILED, detail=_no_answer(origin, e)))
                continue
            out.append(landed(lease.network.cfg, origin, page.url))
        return out
    finally:
        await page.close()


def landed(cfg: NetConfig, origin: str, url: str) -> AuthCheck:
    """A page load's verdict from where it ended: a sign-in URL, or a host off staging (an identity provider not yet
    learned), is signed out; anywhere else on staging, the app loaded with the session."""
    if urlsplit(url).scheme not in ("http", "https"):  # a browser error page: no verdict
        return AuthCheck(origin=origin, status=None, verdict=CHECK_FAILED, detail=f"the page did not load ({url[:80]})")
    if is_auth_call(cfg.policy, url) or not is_staging(cfg, url):
        return AuthCheck(origin=origin, status=None, verdict=SIGNED_OUT, detail=f"loaded a sign-in page ({mask(url)})")
    return AuthCheck(origin=origin, status=None, verdict=SIGNED_IN, detail="the app loaded")


def _no_answer(what: str, e: Exception) -> str:
    """No answer is no verdict: a slow server hangs as an ended session can, so neither is called expired."""
    if isinstance(e, PlaywrightTimeout):
        return f"no answer from {what} in {CHECK_S} s: the session may be fine; check again with argus auth status"
    return first_line(e)


async def _checks(net: Net, auth: AuthConfig) -> list[AuthCheck]:
    body = auth.check_body.encode() or None
    kind = "application/json" if auth.check_body.lstrip()[:1] in ("{", "[") else "text/plain; charset=utf-8"
    out: list[AuthCheck] = []
    for origin in auth.origins:
        url = origin.rstrip("/") + auth.check_path
        try:
            resp = await net.request(
                auth.check_method, url, body=body, headers={"content-type": kind} if body else None, max_redirects=0
            )
        except (Blocked, Error) as e:
            out.append(
                AuthCheck(origin=origin, status=None, verdict=CHECK_FAILED, detail=_no_answer(auth.check_path, e))
            )
            continue
        try:
            got = await resp.body() if auth.check_expect and 200 <= resp.status < 300 else b""
            v, why = verdict(net.cfg.policy, auth, origin, resp.status, resp.headers.get("location", ""), got)
        finally:
            await resp.dispose()
        out.append(AuthCheck(origin=origin, status=resp.status, verdict=v, detail=why))
    return out


async def _answer(lease: Lease, url: str) -> tuple[int, str] | None:
    try:
        resp = await lease.network.request("GET", url, max_redirects=0)
    except (Blocked, Error):
        return None
    try:
        return resp.status, resp.headers.get("location", "")
    finally:
        await resp.dispose()


async def suggest_check(signed: Lease, bare: Lease, urls: Sequence[str]) -> str | None:
    """First observed 2xx GET answering 2xx signed-in and 401/403/auth-redirect without cookies."""
    policy = signed.network.cfg.policy
    for url in urls[:CANDIDATES]:
        mine, theirs = await _answer(signed, url), await _answer(bare, url)
        if mine is None or theirs is None or not 200 <= mine[0] < 300:
            continue
        status, location = theirs
        if status in (401, 403) or (
            300 <= status < 400 and bool(location) and is_auth_call(policy, urljoin(url, location))
        ):
            return urlsplit(url).path or "/"
    return None


async def _human(
    ctx: BrowserContext,
    net: Net,
    origins: Sequence[str],
    wait: WaitForHuman,
    *,
    blocked: list[Block] | None,
    seen: list[str] | None,
) -> StorageState:
    jar: list[list[Cookie]] = []
    nudge, done = asyncio.Event(), asyncio.Event()
    wanted, found = {origin_of(o) for o in origins}, dict[str, str]()

    def heard(resp: Response) -> None:
        req, parts = resp.request, urlsplit(resp.url)
        ours = req.method == "GET" and 200 <= resp.status < 300 and origin_of(resp.url) in wanted
        if ours and not is_auth_call(net.cfg.policy, resp.url):
            found.setdefault(f"{parts.scheme}://{parts.netloc}{parts.path or '/'}", req.resource_type)

    async def poll() -> None:
        while not done.is_set():
            with contextlib.suppress(Error):
                jar[:] = [await ctx.cookies()]
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(nudge.wait(), POLL_S)
            nudge.clear()

    poller = asyncio.create_task(poll())
    try:
        if ctx.pages:
            await ctx.pages[0].set_content(ANCHOR)
        page = await ctx.new_page()
        page.on("load", lambda _: nudge.set())
        ctx.on("response", heard)
        await page.goto(origins[0])
        await wait(page)
        try:
            return await ctx.storage_state(indexed_db=True)
        except Error:
            if not jar:
                raise
            return cast(StorageState, {"cookies": jar[0], "origins": []})
    finally:
        done.set()
        nudge.set()
        await poller
        if blocked is not None:
            blocked.extend(net.blocks)
        if seen is not None:
            seen.extend(sorted(found, key=lambda url: found[url] not in API_RESOURCE_TYPES))


async def sign_in(
    pool: Pool,
    persona: str,
    origins: Sequence[str],
    wait_for_human: WaitForHuman | SignInWaiter,
    save: SaveState | None = None,
    *,
    headless: bool | None = None,
    blocked: list[Block] | None = None,
    seen: list[str] | None = None,
    learned: list[str] | None = None,
) -> StorageState:
    """Interactive sign-in on the first origin, then headless visit of every origin to warm all sessions. With
    `learned`, the window learns the sign-in hosts its writes reached (Net._excused), added there once the human
    finished: a sign-in that fails records none."""
    if not origins:
        raise ValueError("sign_in needs at least one origin (auth.origins)")
    if persona == ANON:
        raise ValueError(f"{ANON!r} is built in and never signs in")
    waiter = wait_for_human
    if headless is None:
        headless = True if callable(waiter) else waiter.headless
    async with pool.sign_in_context(persona, headless=headless, learn=learned is not None) as (ctx, net):

        async def _wait(p: Page) -> None:
            await (waiter(p) if callable(waiter) else waiter.wait(p, net.cfg.policy))

        state = await _human(ctx, net, origins, _wait, blocked=blocked, seen=seen)
        if learned is not None:
            learned.extend(sorted(net.learned)[:MAX_LEARNED])
    lease = await pool.lease(f"sign-in-{secrets.token_hex(4)}", state, persona=persona, signing_in=True)
    stored: Stored = {}
    try:
        page = await lease.page()
        for origin in origins:
            await page.goto(origin)
            await lease.network.idle(quiet_ms=300, timeout_ms=5_000)  # an app sets its token after it loads
            stored |= await _session_storage(page)
        kept = {"sessionStorage": stored, "bearer": dict(lease.network.bearer)}  # what a storage state leaves out
        state = cast(StorageState, {**await lease.context.storage_state(indexed_db=True), **kept})
    finally:
        if blocked is not None:
            blocked.extend(lease.network.blocks)
        await pool.release(lease.lease_id)
    if save is not None:
        save(persona, state)
    return state


async def _session_storage(page: Page) -> Stored:
    """Each origin's sessionStorage in the page and its frames (a frame that cannot be read is skipped)."""
    out: Stored = {}
    for frame in page.frames:
        with contextlib.suppress(Error):
            origin, items = await frame.evaluate(
                "() => [location.origin, Object.fromEntries(Object.entries(sessionStorage))]"
            )
            if items and origin != "null":
                out[str(origin)] = {str(k): str(v) for k, v in items.items()}
    return out


class Auth:
    """Owns Persona Vault state, interactive sign-in, live status checks and Warm profile cool-down/keep-alive."""

    def __init__(
        self,
        pool: Pool,
        vault: Vault,
        settings: WorkspaceSettings,
        *,
        waiter: SignInWaiter | None = None,
        clock: Clock = SYSTEM_CLOCK,
        keep_alive_s: float = KEEP_ALIVE_S,
        log: Log | None = None,
    ) -> None:
        self._pool, self._vault, self._settings = pool, vault, settings
        self._waiter: SignInWaiter = waiter or WindowSignIn()
        self._clock, self._keep_alive_s, self._log = clock, keep_alive_s, log
        self._signing_in: set[str] = set()
        self._signed: dict[str, float] = {}
        self._kept: dict[str, float] = {}
        self._refreshing: dict[str, asyncio.Lock] = {}

    def _emit(self, line: str) -> None:
        if self._log is not None:
            self._log(mask(line))

    def state(self, persona: str) -> StorageState | None:
        if persona == ANON:
            return None
        try:
            return cast(StorageState, json.loads(self._vault.get(persona)))
        except VaultError:
            raise PersonaNotSignedIn(persona) from None

    def signed_personas(self) -> tuple[str, ...]:
        saved = self._vault.names()
        return (ANON, *(p.name for p in self._settings.config.auth.personas if p.name in saved))

    def warm_until(self, persona: str) -> float:
        never = -math.inf  # not monotonic 0: on a machine up for less than keep_warm_hours that reads as recent
        used = self._pool.used.get(persona, never)
        return max(self._signed.get(persona, never), used) + self._settings.config.auth.keep_warm_hours * 3600

    def _wall_of(self, monotonic_ts: float) -> float:
        return self._clock.wall() + monotonic_ts - self._clock.monotonic()

    def warm(self, now: float | None = None) -> list[str]:
        if not self._pool.started:
            return []
        t = self._clock.monotonic() if now is None else now
        leased = {self._pool.get(lid).persona for lid in self._pool.leases()}
        return [p for p in self._pool.warm() if p in leased or t < self.warm_until(p)]

    async def keep_warm(self, now: float | None = None) -> None:
        if not self._pool.started:
            return
        self._pool.refresh_net_cfg()
        t = self._clock.monotonic() if now is None else now
        for p in self._pool.warm():
            if p not in self.warm(t):  # read live: a lease may open while an earlier persona's keep-alive runs
                await self._pool.close_profile(p)
                self._emit(f"argusd: session {p}: cooled down; its profile is closed until its next use")
            elif t - self._kept.get(p, 0.0) >= self._keep_alive_s:
                self._kept[p] = t
                await self._keep_alive(p)

    async def refresh(self, p: str) -> bool:
        """One silent refresh of a persona's session, asked for when a page of its lease ended on a sign-in screen:
        a keep-alive tick now. Its pages may post to the sign-in hosts (a token refresh does); a lease's may not.
        True when the server still knows the session afterwards. One at a time per persona; a persona with no
        profile is never refreshed."""
        async with self._refreshing.setdefault(p, asyncio.Lock()):
            return await self._keep_alive(p)

    async def _keep_alive(self, p: str) -> bool:
        """One persona's tick; True when the session is still alive. A failure is logged and left for the next
        tick, never raised into the watchdog. A
        server that says the session ended (its cookies may still be unexpired) closes the profile and keeps the vault
        as it was. The check runs on the keep-alive pages' own network layer, which is not a use of the persona."""
        auth = self._settings.config.auth
        try:
            saved = json.loads(self._vault.get(p))
            state, net, urls = await self._pool.keep_alive(p, auth.origins, state=saved)
            checks = await _checks(net, auth) if auth.check_path else [landed(net.cfg, *ou) for ou in urls]
        except (Error, ProfileError, VaultError, ValueError) as e:
            self._emit(f"argusd: session {p}: keep-alive failed ({first_line(e)}); the next tick tries again")
            return False
        if any(c.verdict == SIGNED_OUT for c in checks):
            await self._pool.close_profile(p)
            self._emit(f"argusd: session {p}: the server ended its session; run `argus auth login {p}`")
            return False
        _, stored, bearer = split_state(saved)
        kept = {**state, "sessionStorage": stored, "bearer": {**bearer, **net.bearer}}
        self._vault.put(p, json.dumps(kept).encode())
        self._emit(f"argusd: session {p}: kept alive; {session_text(summarize(state), self._clock.wall())}")
        return True

    def reset_warm(self) -> None:
        self._signed.clear()
        self._kept.clear()

    def _classify_blocks(self, blocked: Sequence[Block]) -> RefusedSummary:
        pol = self._settings.policy
        rows = [
            (b.rule, urlsplit(b.url).netloc, b.method, b.resource == "document" or is_auth_call(pol, b.url))
            for b in blocked
        ]
        return classify_refused(rows)

    def _status_row(
        self, persona: str, checks: Sequence[AuthCheck], state: StorageState, warm_ts: float | None
    ) -> PersonaAuthStatus:
        cfg = self._settings.config
        urls = [*cfg.auth.origins, cfg.app.base_url, *(f"//{h}" for h in self._pool.net_cfg.policy.auth_hosts)]
        hosts = [h for h in (urlsplit(u).hostname for u in urls) if h]
        jar = [(str(c.get("domain", "")), float(c.get("expires", -1))) for c in state.get("cookies", [])]
        now = self._clock.wall()
        return PersonaAuthStatus(
            name=persona,
            state="checked",
            checks=tuple(checks),
            cookies=summarize_cookies(jar, hosts, now),
            warm_until=warm_ts,
            checked_at=now,
        )

    async def _borrow(self, persona: str) -> Lease:
        await self._pool.ensure_started()
        return await self._pool.lease(f"auth-{secrets.token_hex(4)}", self.state(persona), persona=persona)

    async def login(self, persona: str) -> LoginResult:
        if persona in self._signing_in:
            raise AuthInProgress(persona)
        self._signing_in.add(persona)
        blocked: list[Block] = []
        seen: list[str] = []
        learned: list[str] | None = [] if self._settings.config.app.auth_hosts is None else None  # set: exact
        try:
            await self._pool.ensure_started()
            self._emit(f"argusd: session {persona}: sign-in window open")
            state = await sign_in(
                self._pool,
                persona,
                self._settings.config.auth.origins,
                self._waiter,
                lambda name, st: self._vault.put(name, json.dumps(st).encode()),
                blocked=blocked,
                seen=seen,
                learned=learned,
            )
        except AuthRefused as e:
            raise AuthRefused(e.reason, refused=self._classify_blocks(blocked)) from None
        except (ValueError, Error, ProfileError) as e:
            why = f"auth login {persona}: {first_line(e)}"
            raise AuthRefused(why, refused=self._classify_blocks(blocked)) from None
        finally:
            self._signing_in.discard(persona)
        if learned:  # before the checks below, whose pages may write there as a token refresh does
            self._vault.learn_hosts(learned)
            self._pool.refresh_net_cfg()
        self._signed[persona] = self._kept[persona] = self._clock.monotonic()
        self._emit(f"argusd: session {persona}: signed in; {session_text(summarize(state), self._clock.wall())}")
        suggested: str | None = None
        lease = await self._borrow(persona)
        try:
            checks = await check_sign_in(lease, self._settings.config.auth)
            if self._settings.config.auth.check_path and not all(c.verdict == SIGNED_IN for c in checks):
                bare = await self._borrow(ANON)
                try:
                    suggested = await suggest_check(lease, bare, seen)
                finally:
                    await self._pool.release(bare.lease_id)
        finally:
            await self._pool.release(lease.lease_id)
        row = self._status_row(persona, checks, state, self._wall_of(self.warm_until(persona)))
        refused = self._classify_blocks(blocked)
        return LoginResult(status=row, refused=refused, suggested_check_path=suggested, learned=tuple(learned or ()))

    async def status(self, personas: Sequence[str] = ()) -> list[PersonaAuthStatus]:
        saved, rows = self._vault.names(), list[PersonaAuthStatus]()
        names = list(personas) or [p.name for p in self._settings.config.auth.personas]
        for p in names:
            if p in self._signing_in or p not in saved:
                st: PersonaState = "in progress" if p in self._signing_in else "not signed in"
                rows.append(PersonaAuthStatus(name=p, state=st))
                continue
            lease = await self._borrow(p)
            try:
                checks = await check_sign_in(lease, self._settings.config.auth)
                state = await lease.context.storage_state(indexed_db=True)
            finally:
                await self._pool.release(lease.lease_id)
            self._emit(f"argusd: session {p}: checked; {session_text(summarize(state), self._clock.wall())}")
            warm_ts = self._wall_of(self.warm_until(p)) if p in self._pool.warm() else None
            rows.append(self._status_row(p, checks, state, warm_ts))
        return rows
