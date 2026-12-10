"""The browser pool (spec section 8.1, `system_channel`): one system Chrome or Edge per process, driven through
Playwright's async API, and one isolated, network-guarded context per lease.

Playwright never sees a browser cache. Before it starts, PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD is set and
PLAYWRIGHT_BROWSERS_PATH points at an empty folder argus owns; the launch names a system channel, so no downloaded
browser is ever looked up. Each context blocks service workers, so every request passes the network layer."""

import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit

import msgspec
from playwright.async_api import (
    APIResponse,
    Browser,
    BrowserContext,
    Page,
    Playwright,
    StorageState,
    async_playwright,
)

from argus.core.config import ANON, AuthConfig, GuardPolicy
from argus.integrations.netlayer import Net, NetConfig, Sink, install, is_auth_call, origin_of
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


@dataclass(eq=False)
class Lease:
    """A context lent out under a lease id: its network layer and flight recorder come with it."""

    lease_id: str
    persona: str
    context: BrowserContext
    network: Net  # not "net": the clean-room check would read "<name> dot net" as a host name
    recorder: Recorder

    async def page(self) -> Page:
        return self.context.pages[0] if self.context.pages else await self.context.new_page()


class Pool:
    def __init__(self, net_cfg: NetConfig, sink: Sink | None = None) -> None:
        self.net_cfg, self.sink = net_cfg, sink
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._leases: dict[str, Lease] = {}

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
        try:
            self._browser = await pw.chromium.launch(
                channel=channel, headless=headless, args=launch_args(isolate_origins)
            )
        except BaseException:
            await pw.stop()
            raise
        self._pw = pw

    async def context(
        self, state: StorageState | None = None, *, signing_in: bool = False, sink: Sink | None = None
    ) -> tuple[BrowserContext, Net]:
        """A new context with the persona's sign-in state (none for anon) and the network layer installed.
        `signing_in` lets writes reach the sign-in hosts; only sign-in uses it."""
        ctx = await self.browser.new_context(storage_state=state, service_workers="block")
        cfg = msgspec.structs.replace(self.net_cfg, signing_in=True) if signing_in else self.net_cfg
        try:
            net = await install(ctx, cfg, sink or self.sink)
        except BaseException:
            await ctx.close()
            raise
        return ctx, net

    async def lease(
        self, lease_id: str, state: StorageState | None = None, *, persona: str = ANON, sink: Sink | None = None
    ) -> Lease:
        if lease_id in self._leases:
            raise ValueError(f"lease {lease_id!r} is already open")
        ctx, net = await self.context(state, sink=sink)
        lease = Lease(lease_id, persona, ctx, net, Recorder(net.cfg).attach(ctx))
        self._leases[lease_id] = lease
        return lease

    def get(self, lease_id: str) -> Lease:
        try:
            return self._leases[lease_id]
        except KeyError:
            raise KeyError(f"no open lease {lease_id!r}") from None

    def leases(self) -> list[str]:
        return list(self._leases)

    async def release(self, lease_id: str) -> None:
        """Close the lease's context and wait for its queued store writes. Releasing an unknown or released lease
        does nothing."""
        lease = self._leases.pop(lease_id, None)
        if lease is not None:
            await lease.context.close()
            await lease.network.flush()

    async def stop(self) -> None:
        for lease_id in list(self._leases):
            await self.release(lease_id)
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None


async def sign_in(
    pool: Pool, persona: str, origins: Sequence[str], wait_for_human: WaitForHuman, save: SaveState | None = None
) -> StorageState:
    """Open the first origin in a signing-in context, wait while the person signs in (they may close the page when
    done: the context lives on), then visit every origin so each keeps its own session, and export the state. `save`
    receives it (the vault); it is returned as well. Run headed for a person; tests pass a sign-in callback."""
    if not origins:
        raise ValueError("sign_in needs at least one origin (auth.origins)")
    if persona == ANON:
        raise ValueError(f"{ANON!r} is built in and never signs in")
    ctx, _ = await pool.context(signing_in=True)
    try:
        page = await ctx.new_page()
        await page.goto(origins[0])
        await wait_for_human(page)
        if page.is_closed():
            page = await ctx.new_page()
        for origin in origins:
            await page.goto(origin)
        state = await ctx.storage_state()
    finally:
        await ctx.close()
    if save is not None:
        save(persona, state)
    return state


class AuthCheck(msgspec.Struct, frozen=True, kw_only=True):
    origin: str
    status: int
    signed_in: bool


def _signed_in(policy: GuardPolicy, origin: str, resp: APIResponse) -> bool:
    """401, 403, a server error, or a redirect to another origin or to a sign-in call (a sign-in host, or a path
    such as '/Account/Login': is_auth_call) mean not signed in."""
    if resp.status in (401, 403, 407) or resp.status >= 500:
        return False
    if 300 <= resp.status < 400:
        target = urljoin(origin.rstrip("/") + "/", resp.headers.get("location", ""))
        return origin_of(target) == origin_of(origin) and not is_auth_call(policy, target)
    return True


async def auth_status(pool: Pool, state: StorageState | None, auth: AuthConfig) -> list[AuthCheck]:
    """One cheap authenticated GET of `auth.check_path` per origin, redirects not followed."""
    ctx, net = await pool.context(state)
    out = []
    try:
        for origin in auth.origins:
            resp = await net.request("GET", origin.rstrip("/") + auth.check_path, max_redirects=0)
            out.append(
                AuthCheck(
                    origin=origin,
                    status=resp.status,
                    signed_in=_signed_in(pool.net_cfg.policy, origin, resp),
                )
            )
            await resp.dispose()
    finally:
        await ctx.close()
    return out
