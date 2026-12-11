"""Passive monitors (spec section 8.6) against the twin: the dashboard's hydration warning becomes a `hydration`
signal and not also a console error, its NaN badge is found by scanning the module iframe, a forbidden mutation
is a GraphQL error, deny-list aborts are not request failures, and every hit is deduplicated, carries recorder
evidence and has a signals row."""

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from playwright.async_api import Page

from argus.core.enums import SignalKind
from argus.core.models import MonitorHit
from argus.integrations import monitors
from argus.integrations.browser_pool import Lease
from argus.integrations.monitors import Monitor, attach, normalize_message
from argus.integrations.netlayer import Net
from argus.store import db
from argus.store.pages import page_for_path
from synthetic_twin.app.server import Twin
from twin_browser import BROWSER, DENY_ROUTE, TwinStore, app_url, members_frame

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


def _monitor(lease: Lease, store: TwinStore, **kw: int) -> Monitor:
    return attach(lease, store.conn, store.cas, run_id=store.run_id, build="a", **kw)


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


async def _open_dashboard(page: Page, twin: Twin, net: Net) -> None:
    await page.goto(app_url(twin, "/dashboard"))
    await members_frame(page).locator("#overdue").filter(has_text="NaN").wait_for()
    await _settle(net)


@BROWSER
async def test_the_dashboard_yields_hydration_and_a_nan_found_in_the_module_iframe(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await _open_dashboard(page, twin, admin.network)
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
    assert len(nan) == 1 and "/modules/catalog/dashboard" in nan[0].frame_url
    assert "#overdue" in nan[0].sig_key and nan[0].url.endswith("/dashboard")
    assert mon.drain() == scanned
    assert await mon.scan(page) == [] and mon.drain() == []  # the same hit again is deduplicated

    rows = _signals(twin_store, "/dashboard")
    assert ("hydration", hydration[0].sig_key) in rows and ("bad_text", nan[0].sig_key) in rows
    assert not [k for k in rows if k[0] == "console_error" and "did not match" in (rows[k] or "")]


@BROWSER
async def test_a_forbidden_mutation_is_a_graphql_error_with_its_status(
    readonly: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(readonly, twin_store)
    page = await readonly.page()
    await page.goto(app_url(twin, "/catalog/items/1/settings"))
    frame = members_frame(page)
    await frame.get_by_test_id("save-limits").click()
    await frame.get_by_role("status").filter(has_text="forbidden").wait_for()
    await _settle(readonly.network)
    await mon.settle()
    hits = mon.drain()
    gql = _of(hits, SignalKind.GRAPHQL_ERROR)
    assert len(gql) == 1 and "UpdateLoanLimits" in gql[0].sig_key and "403" in gql[0].sig_key
    assert "forbidden" in gql[0].message
    assert not _of(hits, SignalKind.HTTP_ERROR)  # one hit per failing call
    assert ("graphql_error", gql[0].sig_key) in _signals(twin_store, "/catalog/items/:itemId/settings")


@BROWSER
async def test_failures_and_errors_are_caught_but_deny_list_aborts_are_not(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog"))
    await members_frame(page).get_by_test_id("catalog-list").get_by_role("listitem").first.wait_for()
    await _settle(admin.network)
    await mon.settle()
    mon.drain()
    denied = app_url(twin, DENY_ROUTE.replace("*", "reset"))
    missing = app_url(twin, "/graphql-nope/7")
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
        "404 GET /graphql-nope/:id",
        "failed GET /flaky net::ERR_CONNECTION_REFUSED",
    ]
    assert len(_of(hits, SignalKind.CONSOLE_ERROR, lambda h: "boom" in h.message)) == 1  # numbers stripped
    errors = sorted(h.sig_key.split(" @ ")[0] for h in _of(hits, SignalKind.JS_ERROR))
    assert errors == ["RangeError: rejected #", "TypeError: kaput #"]
    assert {k for k, _ in _signals(twin_store, "/catalog")} >= {"http_error", "console_error", "js_error"}


@BROWSER
async def test_scan_finds_bad_text_keys_and_broken_images_in_every_frame(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    await page.goto(app_url(twin, "/members"))
    frame = members_frame(page)
    await frame.get_by_role("link", name="Member 1").wait_for()
    await _settle(admin.network)
    members = next(f for f in page.frames if f.url.startswith(twin.origin("members")))
    await members.evaluate(
        """() => document.body.insertAdjacentHTML('beforeend',
             '<p id="u">Due undefined</p><p id="o">[object Object]</p><p id="k">members.list.empty_title</p>' +
             '<p>see app.staging.example.com</p><p hidden>NaN</p><code>a.b.c</code>' +
             '<img id="img" alt="avatar" src="/no-such-image.png">')"""
    )
    await members.locator("#img").evaluate("img => img.complete || new Promise(r => img.onerror = r)")
    hits = await mon.scan(page)
    keys = sorted(h.sig_key.split(" ")[0] for h in hits)
    assert keys == ["broken-image", "i18n-key", "object-object", "undefined"]
    assert all(h.frame_url.startswith(twin.origin("members")) for h in hits)
    assert {h.kind for h in hits} == {SignalKind.BAD_TEXT, SignalKind.BROKEN_IMAGE}


@BROWSER
async def test_slow_calls_use_the_threshold(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    mon = _monitor(admin, twin_store, slow_ms=0)
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog"))
    await members_frame(page).get_by_test_id("catalog-list").get_by_role("listitem").first.wait_for()
    await _settle(admin.network)
    await mon.settle()
    slow = _of(mon.drain(), SignalKind.SLOW_CALL)
    assert [h.sig_key for h in slow] == ["POST /graphql CatalogItems"]  # the second call deduplicates
    default = _monitor(admin, twin_store)
    await page.reload()
    await _settle(admin.network)
    await default.settle()
    assert not _of(default.drain(), SignalKind.SLOW_CALL)


@BROWSER
async def test_faults_argus_injected_are_not_the_apps_errors(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    mon = _monitor(admin, twin_store)
    page = await admin.page()
    admin.network.arm_fault("DashboardStats", 500)
    admin.network.arm_fault("GET /api/members", "timeout")
    await page.goto(app_url(twin, "/dashboard"))
    await _settle(admin.network)
    await page.goto(app_url(twin, "/members"))
    await _settle(admin.network)
    await mon.settle()
    faulted = [c for c in admin.network.calls if c.faulted]
    assert [(c.operation, c.status) for c in faulted] == [("DashboardStats", 500), ("", None)]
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
        await _open_dashboard(page, twin, admin.network)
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
async def test_the_monitor_looks_a_page_up_once_per_route_misses_included(
    admin: Lease, twin: Twin, twin_store: TwinStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    mon = _monitor(admin, twin_store)
    lookups: list[str] = []

    def counted(conn: sqlite3.Connection, path: str) -> int | None:
        lookups.append(path)
        return page_for_path(conn, path)

    monkeypatch.setattr(monitors, "page_for_path", counted)
    for path in ("/catalog/items/1", "/catalog/items/2", "/nowhere/1", "/nowhere/2"):
        mon._claim(app_url(twin, path), SignalKind.JS_ERROR, f"key {path}")
    assert lookups == ["/catalog/items/1", "/nowhere/1"]


# ---------------------------------------------------------------- errors inside a 200 GraphQL answer


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"errors": [{"message": "top"}], "data": {"save": {"errors": [{"message": "nested"}]}}}, "top"),
        ({"data": {"update": {"errors": [{"detail": "Forbidden", "status": 403}]}}}, "Forbidden"),
        ({"data": {"update": {"item": None, "errors": [{"message": "Name is taken"}]}}}, "Name is taken"),
        ({"data": {"update": {"errors": ["plain text"]}}}, "plain text"),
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
def test_a_field_level_error_in_a_200_answer_is_found(body: dict[str, object], error: str) -> None:
    assert monitors._graphql_error(json.dumps(body).encode()) == error


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"items": [{"id": 1, "status": 200, "title": "Ready"}], "errors": []}},
        {"data": {"item": {"__typename": "Item", "title": "Error codes", "detail": "a manual"}}},
        {"data": {"order": {"status": "FAILED", "detail": "a domain field, not a problem status"}}},
        {"data": {"a": {"b": {"c": {"d": {"e": {"errors": [{"message": "too deep to look for"}]}}}}}}},
        {"data": {"rows": [{"id": n} for n in range(20)] + [{"errors": [{"message": "past the cap"}]}]}},
        [{"data": {"update": {"errors": [{"message": "a batched answer is a list"}]}}}],
    ],
)
def test_ordinary_data_is_not_an_error(body: object) -> None:
    assert monitors._graphql_error(json.dumps(body).encode()) is None
