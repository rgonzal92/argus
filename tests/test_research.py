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
from test_honest_verification import AC1, FAULT, OB, _claim, _last_try, _run, _step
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


def test_research_payloads_and_graphql_proof() -> None:
    from argus.integrations import lookup

    url = BASE + "/graphql"
    for raw in (
        b'{"query":"{a}", "query":"{b}"}',
        b'{"query":"query Q{a} query Q{b}"}',
        b'{"query":"{a} query B{b}"}',
        b"{",
    ):
        assert not netlayer.read_only(CFG, "POST", url, raw)
    state = lookup.Lookup()
    state.agency = research.Agency(
        key="agency", storage=("localStorage",), path="/graphql", field="agencyId", operation="Me"
    )
    state.expected = "north"
    doc = {"query": "query Me($agencyId:ID!){me(agencyId:$agencyId){id}}", "variables": {"agencyId": "north"}}
    reply = b'{"data":{"me":{"id":1}}}'
    state.observe("POST", url, json.dumps(doc | {"query": "query Me{me{id}}"}).encode(), 200, reply, {})
    assert not state.proven
    state.observe("GET", url + "?" + urlencode(doc | {"variables": json.dumps(doc["variables"])}), None, 200, reply, {})
    assert state.proven
    state.observe("POST", url, json.dumps(doc | {"variables": {"agencyId": "south"}}).encode(), 200, reply, {})
    assert state.failures["conflicting agency"]
    state.observe("POST", url, None, 403, b"", {})
    assert not state.proven
    state.observe("POST", url, None, 200, b"[", {})
    assert state.failures["incomplete response"]


@pytest.mark.asyncio
async def test_subscription_loss_and_malformed_replies() -> None:
    net = Net(Mock(), CFG)
    ws = Mock(url="wss://app.example.com/graphql", close=AsyncMock())
    await net.socket(ws)
    ws.connect_to_server.assert_called_once()
    net.research = True
    doc = "subscription Watch($agencyId:ID!){rows(agencyId:$agencyId){id}}"
    net.lookup.agency = research.Agency(
        key="agency", storage=("localStorage",), path="/graphql", field="agencyId", subscription=doc
    )
    net.lookup.expected = "north"
    other = Mock(url="wss://other.example.com/graphql", close=AsyncMock())
    await net.socket(other)
    other.connect_to_server.assert_not_called()
    await net.socket(ws)
    server = ws.connect_to_server.return_value
    send, receive = ws.on_message.call_args.args[0], server.on_message.call_args.args[0]
    for i in ("1", "2", "3"):
        await send(
            json.dumps({"type": "subscribe", "id": i, "payload": {"query": doc, "variables": {"agencyId": "north"}}})
        )
    await send('{"type":"complete","id":"1"}')
    receive('{"type":"complete","id":"2"}')
    receive('{"type":"next","id":"1","payload":{"data":{}}}')
    receive('{"type":"error","id":"3"}')
    receive("malformed")
    await server.on_close.call_args.args[0](1000, "closed")
    assert not net.lookup.received
    assert net.lookup.failures == {"live updates unavailable": 2, "subscription error": 1, "unknown live response": 2}


@pytest.mark.asyncio
async def test_scoped_wait_and_batched_frame_proof(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    from argus.engine.ports import BROWSER_STEP
    from argus.integrations import session
    from argus.store import events

    rid, pid, _, _ = _run(conn)
    lid = _claim(conn, rid)
    shell = Mock(url=BASE + "/dashboard")
    frame = Mock(url=BASE + "/units/u7")
    shell.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=0)
    frame.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=1)
    page = Mock(url=shell.url, frames=[shell, frame])
    row = Mock(inner_text=AsyncMock(return_value="u7 red"), get_attribute=AsyncMock(side_effect=["u7", "/units/u7"]))
    row.element_handle = AsyncMock(return_value=Mock(owner_frame=AsyncMock(return_value=frame)))
    row.get_by_text.return_value.or_.return_value.filter.return_value.first.wait_for = AsyncMock()
    monkeypatch.setattr(session.LeaseBrowser, "resolve", AsyncMock(return_value=(row, None, None)))
    monkeypatch.setattr(session, "snapshot", AsyncMock(return_value="units"))
    monkeypatch.setattr(session, "learn", AsyncMock())
    net = Net(Mock(), CFG)
    net.research = True
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=True))
    lease = Lease(lid, Mock(pages=[page]), net, Mock())
    b = session.LeaseBrowser(lease, conn, BASE, rid, None, "explorer", None)
    s = session.Session(b, conn, Mock(), base_url=BASE, run_id=rid, actor=f"explorer:{lid}")
    rt = runtime.BrowserRuntime(Mock(), Mock(), conn, Mock(), Mock(), driver=Mock(spec=runtime.RuntimeDriver))
    rt.sessions[lid] = s
    with pytest.raises(runtime.LeaseRefused, match="read-only"):
        await rt.command(lid, "eval", "true")
    net.lookup.blocked_sockets = 1
    batch = session.batch_steps(b'[{"op":"wait","value":"heading"},{"op":"wait","target":"row","value":"red"}]')
    assert "Static results only" in await rt.batch(lid, batch)
    assert rt.reached(lid, require_complete=True) == (pid, "/dashboard")
    first, last = events.of_type(conn, BROWSER_STEP, run_id=rid)
    assert first.page_id == last.page_id == pid and first.payload["frame"] == last.payload["frame"] == "/units/u7"
    records = last.payload["records"]
    assert isinstance(records, list) and research.scope("u7") in records
    frame.url = "https://other.example.com/units/u7"
    with pytest.raises(session.SessionError, match="origin"):
        await b.assertion("red", None, "")
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=False))
    with pytest.raises(session.SessionError, match="pending"):
        await b.assertion("red", None, "")
    net.lookup.received = True
    assert "Incomplete lookup" in await rt.command(lid, "wait", "idle")
    assert events.of_type(conn, BROWSER_STEP, run_id=rid)[-1].payload["live"] is True
    with pytest.raises(ValueError, match="--missing"):
        rt.reached(lid, require_complete=True)
    lease.tenant_matches = AsyncMock(return_value=False)
    with pytest.raises(session.SessionError, match="agency"):
        await b.collect()
    with pytest.raises(session.SessionError, match="agency"):
        await s.wait("idle")


@pytest.mark.asyncio
async def test_preparation_refresh_and_missing_source(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = agency_fact(conn, tmp_path, BASE, "<button/>")
    rid = _run(conn)[0]
    net = Net(Mock(), CFG)
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=True))

    async def load(url: str) -> None:
        net.lookup.observe("GET", url + "/current?agencyId=north", None, 200, b"{}", {})

    page = Mock(url=BASE, goto=load)
    lease = Lease("L", Mock(pages=[page]), net, Mock())
    pool = Mock(ensure_started=AsyncMock(), lease=AsyncMock(return_value=lease), release=AsyncMock())

    def state(user: str) -> Any:
        return {"origins": [{"origin": BASE, "localStorage": [{"name": "user", "value": user}]}]}

    auth = Mock(state=Mock(return_value=state("7")))
    rt = runtime.BrowserRuntime(pool, auth, conn, Mock(), Mock(config=config))
    await rt.confirm_run(rid)
    driver = rt.driver
    assert isinstance(driver, runtime.PoolDriver)
    initial = driver.prepare(rid, state("7"))
    assert initial is pool.lease.call_args.args[1]
    conn.execute("UPDATE runs SET build='two' WHERE run_id=?", (rid,))
    assert driver.prepare(rid, state("7")) is not initial
    auth.state.return_value = state("9")
    await rt.confirm_run(rid)
    refreshed: Any = pool.lease.call_args.args[1]
    assert refreshed["sessionStorage"][BASE] == {"activeAgency:9": "north"}
    conn.execute("UPDATE repos SET head_sha=NULL")
    with pytest.raises(runtime.LeaseRefused, match="missing source"):
        await rt.confirm_run(rid)
    with pytest.raises(runtime.LeaseRefused, match="missing source"):
        await driver.tenant(lease, rid)
    with pytest.raises(runtime.LeaseRefused, match="preparation"):
        await driver.tenant(lease, rid, prepare=True)
    outsider = runtime.BrowserRuntime(
        pool, auth, conn, Mock(), Mock(config=config), driver=Mock(spec=runtime.RuntimeDriver)
    )
    with pytest.raises(runtime.LeaseRefused, match="isolated"):
        await outsider.confirm_run(rid)


@pytest.mark.asyncio
async def test_research_redirects_and_failure_accounting() -> None:
    ctx = Mock(new_cdp_session=AsyncMock(side_effect=Error("no session")))
    net = Net(ctx, CFG)
    net.research = True
    net.lookup.agency = research.Agency(key="agency", storage=("localStorage",), path="/current", field="agencyId")
    net.lookup.expected = "north"
    proof = Mock(status=200, headers={}, dispose=AsyncMock())
    ctx.request.fetch = AsyncMock(return_value=proof)
    await net.request("GET", BASE + "/current?agencyId=north")
    assert net.lookup.proven
    redirect = Mock(status=302, headers={"location": "/dashboard"}, dispose=AsyncMock())
    route = Mock(fetch=AsyncMock(return_value=redirect), abort=AsyncMock(), fulfill=AsyncMock())
    page = Mock(url=BASE)
    doc = Mock(
        method="GET", resource_type="document", url=BASE, headers={}, post_data_buffer=None, frame=Mock(page=page)
    )
    await net._handle(route, doc)
    assert not net.lookup.proven and net.lookup.failures["unprotected redirect"] == 1
    route.abort.assert_awaited_once()
    route.fulfill.assert_not_awaited()
    for path in ("/v1/traces", "/change"):
        request = Mock(method="POST", resource_type="fetch", url=BASE + path, headers={}, post_data_buffer=b"{}")
        await net._handle(route, request)
    assert net.lookup.failures["blocked write"] == 1
    errors = Mock(status=200, headers={}, body=AsyncMock(return_value=b'{"errors":[{}]}'), dispose=AsyncMock())
    redirect.headers = {"location": "/graphql?query=%7Bitems%7D"}
    route.fetch = AsyncMock(side_effect=[redirect, errors])
    request = Mock(
        method="GET",
        resource_type="fetch",
        url=BASE + "/list",
        headers={},
        post_data_buffer=None,
        frame=Mock(page=page),
    )
    await net._handle(route, request)
    assert route.fetch.await_count == 2 and net.lookup.failures["GraphQL errors or incomplete data"] == 1
    request.failure = "connection lost"
    net._on_done(request)
    assert net.lookup.failures["read failed"] == 1


def test_reject_unrelated_action_wrong_record_and_unobserved_search(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn)
    lid = _last_try(conn, rid)
    with pytest.raises(ValueError, match="No search recorded"):
        leases.record_page(conn, lid, outcome="done", resolutions={}, no_match=[AC1], searches={AC1: "unit list"})
    _step(conn, rid, lid, pid)
    _step(conn, rid, lid, pid, "click")

    def record(text: str) -> leases.Recorded:
        return leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            assertions={AC1: text},
            data={AC1: ("other-unit", "all units | Fault")},
        )

    with pytest.raises(ValueError, match="final browser wait"):
        record("red")
    _step(conn, rid, lid, pid)
    with pytest.raises(ValueError, match="final browser wait"):
        record("Loading...")
    rec = record("red")
    assert "qualifying record" in rec.downgraded[ac]


@pytest.mark.parametrize(
    ("kind", "reason"), [("data", "qualifying record"), ("rule", "expected result"), ("stale", "source changed")]
)
def test_unresolved_requirements_cannot_be_bypassed(conn: sqlite3.Connection, kind: str, reason: str) -> None:
    goal = "Show the status badge"
    rid, pid, ac, _ = _run(conn, ac_text=goal)
    key = research.scope(research.criterion("DEMO-7", AC1, goal))
    src = '[["web","removed.ts",1,"expected","digest"]]' if kind == "stale" else "[]"
    conn.execute(
        "INSERT INTO research VALUES(?,?,?,?,'{}')", (key, "rule" if kind == "stale" else kind, "Check list", src)
    )
    lid = _claim(conn, rid)
    _step(conn, rid, lid, pid)
    result = leases.record_page(
        conn,
        lid,
        outcome="done",
        resolutions={ac: (OB.VERIFIED, None, None)},
        checked="badge",
        rule="color on",
        assertions={AC1: "red"},
        no_preconditions=[AC1] if kind == "data" else [],
    )
    assert reason in result.downgraded[ac]
