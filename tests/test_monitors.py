"""Passive monitors (spec section 8.6) against the twin: the zone reports' hydration warning becomes a `hydration`
signal and not also a console error, its NaN badge is found by scanning the module iframe, a forbidden mutation
is a GraphQL error, a 2xx GraphQL answer that breaks the contract is schema drift, deny-list aborts are not
request failures, and every hit is deduplicated, carries recorder evidence and has a signals row. An IGNORED
signal and a baseline finding only refresh their row: no hit, no evidence."""

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Request, Route

import test_audits
from argus.core.config import GuardPolicy
from argus.core.enums import SignalKind
from argus.core.models import MonitorHit
from argus.integrations import audits, monitors, netlayer
from argus.integrations.audits import Finding
from argus.integrations.browser_pool import Lease
from argus.integrations.monitors import Monitor, attach, normalize_message
from argus.integrations.netlayer import Block, Net
from argus.store import db, route_values, signals
from argus.store.cas import CAS
from argus.store.pages import ensure_page, page_for_path
from synthetic_twin.app.server import LIVE_UNIT, Twin
from twin_browser import BROWSER, DENY_ROUTE, TwinStore, app_url, config_tool_frame, main_frame

UNITS, ZONE_REPORTS, TRANSFER = "/devices/units", "/zone-reports", "/config-tool/transfer"
UNIT_PAGE = "/devices/units/:unitId/:tabId"

# ---------------------------------------------------------------- without a browser


def test_messages_are_normalized_for_dedupe() -> None:
    a = normalize_message('Warning: Server: "0" Client: "4" at http://app.example.com/items/42?x=1')
    b = normalize_message('Warning: Server: "1" Client: "17" at http://app.example.com/items/7?x=2')
    assert a == b and "/items/:id" in a and "42" not in a
    assert normalize_message("token=abcdefgh1234 failed\n  twice") == "token=[masked] failed twice"


def test_ids_in_messages_are_reduced_like_route_ids() -> None:
    uuid = "Item 3f2b8c1e-9a4d-4e7f-b2c6-0d1e2f3a4b5c not found"
    assert normalize_message(uuid) == normalize_message(uuid.replace("3f2b8c1e", "aaaabbbb")) == "Item # not found"
    hexes = [normalize_message(f"order {h} failed") for h in ("deadbeefcafe0123", "0123456789abcdefabcd")]
    assert hexes == ["order # failed"] * 2
    assert normalize_message("decaf coffee") == "decaf coffee"  # a short hex-looking word stays


def test_hydration_messages_are_told_apart_from_other_console_errors() -> None:
    assert monitors.console_kind("Warning: Text content did not match. Server: x Client: y") == SignalKind.HYDRATION
    assert monitors.console_kind("Hydration failed because the initial UI does not match") == SignalKind.HYDRATION
    assert monitors.console_kind("TypeError: cannot read properties of undefined") == SignalKind.CONSOLE_ERROR


# ---------------------------------------------------------------- in the browser


async def _settle(net: Net) -> None:
    assert await net.idle(quiet_ms=300, timeout_ms=10_000), "the page never went quiet"


def _monitor(lease: Lease, store: TwinStore, slow_ms: int = monitors.SLOW_MS) -> monitors.LeaseMonitor:
    return attach(lease, store.conn, store.cas, run_id=store.run_id, build="a", slow_ms=slow_ms)


def _signals(store: TwinStore, route: str) -> dict[tuple[str, str], str]:
    rows = store.conn.execute(
        "SELECT s.kind, s.sig_key, s.sample FROM signals s JOIN pages p USING (page_id) WHERE p.route_pattern = ?",
        (route,),
    )
    return {(r["kind"], r["sig_key"]): r["sample"] for r in rows}


def _of(
    hits: list[MonitorHit], kind: SignalKind, pred: Callable[[MonitorHit], bool] = lambda h: True
) -> list[MonitorHit]:
    return [h for h in hits if h.kind == kind and pred(h)]


async def _open_zone_reports(page: Page, twin: Twin, net: Net) -> None:
    await page.goto(app_url(twin, ZONE_REPORTS))
    await main_frame(page).get_by_test_id("ZoneReports-drift-badge").filter(has_text="NaN").wait_for()
    await _settle(net)


async def _open_units(page: Page, twin: Twin) -> None:
    await page.goto(app_url(twin, UNITS))
    await main_frame(page).get_by_test_id("UnitsGrid-name-link").first.wait_for()


@BROWSER
async def test_the_zone_reports_yield_hydration_and_a_nan_found_in_the_module_iframe(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await _open_zone_reports(page, twin, admin.network)
    await mon.settle()
    hits = mon.drain()
    hydration = _of(hits, SignalKind.HYDRATION)
    assert len(hydration) == 1 and "did not match" in hydration[0].message
    assert not _of(hits, SignalKind.CONSOLE_ERROR, lambda h: "did not match" in h.message)
    assert hydration[0].evidence_cas, "a hit flushes the recorder"
    ring = json.loads(twin_store.cas.get(hydration[0].evidence_cas[0]))
    assert any(e["kind"] == "console" and "did not match" in e["text"] for e in ring["entries"])
    assert mon.drain() == []  # only what is new since the last drain

    scanned = await mon.scan(page)
    nan = _of(scanned, SignalKind.BAD_TEXT, lambda h: "NaN" in h.sig_key)
    assert len(nan) == 1 and nan[0].frame_url == twin.origin("main") + ZONE_REPORTS
    assert "#drift-badge" in nan[0].sig_key and nan[0].url.endswith(ZONE_REPORTS)
    assert mon.drain() == scanned
    assert await mon.scan(page) == [] and mon.drain() == []  # the same hit again is deduplicated

    rows = _signals(twin_store, ZONE_REPORTS)
    assert ("hydration", hydration[0].sig_key) in rows and ("bad_text", nan[0].sig_key) in rows
    assert not [k for k in rows if k[0] == "console_error" and "did not match" in (rows[k] or "")]


@BROWSER
async def test_a_forbidden_mutation_is_a_graphql_error_with_its_status(
    readonly: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    """readonly's settings form keeps Edit disabled, so the module frame sends the mutation the form would."""
    mon = _monitor(readonly, twin_store)
    page = await readonly.page()
    await page.goto(app_url(twin, f"/devices/units/{LIVE_UNIT}/settings"))
    await main_frame(page).get_by_test_id("UnitSettings-edit-button").wait_for()
    frame = next(f for f in page.frames if f.url.startswith(twin.origin("main")))
    saved = await frame.evaluate(
        """async (unitId) => {
             const query = 'mutation UpdateUnitSettings($input: UnitSettingsInput!)'
               + ' { updateUnitSettings(input: $input) { id } }';
             const body = JSON.stringify({operationName: 'UpdateUnitSettings', query,
                                          variables: {input: {unitId, airflowLimit: 150}}});
             const r = await fetch('/graphql', {method: 'POST', headers: {'content-type': 'application/json'}, body});
             return [r.status, await r.text()];
           }""",
        LIVE_UNIT,
    )
    assert saved[0] == 403 and "forbidden" in saved[1], saved
    await _settle(readonly.network)
    await mon.settle()
    hits = mon.drain()
    gql = _of(hits, SignalKind.GRAPHQL_ERROR)
    assert len(gql) == 1 and "UpdateUnitSettings" in gql[0].sig_key and "403" in gql[0].sig_key
    assert "forbidden" in gql[0].message
    assert not _of(hits, SignalKind.HTTP_ERROR)  # one hit per failing call
    assert ("graphql_error", gql[0].sig_key) in _signals(twin_store, UNIT_PAGE)


@BROWSER
async def test_failures_and_errors_are_caught_but_deny_list_aborts_are_not(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await _open_units(page, twin)
    await _settle(admin.network)
    await mon.settle()
    mon.drain()
    denied = app_url(twin, DENY_ROUTE.replace("*", "reset"))
    missing = app_url(twin, "/api/nope/7")
    flaky = app_url(twin, "/flaky")
    await page.route(flaky, lambda route: route.abort("connectionrefused"))  # a failure argus did not cause
    await page.evaluate(
        """async ([denied, missing, flaky]) => {
             await fetch(denied).catch(() => null);
             await fetch(missing).then((r) => r.text()).catch(() => null);
             await fetch(flaky).catch(() => null);
             console.error('boom 1'); console.error('boom 2');
             setTimeout(() => { throw new TypeError('kaput 3'); }, 0);
             Promise.reject(new RangeError('rejected 4'));
             await new Promise(r => setTimeout(r, 100));
           }""",
        [denied, missing, flaky],
    )
    await _settle(admin.network)
    await mon.settle()
    hits = mon.drain()
    assert admin.network.blocks, "the deny route was aborted by the network layer"
    assert not [h for h in hits if "danger" in h.sig_key or "BLOCKED" in h.message]
    http = _of(hits, SignalKind.HTTP_ERROR)
    assert sorted(h.sig_key for h in http) == [
        "404 GET /api/nope/:id",
        "failed GET /flaky net::ERR_CONNECTION_REFUSED",
    ]
    assert len(_of(hits, SignalKind.CONSOLE_ERROR, lambda h: "boom" in h.message)) == 1  # numbers stripped
    errors = sorted(h.sig_key.split(" @ ")[0] for h in _of(hits, SignalKind.JS_ERROR))
    assert errors == ["RangeError: rejected #", "TypeError: kaput #"]
    assert {k for k, _ in _signals(twin_store, UNITS)} >= {"http_error", "console_error", "js_error"}


@BROWSER
async def test_scan_finds_bad_text_keys_and_broken_images_in_every_frame(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await page.goto(app_url(twin, TRANSFER))
    await config_tool_frame(page).get_by_test_id("ConfigTransfer-row").first.wait_for()
    await _settle(admin.network)
    module = next(f for f in page.frames if f.url.startswith(twin.origin("config_tool")))
    await module.evaluate(
        """() => document.body.insertAdjacentHTML('beforeend',
             '<p id="u">Due undefined</p><p id="o">[object Object]</p><p id="k">configTool.list.empty_title</p>' +
             '<p>see app.staging.example.com</p><p hidden>NaN</p><code>a.b.c</code>' +
             '<img id="img" alt="avatar" src="/no-such-image.png">')"""
    )
    await module.locator("#img").evaluate("img => img.complete || new Promise(r => img.onerror = r)")
    hits = await mon.scan(page)
    keys = sorted(h.sig_key.split(" ")[0] for h in hits)
    assert keys == ["broken-image", "i18n-key", "object-object", "undefined"]
    assert all(h.frame_url.startswith(twin.origin("config_tool")) for h in hits)
    assert {h.kind for h in hits} == {SignalKind.BAD_TEXT, SignalKind.BROKEN_IMAGE}


@BROWSER
async def test_slow_calls_use_the_threshold(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    mon = _monitor(admin, twin_store, slow_ms=0)
    page = await admin.page()
    await _open_units(page, twin)
    await _settle(admin.network)
    await mon.settle()
    slow = sorted(h.sig_key for h in _of(mon.drain(), SignalKind.SLOW_CALL))
    assert slow == [  # each call the shell and the module make, once: a call made again deduplicates
        "GET /api/token",
        "GET /me",
        "POST /graphql ActiveBanners",
        "POST /graphql Me",
        "POST /graphql Organizations",
        "POST /graphql SharedViews",
        "POST /graphql Units",
    ]
    default = _monitor(admin, twin_store)
    await page.reload()
    await _settle(admin.network)
    await default.settle()
    assert not _of(default.drain(), SignalKind.SLOW_CALL)


@BROWSER
async def test_faults_argus_injected_are_not_the_apps_errors(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    admin.network.arm_fault("ZoneReportStats", 500)
    admin.network.arm_fault("GET /api/config-transfers", "timeout")
    await page.goto(app_url(twin, ZONE_REPORTS))
    await _settle(admin.network)
    await page.goto(app_url(twin, TRANSFER))
    await _settle(admin.network)
    await mon.settle()
    faulted = [c for c in admin.network.calls if c.faulted]
    assert [(c.operation, c.status) for c in faulted] == [("ZoneReportStats", 500), ("", None)]
    hits = mon.drain()
    assert not _of(hits, SignalKind.HTTP_ERROR) and not _of(hits, SignalKind.GRAPHQL_ERROR), hits
    assert _of(hits, SignalKind.JS_ERROR), "the page's own reaction to the fault is still the app's error"


@BROWSER
async def test_a_write_lock_held_elsewhere_never_stalls_the_page(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    other = db.connect(Path(twin_store.conn.execute("PRAGMA database_list").fetchone()["file"]))
    since = db.now_ms()
    fresh = (
        "SELECT (SELECT count(*) FROM signals WHERE last_seen_ms >= :t)"
        " + (SELECT count(*) FROM api_calls WHERE last_seen_ms >= :t)"
    )
    other.execute("BEGIN IMMEDIATE")  # another process holds the write lock for longer than the busy timeout
    try:
        start = time.monotonic()
        await _open_zone_reports(page, twin, admin.network)
        took = time.monotonic() - start
        await asyncio.sleep(0.5)
        assert twin_store.conn.execute(fresh, {"t": since}).fetchone()[0] == 0  # queued, not written
    finally:
        other.execute("COMMIT")
        other.close()
    assert took < 4, f"the page stalled for {took:.1f} s"  # a blocked write would wait 5 s, once per call or hit
    await mon.settle()
    await admin.network.flush()
    assert _of(mon.drain(), SignalKind.HYDRATION)
    assert twin_store.conn.execute(fresh, {"t": since}).fetchone()[0] >= 2  # the hit and the page's calls landed


@BROWSER
async def test_the_monitor_shares_sink_cache_and_falls_back_when_no_sink(
    admin: Lease, twin: Twin, twin_store: TwinStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups: list[str] = []

    def counted(conn: sqlite3.Connection, path: str) -> int | None:
        lookups.append(path)
        return page_for_path(conn, path)

    monkeypatch.setattr(netlayer, "page_for_path", counted)
    mon = _monitor(admin, twin_store)
    assert admin.network.sink is not None and mon.writes is admin.network.sink.writes
    # Pre-populate route via sink, then verify Monitor reuses the cache with zero extra DB lookups: the cache holds
    # normalized routes, so every unit's page is one lookup
    assert admin.network.sink.page_id(app_url(twin, "/devices/units/unit-01/overview")) is not None
    assert lookups == ["/devices/units/unit-01/overview"]
    for path in ("/devices/units/unit-02/overview", "/nowhere/1", "/nowhere/2"):
        mon.observe_error(app_url(twin, path), SignalKind.JS_ERROR, f"key {path}", "oops")
    assert lookups == ["/devices/units/unit-01/overview", "/nowhere/1", "/nowhere/2"]

    # When sink is None, Monitor creates its own StoreSink and still caches once per route
    monkeypatch.setattr(admin.network, "sink", None)
    solo = _monitor(admin, twin_store)
    lookups.clear()
    for path in ("/devices/units/unit-01/overview", "/devices/units/unit-02/overview", "/missing/1", "/missing/2"):
        solo.observe_error(app_url(twin, path), SignalKind.JS_ERROR, f"key {path}", "oops")
    assert lookups == ["/devices/units/unit-01/overview", "/missing/1", "/missing/2"]


@BROWSER
async def test_monitor_collect_scans_settles_drains_and_suppresses_closed_page_scan(
    admin: Lease, twin: Twin, twin_store: TwinStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await _open_zone_reports(page, twin, admin.network)
    hits = await mon.collect(page)
    assert _of(hits, SignalKind.BAD_TEXT) and await mon.collect() == []

    # Closed-page error during scan still settles and drains passive hits
    async def closed_scan(_page: Page) -> list[MonitorHit]:
        raise PlaywrightError("Target page, context or browser has been closed")

    monkeypatch.setattr(mon, "scan", closed_scan)
    await page.evaluate("console.error('passive after close')")
    await asyncio.sleep(0.05)
    recovered = await mon.collect(page)
    assert _of(recovered, SignalKind.CONSOLE_ERROR, lambda h: "passive after close" in h.message)


@BROWSER
async def test_a_console_error_that_names_a_refused_host_is_no_hit_even_after_a_drain(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    """A telemetry client logs its failed send, often on a later retry: every page showed a console_error hit."""
    page = await admin.page()
    await page.goto(app_url(twin, UNITS))
    mon = _monitor(admin, twin_store)
    url = "https://beacon.example.com:443/collect"
    admin.network._record_block(
        Block(rule="staging_hosts", entry="Beacon.Example.com:443", method="POST", url=url), None
    )
    admin.network.drain_blocks()  # a command reported the refusal; the page complains after it
    await page.evaluate("console.error('send to https://beacon.example.com/collect failed'); console.error('own bug')")
    await mon.settle()
    assert [h.message for h in mon.drain() if h.kind is SignalKind.CONSOLE_ERROR] == ["own bug"]


@BROWSER
async def test_blocked_suppression_uses_request_identity_not_masked_url(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    """Two distinct requests sharing a masked URL: blocking the first (even after drain_blocks) never suppresses a
    real failure on the second."""
    page = await admin.page()
    await page.goto(app_url(twin, UNITS))
    mon = _monitor(admin, twin_store)

    class _Req:
        method, resource_type, post_data_buffer = "GET", "fetch", None
        frame = page.main_frame

        def __init__(self, url: str, failure: str) -> None:
            self.url, self.failure = url, failure

        def is_navigation_request(self) -> bool:
            return False

    url = app_url(twin, "/api/units?token=secret1")
    req_a = cast(Request, _Req(url, "net::ERR_FAILED"))
    req_b = cast(Request, _Req(url, "net::ERR_CONNECTION_REFUSED"))
    admin.network._record_block(Block(rule="deny.http", entry="GET /api/units", method="GET", url=url), req_a)
    admin.network.drain_blocks()  # blocks deque is now empty, yet req_a stays blocked by identity
    mon._on_failed(req_a)
    await mon.settle()
    assert mon.drain() == []
    mon._on_failed(req_b)
    await mon.settle()
    assert _of(mon.drain(), SignalKind.HTTP_ERROR, lambda h: "ERR_CONNECTION_REFUSED" in h.message)


def _plant_ignored(store: TwinStore, route: str, keys: list[tuple[SignalKind, str]]) -> int:
    page_id = page_for_path(store.conn, route)
    assert page_id is not None
    with db.write(store.conn):
        for kind, key in keys:
            signals.set_status(store.conn, signals.record_signal(store.conn, page_id, kind, key, ts_ms=1), "IGNORED")
    return page_id


def _rows(store: TwinStore, page_id: int, kind: SignalKind) -> dict[str, tuple[str, int]]:
    rows = store.conn.execute(
        "SELECT sig_key, status, last_seen_ms FROM signals WHERE page_id = ? AND kind = ?", (page_id, kind.value)
    )
    return {r["sig_key"]: (r["status"], r["last_seen_ms"]) for r in rows}


@BROWSER
async def test_an_ignored_signal_is_refreshed_without_a_hit_or_evidence(
    admin: Lease, twin: Twin, twin_store: TwinStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_wcag = f"control-name {UNITS} body > nav > button:nth-of-type(3)"  # stored before positions collapsed
    page_id = _plant_ignored(
        twin_store,
        UNITS,
        [
            (SignalKind.WCAG, old_wcag),
            (SignalKind.BAD_TEXT, f"NaN {UNITS} #quiet"),
            (SignalKind.CONSOLE_ERROR, "quiet #"),
        ],
    )
    reads: list[int] = []

    def counted(conn: sqlite3.Connection, pid: int, **kw: Any) -> set[tuple[SignalKind, str]]:
        reads.append(pid)
        return signals.known_keys(conn, pid, **kw)

    monkeypatch.setattr(monitors, "known_keys", counted)
    reasons: list[str] = []
    flush = admin.recorder.flush

    async def counted_flush(cas: CAS, p: Page | None, reason: str) -> tuple[str, ...]:
        reasons.append(reason)
        return await flush(cas, p, reason)

    monkeypatch.setattr(admin.recorder, "flush", counted_flush)

    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await _open_units(page, twin)
    await _settle(admin.network)
    await mon.settle()
    mon.drain()
    reasons.clear()

    def found(kind: SignalKind, rule: str, selector: str) -> Finding:
        return Finding(kind=kind, rule=rule, selector=selector, frame_url=page.url, message="planted")

    async def fake_wcag(_page: Page) -> list[Finding]:
        return [found(SignalKind.WCAG, "control-name", "body > nav > button:nth-of-type(1)")]

    async def fake_layout(_page: Page) -> list[Finding]:
        return [found(SignalKind.BAD_TEXT, "NaN", "#quiet"), found(SignalKind.BAD_TEXT, "undefined", "#loud")]

    monkeypatch.setattr(audits, "wcag", fake_wcag)
    monkeypatch.setattr(audits, "layout", fake_layout)
    shot = await audits.screenshot(page)
    await mon.audit_page(page, page_id, shot)
    hits = mon.drain()
    assert [h.sig_key for h in hits] == [found(SignalKind.BAD_TEXT, "undefined", "#loud").sig_key]
    await page.evaluate("console.error('quiet 7'); console.error('loud 8')")
    seen: list[MonitorHit] = []
    async with asyncio.timeout(5):  # the console events arrive in order: once 'loud' is in, 'quiet' was handled
        while not _of(seen, SignalKind.CONSOLE_ERROR, lambda h: "loud" in h.message):
            await asyncio.sleep(0.05)
            await mon.settle()
            seen += mon.drain()
    assert not _of(seen, SignalKind.CONSOLE_ERROR, lambda h: "quiet" in h.message)
    assert reasons == ["1 finding(s), the first bad_text", "console_error: loud 8"]  # no flush for an ignored hit
    assert reads == [page_id, page_id]  # the page's stored and ignored keys: read once per lease

    await mon.settle()
    wcag_rows = _rows(twin_store, page_id, SignalKind.WCAG)
    assert wcag_rows[old_wcag][0] == "IGNORED" and wcag_rows[old_wcag][1] > 1  # refreshed under its stored key
    assert found(SignalKind.WCAG, "control-name", "body > nav > button:nth-of-type(1)").sig_key not in wcag_rows
    for kind, key in ((SignalKind.BAD_TEXT, f"NaN {UNITS} #quiet"), (SignalKind.CONSOLE_ERROR, "quiet #")):
        status, last_seen = _rows(twin_store, page_id, kind)[key]
        assert status == "IGNORED" and last_seen > 1
    assert (
        _rows(twin_store, page_id, SignalKind.BAD_TEXT)[found(SignalKind.BAD_TEXT, "undefined", "#loud").sig_key][0]
        == "ACTIVE"
    )


@BROWSER
async def test_audit_page_baselines_wcag_quietly_and_refreshes_legacy_rows(
    admin: Lease, twin: Twin, twin_store: TwinStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    overview = f"/devices/units/{LIVE_UNIT}/overview"
    page = await admin.page()
    await page.goto(app_url(twin, overview))
    await _settle(admin.network)
    url = page.url
    page_id = page_for_path(twin_store.conn, overview)
    assert page_id is not None

    def found(rule: str, selector: str) -> Finding:
        return Finding(kind=SignalKind.WCAG, rule=rule, selector=selector, frame_url=url, message="planted")

    # 1. First look on a clean page baselines WCAG without flushing Evidence; old IGNORED row wins over ACTIVE
    baseline = [found("control-name", "body > i:nth-of-type(1)"), found("control-name", "body > i:nth-of-type(2)")]
    baseline.append(found("label", "#baseline"))
    old_ign = baseline[0].sig_key.replace("(*)", "(4)")
    old_act = baseline[0].sig_key.replace("(*)", "(5)")
    old_legacy = found("control-name", "body > s:nth-of-type(2)").sig_key.replace("(*)", "(2)")
    _plant_ignored(twin_store, overview, [(SignalKind.WCAG, old_ign)])
    with db.write(twin_store.conn):
        signals.record_signal(twin_store.conn, page_id, SignalKind.WCAG, old_act, ts_ms=1)
        signals.record_signal(twin_store.conn, page_id, SignalKind.WCAG, old_legacy, ts_ms=1)
        twin_store.conn.execute("DELETE FROM visual_baselines WHERE page_id = ?", (page_id,))

    async def no_flush(cas: CAS, p: Page | None, reason: str) -> tuple[str, ...]:
        raise AssertionError(f"a baseline finding flushed the recorder: {reason}")

    async def no_layout(_page: Page) -> list[Finding]:
        return []

    async def planted_wcag(_page: Page) -> list[Finding]:
        return [*baseline, found("control-name", "body > s:nth-of-type(2)")]

    monkeypatch.setattr(admin.recorder, "flush", no_flush)
    monkeypatch.setattr(audits, "layout", no_layout)
    monkeypatch.setattr(audits, "wcag", planted_wcag)
    shot = await audits.screenshot(page)
    # 1. First look on a clean page baselines WCAG without flushing Evidence
    with db.write(twin_store.conn):
        twin_store.conn.execute("DELETE FROM signals WHERE page_id = ? AND kind = 'wcag'", (page_id,))
    mon_first = _monitor(admin, twin_store)
    await mon_first.audit_page(page, page_id, shot)
    await mon_first.settle()
    assert mon_first.drain() == []
    assert _rows(twin_store, page_id, SignalKind.WCAG)[baseline[2].sig_key][0] == "ACTIVE"

    # 2. Legacy IGNORED & ACTIVE rows stored before positions collapsed refresh under their stored keys, IGNORED wins
    with db.write(twin_store.conn):
        twin_store.conn.execute("DELETE FROM signals WHERE page_id = ? AND kind = 'wcag'", (page_id,))
        signals.set_status(
            twin_store.conn,
            signals.record_signal(twin_store.conn, page_id, SignalKind.WCAG, old_ign, ts_ms=1),
            "IGNORED",
        )
        signals.record_signal(twin_store.conn, page_id, SignalKind.WCAG, old_act, ts_ms=1)
        signals.record_signal(twin_store.conn, page_id, SignalKind.WCAG, old_legacy, ts_ms=1)

    async def legacy_wcag(_page: Page) -> list[Finding]:
        return [baseline[0], found("control-name", "body > s:nth-of-type(2)")]

    monkeypatch.setattr(audits, "wcag", legacy_wcag)
    mon_legacy = _monitor(admin, twin_store)
    await mon_legacy.audit_page(page, page_id, shot)
    await mon_legacy.settle()
    assert mon_legacy.drain() == []
    rows = _rows(twin_store, page_id, SignalKind.WCAG)
    assert rows[old_ign][0] == "IGNORED" and rows[old_ign][1] > 1 and rows[old_act] == ("ACTIVE", 1)
    assert baseline[0].sig_key not in rows  # no duplicate (*) row
    assert rows[old_legacy][0] == "ACTIVE" and rows[old_legacy][1] > 1


# ---------------------------------------------------------------- GraphQL contract drift in a 2xx answer

# operation -> (status, content-type, body) the routed /graphql answers with
ANSWERS: dict[str, tuple[int, str, str]] = {
    "DriftHtml": (200, "text/html; charset=utf-8", "<!doctype html><title>Gateway</title><p>try again</p>"),
    "DriftBadJson": (200, "application/json", '{"data": {"items": ['),
    "DriftEmpty": (200, "Application/JSON", "{}"),  # the content type is compared lowercased
    "FineNull": (200, "application/json", '{"data": null}'),
    "FineBatch": (200, "application/json", '[{"data": {}}, {"data": {}}]'),
    "FineNoContent": (204, "text/html", ""),
    "FineEmptyHtml": (200, "text/html", ""),
    "FineStream": (200, "text/event-stream", 'data: {"data": {}}\n\n'),
    "FineDefer": (200, 'multipart/mixed; boundary="-"', '---\r\ncontent-type: application/json\r\n\r\n{"data": {}}'),
    "SignInPersona": (200, "text/html", "<!doctype html><title>Sign in</title>"),  # an auth call shows its page
}


@BROWSER
async def test_a_2xx_graphql_answer_that_breaks_the_contract_is_schema_drift(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await _open_units(page, twin)
    await _settle(admin.network)
    await mon.settle()
    mon.drain()

    async def answer(route: Route) -> None:
        op = json.loads(route.request.post_data or "{}").get("operationName", "")
        if op == "DriftToLogin":  # the session ran out: the gateway sends the call to the sign-in host
            await route.fulfill(status=302, headers={"location": f"{twin.origin('login')}/login"})
            return
        status, ctype, body = ANSWERS[op]
        await route.fulfill(status=status, headers={"content-type": ctype}, body=body)

    await page.route(app_url(twin, "/graphql"), answer)
    await page.evaluate(
        """async (ops) => {
             for (const op of ops) {
               const body = JSON.stringify({operationName: op, query: `query ${op} { items { id } }`});
               await fetch('/graphql', {method: 'POST', headers: {'content-type': 'application/json'}, body})
                 .then((r) => r.text()).catch(() => null);
             }
           }""",
        [*ANSWERS, "DriftToLogin"],
    )
    await _settle(admin.network)
    await mon.settle()
    hits = mon.drain()
    drift = sorted(h.sig_key for h in _of(hits, SignalKind.SCHEMA_DRIFT))
    assert drift == [
        "200 POST /graphql DriftBadJson: invalid-json",
        "200 POST /graphql DriftEmpty: missing-data",
        "200 POST /graphql DriftHtml: non-json",
    ], hits
    assert (
        "returned non-json (HTTP 200)" in _of(hits, SignalKind.SCHEMA_DRIFT, lambda h: "Html" in h.sig_key)[0].message
    )
    assert not _of(hits, SignalKind.HTTP_ERROR) and not _of(hits, SignalKind.GRAPHQL_ERROR), hits
    stored = {k for kind, k in _signals(twin_store, UNITS) if kind == "schema_drift"}
    assert set(drift) <= stored


async def _graphql_hits(conn: sqlite3.Connection, tmp_path: Path, body: bytes | None) -> list[MonitorHit]:
    mon = Monitor(conn, CAS(tmp_path / "cas"))
    mon.observe_http(
        "https://app.example.com/items",
        method="POST",
        request_body={"operationName": "List"},
        request_path="/graphql",
        resource_type="fetch",
        status=200,
        response_body=body,
        content_type="application/json",
    )
    return await mon.collect()


@pytest.mark.parametrize(
    ("body", "drift"),
    [
        (b'[{"data": {}}, {"errors": [{"message": "x"}]}]', None),  # a GraphQL error, not schema drift
        (b'{"data": null}', None),
        (b'{"errors": [{"message": "denied"}]}', None),
        (b'{"data": {"items": []}, "extensions": {}}', None),
        (b"{}", "missing-data"),
        (b'{"extensions": {"cost": 1}}', "missing-data"),
        (b"{bad", "invalid-json"),
        (b"<!doctype html>", "invalid-json"),
        (b"\xff\xfe", "invalid-json"),
        (b"", None),
        (None, None),
        (b'{"x": "' + b"a" * monitors.JSON_CAP + b'"}', None),  # over the cap: not read
    ],
)
@pytest.mark.asyncio
async def test_graphql_drift_names_how_a_2xx_answer_breaks_the_contract(
    conn: sqlite3.Connection, tmp_path: Path, body: bytes | None, drift: str | None
) -> None:
    hits = await _graphql_hits(conn, tmp_path, body)
    assert [h.sig_key.split(": ")[-1] for h in hits if h.kind == SignalKind.SCHEMA_DRIFT] == ([drift] if drift else [])


# ---------------------------------------------------------------- errors inside a 200 GraphQL answer


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"errors": [{"message": "top"}], "data": {"save": {"errors": [{"message": "nested"}]}}}, "top"),
        ({"data": {"update": {"errors": [{"detail": "Forbidden", "status": 403}]}}}, "Forbidden"),
        ({"data": {"update": {"item": None, "errors": [{"message": "Name is taken"}]}}}, "Name is taken"),
        ({"data": {"update": {"errors": ["plain text"]}}}, "plain text"),
        ([{"data": {"update": {"errors": [{"message": "a batched answer is a list"}]}}}], "a batched answer is a list"),
        (
            {
                "data": {
                    "save": {"__typename": "ValidationProblemDetails", "title": "Bad input", "detail": "Name required"}
                }
            },
            "ValidationProblemDetails: Name required",
        ),
        ({"data": {"save": {"status": 409, "title": "Conflict"}}}, "409: Conflict"),
        ({"data": {"a": [{"b": {"__typename": "SaveFailure", "message": "nope"}}]}}, "SaveFailure: nope"),
    ],
)
@pytest.mark.asyncio
async def test_a_field_level_error_in_a_200_answer_is_found(
    conn: sqlite3.Connection, tmp_path: Path, body: object, error: str
) -> None:
    (hit,) = await _graphql_hits(conn, tmp_path, json.dumps(body).encode())
    assert hit.kind == SignalKind.GRAPHQL_ERROR and error in hit.message


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"items": [{"id": 1, "status": 200, "title": "Ready"}], "errors": []}},
        {"data": {"item": {"__typename": "Item", "title": "Error codes", "detail": "a manual"}}},
        {"data": {"order": {"status": "FAILED", "detail": "a domain field, not a problem status"}}},
        {"data": {"a": {"b": {"c": {"d": {"e": {"errors": [{"message": "too deep to look for"}]}}}}}}},
        {"data": {"rows": [{"id": n} for n in range(20)] + [{"errors": [{"message": "past the cap"}]}]}},
        [{"data": {"update": {"errors": []}}}],
    ],
)
@pytest.mark.asyncio
async def test_ordinary_data_is_not_an_error(conn: sqlite3.Connection, tmp_path: Path, body: object) -> None:
    assert not await _graphql_hits(conn, tmp_path, json.dumps(body).encode())


@BROWSER
async def test_a_save_the_server_drops_is_a_silent_write_after_a_reload(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await page.goto(app_url(twin, "/admin/alerts"))
    name = main_frame(page).get_by_test_id("AdminAlerts-name-input").first
    await name.wait_for()
    await _settle(admin.network)
    await main_frame(page).get_by_test_id("AdminAlerts-save-button").click()  # nothing changed: no signal
    await _settle(admin.network)
    await name.fill("Renamed by argus")
    await main_frame(page).get_by_test_id("AdminAlerts-save-button").click()
    await _settle(admin.network)
    await page.reload()
    await main_frame(page).get_by_test_id("AdminAlerts-name-input").first.wait_for()
    await _settle(admin.network)
    await mon.settle()
    (hit,) = _of(mon.drain(), SignalKind.SILENT_WRITE)
    assert hit.sig_key == "POST /graphql SaveAdminAlertRules: name" and "did not save name" in hit.message


@BROWSER
async def test_a_list_reply_gives_a_name_route_its_value(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    with db.write(twin_store.conn):
        twin_store.conn.execute("DELETE FROM route_values")
    assert "/admin/users/:userId" in route_values.unset(twin_store.conn)
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await page.goto(app_url(twin, "/admin/users"))
    await _settle(admin.network)
    await mon.settle()
    await mon.writes.flush()
    path, source, detail = route_values.learned(twin_store.conn)["/admin/users/:userId"]
    assert source == "api" and path.startswith("/admin/users/") and detail.startswith("POST /graphql "), path


@pytest.mark.asyncio
async def test_scan_deduplicates_frame_findings_even_if_evidence_fails(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    with db.write(conn):
        ensure_page(conn, "/form")
    ctx = Mock()
    lease = Lease(
        "scan",
        ctx,
        Net(ctx, netlayer.NetConfig(policy=GuardPolicy(version=1, staging_hosts=("app.example.com",)))),
        Mock(flush=AsyncMock(side_effect=OSError("full"))),
    )
    monitor = attach(lease, conn, CAS(tmp_path / "cas"))
    frame = Mock(url="https://app.example.com/frame")
    row = {"kind": "bad_text", "rule": "text", "selector": "span", "message": "NaN"}
    frame.evaluate = AsyncMock(return_value=[row, row])
    page = Mock(spec=Page, url="https://app.example.com/form", frames=[frame])
    (hit,) = await monitor.collect(page)
    assert hit.frame_url == frame.url and hit.kind == SignalKind.BAD_TEXT
    assert not hit.evidence_cas and "full" in monitor.error
    assert await monitor.collect(page) == []
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_concurrent_errors_share_only_one_page_capture(conn: sqlite3.Connection, tmp_path: Path) -> None:
    ctx = Mock()
    flush = AsyncMock(return_value=("evidence",))
    lease = Lease(
        "burst",
        ctx,
        Net(ctx, netlayer.NetConfig(policy=GuardPolicy(version=1, staging_hosts=("app.example.com",)))),
        Mock(flush=flush),
    )
    monitor = attach(lease, conn, CAS(tmp_path / "cas"))
    page = Mock(spec=Page, url="https://app.example.com/form")
    for i in range(8):
        monitor.observe_error(page.url, SignalKind.CONSOLE_ERROR, str(i), str(i), flush_target=page)
    await monitor.settle()
    flush.assert_awaited_once()
    assert [h.evidence_cas for h in monitor.drain()] == [("evidence",)] * 8
    monitor.observe_error(page.url, SignalKind.CONSOLE_ERROR, "later", "later", flush_target=page)
    page.on.call_args.args[1](page.main_frame)
    monitor.observe_error(page.url, SignalKind.CONSOLE_ERROR, "reload", "reload", flush_target=page)
    page.url += "/next"
    monitor.observe_error(page.url, SignalKind.CONSOLE_ERROR, "next", "next", flush_target=page)
    await monitor.settle()
    assert flush.await_count == 4


@pytest.mark.asyncio
async def test_monitor_baselines_and_refreshes_ignored_without_evidence(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    url = "https://app.example.com/form"
    with db.write(conn):
        pid = ensure_page(conn, "/form")
        signals.set_status(
            conn, signals.record_signal(conn, pid, SignalKind.CONSOLE_ERROR, "ignored", ts_ms=1), "IGNORED"
        )
    cas = CAS(tmp_path / "cas")
    flush = AsyncMock(return_value=("proof",))
    shot = test_audits._png()
    findings = [Finding(kind=SignalKind.WCAG, rule="label", selector="#field", message="missing", frame_url=url)]
    for _ in range(2):
        mon = Monitor(conn, cas, flush=flush)
        mon.observe_console(url, kind="error", text="ignored")
        mon.observe_console(url, kind="warning", text="skip")
        await mon.audit_findings(url, pid, shot, scan_findings=[], wcag_findings=findings, layout_findings=[])
        assert not await mon.collect()
        flush.assert_not_awaited()
    status, seen = conn.execute("SELECT status,last_seen_ms FROM signals WHERE sig_key='ignored'").fetchone()
    assert status == "IGNORED" and seen > 1
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 2
    for _ in range(2):
        mon.observe_error(url, SignalKind.JS_ERROR, "err", "oops")
        mon.observe_failed_request(url, method="GET", error_text="net::ERR_ABORTED", resource_type="fetch")
        mon.observe_http(url, method="GET", status=502, resource_type="fetch", elapsed_ms=4000)
    assert [h.kind for h in await mon.collect()] == [SignalKind.JS_ERROR, SignalKind.SLOW_CALL, SignalKind.HTTP_ERROR]
    flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_context_events_forward_frames_and_filter_refusals(conn: sqlite3.Connection, tmp_path: Path) -> None:
    lease = Mock()
    lease.network.refused_hosts = {"deny.test"}
    lease.network.faulted.return_value = False
    lease.network.shape.return_value = Mock(staging=True, call_key="GET /items")
    lease.recorder.flush = AsyncMock(return_value=())
    mon = attach(lease, conn, CAS(tmp_path / "cas"), slow_ms=0)
    emit = dict(c.args for c in lease.context.on.call_args_list)
    page = Mock(url="https://app.example.com/items")
    loc = {"url": page.url + "/frame"}
    for msg in ("deny.test", "send to https://deny.test/collect failed", "broken near deny.test"):
        emit["console"](Mock(type="error", text=msg, page=page, location=loc))
    error = Mock(stack="at file.js", message="oops")
    error.name = "Error"
    emit["weberror"](Mock(error=error, page=page, location=loc))
    req = Mock(resource_type="fetch")
    req.frame.page = page
    emit["request"](req)
    emit["requestfinished"](req)
    console, js, slow = await mon.collect()
    assert console.message == "broken near deny.test"
    assert console.frame_url == js.frame_url == loc["url"]
    assert slow.kind == SignalKind.SLOW_CALL
