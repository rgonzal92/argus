"""The browser pool (spec section 8.1) and the section 16 assumptions it rests on: an ai-mode snapshot reaches
into the twin's cross-origin (out-of-process) iframe with usable refs, a guarded context is created in under
25 ms, and no browser is ever downloaded."""

import importlib.metadata
import os
import re
import statistics
import sys
import time
from pathlib import Path, PurePosixPath

import pytest
from playwright.async_api import StorageState

from argus.core import config as core_config
from argus.core.auth import CHECK_FAILED, SIGNED_IN, SIGNED_OUT
from argus.core.config import AuthConfig, GuardPolicy, WorkspaceConfig, find_channel
from argus.integrations import browser_pool
from argus.integrations.auth import check_sign_in, sign_in
from argus.integrations.browser_pool import Lease, Pool, launch_args
from argus.integrations.netlayer import NetConfig
from redirect_server import serving
from synthetic_twin.app.server import Twin
from twin_browser import BROWSER, app_url, click_sign_in, main_frame

# ---------------------------------------------------------------- without a browser


def test_find_channel_prefers_the_asked_channel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    chrome, edge = tmp_path / "chrome", tmp_path / "msedge"
    monkeypatch.setattr(core_config, "CHANNEL_PATHS", {sys.platform: {"chrome": str(chrome), "msedge": str(edge)}})
    assert find_channel() is None
    chrome.write_text("")
    chrome.chmod(0o755)
    assert find_channel() == "chrome" and find_channel("msedge") == "chrome"
    edge.write_text("")
    assert find_channel("msedge") == "chrome"  # not executable
    edge.chmod(0o755)
    assert find_channel("msedge") == "msedge"


def test_a_channel_only_on_path_is_not_installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Playwright launches a channel from its fixed path only: `admin doctor` and the pool both say not installed."""
    monkeypatch.setattr(core_config, "CHANNEL_PATHS", {sys.platform: {}})
    edge = tmp_path / "microsoft-edge"
    edge.write_text("")
    edge.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert not core_config.channel_installed("msedge") and find_channel() is None


def test_launch_args_isolate_origins() -> None:
    lna = "--disable-features=LocalNetworkAccessChecks"
    assert launch_args() == [lna]
    assert launch_args(["https://members.staging.example.com"]) == [
        lna,
        "--isolate-origins=https://members.staging.example.com",
    ]
    assert launch_args(["http://127.0.0.1:4100", "https://a.example.com"]) == [
        lna,
        "--isolate-origins=http://127.0.0.1:4100,https://a.example.com",
        "--enable-features=StrictOriginIsolation",
    ]


@pytest.mark.asyncio
async def test_start_refuses_a_browser_folder_that_is_not_empty(tmp_path: Path) -> None:
    pool = Pool(NetConfig(policy=GuardPolicy(version=1, staging_hosts=("app.staging.example.com",))))
    (tmp_path / "chromium-1").mkdir()
    with pytest.raises(RuntimeError, match="must be empty"):
        await pool.start("chrome", tmp_path)
    with pytest.raises(ValueError, match="channel"):
        await pool.start("chromium", tmp_path / "empty")  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="not started"):
        await pool.context()


def test_the_playwright_wheel_carries_no_browser() -> None:
    """Section 16: installing the wheel downloads no browser. Statically: the installed file list holds the Node
    driver and Python only, no browser build, and no startup hook (.pth); its entry points are its CLI and a
    PyInstaller hook directory. At run time the pool fixture asserts its browsers folder is still empty."""
    dist = importlib.metadata.distribution("playwright")
    files = [PurePosixPath(str(f)) for f in dist.files or ()]
    assert files
    build_dir = re.compile(
        r"(?i)(chromium|chromium_headless_shell|firefox|webkit|ffmpeg)-\d+|chrome-(linux|mac|win)\w*"
    )
    executables = {"chrome", "chrome.exe", "msedge", "msedge.exe", "headless_shell", "firefox", "pw_run.sh"}
    assert not [f for f in files if any(build_dir.fullmatch(p) for p in f.parts[:-1]) or f.name in executables]
    assert not [f for f in files if f.suffix == ".pth"]
    assert {ep.group for ep in dist.entry_points} <= {"console_scripts", "pyinstaller40"}
    big = [str(f) for f in dist.files or () if (f.size or 0) > 20_000_000]
    assert big == ["playwright/driver/node"], big


# ---------------------------------------------------------------- section 16, in the browser


@BROWSER
async def test_ai_snapshot_reaches_into_the_cross_origin_iframe(admin: browser_pool.Lease, twin: Twin) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, "/devices/units"))
    await main_frame(page).get_by_role("link", name="Fan Coil South 1").wait_for()
    frame = next(f for f in page.frames if f.url.startswith(twin.origin("main")))
    session = await admin.context.new_cdp_session(frame)  # only an out-of-process frame has a session of its own
    await session.detach()

    snap = await page.aria_snapshot(mode="ai")
    shell = re.search(r'link "Main" \[ref=((?:f\d+)?)e\d+\]', snap)  # in the shell's own frame
    unit = re.search(r'link "Fan Coil South 1" \[ref=((f\d+)e\d+)\]', snap)  # in the iframe: an f...e... ref
    assert shell and unit, snap
    assert unit.group(2) != shell.group(1), "the iframe's refs carry their own frame prefix"
    await page.get_by_ref(unit.group(1)).click()
    await main_frame(page).get_by_role("heading", name="Fan Coil South 1").wait_for()
    assert frame.url.endswith("/devices/units/unit-02/overview")


@BROWSER
async def test_a_guarded_context_is_created_in_under_25_ms(pool: Pool, personas: dict[str, StorageState]) -> None:
    bare, guarded = [], []
    for _ in range(20):
        t = time.perf_counter()
        ctx = await pool.browser.new_context(storage_state=personas["admin"], service_workers="block")
        bare.append((time.perf_counter() - t) * 1000)
        await ctx.close()
        t = time.perf_counter()
        ctx, _ = await pool.context(personas["admin"])
        guarded.append((time.perf_counter() - t) * 1000)
        await ctx.close()
    report = (
        f"new context, median of 20: bare {statistics.median(bare):.2f} ms,"
        f" with netlayer {statistics.median(guarded):.2f} ms"
    )
    print(report)
    assert statistics.median(guarded) < 25, report


@BROWSER
async def test_playwright_runs_on_an_empty_browser_folder(pool: Pool, twin: Twin) -> None:
    ctx, _ = await pool.context()
    try:
        page = await ctx.new_page()
        assert (await page.goto(app_url(twin, "/version"))) is not None
    finally:
        await ctx.close()
    folder = Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"])
    assert os.environ["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] == "1"
    assert folder.is_dir() and not any(folder.iterdir())
    assert folder.resolve() != (Path.home() / ".cache" / "ms-playwright").resolve()


# ---------------------------------------------------------------- leases, sign-in, auth status


@BROWSER
async def test_leases_are_found_by_id_and_released(pool: Pool, personas: dict[str, StorageState]) -> None:
    lease = await pool.lease("lease-a", personas["readonly"], persona="readonly")
    try:
        assert pool.get("lease-a") is lease and lease.persona == "readonly"
        with pytest.raises(ValueError, match="already open"):
            await pool.lease("lease-a")
        assert (await lease.page()) is (await lease.page())
    finally:
        await pool.release("lease-a")
    with pytest.raises(KeyError):
        pool.get("lease-a")
    await pool.release("lease-a")  # releasing twice is harmless
    assert "lease-a" not in pool.leases()


@BROWSER
async def test_sign_in_exports_a_session_per_origin_and_hands_it_over(
    pool: Pool, twin: Twin, twin_ws: WorkspaceConfig
) -> None:
    saved: dict[str, StorageState] = {}
    state = await sign_in(pool, "readonly", twin_ws.auth.origins, click_sign_in("readonly"), saved.__setitem__)
    assert saved == {"readonly": state}
    assert {"idp_sid", "app_sid", "main_sid", "config_tool_sid", "analytics_sid"} <= {
        c["name"] for c in state["cookies"]
    }
    with pytest.raises(ValueError):
        await sign_in(pool, "anon", twin_ws.auth.origins, click_sign_in("admin"))


@BROWSER
async def test_check_sign_in(admin: Lease, anon: Lease, twin_ws: WorkspaceConfig) -> None:
    signed = await check_sign_in(admin, twin_ws.auth)
    assert [c.origin for c in signed] == list(twin_ws.auth.origins)
    assert [(c.status, c.verdict) for c in signed] == [(200, SIGNED_IN)] * 4, (
        signed
    )  # app, main, config_tool, analytics
    out = await check_sign_in(anon, twin_ws.auth)
    assert [(c.status, c.verdict) for c in out] == [(302, SIGNED_OUT)] * 4


@BROWSER
async def test_check_sign_in_reads_a_same_origin_redirect_to_sign_in_as_signed_out(anon: Lease) -> None:
    with serving("127.0.0.1") as app:
        to_login = AuthConfig(origins=(app.origin,), check_path="/r302?to=/Account/Login?ReturnUrl=%2F")
        (login,) = await check_sign_in(anon, to_login)
        (home,) = await check_sign_in(anon, AuthConfig(origins=(app.origin,), check_path="/r302?to=/home"))
    assert (login.status, login.verdict) == (302, SIGNED_OUT)
    assert (home.status, home.verdict, home.detail) == (302, CHECK_FAILED, "302")  # a redirect elsewhere is no proof
