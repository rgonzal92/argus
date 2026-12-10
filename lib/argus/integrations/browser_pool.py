"""The browser pool (spec section 8.1, `system_channel`): one system Chrome or Edge per process, driven through
Playwright's async API, and one network-guarded context per lease.

Playwright never sees a browser cache. Before it starts, PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD is set and
PLAYWRIGHT_BROWSERS_PATH points at an empty folder argus owns; every launch names a system channel, so no downloaded
browser is ever looked up. Each context blocks service workers, so every request passes the network layer.

A persona signed in with a profile (user decision, 2026-12-10) keeps its cookies in `<profiles>/<persona>`, a 0700
folder outside the vault. The pool opens it in a persistent context of a browser of its own, keeps it open (warm),
and shares it among the persona's leases: each lease gets a Share of it, with its own pages, the events of those
pages only, and its own network layer, to which the context's one route hands its pages' requests. A persona
without a profile, and anon, get an isolated context per lease from its saved state."""

import asyncio
import contextlib
import json
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urljoin, urlsplit

import msgspec
from playwright.async_api import (
    Browser,
    BrowserContext,
    Cookie,
    Error,
    Page,
    Playwright,
    Request,
    Response,
    Route,
    StorageState,
    async_playwright,
)

from argus.core.config import ANON, AuthConfig, GuardPolicy
from argus.integrations.netlayer import (
    API_RESOURCE_TYPES,
    Block,
    Blocked,
    Net,
    NetConfig,
    Sink,
    install,
    is_auth_call,
    origin_of,
)
from argus.integrations.recorder import Recorder

Channel = Literal["chrome", "msedge"]
CHANNELS: tuple[Channel, ...] = ("chrome", "msedge")
# Where Playwright looks for each channel (its own registry, inspected in 1.65); argus runs on Linux or WSL2.
CHANNEL_PATHS: dict[str, dict[Channel, str]] = {
    "linux": {"chrome": "/opt/google/chrome/chrome", "msedge": "/opt/microsoft/msedge/msedge"},
    "darwin": {
        "chrome": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "msedge": "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    },
}
SaveState = Callable[[str, StorageState], None]  # (persona, state): hands the state to the vault
WaitForHuman = Callable[[Page], Awaitable[None]]  # returns once the person (or a test) has signed in on the page
RouteHandler = Callable[[Route, Request], Awaitable[None]]
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # one folder name, as a vault entry's
POLL_S = 1.0  # how often sign-in reads the cookies while the person signs in
CANDIDATES = 5  # GETs seen during sign-in that suggest_check tries as a check, at most
SIGNED_IN, SIGNED_OUT, CHECK_FAILED = "signed in", "signed out", "check failed"


class ProfileError(Exception):
    """A persona profile folder argus will not use."""


def find_channel(preferred: Channel = "chrome") -> Channel | None:
    """The installed system channel, the preferred one first; None when neither is installed."""
    paths = CHANNEL_PATHS.get(sys.platform, {})
    for channel in (preferred, *[c for c in CHANNELS if c != preferred]):
        path = paths.get(channel)
        if path and os.access(path, os.X_OK):
            return channel
    return None


def launch_args(isolate_origins: Sequence[str] = ()) -> list[str]:
    """Chromium flags. Local Network Access checks are off: the network layer answers writes with route.fulfill,
    and Chrome takes a page answered that way for a public one, refusing its calls to a private or loopback staging
    host (measured). Each listed origin gets its own renderer process, so a cross-origin iframe is out of process.
    Chromium ignores the port of an isolated origin (measured: an origin that differed only by port shared the
    page's process), so a port-bearing origin also turns on per-origin process isolation."""
    args = ["--disable-features=LocalNetworkAccessChecks"]
    if isolate_origins:
        args.append(f"--isolate-origins={','.join(isolate_origins)}")
    if any(urlsplit(o).port for o in isolate_origins):
        args.append("--enable-features=StrictOriginIsolation")
    return args


def profile_dir(root: Path, persona: str) -> Path:
    """`<root>/<persona>`, each folder made 0700 when absent. ProfileError for a name that is not one folder, or a
    folder that is a symlink, not ours, or wider than 0700: a profile holds the persona's cookies, as the vault
    keyfile holds its key."""
    if not PROFILE_NAME.fullmatch(persona):
        raise ProfileError(f"{persona!r} cannot name a profile folder: use letters, digits, '.', '_' or '-'")
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for folder in (root, root / persona):
        with contextlib.suppress(FileExistsError):
            os.mkdir(folder, 0o700)  # never through a symlink planted meanwhile: lstat below refuses one
        st = os.lstat(folder)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise ProfileError(f"{folder} must be a folder of yours with mode 0700 (it holds sign-in cookies)")
    return root / persona


def _page_of(event: object) -> Page | None:
    """The page a context event came from (a page, a request's or response's frame's, a console message's, a page
    error's); None when it has none, such as a worker's request."""
    try:
        if isinstance(event, Page):
            return event
        if isinstance(event, Request | Response):
            return event.frame.page
        page = getattr(event, "page", None)
    except Error:
        return None
    return page if isinstance(page, Page) else None


class Share:
    """One lease's share of a Warm context: the pages it opened and their popups, the context's events for those
    pages only, and one route handler (its network layer's), which the context's one route hands those pages'
    requests to. It stands in for the BrowserContext a Lease holds (cast once, in Pool.lease): any member it does
    not define, such as cookies, storage_state or request, is the shared context's own. `rest` owns the pages and
    worker requests no other share owns."""

    def __init__(self, warm: "Warm", *, rest: bool = False) -> None:
        self.warm, self.rest = warm, rest
        self._pages: dict[Page, None] = {}  # in the order opened
        self._heard: dict[tuple[str, Callable[[Any], Any]], Callable[[Any], Any]] = {}
        self.handler: RouteHandler | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.warm.context, name)

    def owns(self, page: Page | None) -> bool:
        if self.rest:
            return not any(s.owns(page) for s in self.warm.shares)
        return page is not None and page in self._pages

    def adopt(self, page: Page) -> None:
        """A page of this share, and so is each popup it opens."""
        self._pages[page] = None
        page.on("popup", self.adopt)

    @property
    def pages(self) -> list[Page]:
        return [p for p in self._pages if not p.is_closed()]

    async def new_page(self) -> Page:
        page = await self.warm.context.new_page()
        self.adopt(page)
        return page

    def on(self, event: str, f: Callable[[Any], Any]) -> None:
        def heard(arg: Any) -> Any:
            return f(arg) if self.owns(_page_of(arg)) else None

        self._heard[(event, f)] = heard
        self.warm.context.on(cast(Any, event), heard)

    def remove_listener(self, event: str, f: Callable[[Any], Any]) -> None:
        if (heard := self._heard.pop((event, f), None)) is not None:
            self.warm.context.remove_listener(cast(Any, event), heard)

    async def route(self, url: str, handler: RouteHandler) -> None:
        """The network layer's route (netlayer.install), handed this share's requests by the context's route."""
        if url != "**/*":
            raise ValueError(f"a share of a profile takes one route, for every URL, not {url!r}")
        self.handler = handler

    async def close(self) -> None:
        """Stop hearing the context and close this share's pages; the shared context stays open."""
        for event, f in list(self._heard):
            self.remove_listener(event, f)
        if self in self.warm.shares:
            self.warm.shares.remove(self)
        for page in self.pages:
            with contextlib.suppress(Error):
                await page.close()


@dataclass(eq=False)
class Warm:
    """A persona's profile open in a persistent context, shared by its leases."""

    persona: str
    context: BrowserContext
    shares: list[Share] = field(default_factory=list)
    keep: tuple[Share, Net] | None = None  # the keep-alive's pages and their network layer
    rest_net: Net | None = None  # the network layer of `rest`
    rest: Share = field(init=False)

    def __post_init__(self) -> None:
        self.rest = Share(self, rest=True)

    async def route(self, route: Route, request: Request) -> None:
        """The context's one route: each request goes to the network layer of the share that owns its page."""
        page = _page_of(request)
        share = next((s for s in self.shares if s.owns(page)), self.rest)
        if share.handler is None:  # its layer is not installed yet: nothing goes out unchecked
            await route.abort("blockedbyclient")
        else:
            await share.handler(route, request)


@dataclass(eq=False)
class Lease:
    """A context lent out under a lease id: its network layer and flight recorder come with it."""

    lease_id: str
    persona: str
    context: BrowserContext  # a Share, for a persona with a profile
    network: Net  # not "net": the clean-room check would read "<name> dot net" as a host name
    recorder: Recorder

    async def page(self) -> Page:
        return self.context.pages[0] if self.context.pages else await self.context.new_page()


class Pool:
    def __init__(self, net_cfg: NetConfig, sink: Sink | None = None, *, profiles: Path | None = None) -> None:
        """`profiles`: the folder of persona profiles; None: no persona has one, every lease gets its own context."""
        self.net_cfg, self.sink, self.profiles = net_cfg, sink, profiles
        self.used: dict[str, float] = {}  # persona -> time.monotonic() of its last lease or release
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._launch: tuple[Channel, list[str]] = ("chrome", [])
        self._leases: dict[str, Lease] = {}
        self._warm: dict[str, Warm] = {}
        self._opening: dict[str, asyncio.Lock] = {}
        self._signing: set[str] = set()  # personas whose profile a sign-in holds open

    @property
    def browser(self) -> Browser:
        if self._browser is None:
            raise RuntimeError("the browser pool is not started")
        return self._browser

    async def start(
        self, channel: Channel, browsers_dir: Path, *, headless: bool = True, isolate_origins: Sequence[str] = ()
    ) -> None:
        """Launch the system browser. `browsers_dir` is argus's own browser folder and must be empty."""
        if channel not in CHANNELS:
            raise ValueError(f"channel {channel!r} is not one of {CHANNELS}")
        if self._browser is not None:
            raise RuntimeError("the browser pool is already started")
        browsers_dir.mkdir(parents=True, exist_ok=True)
        if any(browsers_dir.iterdir()):
            raise RuntimeError(f"{browsers_dir} must be empty: argus only uses the system {channel}")
        os.environ["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] = "1"
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_dir)
        pw = await async_playwright().start()
        self._launch = channel, launch_args(isolate_origins)
        try:
            self._browser = await pw.chromium.launch(channel=channel, headless=headless, args=self._launch[1])
        except BaseException:
            await pw.stop()
            raise
        self._pw = pw

    def _cfg(self, signing_in: bool) -> NetConfig:
        return msgspec.structs.replace(self.net_cfg, signing_in=True) if signing_in else self.net_cfg

    def update_net_cfg(self, net_cfg: NetConfig) -> None:
        """Apply a refreshed NetConfig to future leases and to every open lease and warm context."""
        if net_cfg == self.net_cfg:
            return
        self.net_cfg = net_cfg
        for lease in self._leases.values():
            lease.network.cfg = self._cfg(lease.network.cfg.signing_in)
            lease.recorder.cfg = lease.network.cfg
        for warm in self._warm.values():
            if warm.rest_net is not None:
                warm.rest_net.cfg = self.net_cfg
            if warm.keep is not None:
                warm.keep[1].cfg = self._cfg(True)

    async def context(
        self, state: StorageState | None = None, *, signing_in: bool = False, sink: Sink | None = None
    ) -> tuple[BrowserContext, Net]:
        """A new context with the persona's sign-in state (none for anon) and the network layer installed.
        `signing_in` lets writes reach the sign-in hosts; only sign-in uses it."""
        ctx = await self.browser.new_context(storage_state=state, service_workers="block")
        try:
            net = await install(ctx, self._cfg(signing_in), sink or self.sink)
        except BaseException:
            await ctx.close()
            raise
        return ctx, net

    async def launch_profile(self, persona: str, *, headless: bool = True) -> BrowserContext:
        """The persona's profile in a persistent context of a browser of its own, launched as the pool's was (same
        channel, flags and browser folder), service workers blocked. It opens with one blank page, which the caller
        keeps open (see _share); it installs the network layer before navigating."""
        if self._pw is None or self.profiles is None:
            raise RuntimeError("the browser pool is not started, or keeps no profiles")
        channel, args = self._launch
        folder = profile_dir(self.profiles, persona)
        return await self._pw.chromium.launch_persistent_context(
            folder, channel=channel, headless=headless, args=args, service_workers="block"
        )

    def warm(self) -> list[str]:
        """The personas whose profile is open."""
        return list(self._warm)

    def _profiled(self, persona: str) -> bool:
        """Whether the persona's leases share its profile: it has one, and no sign-in holds it."""
        return (
            self.profiles is not None
            and persona not in self._signing
            and bool(PROFILE_NAME.fullmatch(persona))
            and (persona in self._warm or (persona != ANON and (self.profiles / persona).is_dir()))
        )

    async def _share(self, persona: str, state: StorageState | None) -> Warm:
        """The persona's Warm context, opened headless on first use. A browser that closed dropped its session
        cookies: those of `state` (the vault's copy) the profile lacks are put back. The blank page it opens with
        stays open, owned by no lease: Chrome drops a persistent context's session cookies when its last page
        closes (measured)."""
        async with self._opening.setdefault(persona, asyncio.Lock()):
            if (warm := self._warm.get(persona)) is not None:
                return warm
            ctx = await self.launch_profile(persona)
            try:
                warm = Warm(persona, ctx)
                warm.rest_net = await install(cast(BrowserContext, warm.rest), self.net_cfg, self.sink)
                await ctx.route("**/*", warm.route)
                have = {(c.get("name"), c.get("domain"), c.get("path")) for c in await ctx.cookies()}
                saved = state.get("cookies", []) if state else []
                if lost := [c for c in saved if (c.get("name"), c.get("domain"), c.get("path")) not in have]:
                    await ctx.add_cookies(cast(Any, lost))  # a saved cookie is a cookie to set
            except BaseException:
                await ctx.close()
                raise
            ctx.on("close", lambda _: self._forget(warm))
            self._warm[persona] = warm
            return warm

    def _forget(self, warm: Warm) -> None:
        if self._warm.get(warm.persona) is warm:
            del self._warm[warm.persona]

    async def close_profile(self, persona: str) -> None:
        """Close the persona's Warm context; the pages of its leases close with it."""
        if (warm := self._warm.pop(persona, None)) is not None:
            with contextlib.suppress(Error):
                await warm.context.close()

    async def lease(
        self,
        lease_id: str,
        state: StorageState | None = None,
        *,
        persona: str = ANON,
        sink: Sink | None = None,
        signing_in: bool = False,
    ) -> Lease:
        """A context lent out under `lease_id`: a Share of the persona's profile when it has one, else a context of
        its own from `state` (none for anon). `signing_in` lets writes reach the sign-in hosts (sign-in only)."""
        if lease_id in self._leases:
            raise ValueError(f"lease {lease_id!r} is already open")
        if self._profiled(persona):
            share = Share(await self._share(persona, state))
            share.warm.shares.append(share)
            ctx = cast(BrowserContext, share)
            try:
                net = await install(ctx, self._cfg(signing_in), sink or self.sink)
            except BaseException:
                await share.close()
                raise
        else:
            ctx, net = await self.context(state, signing_in=signing_in, sink=sink)
        lease = Lease(lease_id, persona, ctx, net, Recorder(net.cfg).attach(ctx))
        self._leases[lease_id] = lease
        self.used[persona] = time.monotonic()
        return lease

    def get(self, lease_id: str) -> Lease:
        try:
            return self._leases[lease_id]
        except KeyError:
            raise KeyError(f"no open lease {lease_id!r}") from None

    def leases(self) -> list[str]:
        return list(self._leases)

    async def release(self, lease_id: str) -> None:
        """Close the lease's context (a Share: its pages only) and wait for its queued store writes. Releasing an
        unknown or released lease does nothing."""
        lease = self._leases.pop(lease_id, None)
        if lease is not None:
            await lease.context.close()
            await lease.network.flush()
            self.used[lease.persona] = time.monotonic()

    async def keep_alive(self, persona: str, origins: Sequence[str]) -> StorageState:
        """One keep-alive tick: reload each origin in the persona's keep-alive pages, one per origin, so a silent
        sign-on or token refresh runs. Those pages may write to the sign-in hosts, as sign-in may (a token refresh
        posts there); a lease's pages may not. Returns the context's state. Not a use: the persona still cools."""
        warm = await self._share(persona, None)
        if warm.keep is None:
            share = Share(warm)
            warm.shares.append(share)
            warm.keep = share, await install(cast(BrowserContext, share), self._cfg(True), self.sink)
        share, net = warm.keep
        pages = share.pages
        for i, origin in enumerate(origins):
            await (pages[i] if i < len(pages) else await share.new_page()).goto(origin)
        await net.idle(quiet_ms=500, timeout_ms=10_000)
        return await warm.context.storage_state()

    async def stop(self) -> None:
        for lease_id in list(self._leases):
            await self.release(lease_id)
        for persona in list(self._warm):
            await self.close_profile(persona)
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None


ANCHOR = (
    "<!doctype html><title>argus sign-in</title><p>argus: sign in in the other window, then close that window when"
    " the app has loaded. This one closes by itself.</p>"
)


async def _human(
    ctx: BrowserContext,
    net: Net,
    origins: Sequence[str],
    wait: WaitForHuman,
    *,
    blocked: list[Block] | None,
    seen: list[str] | None,
) -> StorageState:
    """Open the first origin in a page of its own, wait while the person signs in, and return the state. The
    context's other page (a profile's first; ANCHOR in its window) stays open, as Chrome drops a profile's session
    cookies with its last page. The cookies are also read every POLL_S and on each load meanwhile, so a browser that
    quits as its window closes still leaves them (without local storage). `seen` receives each GET to an origin
    that answered 2xx meanwhile, as origin and path (no query, no body; no sign-in call), fetch and XHR first. The
    context is closed on the way out."""
    jar: list[list[Cookie]] = []
    nudge, done = asyncio.Event(), asyncio.Event()
    wanted, found = {origin_of(o) for o in origins}, dict[str, str]()  # URL -> resource type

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
            return await ctx.storage_state()
        except Error:  # the browser quit with its window: the cookies read last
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
        with contextlib.suppress(Error):
            await ctx.close()


async def sign_in(
    pool: Pool,
    persona: str,
    origins: Sequence[str],
    wait_for_human: WaitForHuman,
    save: SaveState | None = None,
    *,
    headless: bool = True,
    blocked: list[Block] | None = None,
    seen: list[str] | None = None,
) -> StorageState:
    """The person signs in on the first origin: in a window on the persona's profile when the pool keeps profiles
    (headed unless `headless`), else in a fresh context. Then every origin is visited headless, in a signing-in
    lease of the persona (its profile reopened in the pool, and kept warm), so that each origin keeps its own
    session; the state is exported, handed to `save` (the vault) and returned. `blocked` receives the requests the
    network layer refused meanwhile, `seen` the GETs the app answered 2xx while the person signed in (_human).
    Tests pass a sign-in callback for the person."""
    if not origins:
        raise ValueError("sign_in needs at least one origin (auth.origins)")
    if persona == ANON:
        raise ValueError(f"{ANON!r} is built in and never signs in")
    profiled = pool.profiles is not None
    await pool.close_profile(persona)  # its browser holds the profile's lock
    pool._signing.add(persona)
    try:
        if profiled:
            ctx = await pool.launch_profile(persona, headless=headless)
            try:
                net = await install(ctx, pool._cfg(True), pool.sink)
            except BaseException:
                await ctx.close()
                raise
        else:
            ctx, net = await pool.context(signing_in=True)
        state = await _human(ctx, net, origins, wait_for_human, blocked=blocked, seen=seen)
    finally:
        pool._signing.discard(persona)
    lease = await pool.lease(f"sign-in-{secrets.token_hex(4)}", state, persona=persona, signing_in=True)
    try:
        page = await lease.page()
        for origin in origins:
            await page.goto(origin)
        state = await lease.context.storage_state()
    finally:
        if blocked is not None:
            blocked.extend(lease.network.blocks)
        await pool.release(lease.lease_id)
    if save is not None:
        save(persona, state)
    return state


# ---------------------------------------------------------------- what a sign-in holds, and whether it still works


class SessionSummary(msgspec.Struct, frozen=True, kw_only=True):
    """What a sign-in state holds, never a value or a name: per cookie domain its cookie count and earliest expiry
    (Unix time; None when all are session cookies, which end with the browser), and per origin its localStorage
    key count. sessionStorage and page memory are never in a state."""

    cookies: dict[str, tuple[int, float | None]]
    local_storage: dict[str, int]


def summarize(state: StorageState) -> SessionSummary:
    jar: dict[str, tuple[int, float | None]] = {}
    for c in state.get("cookies", []):
        domain, ends = c.get("domain", ""), c.get("expires", -1)
        n, first = jar.get(domain, (0, None))
        jar[domain] = (n + 1, first if ends <= 0 else min(ends, first or ends))
    stored = {o.get("origin", ""): len(o.get("localStorage", [])) for o in state.get("origins", [])}
    return SessionSummary(cookies=jar, local_storage=stored)


class AuthCheck(msgspec.Struct, frozen=True, kw_only=True):
    origin: str
    status: int | None  # None when no reply came: the network layer refused the check, or it failed
    verdict: str  # SIGNED_IN, SIGNED_OUT or CHECK_FAILED
    detail: str


def _holds(body: bytes, expect: str) -> bool:
    """A JSON object body holds `expect` as a dotted key with a value (not null); any other body as text."""
    text = body.decode(errors="replace")
    try:
        doc: object = json.loads(text)
    except ValueError:
        return expect in text
    if not isinstance(doc, dict):
        return expect in text
    for key in expect.split("."):
        doc = doc.get(key) if isinstance(doc, dict) else None
    return doc is not None


def verdict(
    policy: GuardPolicy, auth: AuthConfig, origin: str, status: int, location: str, body: bytes
) -> tuple[str, str]:
    """How `auth status` reads one check's reply, as (verdict, detail): a 2xx (holding auth.check_expect, when set)
    is signed in; a redirect to a sign-in URL (a sign-in host, or a sign-in path: is_auth_call, as the pre-pass
    reads a page) is signed out; anything else is a failed check, never signed in."""
    if 200 <= status < 300:
        if not auth.check_expect or _holds(body, auth.check_expect):
            return SIGNED_IN, f"HTTP {status}"
        return CHECK_FAILED, f"{status} without {auth.check_expect!r}"
    if 300 <= status < 400 and location and is_auth_call(policy, urljoin(origin.rstrip("/") + "/", location)):
        return SIGNED_OUT, f"HTTP {status} to sign-in"
    return CHECK_FAILED, str(status)


async def check_sign_in(lease: Lease, auth: AuthConfig) -> list[AuthCheck]:
    """`auth status`'s check of each origin, made through the lease's network layer (staging-only writes, the deny
    list): auth.check_method on auth.check_path, with auth.check_body, redirects not followed."""
    body = auth.check_body.encode() or None
    kind = "application/json" if auth.check_body.lstrip()[:1] in ("{", "[") else "text/plain; charset=utf-8"
    out = []
    for origin in auth.origins:
        url = origin.rstrip("/") + auth.check_path
        try:
            resp = await lease.network.request(
                auth.check_method, url, body=body, headers={"content-type": kind} if body else None, max_redirects=0
            )
        except (Blocked, Error) as e:
            why = (str(e).strip().splitlines() or [type(e).__name__])[0]
            out.append(AuthCheck(origin=origin, status=None, verdict=CHECK_FAILED, detail=why))
            continue
        try:
            got = await resp.body() if auth.check_expect and 200 <= resp.status < 300 else b""
            v, why = verdict(lease.network.cfg.policy, auth, origin, resp.status, resp.headers.get("location", ""), got)
        finally:
            await resp.dispose()
        out.append(AuthCheck(origin=origin, status=resp.status, verdict=v, detail=why))
    return out


async def _answer(lease: Lease, url: str) -> tuple[int, str] | None:
    """A GET's status and Location through the lease's network layer, redirects not followed; None for no reply."""
    try:
        resp = await lease.network.request("GET", url, max_redirects=0)
    except (Blocked, Error):
        return None
    try:
        return resp.status, resp.headers.get("location", "")
    finally:
        await resp.dispose()


async def suggest_check(signed: Lease, bare: Lease, urls: Sequence[str]) -> str | None:
    """A check_path for [auth]: the path of the first of up to CANDIDATES URLs (GETs seen during sign-in) that
    answers 2xx with the session (`signed`) and, without one (`bare`, a context with no cookies), 401, 403 or a
    redirect to a sign-in URL. None when none does."""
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
