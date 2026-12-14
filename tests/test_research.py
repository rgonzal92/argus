"""Research keeps source evidence and rechecks live values."""

import asyncio
import json
import sqlite3
from contextlib import nullcontext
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
from twin_workspace import commit, git, static_result
from twin_workspace import ref as snapshot_ref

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
        "export const Badge = ({settings,row}) => <span>{row.settings.color && row.fault ? 'red' : 'grey'}</span>;\n"
        'export const App = () => <Routes><Route path="/units/:unitId" element={<Badge/>}/></Routes>;'
    )
    commit(tmp_path, "first")
    repos = [RepoConfig(id="web", role="frontend", root=".")]
    sync.sync(conn, repos, tmp_path)
    assert "Screen.tsx" in mapper.find(conn, "Badge")
    fact = {"ac": AC1, "kind": "rule", "note": "Check color and fault", "sources": [["web", "Screen.tsx", 1]]}
    mapper.save(conn, json.dumps([fact]), {AC1: FAULT}, "DEMO-7")
    key = research.criterion("DEMO-7", AC1, FAULT)
    assert research.needs_live(conn, key)
    assert research.settings(conn, key) == {"color", "fault"}
    assert research.settings(conn, key, per_record=True) == {"color", "fault"}
    assert not research.notes(conn, research.criterion("DEMO-8", AC1, FAULT))
    rid, pid, ac, _ = _run(conn)
    lease = _claim(conn, rid)
    assert "Check color and fault" in leases.brief_again(conn, lease)
    _step(conn, rid, lease, pid)
    with pytest.raises(ValueError, match="missing live"):
        leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="red",
            data={AC1: ("u-fault-7", "/units | Fault")},
        )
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
    _step(conn, rid, lease, pid, "select", value="Fault", frame="/units")
    _step(conn, rid, lease, pid, value="No results", frame="/units")
    result = leases.record_page(
        conn, lease, outcome="done", resolutions={}, no_match=[AC1], searches={AC1: "/units | Fault"}
    )
    assert result.downgraded == {ac: "no matching item"}
    assert json.loads(
        conn.execute("SELECT payload FROM run_events WHERE event_type=?", (leases.RECORDED,)).fetchone()[0]
    )["searches"] == {AC1: "/units | Fault"}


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
    query = "subscription Watch($agencyId:ID!){rows(agencyId:$agencyId){id agencyId}}"
    ws = Mock(url="wss://app.example.com/graphql", close=AsyncMock())
    ws.connect_to_server.return_value.close = AsyncMock()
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
    assert not net.lookup.live((research.scope("u7"),))
    receive = ws.connect_to_server.return_value.on_message.call_args.args[0]
    receive('{"type":"next","id":"1","payload":{"data":{"rows":[]}}}')
    assert not net.lookup.live((research.scope("u7"),))
    receive('{"type":"next","id":"1","payload":{"data":{"rows":[{"id":"u7","agencyId":"north"}]}}}')
    assert net.lookup.live((research.scope("u7"),))
    receive('{"type":"next","id":"1","payload":{"data":{"rows":[{"id":"u7","agencyId":"south"}]}}}')
    assert not net.lookup.live((research.scope("u7"),))
    receive('{"type":"next","id":"1","payload":{"data":{"rows":[{"id":"u7","agencyId":"north"}]}}}')
    net.lookup.used.add(research.scope("u7"))
    assert not net.lookup.live((research.scope("u7"),), fresh=True)
    net.lookup.invalidate_records()
    assert not net.lookup.live((research.scope("u7"),))
    receive('{"type":"next","id":"1","payload":{"data":{"rows":[{"id":"u7","agencyId":"north"}]}}}')
    assert net.lookup.live((research.scope("u7"),))
    assert net.lookup.live((research.scope("u7"),), fresh=True)
    assert not net.lookup.live((research.scope("u9"),))
    receive('{"type":"complete","id":"1"}')
    assert not net.lookup.live((research.scope("u7"),))
    await send("unknown")
    assert ws.connect_to_server.return_value.send.call_count == 2
    assert net.lookup.failures["unsafe live updates blocked"] == 2
    await ws.on_close.call_args.args[0](1000, None)
    assert not net.lookup.streams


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
    assert rec.retried == {ac: "list access"}


def test_long_evidence_fields_have_separate_limits(conn: sqlite3.Connection) -> None:
    text = "x" * 500
    rid, pid, ac, _ = _run(conn, ac_text="shows red " + text)
    lease = _claim(conn, rid)
    _step(conn, rid, lease, pid, "select", value="status " + text, frame="/units" + text)
    _step(conn, rid, lease, pid, value="status " + text, frame="/units" + text)
    _step(conn, rid, lease, pid, value="red " + text)
    rec = leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions={ac: (OB.VERIFIED, None, None)},
        assertions={AC1: "red " + text},
        rule="rule " + text,
        expected="red " + text,
        checked="checked " + text,
        data={AC1: ("u-fault-7", "/units" + text + " | status " + text)},
    )
    assert not rec.downgraded and not rec.retried
    body = json.loads(
        conn.execute("SELECT payload FROM run_events WHERE event_type=?", (leases.RECORDED,)).fetchone()[0]
    )
    for field, value in (
        ("rule", "rule"),
        ("expected", "red"),
        ("sources", "/units"),
        ("filters", "status"),
        ("checked", "checked"),
    ):
        val = body[field] if isinstance(body[field], str) else next(iter(body[field].values()))
        assert val.startswith(value) and len(val) == leases.EVIDENCE_CHARS
    assert body["assertions"] == {AC1: ("red " + text)[: leases.EVIDENCE_CHARS]}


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
        if repo == "web":
            (root / "App.tsx").write_text(
                "export const Label=()=> <span>{displayLabel()}</span>;\n"
                'export const App=()=> <Routes><Route path="/units" element={<Label/>}/></Routes>;'
            )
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
        "sources": [*source, ["rules", "DisplayOptions.ts", 1], ["web", "App.tsx", 1]],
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
    doc = {"query": "query Me($agencyId:ID!){me(agencyId:$agencyId){id agencyId}}", "variables": {"agencyId": "north"}}
    reply = b'{"data":{"me":{"id":1,"agencyId":"north"}}}'
    state.observe("POST", url, json.dumps(doc | {"query": "query Me{me{id}}"}).encode(), 200, reply, {})
    assert not state.proven
    wrong = doc | {"query": "query Me($agencyId:ID!){unrelated(agencyId:$agencyId){id}}"}
    state.observe("POST", url, json.dumps(wrong).encode(), 200, b'{"data":{"unrelated":{"id":1}}}', {})
    assert not state.proven
    state.observe("GET", url + "?" + urlencode(doc | {"variables": json.dumps(doc["variables"])}), None, 200, reply, {})
    assert state.proven
    state.observe("POST", url, json.dumps(doc).encode(), 200, b'{"data":{"me":{"id":1}}}', {})
    assert not state.proven
    state.observe("POST", url, json.dumps(doc | {"variables": {"agencyId": "south"}}).encode(), 200, reply, {})
    assert state.failures["conflicting agency"]
    state.observe("POST", url, None, 403, b"", {})
    assert not state.proven
    state.observe("POST", url, None, 200, b"[", {})
    assert state.failures["incomplete response"]
    state.observe(
        "POST", url, json.dumps(doc).encode(), 200, b'{"data":{"units":{"pageInfo":{"hasNextPage":true}}}}', {}
    )
    assert state.failures["incomplete response"] == 2


@pytest.mark.asyncio
async def test_subscription_loss_and_malformed_replies() -> None:
    net = Net(Mock(), CFG)
    ws = Mock(url="wss://app.example.com/graphql", close=AsyncMock())
    ws.connect_to_server.return_value.close = AsyncMock()
    await net.socket(ws)
    ws.connect_to_server.assert_called_once()
    net.research = True
    doc = "subscription Watch($agencyId:ID!){rows(agencyId:$agencyId){id agencyId}}"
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
    assert not net.lookup.live((research.scope("u7"),))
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
    frame.get_by_text.return_value.filter.return_value.first.evaluate = AsyncMock(return_value=True)
    frame.get_by_text.return_value.filter.return_value.first.inner_text = AsyncMock(side_effect=["heading", "red"])
    page = Mock(url=shell.url, frames=[shell, frame])
    row = Mock(inner_text=AsyncMock(return_value="u7 red"), get_attribute=AsyncMock(side_effect=["u7", "/units/u7"]))
    row.get_by_text.return_value.or_.return_value.filter.return_value.count = AsyncMock(return_value=1)
    row.get_by_text.return_value.or_.return_value.filter.return_value.first.evaluate = AsyncMock(return_value=True)
    match = row.get_by_text.return_value.or_.return_value.filter.return_value.first
    match.element_handle = AsyncMock(return_value=Mock(owner_frame=AsyncMock(return_value=frame)))
    match.inner_text = AsyncMock(return_value="red")
    match.wait_for = AsyncMock()
    match.evaluate = AsyncMock(return_value=[False, ["u7"], "red"])
    frame.get_by_text.return_value.filter.return_value.first.evaluate = AsyncMock(return_value=[False, [], "heading"])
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
    net.lookup.streams[Mock()] = {"one": {research.scope("u7")}}
    assert "Static results only" in await rt.batch(lid, batch)
    assert rt.reached(lid, require_complete=True) == (pid, "/dashboard")
    first, last = events.of_type(conn, BROWSER_STEP, run_id=rid)
    assert first.page_id == last.page_id == pid and first.payload["frame"] == last.payload["frame"] == "/units/u7"
    assert "live" not in first.payload and last.payload["live"] == [research.scope("u7")]
    assert last.payload["asserted"] and not first.payload["asserted"]
    match.is_visible = AsyncMock(return_value=True)
    await rt.recheck(lid)
    net.research = False
    await rt.recheck(lid)
    rt.fails[lid] = 1
    assert rt.reached(lid, require_complete=True) is None
    rt.fails.clear()
    match.evaluate.return_value = [False, ["u8"], "red"]
    with pytest.raises(ValueError, match="evidence changed"):
        await rt.recheck(lid)
    net.research = True
    match.evaluate.return_value = [False, ["u7"], "red chip"]
    with pytest.raises(session.SessionError, match="exact rendered"):
        await b.assertion("red", "row", "")
    match.element_handle.return_value.owner_frame.return_value = None
    with pytest.raises(session.SessionError, match="exact rendered"):
        await b.assertion("red", "row", "")
    net.lookup.streams.clear()
    with pytest.raises(ValueError, match="live evidence"):
        rt.reached(lid, require_complete=True)
    records = last.payload["records"]
    assert isinstance(records, list) and research.scope("u7") in records
    frame.url = "https://other.example.com/units/u7"
    with pytest.raises(ValueError, match="Page or"):
        rt.reached(lid, require_complete=True)
    with pytest.raises(session.SessionError, match="origin"):
        await b.assertion("red", None, "")
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=False))
    with pytest.raises(session.SessionError, match="pending"):
        await b.assertion("red", None, "")
    net.lookup.streams[Mock()] = {"sub": {research.scope("u7")}}
    assert "Incomplete lookup" in await rt.command(lid, "wait", "idle")
    assert "live" not in events.of_type(conn, BROWSER_STEP, run_id=rid)[-1].payload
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
        net.lookup.observe("GET", url + "/current?agencyId=north", None, 200, b'{"agencyId":"north"}', {})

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
    proof = Mock(status=200, headers={}, body=AsyncMock(return_value=b'{"agencyId":"north"}'), dispose=AsyncMock())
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
    lid = _claim(conn, rid)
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

    with pytest.raises(ValueError, match="final browser"):
        record("red")
    _step(conn, rid, lid, pid)
    with pytest.raises(ValueError, match="final browser wait"):
        record("Loading...")
    with pytest.raises(ValueError, match="qualifying record"):
        record("red")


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
    with pytest.raises(ValueError, match=reason):
        leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            rule="color on",
            assertions={AC1: "red"},
            no_preconditions=[AC1],
        )


@pytest.mark.parametrize(("target", "records"), [("", ["u-fault-7"]), ("row", []), ("row", ["u9"])])
def test_url_and_unrelated_text_cannot_identify_the_record(
    conn: sqlite3.Connection, target: str, records: list[str]
) -> None:
    rid, pid, ac, _ = _run(conn)
    lid = _last_try(conn, rid)
    _step(conn, rid, lid, pid, target=target, records=[research.scope(x) for x in records])
    with pytest.raises(ValueError, match="qualifying record"):
        leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )


def test_expected_must_match_final_wait(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn)
    lid = _claim(conn, rid)
    _step(conn, rid, lid, pid)
    with pytest.raises(ValueError, match="--expected"):
        leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            expected="green",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )


@pytest.mark.parametrize(
    ("observations", "rule", "passes"),
    [
        ([], "Color=On | Level=3", False),
        (["Color: On"], "Color=On", False),
        (["Color: On", "Level: 3", "Color: Off"], "Color=On | Level=3", False),
        (["Color: On", "Level: 3"], "Color=On | Level=3", True),
        (["Color: On", "Level: 3"], "Color=On | Level=3 | show grey", False),
    ],
)
def test_each_setting_needs_a_prior_scoped_observation(
    conn: sqlite3.Connection, observations: list[str], rule: str, passes: bool
) -> None:
    rid, pid, ac, _ = _run(conn)
    scope = research.scope(research.criterion("DEMO-7", AC1, FAULT))
    conn.execute(
        "INSERT INTO research VALUES(?,'rule','threshold','[]',?)",
        (
            scope,
            json.dumps(
                {
                    "settings": ["Color", "Level"],
                    "field": "badge",
                    "expr": [
                        "?",
                        [
                            "&&",
                            ["===", ["read", "Color"], ["literal", "On"]],
                            ["===", ["read", "Level"], ["literal", "3"]],
                        ],
                        ["literal", "red"],
                        ["literal", "grey"],
                    ],
                }
            ),
        ),
    )
    lid = _claim(conn, rid)
    _step(conn, rid, lid, pid, "select", value="Fault", frame="/units")
    _step(conn, rid, lid, pid, value="Fault", frame="/units")
    for value in observations:
        _step(
            conn,
            rid,
            lid,
            pid,
            value=value,
            frame="/settings",
            records=[],
            fields=[research.scope(value.split(":")[0])],
        )
    _step(conn, rid, lid, pid, fields=[research.scope("badge")])
    with nullcontext() if passes else pytest.raises(ValueError, match="setting"):
        result = leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            rule=rule,
            expected="red",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )
    if passes:
        assert not result.downgraded and not result.retried


def test_live_proof_is_for_this_record_and_wait(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn, ac_text=FAULT + " in real time")
    lid = _claim(conn, rid)

    def record() -> leases.Recorded:
        return leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )

    _step(conn, rid, lid, pid, "select", value="Fault", frame="/units")
    _step(conn, rid, lid, pid, value="Fault", frame="/units")
    for update in (True, [research.scope("u9")]):
        _step(conn, rid, lid, pid, live=update)
        with pytest.raises(ValueError, match="No live update"):
            record()
    _step(conn, rid, lid, pid, live=[research.scope("u-fault-7")])
    assert not record().downgraded


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["redirect", "pending", "denied", "agency", "idle", "record", "success"])
async def test_replay_requires_current_screen_agency_and_complete_reads(conn: sqlite3.Connection, problem: str) -> None:
    from argus.core.enums import MacroOp
    from argus.core.models import MacroStep, NavMacro, ReproPlan
    from argus.integrations import macros, page_check
    from argus.store import navigation

    rid, pid, _, _ = _run(conn)
    path = "/units/u7"
    url = BASE + {"redirect": "/dashboard", "record": "/units/u9"}.get(problem, path)
    page = Mock(url=url, goto=AsyncMock())
    page.frames = [page]
    page.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=1)
    page.get_by_text.return_value.filter.return_value.first.evaluate = AsyncMock(return_value=True)
    page.get_by_text.return_value.filter.return_value.first.inner_text = AsyncMock(return_value="red")
    net = Net(Mock(), CFG)
    net.research = True
    net.idle = AsyncMock(return_value=problem != "idle")  # type: ignore[method-assign]
    if problem == "pending":
        net._inflight.add(Mock())
    if problem == "denied":
        net.lookup.fail("permission denied")
    lease = Lease("test", Mock(pages=[page]), net, Mock(), tenant_matches=AsyncMock(return_value=problem != "agency"))
    step = MacroStep(op=MacroOp.GOTO, target=path)
    plan = ReproPlan(rid, "bug", None, pid, (step,), ("red",))
    adapter = page_check.LeaseRepro(conn, lease, Mock(collect=AsyncMock(return_value=[])), BASE, plan)
    result, _, _ = await page_check.reproduce(adapter, plan)
    assert result is (True if problem == "success" else None)
    if problem in ("pending", "idle", "denied", "agency", "success"):
        macro = NavMacro("test", pid, (step,))
        navigation.save_macro(conn, macro, source_run=rid)
        assert (await macros.replay(conn, lease, macro, base_url=BASE)).ok == (problem == "success")


@pytest.mark.parametrize(
    ("tab", "mode", "ok"),
    [("overview", "shell", False), ("bad", "shell", False), ("settings", "popup", False), ("settings", "shell", True)],
)
def test_final_wait_rechecks_screen_parameters_after_ui_navigation(
    conn: sqlite3.Connection, tab: str, mode: str, ok: bool
) -> None:
    rid, pid, ac, _ = _run(conn)
    route = "/units/:unitId"
    detail = research.Serving(tabs={"unitId": ("settings", "overview")})
    conn.execute(
        "INSERT INTO research VALUES(?,'serving',?,'[]','{}')",
        (research.scope("route:" + route), msgspec.json.encode(detail).decode()),
    )
    conn.execute("INSERT INTO screens VALUES(?,?,?,'',?)", (rid, AC1, AC1, json.dumps({"unitId": "settings"})))
    lid = _last_try(conn, rid)
    _step(conn, rid, lid, pid, "select", value="Fault", frame="/units")
    _step(conn, rid, lid, pid, value="Fault", frame="/units")
    _step(conn, rid, lid, pid, frame="/units/" + tab, mode=mode)
    with nullcontext() if ok else pytest.raises(ValueError, match=r"screen|record|parameters"):
        result = leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )
    if ok:
        assert not result.downgraded and not result.retried


@pytest.fixture
def declared_screens(conn: sqlite3.Connection, tmp_path: Path) -> dict[str, Any]:
    git(tmp_path, "init", "-q")
    (tmp_path / "App.tsx").write_text(
        "export const Badge = () => <p>Ready</p>;\n"
        "export const Orders = () => <Dialog open={show}>Details</Dialog>;\n"
        "export const App = () => <Routes>\n"
        '<Route path="/module/orders/:tabId" element={<Badge />} />\n'
        '<Route path="/orders" element={<Orders />} />\n'
        "</Routes>;\n"
        'export const tabs = ["overview","settings","Open","Color"];\n'
        'export const Flag=()=> <span data-testid="flag">{settings.Color && settings.Level ? "a" : "b"}</span>;\n'
        'export const More=()=> <Routes><Route path="/flag" element={<Flag/>}/></Routes>;'
    )
    commit(tmp_path, "screens")
    sync.sync(conn, [RepoConfig(id="web", root=".", role="frontend")], tmp_path)
    return {
        "ac": AC1,
        "kind": "route",
        "note": "/module/orders/:tabId",
        "sources": [["web", "App.tsx", 4], ["web", "App.tsx", 7]],
    }


def test_serving_restrictions_survive_other_tickets_and_separate_submissions(
    conn: sqlite3.Connection, declared_screens: dict[str, Any]
) -> None:
    from argus.store import route_values

    route = declared_screens
    criteria = {AC1: "show Ready"}
    for tab in ("overview", "settings"):
        detail = {"mode": "module", "mount": "/module", "tabs": {"tabId": [tab]}}
        mapper.save(conn, json.dumps([route | {"serving": detail}]), criteria, "DEMO-7")
    key = research.criterion("DEMO-7", AC1, criteria[AC1])
    assert len(research.screens(conn, key)) == 2
    mapper.save(conn, json.dumps([route]), criteria, "DEMO-8")
    for bad in ({"tabs": {"tab": ["overview"]}}, {"mode": "shell"}, {"mode": "popup", "entry": "Open"}):
        with pytest.raises(ValueError, match=r"Cite serving|Conflicting"):
            mapper.save(conn, json.dumps([route | {"serving": bad}]), criteria, "DEMO-9")
    pattern = route["note"]
    assert route_values.resolve(conn, pattern, {}, None, {"tabId": "settings"}) == ("/module/orders/settings", ())
    assert pages.page_for_path(conn, "/module/orders/settings") == pages.page_id(conn, pattern)
    assert route_values.direct(conn, "/module/orders/overview") and route_values.direct(conn, "/module/orders/settings")
    assert not route_values.direct(conn, "/module/module/orders/overview")
    assert not route_values.direct(conn, "/module/orders/other")
    rule = route | {"kind": "rule", "settings": ["Color"]}
    with pytest.raises(ValueError, match="rendering screen"):
        mapper.save(conn, json.dumps([rule]), criteria, "DEMO-7")
    assert not research.settings(conn, key)
    with pytest.raises(ValueError, match="setting"):
        mapper.save(conn, json.dumps([rule | {"settings": ["uncited"]}]), criteria, "DEMO-7")


def test_a_partial_setting_list_cannot_hide_a_cited_dependency(
    conn: sqlite3.Connection, declared_screens: dict[str, Any]
) -> None:
    rule = declared_screens | {"kind": "rule", "settings": ["Color"], "sources": [["web", "App.tsx", 8]]}
    mapper.save(conn, json.dumps([rule]), {AC1: FAULT}, "DEMO-7")
    assert research.settings(conn, research.criterion("DEMO-7", AC1, FAULT)) == {"Color", "Level"}


def test_a_required_tab_remains_required_when_also_listed_as_an_alternative(
    conn: sqlite3.Connection, declared_screens: dict[str, Any]
) -> None:
    detail = {"tabs": {"tabId": ["overview"]}}
    facts = [declared_screens | {"serving": detail | {"alternative": group}} for group in ("", "choice")]
    mapper.save(conn, json.dumps(facts), {AC1: FAULT}, "DEMO-7")
    assert research.screens(conn, research.criterion("DEMO-7", AC1, FAULT)) == [
        (declared_screens["note"], "", '{"tabId": "overview"}')
    ]


def test_ui_navigation_without_serving_metadata_still_requires_a_confirmed_parameter(
    conn: sqlite3.Connection, declared_screens: dict[str, Any]
) -> None:
    from argus.store import route_values

    route, path = declared_screens["note"], "/module/orders/overview"
    assert not route_values.on_screen(conn, route, "run", AC1, path, "shell")
    route_values.learn(conn, [path], "link", run_id="run")
    assert route_values.on_screen(conn, route, "run", AC1, path, "shell")


def test_no_declaration_only_or_partial_independence(
    conn: sqlite3.Connection, declared_screens: dict[str, Any]
) -> None:
    route = declared_screens
    criteria = {AC1: "show Ready"}
    key = research.criterion("DEMO-7", AC1, criteria[AC1])
    claim = route | {"kind": "independent", "note": "Fixed text"}
    with pytest.raises(ValueError, match="static renderer"):
        mapper.save(conn, json.dumps([claim]), criteria, "DEMO-7")
    claim["sources"] = [*route["sources"], ["web", "App.tsx", 1]]
    assert mapper.save(conn, json.dumps([route, claim, {"invalid": 1}]), criteria, "DEMO-7")
    assert any(k == "independent" for k, _, _ in research.facts(conn, key))
    assert not research.needs_live(conn, key)
    mapper.save(conn, json.dumps([claim]), criteria, "DEMO-7")
    assert not research.needs_live(conn, key)
    other = route | {"note": "/orders", "sources": [["web", "App.tsx", 5]]}
    mapper.save(conn, json.dumps([other]), criteria, "DEMO-7")
    assert research.needs_live(conn, key)


def test_overlay_needs_its_source_and_a_scoped_dialog(
    conn: sqlite3.Connection, declared_screens: dict[str, Any]
) -> None:
    from argus.store import route_values

    overlay = declared_screens | {
        "note": "/orders",
        "serving": {"mode": "overlay", "entry": "Open"},
        "sources": [["web", "App.tsx", 5], ["web", "App.tsx", 7]],
    }
    with pytest.raises(ValueError, match="overlay"):
        mapper.save(conn, json.dumps([overlay]), {AC1: FAULT})
    overlay["sources"].append(["web", "App.tsx", 2])
    forged = overlay | {"serving": overlay["serving"] | {"marker": "invented"}}
    with pytest.raises(ValueError, match="identity"):
        mapper.save(conn, json.dumps([forged]), {AC1: FAULT})
    mapper.save(conn, json.dumps([overlay]), {AC1: FAULT})
    assert not route_values.direct(conn, "/orders")
    assert not route_values.on_screen(conn, "/orders", "run", AC1, "/orders", "shell")
    assert not route_values.on_screen(conn, "/orders", "run", AC1, "/orders", "overlay")
    assert route_values.on_screen(conn, "/orders", "run", AC1, "/orders", "overlay:" + research.scope("Details"))


@pytest.mark.asyncio
async def test_redirect_is_only_credited_for_the_goto_that_landed_there(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus.integrations import session

    root = pages.ensure_page(conn, "/")
    dest = pages.ensure_page(conn, "/dashboard")
    page = Mock(url=BASE + "/", goto=AsyncMock())
    net = Net(Mock(), CFG)
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=True))
    lease = Lease("L", Mock(pages=[page]), net, Mock())
    browser = session.LeaseBrowser(lease, conn, BASE, None, None, "explorer", None)
    monkeypatch.setattr(session, "learn", AsyncMock())
    await browser.open(BASE + "/")
    page.url = BASE + "/dashboard"
    assert (await browser.collect())[1] == dest
    await browser.open(BASE + "/")
    assert (await browser.collect())[1] == root
    page.keyboard.press = AsyncMock()
    await browser.press("Enter")
    assert (await browser.collect())[1] == dest


def test_ticket_hint_survives_build_discovery_but_needs_current_confirmation(
    conn: sqlite3.Connection, declared_screens: dict[str, Any]
) -> None:
    from argus.store import route_values

    rid = _run(conn)[0]
    route = declared_screens["note"]
    path = "/module/orders/overview"
    route_values.learn_text(conn, path, BASE, detail="from ticket", run_id=rid)
    conn.execute("UPDATE runs SET build='one' WHERE run_id=?", (rid,))
    conn.execute("INSERT INTO investigation(run_id,agency) VALUES(?,'north')", (rid,))
    assert route not in route_values.learned(conn, run_id=rid)
    assert not route_values.learn(conn, ["/unrelated" + path], "visited", run_id=rid)
    assert not route_values.direct(conn, path, rid)
    route_values.learn(conn, [path], "api", run_id=rid)
    assert route_values.learned(conn, run_id=rid)[route][1] == "ticket"
    other = _run(conn)[0]
    conn.execute("UPDATE runs SET build='one' WHERE run_id=?", (other,))
    conn.execute("INSERT INTO investigation(run_id,agency) VALUES(?,'north')", (other,))
    assert route_values.learned(conn, run_id=other)[route][1] == "api"
    conn.execute("UPDATE investigation SET agency='south' WHERE run_id=?", (rid,))
    assert not route_values.direct(conn, path, rid)


def test_incomplete_or_unrelated_search_cannot_claim_no_match(conn: sqlite3.Connection) -> None:
    rid, pid, _, _ = _run(conn)
    lid = _claim(conn, rid)
    for op, value, source in [
        ("goto", "", "all pages"),
        ("wait", "No results", "/units | Fault"),
        ("select", "Fault", "/units | Fault"),
        ("wait", "1 of 5", "/units | Fault"),
        ("wait", "No results", "/units | Online"),
        ("select", "Online", "/units | Online"),
        ("wait", "No results", "/units | Online"),
    ]:
        _step(conn, rid, lid, pid, op, frame="/units", value=value)
        with pytest.raises(ValueError, match="--missing"):
            leases.record_page(conn, lid, outcome="done", resolutions={}, no_match=[AC1], searches={AC1: source})


def test_recording_reads_browser_steps_once(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn)
    lid = _claim(conn, rid)
    _step(conn, rid, lid, pid, "select", value="Fault", frame="/units")
    _step(conn, rid, lid, pid, value="Fault", frame="/units")
    _step(conn, rid, lid, pid)
    sql: list[str] = []
    conn.set_trace_callback(sql.append)
    try:
        leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )
    finally:
        conn.set_trace_callback(None)
    assert len([q for q in sql if "SELECT" in q.upper() and "browser.step" in q]) == 1


def test_route_resolution_has_a_bounded_query_count(conn: sqlite3.Connection, declared_screens: dict[str, Any]) -> None:
    from argus.store import route_values

    rid = _run(conn)[0]
    detail = {"tabs": {"tabId": ["overview"]}}
    mapper.save(conn, json.dumps([declared_screens | {"serving": detail}]), {AC1: FAULT})
    for i in range(200):
        route = f"/r{i}/:id"
        pid = pages.ensure_page(conn, route)
        conn.execute(
            "INSERT INTO code_nodes(node_id,repo_id,rel_path,kind,name,terms) "
            "VALUES(?,'web','App.tsx','route',?,'units')",
            (1000 + i, route),
        )
        conn.execute("INSERT INTO page_nodes VALUES(?,?)", (pid, 1000 + i))
        conn.execute("INSERT INTO route_values VALUES(?,'spec',?,'',1,'')", (route, f"/r{i}/7"))
    sql: list[str] = []
    conn.set_trace_callback(sql.append)
    try:
        assert route_values.resolve(conn, "/r99/:id", {}, rid)[1] == ("id",)
        assert pages.page_for_path(conn, "/r99/7")
    finally:
        conn.set_trace_callback(None)
    assert len(sql) < 20
    assert sum("FROM research WHERE kind='serving'" in query for query in sql) == 2


@BROWSER
async def test_chromium_scopes_proof_to_the_visible_record_and_detects_a_later_spa_change(
    conn: sqlite3.Connection, pool: Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus.integrations import session

    with serving("127.0.0.1") as server:
        ctx, net = await pool.context()
        try:
            net.cfg = netlayer.NetConfig(policy=GuardPolicy(version=1, staging_hosts=("127.0.0.1",)), api_origins=None)
            net.research = True
            page = await ctx.new_page()
            await page.goto(server.url("/picker"))
            await page.evaluate("history.replaceState({}, '', '/units/u7')")
            await page.set_content(
                '<main data-id="u7">u7 <b>green</b></main><aside data-itemid="u9">related u7 <b>red</b></aside>'
            )
            rid, pid, _, _ = _run(conn)
            lid = _claim(conn, rid)
            driver = session.LeaseBrowser(
                Lease(lid, ctx, net, Mock()), conn, server.origin, rid, None, "explorer", None
            )
            monkeypatch.setattr(
                session.LeaseBrowser, "resolve", AsyncMock(return_value=(page.locator("aside"), None, None))
            )
            await page.locator("aside").evaluate("""el => el.innerHTML = "related <span hidden>red</span>" """)
            driver.timeout_ms = 1200
            from argus.integrations import macros

            with pytest.raises(TimeoutError):
                await macros.wait_for_text(page, "green", 100, exact=True, section=True)
            with pytest.raises(session.SessionError):
                await driver.assertion("related red", "row", "")
            await page.locator("aside").evaluate("""el => el.innerHTML = "related u7 <b>red</b>" """)
            await driver.assertion("red", "row", "")
            assert driver.records == (research.scope("u9"),)
            assert research.scope("u7") not in driver.records
            browser = runtime.BrowserRuntime(
                Mock(), Mock(), conn, Mock(), Mock(), driver=Mock(spec=runtime.RuntimeDriver)
            )
            s = session.Session(driver, conn, Mock(), base_url=server.origin, run_id=rid, actor="explorer")
            browser.sessions[lid] = s
            await browser.command(lid, "wait", "red")
            assert browser.reached(lid, require_complete=True) == (pid, "/units/u7")
            await browser.recheck(lid)
            await page.locator("aside b").evaluate("el => el.textContent = 'green'")
            with pytest.raises(ValueError, match="evidence"):
                await browser.recheck(lid)
            await page.evaluate("history.replaceState({}, '', '/dashboard')")
            with pytest.raises(ValueError, match="evidence changed"):
                browser.reached(lid, require_complete=True)
        finally:
            await ctx.close()


@pytest.mark.asyncio
async def test_saved_checks_require_a_visible_result_in_the_right_frame_after_a_complete_read(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus.core.enums import MacroOp
    from argus.core.models import MacroStep, NavMacro, PageTask
    from argus.integrations import macros, page_check
    from argus.store import navigation

    rid, pid, _, _ = _run(conn)
    page = Mock(url=BASE + "/units/u7", goto=AsyncMock())
    page.frames = [page]
    page.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=1)
    page.get_by_text.return_value.filter.return_value.first.evaluate = AsyncMock(return_value=True)
    page.get_by_text.return_value.filter.return_value.first.inner_text = AsyncMock(return_value="red")
    net = Net(Mock(), CFG)
    net.research = True
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=True))
    lease = Lease("L", Mock(pages=[page]), net, Mock())
    task = PageTask(rid, pid, "/units/:unitId", None)
    driver = page_check.LeasePage(conn, lease, page, Mock(), task, base_url=BASE, look_key="demo")
    goto = MacroStep(op=MacroOp.GOTO, target="/units/u7")
    wait = MacroStep(op=MacroOp.WAIT, value="red")
    macro = NavMacro("ac:DEMO-7:ref:h", pid, (goto, wait), assert_text="red")
    navigation.save_macro(conn, macro, source_run=rid)
    assert (await driver.replay(macro, settle=False))[0]
    assert (await driver.replay(macro, settle=True))[0]
    page.get_by_text.assert_called_with("red", exact=True)
    scoped = msgspec.structs.replace(macro, steps=(goto, msgspec.structs.replace(wait, target="old-ref")))
    assert not (await driver.replay(scoped, settle=False))[0]
    page.frames = [Mock(url=BASE + "/dashboard")]
    assert not (
        await macros.replay(conn, lease, macro, base_url=BASE, landed=AsyncMock(return_value=True), timeout_ms=1)
    ).ok
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=False))
    assert not (await driver.replay(macro, settle=False))[0]
    monkeypatch.setattr(reach, "checked_missing", AsyncMock(return_value=""))
    await driver.open(page.url)
    assert net.incomplete


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "message", "path", "expected"),
    [
        ("UnitDetail", "invalid field", "/units/u7", True),
        ("UnitDetail", "different error", "/units/u7", None),
        ("Other", "invalid field", "/units/u7", None),
        ("UnitDetail", "permission denied", "/units/u7", None),
        ("UnitDetail", "invalid field", "/units/u9", None),
    ],
)
async def test_only_the_recorded_response_error_can_reproduce_the_bug(
    conn: sqlite3.Connection,
    operation: str,
    message: str,
    path: str,
    expected: bool | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus.core.enums import MacroOp, SignalKind
    from argus.core.models import MacroStep, MonitorHit, ReproPlan
    from argus.integrations import page_check

    rid, pid, _, _ = _run(conn)
    page = Mock(url=BASE + "/units/u7", goto=AsyncMock())
    net = Net(Mock(), CFG)
    net.research = True
    monkeypatch.setattr(net, "idle", AsyncMock(return_value=True))
    raw = json.dumps({"data": None, "errors": [{"message": message}]}).encode()
    net.lookup.observe("POST", BASE + "/graphql", None, 200, raw, {})
    plan = ReproPlan(
        rid,
        "bug",
        None,
        pid,
        (MacroStep(op=MacroOp.GOTO, target="/units/u7"),),
        match_keys=("UnitDetail",),
        graphql="200 POST /graphql UnitDetail: invalid field",
        path="/units/u7",
    )
    hit = MonitorHit(
        SignalKind.GRAPHQL_ERROR, "200 POST /graphql " + operation + ": " + message, message, BASE + path, 1
    )
    adapter = page_check.LeaseRepro(
        conn, Lease("L", Mock(pages=[page]), net, Mock()), Mock(collect=AsyncMock(return_value=[hit])), BASE, plan
    )
    assert (await page_check.reproduce(adapter, plan))[0] is expected
    assert net.incomplete


def test_unrelated_graphql_argument_cannot_prove_agency() -> None:
    from argus.integrations.lookup import operation

    doc = {"query": "query Me($agencyId:ID!){me(other:$agencyId){id}}"}
    assert operation(doc, frozenset(), field="agencyId") is None


def test_static_result_must_be_rendered(conn: sqlite3.Connection, declared_screens: dict[str, Any]) -> None:
    route = declared_screens
    claim = route | {"kind": "independent", "sources": [*route["sources"], ["web", "App.tsx", 1]]}
    with pytest.raises(ValueError, match="static renderer"):
        mapper.save(conn, json.dumps([claim]), {AC1: "show ReadySoon"}, "DEMO-7")


def test_ticket_does_not_support_arbitrary_text(conn: sqlite3.Connection) -> None:
    rid, pid, ac, _ = _run(conn)
    lid = _last_try(conn, rid)
    _step(conn, rid, lid, pid, value="green")
    with pytest.raises(ValueError, match="ticket"):
        leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="chip",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "green"},
        )


@pytest.mark.parametrize("records", [[], [research.scope("other")]])
def test_wrong_record_setting_cannot_prove_result(conn: sqlite3.Connection, records: list[str]) -> None:
    rid, pid, ac, _ = _run(conn)
    key = research.scope(research.criterion("DEMO-7", AC1, FAULT))
    conn.execute(
        "INSERT INTO research VALUES(?,'rule','color','[]',?)",
        (key, json.dumps({"settings": ["Color"], "record_settings": ["Color"]})),
    )
    lid = _last_try(conn, rid)
    _step(conn, rid, lid, pid, value="Color: On", records=records)
    _step(conn, rid, lid, pid)
    with pytest.raises(ValueError, match="setting"):
        leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="chip",
            data={AC1: ("u-fault-7", "/units | Fault")},
            rule="Color=On",
            expected="red",
            assertions={AC1: "red"},
        )


def test_failure_without_observation(conn: sqlite3.Connection) -> None:
    rid, _, ac, _ = _run(conn)
    lid = _last_try(conn, rid)
    with pytest.raises(ValueError, match="missing evidence"):
        leases.record_page(conn, lid, outcome="done", resolutions={ac: (OB.FAILED, "bug", None)})


def test_incomplete_pagination(conn: sqlite3.Connection) -> None:
    rid, pid, _, _ = _run(conn)
    lid = _claim(conn, rid)
    for op, value in [("select", "Fault"), ("wait", "1 of 5"), ("wait", "No results")]:
        _step(conn, rid, lid, pid, op, value=value, frame="/units")
    with pytest.raises(ValueError, match="--missing"):
        leases.record_page(conn, lid, outcome="done", resolutions={}, no_match=[AC1], searches={AC1: "/units | Fault"})


def test_partial_tab_literal(conn: sqlite3.Connection, declared_screens: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Cite serving"):
        mapper.save(conn, json.dumps([declared_screens | {"serving": {"tabs": {"tabId": ["view"]}}}]), {AC1: FAULT})


def test_ambiguous_owner(conn: sqlite3.Connection) -> None:
    pages.ensure_page(conn, "/orders/:order")
    pages.ensure_page(conn, "/orders/:id")
    assert pages.page_for_path(conn, "/orders/7") is None


def test_tab_pairs_remain_together(conn: sqlite3.Connection) -> None:
    from argus.store import route_values

    route = "/orders/:type/:view"
    pages.ensure_page(conn, route)
    for kind, tab in [("archived", "summary"), ("current", "edit")]:
        detail = research.Serving(tabs={"type": (kind,), "view": (tab,)})
        conn.execute(
            "INSERT INTO research VALUES(?,'serving',?,'[]','{}')",
            (research.scope("route:" + route), msgspec.json.encode(detail).decode()),
        )
    assert route_values.on_screen(conn, route, "r", "ac", "/orders/current/edit", "shell")
    assert not route_values.on_screen(conn, route, "r", "ac", "/orders/archived/edit", "shell")


def test_wrong_path_without_serving(conn: sqlite3.Connection) -> None:
    from argus.store import route_values

    pages.ensure_page(conn, "/orders")
    pages.ensure_page(conn, "/units")
    assert not route_values.on_screen(conn, "/orders", "r", "ac", "/units", "shell")


def test_ticket_result_excludes_precondition() -> None:
    from argus.core.models import ticket_result

    goal = "a unit with status Fault shows a red chip"
    assert not ticket_result(goal, "Fault")
    assert ticket_result(goal, "red chip")


def test_agency_query_requires_contiguous_citation(conn: sqlite3.Connection, tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    (tmp_path / "Store.ts").write_text(
        'localStorage.getItem("agency"); localStorage.setItem("agency", id); fetch("/graphql")\n'
        "const query = `query Current($agencyId: ID!) {\n"
        "  viewer(agencyId: $agencyId) { id } }`\n"
        "other(agencyId: $agencyId)\n"
    )
    commit(tmp_path, "store")
    sync.sync(conn, [RepoConfig(id="web", role="frontend", root=".")], tmp_path)
    agency = {
        "key": "agency",
        "storage": ["localStorage"],
        "field": "agencyId",
        "path": "/graphql",
        "operation": "Current",
    }

    def save(line: int, root: str) -> None:
        fact = {
            "kind": "tenant",
            "note": "active agency",
            "agency": agency | {"root": root},
            "sources": [["web", "Store.ts", n] for n in (1, 2, line)],
        }
        mapper.save(conn, json.dumps([fact]), {})

    with pytest.raises(ValueError, match="root field"):
        save(4, "")
    with pytest.raises(ValueError, match="root field"):
        save(3, "other")
    save(3, "")
    stored = research.agency(conn)
    assert stored and stored.root == "viewer"


def test_search_cursors_are_independent_and_never_clear_errors() -> None:
    net = Net(Mock(), CFG)
    assert netlayer.read_only(CFG, "GET", BASE + "/search?query=New+York", None)
    assert not netlayer.read_only(CFG, "GET", BASE + "/search?query=mutation%20M%7Bsave%7D", None)

    def observe(term: str, cursor: str | None, more: bool) -> None:
        body = {
            "query": "query List { rows { pageInfo { hasNextPage endCursor } } }",
            "variables": {"filter": term, "after": cursor},
        }
        data = {"data": {"rows": {"pageInfo": {"hasNextPage": more, "endCursor": "next"}}}}
        net.lookup.observe("POST", BASE + "/graphql", json.dumps(body).encode(), 200, json.dumps(data).encode(), {})

    observe("one", None, True)
    observe("two", None, True)
    observe("one", "next", False)
    assert net.incomplete
    observe("two", "next", False)
    assert not net.incomplete
    observe("other", "skipped", False)
    observe("other", None, False)
    assert net.incomplete


def test_wrong_response_agency_invalidates_request_proof() -> None:
    state = Net(Mock(), CFG).lookup
    state.agency = research.Agency(key="agency", storage=("localStorage",), path="/current", field="agencyId")
    state.expected = "north"
    for reply in ("north", "south"):
        state.observe("GET", BASE + "/current?agencyId=north", None, 200, json.dumps({"agencyId": reply}).encode(), {})
        assert state.proven == (reply == "north")


@BROWSER
async def test_rendered_panel_and_enclosing_record(pool: Pool) -> None:
    from argus.integrations import macros

    ctx, _ = await pool.context()
    try:
        page = await ctx.new_page()
        await page.set_content("""<span style="opacity:0">Ready</span>
        <button aria-controls="live" aria-expanded="true">Open</button>
        <div id="live" data-id="u1"><a href="/units/u1">Ready</a></div>""")
        _, target = await macros.wait_for_text(page, "Ready", 500, exact=True, section=True)
        assert "u1" in (await target.evaluate(macros.RENDERED))[1]
        await page.locator("button").evaluate("el=>el.setAttribute('aria-expanded','false')")
        with pytest.raises(TimeoutError):
            await macros.wait_for_text(page, "Ready", 50, exact=True, section=True)
        await page.locator("#live").evaluate("el=>el.style.color='transparent'")
        await page.locator("a").evaluate("el=>el.style.color='transparent'")
        with pytest.raises(TimeoutError):
            await macros.wait_for_text(page, "Ready", 50, exact=True)
    finally:
        await ctx.close()


@pytest.mark.parametrize(
    "expression",
    [
        "settings.enabled && device.enabled",
        "{Fault:'red',Fault:'green'}[device.status]",
        "!" * 18 + "device.enabled",
        "device.count > 0",
    ],
)
def test_ambiguous_or_unsupported_renderers_cannot_predict(expression: str) -> None:
    from argus.codemap.outcomes import rendered

    source = 'export const Badge = () => <span id="badge">{' + expression + "}</span>"
    assert not rendered(source.encode(), "Badge.tsx", {1}, 1, "Badge", "badge")


@pytest.mark.parametrize(
    "expression",
    [
        "device.settings.enabled && device.status === 'Fault' ? 'red' : 'grey'",
        "!(!(device.settings.enabled === true) || device.status !== 'Fault') ? 'red' : 'grey'",
        "(device.status === 'Fault' && device.settings.enabled) ? 'red' : 'grey'",
        "device.settings.enabled ? {Fault:'red',Ok:'green'}[device.status] : 'grey'",
    ],
)
def test_rule_predicts_result_and_expires_without_sync(
    conn: sqlite3.Connection, tmp_path: Path, expression: str
) -> None:
    from argus.engine import obligations
    from argus.store import coverage

    git(tmp_path, "init", "-q")
    src = tmp_path / "App.tsx"
    src.write_text(
        'export const Badge = ({device}) => <span data-testid="badge">{' + expression + "}</span>;\n"
        'export const App = () => <Routes><Route path="/units/:unitId" element={<Badge/>}/></Routes>;\n'
        "// device.settings.enabled\n"
    )
    commit(tmp_path, "renderer")
    sync.sync(conn, [RepoConfig(id="web", root=".", role="frontend")], tmp_path)
    key = research.criterion("DEMO-7", AC1, FAULT)
    route = "/units/:unitId"
    rule = {
        "kind": "rule",
        "ac": AC1,
        "note": "Badge outcome",
        "screen": route,
        "field": "badge",
        "sources": [["web", "App.tsx", 1]],
    }
    for line in (2, 3):
        with pytest.raises(ValueError):
            mapper.save(conn, json.dumps([rule | {"sources": [["web", "App.tsx", line]]}]), {AC1: FAULT}, "DEMO-7")
    mapper.save(
        conn,
        json.dumps([rule, {"kind": "route", "ac": AC1, "note": route, "sources": [["web", "App.tsx", 2]]}]),
        {AC1: FAULT},
        "DEMO-7",
    )
    fields = [research.scope("badge")]
    claims = "enabled=true | status=Fault"
    assert research.settings(conn, key, per_record=True) == {"enabled", "status"}
    assert research.prediction(conn, key, route, claims, "grey", fields)
    assert research.prediction(conn, key, route, claims, "red", [])
    assert not research.prediction(conn, key, route, claims, "red", fields)
    assert research.prediction(conn, key, route, "enabled=unknown | status=Fault", "red", fields)
    rid, pid, ac, _ = _run(conn)
    lease = _claim(conn, rid)
    from argus.store import route_values

    route_values.learn(conn, ["/units/u-fault-7"], "link", run_id=rid)
    _step(conn, rid, lease, pid, "select", value="Fault", frame="/units")
    _step(conn, rid, lease, pid, value="Fault", frame="/units")
    for value in ("enabled: true", "status: Fault"):
        _step(conn, rid, lease, pid, value=value, fields=[research.scope(value.split(":")[0])])
    _step(conn, rid, lease, pid, fields=fields)

    def record() -> leases.Recorded:
        return leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="badge",
            data={AC1: ("u-fault-7", "/units | Fault")},
            rule=claims,
            expected="red",
            assertions={AC1: "red"},
        )

    original = src.read_text()
    src.write_text(original.replace("red", "green"))
    with pytest.raises(ValueError, match="source changed"):
        record()
    assert next(o.status for o in coverage.for_run(conn, rid) if o.ref == AC1) == OB.OPEN
    src.write_text(original)
    rec = record()
    assert not rec.downgraded and not rec.retried
    src.write_text(src.read_text().replace("red", "green"))
    obligations.invalidate_changed(conn, rid)
    assert next(o.status for o in coverage.for_run(conn, rid) if o.ref == AC1) == OB.UNVERIFIED


def test_negation_and_incomplete_ticket_outcomes() -> None:
    from argus.core.models import ticket_result

    assert not ticket_result("does not show Ready", "Ready")
    assert not ticket_result("shows Ready for pickup", "Ready")
    assert ticket_result("shows Ready for pickup", "Ready for pickup")


def test_query_selector_is_cited_and_filtered(conn: sqlite3.Connection, tmp_path: Path) -> None:
    from argus.store import route_values

    git(tmp_path, "init", "-q")
    (tmp_path / "App.tsx").write_text(
        'export const Board = () => <div>{searchParams.get("tab") === "active" ? "A" : "B"}</div>;\n'
        'export const App = () => <Routes><Route path="/board" element={<Board/>}/></Routes>;\n'
    )
    commit(tmp_path, "query")
    sync.sync(conn, [RepoConfig(id="web", root=".", role="frontend")], tmp_path)
    fact = {
        "ac": AC1,
        "kind": "route",
        "note": "/board",
        "sources": [["web", "App.tsx", 1], ["web", "App.tsx", 2]],
        "serving": {"tabs": {"?tab": ["active"]}},
    }
    mapper.save(conn, json.dumps([fact]), {AC1: FAULT})
    with pytest.raises(ValueError):
        mapper.save(conn, json.dumps([fact | {"serving": {"tabs": {"?tab": ["B"]}}}]), {AC1: FAULT})
    path = "/board?tab=active"
    assert pages.target_path(conn, path + "&other=omit") == path
    assert route_values.resolve(conn, "/board", {}, None, {"?tab": "active"}) == (path, ())
    assert route_values.on_screen(conn, "/board", "r", "ref", path, "shell")
    assert not route_values.on_screen(conn, "/board", "r", "ref", path + "&tab=other", "shell")
    assert not route_values.on_screen(conn, "/board", "r", "ref", "/board", "shell")


def test_two_owners_block_a_broader_match(conn: sqlite3.Connection, tmp_path: Path) -> None:
    from argus.store import route_values

    git(tmp_path, "init", "-q")
    (tmp_path / "App.tsx").write_text(
        "export const A=()=> <div>A</div>;\nexport const B=()=> <div>B</div>;\n"
        'export const App=()=> <Routes><Route path="/orders/view" element={<A/>}/>'
        '<Route path="/orders/view" element={<B/>}/><Route path="/orders/:id" element={<A/>}/></Routes>;'
    )
    commit(tmp_path, "ambiguous")
    sync.sync(conn, [RepoConfig(id="web", root=".", role="frontend")], tmp_path)
    assert pages.page_id(conn, "/orders/view")
    assert not pages.resolve_page(conn, "/orders/view")
    assert not route_values.direct(conn, "/orders/view")
    assert not route_values.learn(conn, ["/orders/view"], "visited")


@pytest.mark.asyncio
async def test_replacement_keeps_lock_until_the_lease_is_dead(conn: sqlite3.Connection) -> None:
    driver = Mock(spec=runtime.RuntimeDriver)
    browser = runtime.BrowserRuntime(Mock(), Mock(), conn, Mock(), Mock(), driver=driver)
    lock = browser.record_lock("old")
    async with lock:
        await browser.drop("old")
        assert browser.record_lock("old") is lock
        assert await browser.drop_dead(1) == ["old"]
        assert browser.record_lock("old") is lock
    await browser.drop_dead(2)
    assert browser.record_lock("old") is not lock


def test_simultaneous_conflicting_screen_facts(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Barrier

    from argus.store import db

    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q")
    (src / "App.tsx").write_text(
        "export const View=()=> <b>Open</b>;\n"
        'export const App=()=> <Routes><Route path="/view" element={<View/>}/></Routes>;'
    )
    commit(src, "first")
    store = tmp_path / "store.db"
    with closing(db.connect(store)) as conn:
        sync.sync(conn, [RepoConfig(id="web", root=".", role="frontend")], src)
    ready = Barrier(2)

    def submit(mode: str) -> bool:
        fact = {
            "ac": AC1,
            "kind": "route",
            "note": "/view",
            "sources": [["web", "App.tsx", 1], ["web", "App.tsx", 2]],
            "serving": {"mode": mode, "entry": "Open"},
        }
        with closing(db.connect(store)) as writer:
            ready.wait(timeout=5)
            try:
                mapper.save(writer, json.dumps([fact]), {AC1: FAULT})
            except ValueError as exc:
                assert "Conflicting" in str(exc)
                return False
        return True

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(submit, ["popup", "frame"])) == [False, True]


@BROWSER
async def test_exact_ticket_result_from_a_fresh_browser_can_pass(conn: sqlite3.Connection, pool: Pool) -> None:
    from argus.integrations import session
    from argus.store import coverage

    with serving("127.0.0.1") as server:
        ctx, net = await pool.context()
        try:
            net.cfg = netlayer.NetConfig(policy=GuardPolicy(version=1, staging_hosts=("127.0.0.1",)), api_origins=None)
            net.research = True
            page = await ctx.new_page()
            await page.goto(server.url("/picker"))
            await page.evaluate("history.replaceState({}, '', '/units/u7')")
            await page.set_content("<main><h1>Ready</h1></main>")
            rid, _, ac, page_check = _run(conn, ac_text="Screen shows Ready")
            static_result(conn, "Screen shows Ready", "/units/:unitId", "Ready")
            lid = _claim(conn, rid)
            driver = session.LeaseBrowser(
                Lease(lid, ctx, net, Mock()), conn, server.origin, rid, None, "explorer", None
            )
            browser = runtime.BrowserRuntime(
                Mock(), Mock(), conn, Mock(), Mock(), driver=Mock(spec=runtime.RuntimeDriver)
            )
            browser.sessions[lid] = session.Session(
                driver, conn, Mock(), base_url=server.origin, run_id=rid, actor="explorer"
            )
            await browser.command(lid, "wait", "Ready")
            await browser.recheck(lid)
            rec = leases.record_page(
                conn,
                lid,
                outcome="done",
                resolutions={ac: (OB.VERIFIED, None, None)},
                checked="Ready",
                assertions={AC1: "Ready"},
                no_preconditions=[AC1],
                reached=browser.reached(lid, require_complete=True),
            )
            assert not rec.downgraded and rec.ac_macros
            assert next(o.status for o in coverage.for_run(conn, rid) if o.ref == AC1) == OB.VERIFIED

            net.research = False
            lid = _claim(conn, rid)
            browser.sessions[lid] = session.Session(
                session.LeaseBrowser(Lease(lid, ctx, net, Mock()), conn, server.origin, rid, None, "explorer", None),
                conn,
                Mock(),
                base_url=server.origin,
                run_id=rid,
                actor="explorer",
            )
            scope = snapshot_ref(await browser.command(lid, "snapshot"), 'heading "Ready"')
            await browser.command(lid, "wait", "Ready", scope=scope)
            await browser.recheck(lid)
            rec = leases.record_page(
                conn,
                lid,
                outcome="done",
                resolutions={page_check: (OB.VERIFIED, None, None)},
                checked="main heading",
                expected="Ready",
                reached=browser.reached(lid, require_complete=True),
            )
            assert not rec.retried and not rec.downgraded
            assert {o.status for o in coverage.for_run(conn, rid)} == {OB.VERIFIED}
        finally:
            await ctx.close()


def test_live_observation_is_bound_to_route_entity_and_parent(conn: sqlite3.Connection) -> None:
    from argus.integrations.lookup import Lookup, _record_ids
    from argus.store import route_values

    route = "/org/:orgId/units/:unitId"
    pages.ensure_page(conn, route)
    detail = research.Serving(entities={"orgId": "organization", "unitId": "unit"})
    conn.execute(
        "INSERT INTO research VALUES(?,'serving',?,'[]','{}')",
        (research.scope("route:" + route), msgspec.json.encode(detail).decode()),
    )
    lookup = Lookup()
    required = route_values.live_keys(conn, "/org/42/units/u7")
    for name, org, ok in [("Unit", "42", True), ("Other", "42", False), ("Unit", "14", False)]:
        lookup.streams[Mock()] = {"key": _record_ids({"id": "u7", "__typename": name, "orgId": org})}
        assert bool(lookup.live((research.scope("u7"),), required=required)) == ok
        lookup.streams.clear()


@pytest.mark.parametrize("kind", ["units", "orders"])
def test_filter_response_matches_the_observed_record(conn: sqlite3.Connection, kind: str) -> None:
    from argus.integrations.lookup import Lookup

    lookup = Lookup()
    lookup.observed(kind, "u-fault-7", {"status": "Fault"})
    rid, pid, ac, _ = _run(conn)
    lease = _last_try(conn, rid)
    _step(conn, rid, lease, pid, "select", value="Fault", frame="/units")
    _step(conn, rid, lease, pid, traits=list(lookup.traits[research.scope("u-fault-7")][kind]))
    with nullcontext() if kind == "units" else pytest.raises(ValueError, match="filter"):
        rec = leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions={ac: (OB.VERIFIED, None, None)},
            checked="chip",
            data={AC1: ("u-fault-7", "/units | Fault")},
            assertions={AC1: "red"},
        )
    if kind == "units":
        assert not rec.downgraded and not rec.retried
