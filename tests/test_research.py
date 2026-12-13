"""Research keeps source evidence and rechecks live values."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error

from argus.codemap import research as mapper
from argus.codemap import sync
from argus.core.config import AppConfig, GuardPolicy, Redirect, RepoConfig, WorkspaceConfig
from argus.engine import leases
from argus.integrations import netlayer, reach, runtime
from argus.integrations.browser_pool import Lease
from argus.integrations.netlayer import Net
from argus.store import pages, research
from test_honest_verification import AC1, FAULT, OB, _claim, _run, _step
from twin_workspace import commit, git

BASE = "https://app.example.com"
CFG = netlayer.NetConfig(
    policy=GuardPolicy(version=1, staging_hosts=("app.example.com",)),
    api_origins=None,
    redirects=(Redirect(source="/", destination="/dashboard"),),
)


def test_cold_rule(conn: sqlite3.Connection, tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    src = tmp_path / "Screen.tsx"
    src.write_text(
        "export const Badge = ({settings,row}) => <span>{settings.color && row.fault ? 'red' : 'grey'}</span>;"
    )
    commit(tmp_path, "first")
    repos = [RepoConfig(id="web", role="frontend", root=".")]
    sync.sync(conn, repos, tmp_path)
    assert "Screen.tsx" in mapper.find(conn, "Badge")
    fact = {"ac": AC1, "kind": "rule", "note": "Check color and fault", "sources": [["web", "Screen.tsx", 1]]}
    mapper.save(conn, json.dumps([fact]), {AC1: FAULT})
    assert research.needs_live(conn, FAULT)
    rid, pid, ac, _ = _run(conn)
    lease = _claim(conn, rid)
    assert "Check color and fault" in leases.brief_again(conn, lease)
    _step(conn, rid, lease, pid)
    result = leases.record_page(conn, lease, outcome="done", resolutions={ac: (OB.VERIFIED, None, None)}, checked="red")
    assert "missing live" in result.downgraded[ac]
    (tmp_path / "other.ts").write_text("export const value=1")
    commit(tmp_path, "second")
    sync.sync(conn, repos, tmp_path)
    assert not research.notes(conn, FAULT) and research.facts(conn, FAULT, stale=True)
    mapper.save(conn, json.dumps([fact]), {AC1: FAULT})
    src.write_text("export const Badge = () => 'green';")
    sync.sync(conn, repos, tmp_path)
    assert not research.notes(conn, FAULT)
    with pytest.raises(ValueError):
        mapper.save(conn, json.dumps([{**fact, "sources": []}]), {AC1: FAULT})


def test_only_listed_arrivals(conn: sqlite3.Connection) -> None:
    root = pages.ensure_page(conn, "/")
    dest = pages.ensure_page(conn, "/dashboard")
    assert reach.arrival(conn, CFG, BASE, BASE + "/", BASE + "/dashboard", dest) == root
    assert reach.arrival(conn, CFG, BASE, BASE + "/", BASE + "/else", dest) == dest
    assert reach.arrival(conn, CFG, BASE, BASE + "/", "https://other.example.com/dashboard", dest) is None


def test_read_only_requests() -> None:
    url = BASE + "/graphql"
    assert netlayer.read_only(CFG, "POST", url, b'{"query":"query List {items}"}')
    for body in (
        b"{}",
        b'{"operationName":"Run"}',
        b'{"query":"mutation Run {run}"}',
        b'[{"query":"query List {items}"},{"query":"mutation Run {run}"}]',
    ):
        assert not netlayer.read_only(CFG, "POST", url, body)
    assert not netlayer.read_only(CFG, "DELETE", url, None)


def test_search_evidence_survives_no_match(conn: sqlite3.Connection) -> None:
    rid, _, ac, _ = _run(conn)
    lease = _claim(conn, rid)
    result = leases.record_page(
        conn, lease, outcome="done", resolutions={}, no_match=[AC1], searches={AC1: "status filter Fault"}
    )
    assert result.downgraded == {ac: "no matching item"}
    assert json.loads(
        conn.execute("SELECT payload FROM run_events WHERE event_type=?", (leases.RECORDED,)).fetchone()[0]
    )["searches"] == {AC1: "status filter Fault"}


def test_research_config() -> None:
    hosts = ("app.example.com",)
    with pytest.raises(ValueError, match="nonempty"):
        AppConfig(staging_hosts=hosts, qa_tenant_id=" ")
    with pytest.raises(ValueError, match="exact"):
        AppConfig(staging_hosts=hosts, expected_redirects=(Redirect(source="/", destination="/*"),))
    app = AppConfig(staging_hosts=hosts, expected_redirects=CFG.redirects)
    assert app.expected_redirects == CFG.redirects


@pytest.mark.asyncio
async def test_local_selection_and_recheck(conn: sqlite3.Connection, tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    src = tmp_path / "Picker.tsx"
    src.write_text("""export const Picker = () => <select data-testid="picker"
      onChange={e=>localStorage.setItem("active",e.target.value)} />;""")
    commit(tmp_path, "picker")
    app = AppConfig(staging_hosts=("app.example.com",), qa_tenant_id="north", base_url=BASE)
    config = WorkspaceConfig(app=app, source_repos=(RepoConfig(id="web", role="frontend", root="."),))
    mapper.refresh(conn, config, tmp_path)
    assert not reach.declared(conn, BASE + "/guess")
    rid = _run(conn)[0]
    pool = Mock()
    pool.warm.return_value = False
    driver = runtime.PoolDriver(pool, Mock(), conn, Mock(), Mock(config=config))
    page = Mock(
        url="about:blank",
        frames=[],
        reload=AsyncMock(return_value=None),
        goto=AsyncMock(),
        add_init_script=AsyncMock(),
        evaluate=AsyncMock(return_value=["active"]),
    )
    page.goto.side_effect = lambda url: setattr(page, "url", url)
    lease = Lease("L", Mock(pages=[page]), Net(Mock(), CFG), Mock())
    with pytest.raises(runtime.LeaseRefused, match="missing source"):
        await driver.tenant(lease, rid, prepare=True)
    fact = {"kind": "tenant", "note": "picker", "sources": [["web", "Picker.tsx", 1]]}
    for invalid in (
        {"note": "wrong"},
        {"note": "not valid"},
        {"kind": "route", "ac": AC1, "note": "/guess"},
        {"kind": "data"},
        {"sources": [["web", "missing", 1]]},
        {"sources": [["web", "Picker.tsx", 10]]},
    ):
        with pytest.raises(ValueError):
            mapper.save(conn, json.dumps([{**fact, **invalid}]), {AC1: FAULT})
    mapper.save(conn, json.dumps([fact]), {})
    control = page.get_by_test_id.return_value
    control.wait_for = AsyncMock()
    control.evaluate = AsyncMock(return_value=True)
    control.input_value = AsyncMock(side_effect=["other", "north", "north", "other", "north", "other", "other"])
    control.select_option = AsyncMock()
    await driver.tenant(lease, rid, prepare=True)
    page.url = "about:blank"
    await driver.tenant(lease, rid)
    page.add_init_script.assert_awaited_once()
    assert await reach.checked_missing(lease, page, Mock(status=404)) == ""
    assert page.reload.await_count == 2
    with pytest.raises(runtime.LeaseRefused, match="mismatch"):
        await driver.tenant(lease, rid)
    with pytest.raises(Error, match="mismatch"):
        await reach.checked_missing(lease, page, None)
    control.select_option.assert_awaited_once()
    assert not lease.network.research
    mapper.refresh(conn, WorkspaceConfig(app=app), tmp_path)
    assert not research.facts(conn, "")


def test_research_network() -> None:
    network = Net(Mock(), CFG)
    network.research = True
    assert network._check("GET", BASE, None) is None
    assert network._check("POST", BASE, b"{}") is not None
    assert not netlayer.read_only(CFG, "POST", BASE + "/graphql", b'{"query":"query List {items}","extra":true}')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("custom", "Cannot verify"),
        ("timeout", "Cannot confirm"),
        ("write", "attempted a write"),
        ("volatile", "did not persist"),
    ],
)
async def test_unsafe_agency_selection_blocks(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, failure: str, reason: str
) -> None:
    monkeypatch.setattr(research, "facts", lambda *_: [("tenant", "picker", "source")])
    app = AppConfig(staging_hosts=("app.example.com",), qa_tenant_id="north", base_url=BASE)
    driver = runtime.PoolDriver(Mock(), Mock(), conn, Mock(), Mock(config=WorkspaceConfig(app=app)))
    page = Mock(url=BASE, reload=AsyncMock())
    network = Net(Mock(), CFG)
    lease = Lease("L", Mock(pages=[page]), network, Mock())
    control = page.get_by_test_id.return_value
    control.wait_for = AsyncMock(side_effect=Error("unavailable") if failure == "timeout" else None)
    control.evaluate = AsyncMock(return_value=failure != "custom")
    control.input_value = AsyncMock(return_value="other")

    async def switch(**kwargs: object) -> None:
        if failure == "write":
            block = network._check("POST", BASE, b"{}")
            assert block and block.rule == "research"
            network.blocks.append(block)

    control.select_option = AsyncMock(side_effect=switch)
    with pytest.raises(runtime.LeaseRefused, match=reason):
        await driver.tenant(lease, _run(conn)[0], prepare=True)
    assert not network.research
    if failure in ("custom", "timeout"):
        control.select_option.assert_not_awaited()
    if failure == "write":
        page.reload.assert_not_awaited()
