"""Research keeps source evidence and rechecks live values."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, Literal
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

import msgspec
import pytest
from playwright.async_api import Error

from argus.codemap import research as mapper
from argus.codemap import sync
from argus.core.config import AppConfig, GuardPolicy, Redirect, RepoConfig, WorkspaceConfig
from argus.engine import leases
from argus.integrations import netlayer, reach, runtime
from argus.integrations.browser_pool import Lease, Pool
from argus.integrations.netlayer import Net
from argus.store import pages, research
from redirect_server import serving
from test_honest_verification import AC1, FAULT, OB, _claim, _run, _step
from twin_browser import BROWSER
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
    mapper.save(conn, json.dumps([fact]), {AC1: FAULT}, "DEMO-7")
    key = research.criterion("DEMO-7", AC1, FAULT)
    assert research.needs_live(conn, key)
    assert not research.notes(conn, research.criterion("DEMO-8", AC1, FAULT))
    rid, pid, ac, _ = _run(conn)
    lease = _claim(conn, rid)
    assert "Check color and fault" in leases.brief_again(conn, lease)
    _step(conn, rid, lease, pid)
    result = leases.record_page(conn, lease, outcome="done", resolutions={ac: (OB.VERIFIED, None, None)}, checked="red")
    assert "missing live" in result.downgraded[ac]
    (tmp_path / "other.ts").write_text("export const value=1")
    commit(tmp_path, "second")
    sync.sync(conn, repos, tmp_path)
    assert not research.notes(conn, key) and research.facts(conn, key, stale=True)
    mapper.save(conn, json.dumps([fact]), {AC1: FAULT}, "DEMO-7")
    src.write_text("export const Badge = () => 'green';")
    sync.sync(conn, repos, tmp_path)
    assert not research.notes(conn, key)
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
    rid, pid, ac, _ = _run(conn)
    lease = _claim(conn, rid)
    _step(conn, rid, lease, pid)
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


def agency_fact(conn: sqlite3.Connection, root: Path, base: str, control: str) -> WorkspaceConfig:
    git(root, "init", "-q")
    src = root / "Picker.tsx"
    src.write_text(
        """const userId=localStorage.getItem("user")
const agencyId=sessionStorage.getItem(`activeAgency:${userId}`) || localStorage.getItem(`activeAgency:${userId}`)
function remember(){sessionStorage.setItem(`activeAgency:${userId}`,agencyId);
localStorage.setItem(`activeAgency:${userId}`,agencyId)}
fetch("/current?agencyId="+agencyId)
export const Picker=()=>"""
        + control
    )
    commit(root, "picker")
    app = AppConfig(staging_hosts=("app.example.com", "127.0.0.1"), qa_tenant_id="north", base_url=base)
    config = WorkspaceConfig(app=app, source_repos=(RepoConfig(id="web", role="frontend", root="."),))
    mapper.refresh(conn, config, root)
    agency = {
        "key": "activeAgency:{user}",
        "user_key": "user",
        "storage": ["sessionStorage", "localStorage"],
        "field": "agencyId",
        "path": "/current",
    }
    fact = {
        "kind": "tenant",
        "note": "Active agency",
        "agency": agency,
        "sources": [["web", "Picker.tsx", n] for n in range(1, 7)],
    }
    for invalid in (
        {"key": "user"},
        {"key": "authAgency"},
        {"user_key": "other"},
        {"path": "/wrong"},
        {"storage": ["localStorage", "sessionStorage"]},
        {"storage": ["localStorage"]},
    ):
        with pytest.raises(ValueError):
            mapper.save(conn, json.dumps([{**fact, "agency": agency | invalid}]), {})
    errors = mapper.save(conn, json.dumps([fact, {"kind": "bad"}, fact | {"sources": [["web", "missing", 1]]}]), {})
    assert len(errors) == 2
    return config


@BROWSER
@pytest.mark.parametrize("control", ["<select/>", "<button>Menu</button>"])
async def test_local_selection_and_recheck(conn: sqlite3.Connection, tmp_path: Path, pool: Pool, control: str) -> None:
    with serving("127.0.0.1") as server:
        config = agency_fact(conn, tmp_path, server.url("/picker"), control)
        rid = _run(conn)[0]
        saved: Any = {
            "cookies": [],
            "origins": [
                {
                    "origin": server.origin,
                    "localStorage": [{"name": "user", "value": "7"}, {"name": "activeAgency:7", "value": "south"}],
                }
            ],
            "sessionStorage": {server.origin: {"activeAgency:7": "west"}},
        }
        driver = runtime.PoolDriver(pool, Mock(state=lambda: saved), conn, Mock(), Mock(config=config))

        async def check() -> None:
            async with driver.fresh(rid) as lease:
                lease.network.cfg = netlayer.NetConfig(policy=config_policy, api_origins=None)
                await driver.tenant(lease, rid)
                assert lease.tenant_matches and await lease.tenant_matches()
                page = await lease.page()
                assert await page.evaluate("localStorage.getItem('activeAgency:7')") == "north"
                lease.network.lookup.proven = False
                assert await reach.checked_missing(lease, page, Mock(status=404)) == ""
                lease.network.lookup.fail("conflicting agency")
                with pytest.raises(Error, match="mismatch"):
                    await reach.checked_missing(lease, page, None)

        config_policy = GuardPolicy(version=1, staging_hosts=("127.0.0.1",))
        await asyncio.gather(check(), check())
        driver.invalidate()
        await check()
        assert (
            saved["sessionStorage"][server.origin]["activeAgency:7"] == "west"
            and saved["origins"][0]["localStorage"][1]["value"] == "south"
        )
        assert all(h.method == "GET" and "south" not in h.path and "west" not in h.path for h in server.hits)
        mapper.refresh(conn, WorkspaceConfig(app=config.app), tmp_path)
        assert not research.facts(conn, "")


def test_research_network() -> None:
    network = Net(Mock(), CFG)
    network.research = True
    assert network._check("GET", BASE, None) is None
    assert network._check("POST", BASE, b"{}") is not None
    assert not netlayer.read_only(CFG, "POST", BASE + "/graphql", b'{"query":"query List {items}","extra":true}')


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "write", "conflict", "absent"])
async def test_unsafe_agency_selection_blocks(
    conn: sqlite3.Connection, tmp_path: Path, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = agency_fact(conn, tmp_path, BASE, "<button/>")
    driver = runtime.PoolDriver(Mock(), Mock(), conn, Mock(), Mock(config=config))
    rid = _run(conn)[0]
    with pytest.raises(runtime.LeaseRefused, match="derive"):
        driver.prepare(rid, {})
    state: Any = {"origins": [{"origin": BASE, "localStorage": [{"name": "user", "value": "7"}]}]}
    driver.prepare(rid, state)
    page = Mock(url=BASE)
    net = Net(Mock(), CFG)
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=True))

    async def boot(url: str) -> None:
        if failure == "timeout":
            raise Error("timeout")
        net.lookup.proven = failure != "absent"
        if failure == "write":
            net.lookup.fail("blocked write")
        if failure == "conflict":
            net.lookup.fail("conflicting agency")

    page.goto = boot
    with pytest.raises(runtime.LeaseRefused, match="Cannot confirm"):
        await driver.tenant(Lease("L", Mock(pages=[page]), net, Mock()), rid, prepare=True)
    page.get_by_test_id.assert_not_called()
    assert not net.research and leases.claim(conn, rid) is None


def test_document_selection_and_responses() -> None:
    url = BASE + "/graphql"
    doc = {"query": "# list\nfragment F on Row { id } query A{rows{...F}} query B { names }", "operationName": "A"}
    for value, ok in [
        (doc, True),
        ({"query": doc["query"]}, False),
        (doc | {"operationName": "C"}, False),
        (doc | {"query": "query A {a} mutation B {b}"}, False),
        ({"query": "subscription X{a}"}, False),
        ({"query": "query A { a "}, False),
        ({"query": "{rows}"}, True),
    ]:
        assert netlayer.read_only(CFG, "GET", url + "?" + urlencode(value), None) == ok
        assert netlayer.read_only(CFG, "POST", url, json.dumps(value).encode()) == ok
    net = Net(Mock(), CFG)
    net.research = True
    for status, raw in [(403, b""), (200, b'{"errors":[{}]}'), (200, b'{"data":null}'), (206, b"")]:
        net.lookup.observe("POST", url, None, status, raw, {})
    net.drain_blocks()
    assert sum(net.lookup.failures.values()) == 4


@pytest.mark.asyncio
async def test_subscription_protocol() -> None:
    query = "subscription Watch($agencyId:ID!){rows(agencyId:$agencyId){id}}"
    ws = Mock(url="wss://app.example.com/graphql", close=AsyncMock())
    net = Net(Mock(), CFG)
    net.research = True
    await net.socket(ws)
    ws.close.assert_awaited_once()
    net.lookup.agency = research.Agency(
        key="agency", storage=("localStorage",), path="/graphql", field="agencyId", subscription=query
    )
    net.lookup.expected = "north"
    await net.socket(ws)
    send = ws.on_message.call_args.args[0]
    await send('{"type":"connection_init"}')
    for agency in ("north", "south"):
        await send(
            json.dumps({"type": "subscribe", "id": "1", "payload": {"query": query, "variables": {"agencyId": agency}}})
        )
    assert not net.lookup.received
    receive = ws.connect_to_server.return_value.on_message.call_args.args[0]
    receive('{"type":"next","id":"1","payload":{"data":{"rows":[]}}}')
    assert net.lookup.received
    await send("unknown")
    assert ws.connect_to_server.return_value.send.call_count == 2
    assert net.lookup.failures["unsafe live updates blocked"] == 2


def test_route_serving_and_live_scope(conn: sqlite3.Connection) -> None:
    from argus.store import observed, route_values

    rid = _run(conn)[0]
    route = "/units/:unitId/:tab"
    conn.execute("UPDATE runs SET build='b' WHERE run_id=?", (rid,))
    conn.execute("INSERT INTO investigation(run_id,agency) VALUES(?,?)", (rid, "north"))
    observed.record(conn, [("unit", "u2", "{}"), ("order", "o1", "{}")], rid)

    def serve(mode: Literal["module", "popup"]) -> None:
        detail = research.Serving(
            mode=mode,
            entry="View details",
            mount="/module",
            tabs={"tab": ("settings", "overview")},
            entities={"unitId": "unit"},
        )
        conn.execute("DELETE FROM research")
        conn.execute(
            "INSERT INTO research VALUES(?,'serving',?,'[]','{}')",
            (research.scope("route:" + route), json.dumps(msgspec.to_builtins(detail))),
        )

    serve("module")
    pid = pages.ensure_page(conn, route)
    conn.execute("INSERT INTO repos(repo_id,root,role,head_sha) VALUES('web','.','frontend','head')")
    conn.execute(
        "INSERT INTO indexed_files(repo_id,rel_path,blake3_hash,lang,last_synced_ms) VALUES('web','a.ts','a','ts',1)"
    )
    conn.execute(
        "INSERT INTO code_nodes(node_id,repo_id,rel_path,kind,name,terms) VALUES(1,'web','a.ts','route',?,'units')",
        (route,),
    )
    conn.execute("INSERT INTO page_nodes VALUES(?,1)", (pid,))
    assert pages.page_for_path(conn, "/module/units/u2/settings") == pid
    assert route_values.direct(conn, "/module/units/u2/settings", rid)
    assert not route_values.direct(conn, "/module/units/u2/invalid", rid)
    assert not route_values.direct(conn, "/module/units/o1/settings", rid)
    assert not route_values.direct(conn, "/module/units/u2", rid)
    assert not route_values.direct(conn, "/units/u2/settings", rid)
    config = {"tab": "unknown", "unitId": "o1"}
    assert route_values.resolve(conn, route, config, rid) == ("/module/units/u2/settings", ())
    next_run = _run(conn)[0]
    conn.execute("UPDATE runs SET build='b' WHERE run_id=?", (next_run,))
    conn.execute("INSERT INTO investigation(run_id,agency) VALUES(?,?)", (next_run, "north"))
    assert route_values.resolve(conn, route, config, next_run)[1] == ()
    conn.execute("UPDATE investigation SET agency='south' WHERE run_id=?", (next_run,))
    assert route_values.resolve(conn, route, config, next_run)[1] == ("unitId",)
    conn.execute("UPDATE runs SET build=NULL WHERE run_id=?", (rid,))
    assert route_values.resolve(conn, route, config, rid)[1] == ("unitId",)
    serve("popup")
    assert not route_values.direct(conn, "/module/units/u2/settings", rid)
    assert route_values.resolve(conn, route, config, rid)[1] == ("popup via View details",)


@BROWSER
async def test_lookup_protects_the_first_popup_and_frame_requests(pool: Pool) -> None:
    with serving("127.0.0.1") as server:
        ctx, net = await pool.context()
        try:
            net.cfg = netlayer.NetConfig(policy=GuardPolicy(version=1, staging_hosts=("127.0.0.1",)), api_origins=None)
            net.research = True
            page = await ctx.new_page()
            await page.goto(server.url("/picker"))
            await net.idle()
            forbidden = "/graphql?" + urlencode({"query": "mutation Save {save}"})
            async with page.expect_popup() as popup:
                await page.evaluate("path=>{window.open(path)}", forbidden)
            await (await popup.value).wait_for_load_state()
            await page.evaluate(
                "path=>{const f=document.createElement('iframe');f.src=path;document.body.append(f)}", forbidden
            )
            await page.evaluate("()=>fetch('/v1/traces',{method:'POST'}).catch(()=>{})")
            await net.idle()
            assert all(not h.path.startswith(("/graphql", "/v1/traces")) for h in server.hits)
            assert len(net.drain_blocks()) >= 3
            assert net.lookup.failures["blocked read"] >= 2
            assert net.lookup.failures["blocked write"] == 0
            with pytest.raises(netlayer.Blocked):
                await net.request("GET", server.url("/r302?to=" + forbidden))
            assert not any(h.path.startswith("/graphql") for h in server.hits)
        finally:
            await ctx.close()


def test_static_text_cannot_prove_live_updates(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn, ac_text="Show live updates")
    lease = _claim(conn, rid)
    _step(conn, rid, lease, pid)
    with pytest.raises(ValueError, match="No live update observed"):
        leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="red",
            no_preconditions=[AC1],
            assertions={AC1: "red"},
        )
    with pytest.raises(ValueError, match="No live update observed"):
        leases.record_page(conn, lease, outcome="done", resolutions={}, no_match=[AC1], searches={AC1: "all units"})


def test_failed_lookup_survives_recording_and_requires_missing(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn)
    lease = _claim(conn, rid)
    _step(conn, rid, lease, pid)
    conn.execute("UPDATE lookup_leases SET failure='permission denied (1)' WHERE lease_id=?", (lease,))
    for empty in (True, False):
        with pytest.raises(ValueError, match=r"permission denied.*--missing"):
            leases.record_page(
                conn,
                lease,
                outcome="done",
                resolutions={} if empty else {ac: (OB.VERIFIED, None, None)},
                no_match=[AC1] if empty else [],
                searches={AC1: "unit list | Fault"},
            )
    rec = leases.record_page(conn, lease, outcome="done", resolutions={}, gap="list access")
    assert rec.downgraded == {ac: "list access"}


def test_long_evidence_fields_have_separate_limits(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn)
    lease = _claim(conn, rid)
    _step(conn, rid, lease, pid)
    text = "x" * 500
    rec = leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions={ac: (OB.VERIFIED, None, None)},
        assertions={AC1: "red"},
        rule="rule " + text,
        expected="red " + text,
        checked="checked " + text,
        data={AC1: ("u-fault-7", "units " + text + " | status " + text)},
    )
    assert not rec.downgraded and not rec.retried
    body = json.loads(
        conn.execute("SELECT payload FROM run_events WHERE event_type=?", (leases.RECORDED,)).fetchone()[0]
    )
    for field, value in (
        ("rule", "rule"),
        ("expected", "red"),
        ("sources", "units"),
        ("filters", "status"),
        ("checked", "checked"),
    ):
        val = body[field] if isinstance(body[field], str) else next(iter(body[field].values()))
        assert val.startswith(value) and len(val) == leases.EVIDENCE_CHARS
    assert body["assertions"] == {AC1: "red"}


def test_first_sync_with_disconnected_frontend_keeps_requirements(conn: sqlite3.Connection, tmp_path: Path) -> None:
    from argus.store import route_values

    config = WorkspaceConfig(
        app=AppConfig(staging_hosts=("app.example.com",)),
        source_repos=(RepoConfig(id="web", root="offline", role="frontend"),),
    )
    mapper.refresh(conn, config, tmp_path)
    assert research.needs_live(conn, research.criterion("DEMO-7", AC1, FAULT))
    assert not route_values.direct(conn, "/uncertain")


def test_multiword_search_and_each_repository_dependency(conn: sqlite3.Connection, tmp_path: Path) -> None:
    roots = []
    for repo in ("web", "rules"):
        root = tmp_path / repo
        root.mkdir()
        git(root, "init", "-q")
        (root / "DisplayOptions.ts").write_text("export const enabled = true")
        (root / "helpers.ts").write_text("export function displayLabel(){return 'label'}")
        commit(root, "first")
        roots.append(RepoConfig(id=repo, root=repo, role="frontend"))
    config = WorkspaceConfig(app=AppConfig(staging_hosts=("app.example.com",)), source_repos=tuple(roots))
    mapper.refresh(conn, config, tmp_path)
    assert "DisplayOptions.ts" in mapper.find(conn, "display options")
    assert "displayLabel" in mapper.find(conn, "display label")
    source = [["web", "helpers.ts", 1]]
    rule = {
        "ac": AC1,
        "kind": "rule",
        "note": "Read display options",
        "sources": [*source, ["rules", "DisplayOptions.ts", 1]],
    }
    data = {"ac": AC1, "kind": "data", "note": "Match the label", "sources": source}
    criteria = {AC1: FAULT}
    mapper.save(conn, json.dumps([rule, data]), criteria, "DEMO-7")
    scope = research.criterion("DEMO-7", AC1, FAULT)
    assert len(research.facts(conn, scope)) == 2
    other = rule | {"note": "Also check visibility"}
    assert mapper.save(conn, json.dumps([rule, other | {"sources": []}]), criteria, "DEMO-7")
    mapper.save(conn, json.dumps([other]), criteria, "DEMO-7")
    assert len(research.facts(conn, scope)) == 3
    (tmp_path / "rules").rename(tmp_path / "offline")
    mapper.refresh(conn, config, tmp_path)
    assert [k for k, _, _ in research.facts(conn, scope)] == ["data"]
    assert [k for k, _, _ in research.facts(conn, scope, stale=True)] == ["rule", "rule"]
    assert mapper.save(conn, json.dumps([rule, data]), criteria, "DEMO-7") == ["#1 Missing indexed source or commit"]
    (tmp_path / "web/helpers.ts").write_text("export function displayLabel(){return 'other'}")
    commit(tmp_path / "web", "changed")
    mapper.refresh(conn, config, tmp_path)
    assert not research.facts(conn, scope)
    assert not research.facts(conn, research.criterion("DEMO-7", AC1, FAULT + " changed"))
