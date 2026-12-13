"""Shared fixtures. The twin, browser and code-map fixtures are session-scoped and lazy (see twin_browser and
twin_workspace for what each holds); they import their helpers when first used, since those helpers import ROOT
from here."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from argus.store import db

if TYPE_CHECKING:
    from playwright.async_api import StorageState

    from argus.core.config import GuardPolicy, WorkspaceConfig
    from argus.integrations.browser_pool import Lease, Pool
    from argus.integrations.netlayer import NetConfig
    from synthetic_twin.app.server import Twin
    from twin_browser import TwinStore
    from twin_workspace import Mapped

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "argus.db")
    yield c
    c.close()


def _shared_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The temp folder every xdist worker of this run shares (a worker's own sits under it), or the run's own."""
    base = tmp_path_factory.getbasetemp()
    return base.parent if base.name.startswith("popen-gw") else base


@pytest.fixture(scope="session")
def mapped(tmp_path_factory: pytest.TempPathFactory) -> Mapped:
    import twin_workspace

    return twin_workspace.load_or_build_mapped(_shared_root(tmp_path_factory))


@pytest.fixture(scope="session")
def twin() -> Iterator[Twin]:
    from synthetic_twin.app.server import running

    if os.environ.get("ARGUS_NO_TWIN") == "1":  # CI: no Node, so nothing that needs the served twin
        pytest.skip("the served twin is off (ARGUS_NO_TWIN=1)")
    with running("a") as t:
        yield t


@pytest.fixture(scope="session")
def twin_ws(twin: Twin) -> WorkspaceConfig:
    from twin_browser import build_twin_ws

    return build_twin_ws(twin)


@pytest.fixture(scope="session")
def twin_policy(twin_ws: WorkspaceConfig) -> GuardPolicy:
    from twin_browser import build_twin_policy

    return build_twin_policy(twin_ws)


@pytest.fixture(scope="session")
def _twin_db_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from twin_browser import load_or_build_twin_db

    return load_or_build_twin_db(_shared_root(tmp_path_factory))


@pytest.fixture(scope="session")
def net_cfg(twin_ws: WorkspaceConfig, twin_policy: GuardPolicy, _twin_db_template: Path) -> NetConfig:
    from argus.integrations.netlayer import net_config
    from argus.store.pages import mutation_names

    c = sqlite3.connect(f"file:{_twin_db_template}?mode=ro", uri=True)
    try:
        mutations = frozenset(mutation_names(c))
    finally:
        c.close()
    return net_config(twin_ws, twin_policy, mutations)


@pytest.fixture(scope="module")
def twin_store(tmp_path_factory: pytest.TempPathFactory, _twin_db_template: Path) -> Iterator[TwinStore]:
    from argus.store.cas import CAS
    from twin_browser import RUN_ID, TwinStore

    root = tmp_path_factory.mktemp("twin-store")
    shutil.copy(_twin_db_template, root / "argus.db")
    c = db.connect(root / "argus.db")
    from argus.store import route_values
    from synthetic_twin.app.server import LIVE_UNIT

    route_values.learn(
        c,
        [f"/devices/units/{u}/{tab}" for u in (LIVE_UNIT, "unit-02", "unit-03") for tab in ("settings", "overview")],
        "link",
        run_id=RUN_ID,
    )
    yield TwinStore(c, CAS(root / "cas"), RUN_ID)
    c.close()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def pool(twin: Twin, net_cfg: NetConfig, tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[Pool]:
    from argus.integrations.browser_pool import Pool
    from twin_browser import require_channel

    channel = require_channel()
    browsers = tmp_path_factory.mktemp("argus-browsers")
    p = Pool(net_cfg)  # no sink of its own: each lease fixture passes its module's twin_store
    await p.start(
        channel, browsers, isolate_origins=tuple(twin.origin(r) for r in ("main", "config_tool", "analytics"))
    )
    try:
        yield p
    finally:
        await p.stop()
    assert not any(Path(browsers).iterdir()), "something wrote into argus's own browser folder"


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def personas(pool: Pool, twin_ws: WorkspaceConfig) -> dict[str, StorageState]:
    from argus.integrations.auth import sign_in
    from synthetic_twin.app.server import PERSONAS
    from twin_browser import click_sign_in

    states = await asyncio.gather(*(sign_in(pool, twin_ws.auth.origins, click_sign_in(p)) for p in PERSONAS))
    return dict(zip(PERSONAS, states, strict=True))


@pytest_asyncio.fixture(loop_scope="session")
async def admin(pool: Pool, personas: dict[str, StorageState], twin_store: TwinStore) -> AsyncIterator[Lease]:
    from twin_browser import leased

    async for lease in leased(pool, "admin", personas["admin"], twin_store):
        yield lease


@pytest_asyncio.fixture(loop_scope="session")
async def readonly(pool: Pool, personas: dict[str, StorageState], twin_store: TwinStore) -> AsyncIterator[Lease]:
    from twin_browser import leased

    async for lease in leased(pool, "readonly", personas["readonly"], twin_store):
        yield lease


@pytest_asyncio.fixture(loop_scope="session")
async def anon(pool: Pool, twin_store: TwinStore) -> AsyncIterator[Lease]:
    from twin_browser import leased

    async for lease in leased(pool, "anon", None, twin_store):
        yield lease
