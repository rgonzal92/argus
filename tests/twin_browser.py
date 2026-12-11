"""Helpers for tests that drive the synthetic twin in a real browser through argus's integrations. The fixtures
live in conftest.py, so pytest shares them across modules; import only the helpers a module uses:

    from twin_browser import BROWSER, app_url

and mark each async test `@BROWSER` (= pytest.mark.asyncio(loop_scope="session")): the browser and the sign-in
states are session-scoped, so every browser test and fixture runs on the session's event loop.

Fixtures (scope), all lazy: a test that asks for none of them starts no twin and no browser.
  twin        (session)   the served twin (Atlas Ops, build a) on dynamic ports; skips when ARGUS_NO_TWIN=1
  twin_ws     (session)   WorkspaceConfig (build_twin_ws): tests/synthetic_twin/config.toml plus the twin's ports.
                          Staging hosts, API origins and auth.origins (checked on /me) are the four app origins
                          (app = the shell, main, config_tool, analytics), the sign-in host is the login origin,
                          personas are admin and readonly.
  twin_policy (session)   GuardPolicy (build_twin_policy) with the same hosts and the fictional deny entries
                          DENY_ROUTE, DENY_OPERATION and DENY_HTTP; `deny.reviewed_ms` is 0 (replace it in a test
                          that needs reviewed)
  twin_store  (module)    TwinStore(conn, cas, run_id): a private copy of a store holding the twin's code map (pages,
                          mutations), built once per pytest run from config.toml alone (load_or_build_twin_db),
                          so it needs no running twin
  net_cfg     (session)   NetConfig for the twin, mutations taken from the code map
  pool        (session)   a started headless Pool on the system channel, the module origins isolated so their
                          iframes run out of process, no sink of its own (a lease fixture passes its module's).
                          Its own browsers folder is asserted empty at teardown. Skips when no system Chrome or
                          Edge is installed (fails instead when ARGUS_REQUIRE_BROWSER=1), and always skips when
                          ARGUS_NO_BROWSER=1.
  personas    (session)   {'admin': StorageState, 'readonly': StorageState}, signed in concurrently through sign_in
                          with a callback that fills the sign-in form (`LoginForm-*`)
  admin, readonly, anon (function)  a fresh Lease per test with that persona's state, its events written to the
                          module's twin_store as actor 'prepass', released afterwards

Helpers: `click_sign_in(persona)` is the sign-in callback, and `ScriptedSignIn` runs one as `Auth`'s sign-in waiter;
`app_url(twin, path)`, `main_frame(page)` and `config_tool_frame(page)`;
`seed_recipes(twin)` (unit, unit_check and config_transfer recipes, as an untracked config would hold them),
`RESTORE_UNIT_SETTINGS` (a restore recipe for TEST-UNIT-01's settings) and `new_run(store)`, a fresh `runs` row
for the fixtures ledger to hang on (its tenant NULL). `BorrowedPool` is a Pool of its own
(leases, profiles, sink, net config) on the session's already-started browser.

No tracked file holds the twin's ports: every host and origin above is built at run time."""

import asyncio
import os
import re
import secrets
import sqlite3
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import msgspec
import pytest
from playwright.async_api import FrameLocator, Page, StorageState

from argus.codemap import sync
from argus.core.config import (
    CHANNELS,
    SYSTEM_CLOCK,
    AppConfig,
    AuthConfig,
    Channel,
    Clock,
    DenyPolicy,
    GuardPolicy,
    HttpDeny,
    Persona,
    RestoreRecipe,
    SeedCall,
    SeedRecipe,
    WorkspaceConfig,
    find_channel,
    parse_config,
)
from argus.integrations.auth import LOGIN_TIMEOUT_S, WaitForHuman, WindowSignIn
from argus.integrations.browser_pool import Lease, NetConfigSource, Pool, launch_args
from argus.integrations.netlayer import StoreSink
from argus.store import db
from argus.store.cas import CAS
from argus.store.db import now_ms
from conftest import ROOT
from synthetic_twin.app.server import LIVE_UNIT, PASSWORDS, PERSONAS, Twin
from twin_workspace import built_once

TWIN_DIR = ROOT / "tests" / "synthetic_twin"
BROWSER = pytest.mark.asyncio(loop_scope="session")
DENY_ROUTE = "/settings/danger/*"
DENY_OPERATION = "PurgeAllRecords"
DENY_HTTP = HttpDeny(method="POST", path="/api/commands/*")
RUN_ID = "run_twin"


@dataclass
class TwinStore:
    conn: sqlite3.Connection
    cas: CAS
    run_id: str


def app_url(twin: Twin, path: str) -> str:
    return twin.origin("app") + path


def main_frame(page: Page) -> FrameLocator:
    """The shell's main-module iframe (cross-origin: the main origin)."""
    return page.frame_locator("#module-main")


def config_tool_frame(page: Page) -> FrameLocator:
    """The shell's config-tool iframe (cross-origin: the config_tool origin, REST with a bearer token)."""
    return page.frame_locator("#module-config-tool")


def _documents() -> dict[str, str]:
    """The main app's GraphQL documents by operation name, read from its .graphql files (one blank-line-separated
    document per operation)."""
    docs = {}
    for f in sorted((TWIN_DIR / "web/apps/main/src/graphql").glob("*.graphql")):
        for doc in f.read_text(encoding="utf-8").split("\n\n"):
            if m := re.match(r"\s*(?:query|mutation|subscription) (\w+)", doc):
                docs[m.group(1)] = doc.strip()
    return docs


_DOCUMENTS = _documents()


def _gql(op: str, **variables: object) -> SeedCall:
    """A seed/restore call as the app sends it: Atlas Ops needs the query text, not just the operation name."""
    body = {"operationName": op, "query": _DOCUMENTS[op], "variables": variables}
    return SeedCall(method="POST", url="/graphql", body=body)


def seed_recipes(twin: Twin) -> dict[str, SeedRecipe]:
    """The twin's seed recipes: units (standing in for the settings form), unit checks (made by the schedule-check
    dialog) and config transfers (standing in for the config-tool REST writes)."""
    config_tool = twin.origin("config_tool")
    return {
        "unit": SeedRecipe(
            kind="unit",
            create=_gql("CreateUnit", input={"organizationId": "org-central", "name": "argus fixture"}),
            id_path="data.createUnit.id",
            teardown=_gql("DeleteUnit", id="{id}"),
            persona="admin",
            stands_in_for=("UpdateUnitSettings",),
            bind_var="unitId",
        ),
        "unit_check": SeedRecipe(
            kind="unit_check",
            create=_gql("CreateUnitCheck", input={"unitId": LIVE_UNIT, "note": "argus fixture"}),
            id_path="data.createUnitCheck.id",
            teardown=_gql("DeleteUnitCheck", id="{id}"),
            persona="admin",
            created_by=("CreateUnitCheck",),
        ),
        "config_transfer": SeedRecipe(
            kind="config_transfer",
            create=SeedCall(
                method="POST",
                url=f"{config_tool}/api/config-transfers",
                body={"name": "argus fixture", "presetId": "preset-01", "organizationId": "org-central"},
            ),
            id_path="id",
            teardown=SeedCall(method="DELETE", url=f"{config_tool}/api/config-transfers/{{id}}"),
            persona="admin",
            warm_route="/config-tool/transfer",
            stands_in_for=("DELETE /api/config-transfers/:transferId",),
            bind_var="transferId",
        ),
    }


_SETTINGS = ("airflowLimit", "alias", "commissionedAt", "purgeDuration", "fanSpeed", "enabledStages", "tags", "notes")
RESTORE_UNIT_SETTINGS = RestoreRecipe(  # TEST-UNIT-01, probed in place: its settings read first and written back after
    kind="unit_settings",
    target_id=LIVE_UNIT,
    read=_gql("UnitDetail", id="{id}"),
    baseline_path="data.unit.settings",
    restore=_gql(
        "UpdateUnitSettings",
        # every field the page's call sends, so a probe's replay changes nothing the restore misses
        input={"unitId": "{id}", **{f: f"{{baseline.{f}}}" for f in (*_SETTINGS, "ecoMode")}},
    ),
    persona="admin",
    stands_in_for=("UpdateUnitSettings",),
    bind_var="unitId",
)


def new_run(store: TwinStore) -> str:
    run_id = f"run_{secrets.token_hex(4)}"
    with db.write(store.conn):
        store.conn.execute(
            "INSERT INTO runs(run_id, mode, ticket_key, persona, status, created_ms, updated_ms)"
            " VALUES (?, 'VERIFY', 'DEMO-1', 'admin', 'EXPLORING', ?, ?)",
            (run_id, now_ms(), now_ms()),
        )
    return run_id


def click_sign_in(persona: str) -> WaitForHuman:
    """The sign-in callback the tests use in place of a person: fill the sign-in form, wait to leave it."""

    async def click(page: Page) -> None:
        await page.get_by_test_id("LoginForm-username-input").fill(persona)
        await page.get_by_test_id("LoginForm-password-input").fill(PASSWORDS[persona])
        await page.get_by_test_id("LoginForm-submit-button").click()
        await page.wait_for_url(re.compile(r"^[a-z]+://[^/]+/(?!authorize|login)"))

    return click


class ScriptedSignIn:
    """Headless test adapter: runs `act(page)` directly, or concurrently with `WindowSignIn` when `wait_close=True`."""

    def __init__(
        self, act: WaitForHuman, *, headless: bool = True, wait_close: bool = False, timeout_s: float = LOGIN_TIMEOUT_S
    ) -> None:
        self._act, self._headless, self._wait_close, self._timeout_s = act, headless, wait_close, timeout_s

    @property
    def headless(self) -> bool:
        return self._headless

    async def wait(self, page: Page, policy: GuardPolicy) -> None:
        if not self._wait_close:
            await self._act(page)
            return
        acting: asyncio.Future[object] = asyncio.ensure_future(self._act(page))
        try:
            await WindowSignIn(timeout_s=self._timeout_s, headless=self._headless).wait(page, policy)
        finally:
            await acting


def require_channel() -> Channel:
    if os.environ.get("ARGUS_NO_BROWSER") == "1":  # CI runs the browser-free tests only
        pytest.skip("browser tests are off (ARGUS_NO_BROWSER=1)")
    channel = find_channel()
    if channel is None:
        if os.environ.get("ARGUS_REQUIRE_BROWSER") == "1":
            pytest.fail("ARGUS_REQUIRE_BROWSER=1 but no system Chrome or Edge is installed")
        pytest.skip("no system Chrome or Edge installed")
    return channel


def build_twin_ws(twin: Twin) -> WorkspaceConfig:
    base = parse_config((TWIN_DIR / "config.toml").read_text(encoding="utf-8"))
    apps = tuple(twin.origin(r) for r in ("app", "main", "config_tool", "analytics"))
    return msgspec.structs.replace(
        base,
        app=AppConfig(
            staging_hosts=tuple(o.removeprefix("http://") for o in apps),
            auth_hosts=(f"127.0.0.1:{twin.ports['login']}",),
            api_origins=apps,
            base_url=apps[0],
            route_params={  # the twin's live unit and first group, day plan and user
                "unitId": LIVE_UNIT,
                "deviceId": LIVE_UNIT,
                "groupId": "grp-01",
                "dayPlanId": "plan-01",
                "userId": "usr-01",
                "tabId": "overview",
            },
        ),
        auth=AuthConfig(origins=apps, check_path="/me", personas=tuple(Persona(name=p) for p in PERSONAS)),
    )


def build_twin_policy(twin_ws: WorkspaceConfig) -> GuardPolicy:
    return GuardPolicy(
        version=1,
        staging_hosts=twin_ws.app.staging_hosts,
        auth_hosts=twin_ws.app.auth_hosts or (),
        deny=DenyPolicy(routes=(DENY_ROUTE,), graphql_operations=(DENY_OPERATION,), http=(DENY_HTTP,)),
    )


def load_or_build_twin_db(shared_root: Path) -> Path:
    """A store holding the twin's code map, synced once per pytest run (`built_once`); copy it, never open it.
    It reads only the sources config.toml names, so it needs no running twin (nor Node)."""
    cfg = parse_config((TWIN_DIR / "config.toml").read_text(encoding="utf-8"))

    def build(base: Path) -> None:
        conn = db.connect(base / "template.db")
        sync.sync(conn, cfg.source_repos, TWIN_DIR, cfg.codemap.names)
        conn.close()

    return built_once(shared_root, "twin-db", build) / "template.db"


async def leased(pool: Pool, persona: str, state: StorageState | None, store: TwinStore) -> AsyncIterator[Lease]:
    """A Lease for one test, its events written to `store` as actor 'prepass', released afterwards."""
    lease_id = f"test-{persona}-{secrets.token_hex(4)}"
    sink = StoreSink(store.conn, cas=store.cas, run_id=store.run_id, actor="prepass")
    lease = await pool.lease(lease_id, state, persona=persona, sink=sink)
    try:
        yield lease
    finally:
        await pool.release(lease_id)


class BorrowedPool(Pool):
    """A Pool of its own (net config, sink, profiles, leases, warm profiles) on another pool's started Playwright
    driver and browser, so a test that builds a Pool launches no browser. Persistent profiles still launch, from
    the shared driver. `stop()` releases its leases and closes its profiles; the shared browser stays open."""

    def __init__(
        self,
        net_cfg: NetConfigSource,
        sink: StoreSink | None = None,
        *,
        shared: Pool,
        profiles: Path | None = None,
        browsers_dir: Path | None = None,
        channel: Callable[[], Channel] | None = None,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        super().__init__(net_cfg, sink, profiles=profiles, browsers_dir=browsers_dir, channel=channel, clock=clock)
        self._shared = shared

    async def start(
        self, channel: Channel, browsers_dir: Path, *, headless: bool = True, isolate_origins: Sequence[str] = ()
    ) -> None:
        """Pool.start's checks, then borrow; PLAYWRIGHT_BROWSERS_PATH keeps naming the shared pool's folder."""
        if channel not in CHANNELS:
            raise ValueError(f"channel {channel!r} is not one of {CHANNELS}")
        if self._browser is not None:
            raise RuntimeError("the browser pool is already started")
        browsers_dir.mkdir(parents=True, exist_ok=True)
        if any(browsers_dir.iterdir()):
            raise RuntimeError(f"{browsers_dir} must be empty: argus only uses the system {channel}")
        self._launch = channel, launch_args(isolate_origins)  # its own profiles launch as a Pool of its own would
        self._stopping = False
        self._pw, self._browser = self._shared._pw, self._shared.browser

    async def stop(self) -> None:
        self._stopping = True  # as Pool.stop: no profile opens again
        for lease_id in list(self._leases):
            await self.release(lease_id)
        for persona in list(self._warm):
            await self.close_profile(persona)
        self._browser = None
        self._pw = None
