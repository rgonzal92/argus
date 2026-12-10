"""Shared fixtures for tests that drive the synthetic twin in a real browser through argus's integrations.

Use them from a test module with

    from twin_browser import *  # noqa: F403  (the fixtures: pytest finds them in the module's namespace)
    from twin_browser import BROWSER, app_url  # the helpers the module uses, named so linters can see them

and mark each async test `@BROWSER` (= pytest.mark.asyncio(loop_scope="module")). A star import, rather than
`pytest_plugins`, keeps the fixtures scoped to the modules that ask for them and avoids pytest's warning about a
plugin module imported before assertion rewriting. The browser and the sign-in states are module-scoped, so every
test and fixture of a module runs on that module's event loop. Under xdist each worker builds its own set per module.

Fixtures (scope):
  twin        (module)    the served twin, build a, on dynamic ports
  twin_ws     (module)    WorkspaceConfig: tests/synthetic_twin/config.toml plus the twin's ports. Staging hosts and
                          API origins are the app and members origins, the sign-in host is the login origin,
                          auth.origins are app and members (checked on /me), personas are admin and readonly.
  twin_policy (module)    GuardPolicy with the same hosts and the fictional deny entries DENY_ROUTE, DENY_OPERATION
                          and DENY_HTTP; `deny.reviewed_ms` is 0 (replace it in a test that needs reviewed)
  twin_store  (module)    TwinStore(conn, cas, run_id): a store holding the twin's code map (pages, mutations)
  net_cfg     (module)    NetConfig for the twin, mutations taken from the code map
  pool        (module)    a started headless Pool on the system channel, the members origin isolated so its
                          iframe runs out of process, sink StoreSink(twin_store, actor 'prepass'). Its own browsers
                          folder is asserted empty at teardown. Skips when no system Chrome or Edge is installed,
                          and fails instead when ARGUS_REQUIRE_BROWSER=1.
  personas    (module)    {'admin': StorageState, 'readonly': StorageState}, each signed in once through sign_in
                          with a callback that clicks `login-<persona>`
  admin, readonly, anon (function)  a fresh Lease per test with that persona's state, released afterwards

Helpers: `click_sign_in(persona)` is the sign-in callback; `app_url(twin, path)` and `members_frame(page)`;
`seed_recipes(twin)` (item, reservation and member recipes, as an untracked config would hold them) and
`new_run(store)`, a fresh `runs` row for the fixtures ledger to hang on.

No tracked file holds the twin's ports: every host and origin above is built at run time."""

import os
import re
import secrets
import sqlite3
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import msgspec
import pytest
import pytest_asyncio
from playwright.async_api import FrameLocator, Page, StorageState

from argus.codemap import sync
from argus.core.config import (
    AppConfig,
    AuthConfig,
    DenyPolicy,
    GuardPolicy,
    HttpDeny,
    Persona,
    SeedCall,
    SeedRecipe,
    WorkspaceConfig,
    parse_config,
)
from argus.integrations.browser_pool import Channel, Lease, Pool, WaitForHuman, find_channel, sign_in
from argus.integrations.netlayer import NetConfig, StoreSink, net_config
from argus.store import db
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.pages import mutation_names
from conftest import ROOT
from synthetic_twin.app.server import PERSONAS, Twin, running

TWIN_DIR = ROOT / "tests" / "synthetic_twin"
BROWSER = pytest.mark.asyncio(loop_scope="module")
DENY_ROUTE = "/settings/danger/*"
DENY_OPERATION = "PurgeAllRecords"
DENY_HTTP = HttpDeny(method="POST", path="/api/commands/*")
RUN_ID = "run_twin"
__all__ = [  # the fixtures; helpers are imported by name
    "admin",
    "anon",
    "net_cfg",
    "personas",
    "pool",
    "readonly",
    "twin",
    "twin_policy",
    "twin_store",
    "twin_ws",
]


@dataclass
class TwinStore:
    conn: sqlite3.Connection
    cas: CAS
    run_id: str


def app_url(twin: Twin, path: str) -> str:
    return twin.origin("app") + path


def members_frame(page: Page) -> FrameLocator:
    """The shell's module iframe (catalog or members)."""
    return page.frame_locator("#module")


def _gql(op: str, **variables: object) -> SeedCall:
    return SeedCall(method="POST", url="/graphql", body={"operationName": op, "variables": variables})


def seed_recipes(twin: Twin) -> dict[str, SeedRecipe]:
    """The twin's seed recipes: items (standing in for the settings form), reservations (made by the reserve
    form) and members (standing in for the members REST writes)."""
    members = twin.origin("members")
    return {
        "item": SeedRecipe(
            kind="item",
            create=_gql("CreateItem", branch="north", input={"name": "argus fixture"}),
            id_path="data.createItem.id",
            teardown=_gql("DeleteItem", branch="north", id="{id}"),
            persona="admin",
            stands_in_for=("UpdateLoanLimits",),
            bind_route="/catalog/items/:itemId/settings",
            bind_var="itemId",
        ),
        "reservation": SeedRecipe(
            kind="reservation",
            create=_gql("ReserveItem", input={"itemId": "1", "days": 7}),
            id_path="data.reserveItem.id",
            teardown=_gql("DeleteReservation", id="{id}"),
            persona="admin",
            created_by=("ReserveItem",),
        ),
        "member": SeedRecipe(
            kind="member",
            create=SeedCall(method="POST", url=f"{members}/api/members", body={"name": "argus fixture"}),
            id_path="id",
            teardown=SeedCall(method="DELETE", url=f"{members}/api/members/{{id}}"),
            persona="admin",
            warm_route="/members",
            stands_in_for=("DELETE /api/members/:memberId",),
            bind_route="/members/:memberId",
            bind_var="memberId",
        ),
    }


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
    """The sign-in callback the tests use in place of a person: click the persona's button, wait for the app."""

    async def click(page: Page) -> None:
        await page.get_by_test_id(f"login-{persona}").click()
        await page.wait_for_url(re.compile(r"/catalog$"))

    return click


def require_channel() -> Channel:
    channel = find_channel()
    if channel is None:
        if os.environ.get("ARGUS_REQUIRE_BROWSER") == "1":
            pytest.fail("ARGUS_REQUIRE_BROWSER=1 but no system Chrome or Edge is installed")
        pytest.skip("no system Chrome or Edge installed")
    return channel


@pytest.fixture(scope="module")
def twin() -> Iterator[Twin]:
    with running("a") as t:
        yield t


@pytest.fixture(scope="module")
def twin_ws(twin: Twin) -> WorkspaceConfig:
    base = parse_config((TWIN_DIR / "config.toml").read_text(encoding="utf-8"))
    app, members = twin.origin("app"), twin.origin("members")
    return msgspec.structs.replace(
        base,
        app=AppConfig(
            staging_hosts=(f"127.0.0.1:{twin.ports['app']}", f"127.0.0.1:{twin.ports['members']}"),
            auth_hosts=(f"127.0.0.1:{twin.ports['login']}",),
            api_origins=(app, members),
            base_url=app,
        ),
        auth=AuthConfig(origins=(app, members), check_path="/me", personas=tuple(Persona(name=p) for p in PERSONAS)),
    )


@pytest.fixture(scope="module")
def twin_policy(twin_ws: WorkspaceConfig) -> GuardPolicy:
    return GuardPolicy(
        version=1,
        staging_hosts=twin_ws.app.staging_hosts,
        auth_hosts=twin_ws.app.auth_hosts,
        deny=DenyPolicy(routes=(DENY_ROUTE,), graphql_operations=(DENY_OPERATION,), http=(DENY_HTTP,)),
    )


@pytest.fixture(scope="module")
def twin_store(tmp_path_factory: pytest.TempPathFactory, twin_ws: WorkspaceConfig) -> Iterator[TwinStore]:
    root = tmp_path_factory.mktemp("twin-store")
    conn = db.connect(root / "argus.db")
    sync.sync(conn, twin_ws.source_repos, TWIN_DIR, twin_ws.codemap.names)
    yield TwinStore(conn, CAS(root / "cas"), RUN_ID)
    conn.close()


@pytest.fixture(scope="module")
def net_cfg(twin_ws: WorkspaceConfig, twin_policy: GuardPolicy, twin_store: TwinStore) -> NetConfig:
    return net_config(twin_ws, twin_policy, frozenset(mutation_names(twin_store.conn)))


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def pool(
    twin: Twin, net_cfg: NetConfig, twin_store: TwinStore, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Pool]:
    channel = require_channel()
    browsers = tmp_path_factory.mktemp("argus-browsers")
    sink = StoreSink(twin_store.conn, cas=twin_store.cas, run_id=twin_store.run_id, actor="prepass")
    p = Pool(net_cfg, sink)
    await p.start(channel, browsers, isolate_origins=(twin.origin("members"),))
    try:
        yield p
    finally:
        await p.stop()
    assert not any(Path(browsers).iterdir()), "something wrote into argus's own browser folder"


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def personas(pool: Pool, twin_ws: WorkspaceConfig) -> dict[str, StorageState]:
    return {p: await sign_in(pool, p, twin_ws.auth.origins, click_sign_in(p)) for p in PERSONAS}


async def _lease(pool: Pool, persona: str, state: StorageState | None) -> AsyncIterator[Lease]:
    lease_id = f"test-{persona}-{secrets.token_hex(4)}"
    lease = await pool.lease(lease_id, state, persona=persona)
    try:
        yield lease
    finally:
        await pool.release(lease_id)


@pytest_asyncio.fixture(loop_scope="module")
async def admin(pool: Pool, personas: dict[str, StorageState]) -> AsyncIterator[Lease]:
    async for lease in _lease(pool, "admin", personas["admin"]):
        yield lease


@pytest_asyncio.fixture(loop_scope="module")
async def readonly(pool: Pool, personas: dict[str, StorageState]) -> AsyncIterator[Lease]:
    async for lease in _lease(pool, "readonly", personas["readonly"]):
        yield lease


@pytest_asyncio.fixture(loop_scope="module")
async def anon(pool: Pool) -> AsyncIterator[Lease]:
    async for lease in _lease(pool, "anon", None):
        yield lease
