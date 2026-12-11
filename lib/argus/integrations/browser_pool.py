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
import stat
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import msgspec
from playwright.async_api import (
    Browser,
    BrowserContext,
    Error,
    Page,
    Playwright,
    Request,
    Response,
    Route,
    StorageState,
    async_playwright,
)

from argus.core.config import ANON, CHANNELS, SYSTEM_CLOCK, Channel, Clock, find_channel
from argus.integrations.netlayer import Net, NetConfig, StoreSink, install
from argus.integrations.recorder import Recorder

RouteHandler = Callable[[Route, Request], Awaitable[None]]
NetConfigSource = NetConfig | Callable[[], NetConfig]
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # one folder name, as a vault entry's


class ProfileError(Exception):
    """A persona profile folder argus will not use."""


class ChannelUnavailable(Exception):
    """No installed system Chrome or Edge channel could be found."""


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


def page_of(event: object) -> Page | None:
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
            return f(arg) if self.owns(page_of(arg)) else None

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


Stored = dict[str, dict[str, str]]  # origin -> that origin's sessionStorage items


def split_state(saved: Mapping[str, Any] | None) -> tuple[StorageState | None, Stored, dict[str, str]]:
    """The vault's copy of a persona as (Playwright's storage state, each origin's sessionStorage, each API origin's
    last Authorization header): a storage state holds neither of the last two."""
    if saved is None:
        return None, {}, {}
    state = cast(StorageState, {k: v for k, v in saved.items() if k not in ("sessionStorage", "bearer")})
    return state, dict(saved.get("sessionStorage") or {}), dict(saved.get("bearer") or {})


def session_storage_script(stored: Stored) -> str:
    """Puts an origin's saved sessionStorage back in a tab that has none yet (a new tab or context); a tab whose app
    already set its own keeps it."""
    items = json.dumps(stored)
    return (
        f"(() => {{ try {{ const items = ({items})[location.origin];"
        " if (items && sessionStorage.length === 0) for (const [k, v] of Object.entries(items))"
        " sessionStorage.setItem(k, v); } catch (e) {} })()"
    )


@dataclass(eq=False)
class Warm:
    """A persona's profile open in a persistent context, shared by its leases."""

    persona: str
    context: BrowserContext
    shares: list[Share] = field(default_factory=list)
    keep: tuple[Share, Net] | None = None  # the keep-alive's pages and their network layer
    rest_net: Net | None = None  # the network layer of `rest`
    stored: Stored = field(default_factory=dict)  # the sessionStorage its new tabs are given
    rest: Share = field(init=False)

    def __post_init__(self) -> None:
        self.rest = Share(self, rest=True)

    async def restore(self, stored: Stored) -> None:
        """Give its new tabs this sessionStorage (a profile keeps none across tabs or restarts)."""
        if stored and stored != self.stored:
            await self.context.add_init_script(session_storage_script(stored))
            self.stored = stored

    async def route(self, route: Route, request: Request) -> None:
        """The context's one route: each request goes to the network layer of the share that owns its page."""
        page = page_of(request)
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
    def __init__(
        self,
        net_cfg: NetConfigSource,
        sink: StoreSink | None = None,
        *,
        profiles: Path | None = None,
        browsers_dir: Path | None = None,
        channel: Callable[[], Channel] | None = None,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        """`profiles`: the folder of persona profiles; None: no persona has one, every lease gets its own context."""
        self._net_src: Callable[[], NetConfig] | None = net_cfg if callable(net_cfg) else None
        self.net_cfg: NetConfig = net_cfg() if callable(net_cfg) else net_cfg
        self.sink, self.profiles = sink, profiles
        self._browsers_dir, self._channel_fn, self._clock = browsers_dir, channel, clock
        self.used: dict[str, float] = {}  # persona -> clock.monotonic() of its last lease or release
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._launch: tuple[Channel, list[str]] = ("chrome", [])
        self._leases: dict[str, Lease] = {}
        self._warm: dict[str, Warm] = {}
        self._opening: dict[str, asyncio.Lock] = {}
        self._starting = asyncio.Lock()
        self._signing: set[str] = set()  # personas whose profile a sign-in holds open
        self._stopping = False  # stop() runs: no profile opens again

    @property
    def started(self) -> bool:
        return self._browser is not None

    @property
    def browser(self) -> Browser:
        if self._browser is None:
            raise RuntimeError("the browser pool is not started")
        return self._browser

    def refresh_net_cfg(self) -> NetConfig:
        """Single chokepoint: re-read dynamic NetConfig if configured and push changes to open leases/profiles."""
        if self._net_src is not None:
            self.update_net_cfg(self._net_src())
        return self.net_cfg

    async def ensure_started(self) -> None:
        """Lazily start the system browser if configured with `browsers_dir` + `channel`, and refresh NetConfig."""
        async with self._starting:
            if self._browser is None:
                if self._browsers_dir is None or self._channel_fn is None:
                    raise RuntimeError("the browser pool is not started")
                self.refresh_net_cfg()
                if (ch := find_channel(self._channel_fn())) is None:
                    raise ChannelUnavailable("no system Chrome or Edge is installed")
                await self.start(ch, self._browsers_dir)
            else:
                self.refresh_net_cfg()

    async def start(
        self, channel: Channel, browsers_dir: Path, *, headless: bool = True, isolate_origins: Sequence[str] = ()
    ) -> None:
        """Launch the system browser. `browsers_dir` is argus's own browser folder and must be empty."""
        if channel not in CHANNELS:
            raise ValueError(f"channel {channel!r} is not one of {CHANNELS}")
        if self._browser is not None:
            raise RuntimeError("the browser pool is already started")
        self._stopping = False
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
        self, state: StorageState | None = None, *, signing_in: bool = False, sink: StoreSink | None = None
    ) -> tuple[BrowserContext, Net]:
        """A new context with the persona's sign-in state (none for anon) and the network layer installed.
        `signing_in` lets writes reach the sign-in hosts; only sign-in uses it."""
        state, stored, _ = split_state(state)
        ctx = await self.browser.new_context(storage_state=state, service_workers="block")
        try:
            if stored:
                await ctx.add_init_script(session_storage_script(stored))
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
            and not self._stopping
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
            if (warm := self._warm.get(persona)) is None:
                warm = await self._open(persona, state)
            await warm.restore(split_state(state)[1])
            return warm

    async def _open(self, persona: str, state: StorageState | None) -> Warm:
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
        """Close the persona's Warm context, once any open of it in flight is done; its leases' pages close with it."""
        async with self._opening.setdefault(persona, asyncio.Lock()):
            if (warm := self._warm.pop(persona, None)) is not None:
                with contextlib.suppress(Error):
                    await warm.context.close()

    async def lease(
        self,
        lease_id: str,
        state: StorageState | None = None,
        *,
        persona: str = ANON,
        sink: StoreSink | None = None,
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
        net.bearer.update(split_state(state)[2])  # an API that takes a bearer header gets the one saved at sign-in
        lease = Lease(lease_id, persona, ctx, net, Recorder(net.cfg).attach(ctx))
        self._leases[lease_id] = lease
        self.used[persona] = self._clock.monotonic()
        return lease

    @contextlib.asynccontextmanager
    async def sign_in_context(
        self, persona: str, *, headless: bool = True
    ) -> AsyncIterator[tuple[BrowserContext, Net]]:
        """Close any Warm profile for `persona`, reserve it from shared leases, open a signing-in context
        (persistent profile when `profiles` is set, else isolated), and guarantee cleanup on exit."""
        if self._browser is None and self._browsers_dir is not None:
            await self.ensure_started()
        else:
            self.refresh_net_cfg()
        self._signing.add(persona)  # first: a keep-alive that fails while the profile closes must not reopen it
        ctx: BrowserContext | None = None
        try:
            await self.close_profile(persona)  # its browser holds the profile's lock
            if self.profiles is not None:
                ctx = await self.launch_profile(persona, headless=headless)
                net = await install(ctx, self._cfg(True), self.sink)
            else:
                ctx, net = await self.context(signing_in=True)
            yield ctx, net
        finally:
            if ctx is not None:
                with contextlib.suppress(Error):
                    await ctx.close()
            self._signing.discard(persona)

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
            self.used[lease.persona] = self._clock.monotonic()

    async def keep_alive(
        self, persona: str, origins: Sequence[str], *, state: Mapping[str, Any] | None = None
    ) -> tuple[StorageState, Net]:
        """One keep-alive tick: reload each origin in the persona's keep-alive pages, one per origin, so a silent
        sign-on or token refresh runs. Those pages may write to the sign-in hosts, as sign-in may (a token refresh
        posts there); a lease's pages may not. Returns the context's state and the pages' network layer. Not a use:
        the persona still cools. A profile whose browser closed under it is opened again from `state` (the vault's
        copy) and the tick tried once more; any other error is raised, the profile left open."""
        try:
            return await self._keep(persona, origins, state)
        except Error:
            if persona in self._warm or not self._profiled(persona):  # still open, or a sign-in or stop closed it
                raise
            return await self._keep(persona, origins, state)

    async def _keep(
        self, persona: str, origins: Sequence[str], state: Mapping[str, Any] | None
    ) -> tuple[StorageState, Net]:
        if not self._profiled(persona):
            raise ProfileError(f"{persona}: no profile to keep alive (signing in, or none)")
        warm = await self._share(persona, cast(StorageState | None, state))
        if warm.keep is None:
            share = Share(warm)
            warm.shares.append(share)
            warm.keep = share, await install(cast(BrowserContext, share), self._cfg(True), self.sink)
            warm.keep[1].bearer.update(split_state(state)[2])
        share, net = warm.keep
        pages = share.pages
        for i, origin in enumerate(origins):
            await (pages[i] if i < len(pages) else await share.new_page()).goto(origin)
        await net.idle(quiet_ms=500, timeout_ms=10_000)
        return await warm.context.storage_state(), net

    async def stop(self) -> None:
        self._stopping = True
        for lease_id in list(self._leases):
            await self.release(lease_id)
        for persona in list(self._opening):  # every profile ever opened, or opening now
            await self.close_profile(persona)
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None
