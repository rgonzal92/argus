"""Sign-in without a browser: the [auth] keys, how a sign-in check's reply is read, the masked summary of a sign-in
state, the Workspace profile folder's mode, the guard fencing that folder, and the doctor's sign-in row."""

import asyncio
import json
import os
import time
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import Page, StorageState
from playwright.async_api import TimeoutError as PlaywrightTimeout

import test_admin
import test_browser_offline as offline_browser
import test_guard
import test_leases
from argus.core import policy as pol
from argus.core.auth import (
    CHECK_FAILED,
    SIGNED_IN,
    SIGNED_OUT,
    AuthCheck,
    AuthStatus,
    CookieHostSummary,
    CookieReport,
    LoginResult,
    classify_refused,
    summarize_cookies,
)
from argus.core.config import AuthConfig, GuardPolicy, parse_config
from argus.core.models import encode_json
from argus.engine import leases
from argus.integrations import auth as auth_mod
from argus.integrations.auth import summarize, verdict
from argus.integrations.browser_pool import ProfileError, profile_dir
from argus.integrations.netlayer import Block, Net
from argus.integrations.runtime import AuthPort, BrowserRuntime, LeaseRefused, RuntimeDriver
from argus.integrations.session import SessionError
from argus.store import db
from argus.surface import admin, browser, cli
from argus.surface.context import Args, Ctx, Refused, Usage
from argus.views import setup

ctx, home, runtime = test_admin.ctx, test_admin.home, test_admin.runtime  # fixtures
ws = test_guard.ws  # a fixture: a workspace with the guard's policy
call, line = test_admin.call, test_admin._line

BASE = """
[app]
staging_hosts = ["app.staging.example.com"]
auth_hosts = ["login.example.com"]
[auth]
origins = ["https://app.staging.example.com"]
"""
POLICY = GuardPolicy(version=1, staging_hosts=("app.staging.example.com",), auth_hosts=("login.example.com",))
APP = "https://app.staging.example.com"


# ---------------------------------------------------------------- [auth] keys


def test_auth_defaults_check_with_a_get_and_keep_warm_ten_hours() -> None:
    auth = parse_config(BASE).auth
    assert (auth.check_method, auth.check_body, auth.check_expect, auth.keep_warm_hours) == ("GET", "", "", 10)


def test_auth_reads_a_post_check_with_a_body_and_an_expected_key() -> None:
    text = BASE + 'check_method = "POST"\ncheck_path = "/graphql"\ncheck_body = \'{"query": "{ me { id } }"}\'\n'
    auth = parse_config(text + 'check_expect = "data.me"\nkeep_warm_hours = 24\n').auth
    assert (auth.check_method, auth.check_path, auth.check_expect, auth.keep_warm_hours) == (
        "POST",
        "/graphql",
        "data.me",
        24,
    )
    assert json.loads(auth.check_body) == {"query": "{ me { id } }"}


@pytest.mark.parametrize(
    "extra",
    [
        'check_method = "DELETE"',
        'check_method = "get"',
        'check_body = "{}"',  # a body needs POST
        "keep_warm_hours = 0",
        "keep_warm_hours = 25",
        'check_expect = " "',
    ],
)
def test_auth_rejects(extra: str) -> None:
    with pytest.raises(ValueError):
        parse_config(BASE + extra + "\n")


# ---------------------------------------------------------------- reading a check's reply


def _verdict(status: int, location: str = "", body: bytes = b"", **auth: str) -> tuple[str, str]:
    return verdict(POLICY, AuthConfig(origins=(APP,), **auth), APP, status, location, body)  # type: ignore[arg-type]


def test_a_2xx_is_signed_in_and_a_redirect_to_sign_in_is_signed_out() -> None:
    assert _verdict(200)[0] == SIGNED_IN and _verdict(204)[0] == SIGNED_IN
    assert _verdict(302, "https://login.example.com/authorize?x=1")[0] == SIGNED_OUT
    assert _verdict(303, "/Account/Login?ReturnUrl=%2F")[0] == SIGNED_OUT  # a sign-in path on the same origin


@pytest.mark.parametrize(("status", "location"), [(404, ""), (401, ""), (403, ""), (500, ""), (302, "/home")])
def test_anything_else_is_a_failed_check_never_signed_in(status: int, location: str) -> None:
    assert _verdict(status, location) == (CHECK_FAILED, str(status))


def test_check_expect_is_a_dotted_key_of_a_json_body_or_else_a_substring() -> None:
    gql = {"check_expect": "data.me"}
    assert _verdict(200, body=b'{"data": {"me": {"id": "1"}}}', **gql)[0] == SIGNED_IN
    assert _verdict(200, body=b'{"data": {"me": null}, "errors": [{"message": "data.me"}]}', **gql)[0] == CHECK_FAILED
    assert _verdict(200, body=b'{"errors": []}', **gql) == (CHECK_FAILED, "200 without 'data.me'")
    assert _verdict(200, body=b"<h1>Welcome, Ada</h1>", check_expect="Welcome")[0] == SIGNED_IN
    assert _verdict(200, body=b"<h1>Sign in</h1>", check_expect="Welcome")[0] == CHECK_FAILED


# ---------------------------------------------------------------- the masked summary of a state


def _state() -> StorageState:
    soon = time.time() + 3600
    return {
        "cookies": [
            {"name": "app_sid", "value": "s3cr3t-a", "domain": "app.staging.example.com", "path": "/", "expires": -1},
            {"name": "idp", "value": "s3cr3t-b", "domain": ".login.example.com", "path": "/", "expires": soon + 60},
            {"name": "idp2", "value": "s3cr3t-c", "domain": ".login.example.com", "path": "/", "expires": soon},
        ],
        "origins": [{"origin": APP, "localStorage": [{"name": "oidc.user", "value": "s3cr3t-d"}]}],
    }


def test_the_summary_names_domains_storage_and_expiry_but_no_value() -> None:
    s = summarize(_state())
    assert s.cookies["app.staging.example.com"] == (1, None)
    count, first = s.cookies[".login.example.com"]
    assert count == 2 and first is not None and abs(first - (time.time() + 3600)) < 5
    assert s.local_storage == {APP: 1}
    text = setup.session_text(s, time.time())
    assert "app.staging.example.com" in text and ".login.example.com" in text and "localStorage" in text
    assert "s3cr3t" not in text and "oidc.user" not in text and "app_sid" not in text


def test_the_earliest_expiry_reads_session_cookie_when_none_expires() -> None:
    now = time.time()
    assert setup.expiry_text({"a.example.com": (2, None)}, now).startswith("session cookie")
    assert setup.expiry_text({}, now) == "no cookies"
    ends = setup.expiry_text({"a.example.com": (1, now + 7260), "b.example.com": (1, None)}, now)
    assert "in 2 h 1 min" in ends
    assert "expired" in setup.expiry_text({"a.example.com": (1, now - 5)}, now)


def test_refused_hosts_name_each_host_once_and_what_to_add() -> None:
    blocked = [
        ("staging_hosts", "sso.example.com", "POST", True),
        ("staging_hosts", "sso.example.com", "PUT", True),
        ("deny.graphql_operations", "app.staging.example.com", "POST", False),
    ]
    assert setup.refused_hosts_text(classify_refused(blocked)) == [
        "POST, PUT to sso.example.com refused: add sso.example.com to [app] auth_hosts",
        "POST to app.staging.example.com refused by deny.graphql_operations",
    ]


def test_refused_background_writes_are_counted_on_one_line_never_suggested() -> None:
    """A work PC's sign-in suggested auth_hosts for telemetry beacons: only a navigation, a form submission or a
    sign-in call names a host to add."""
    blocked = [
        ("staging_hosts", "telemetry.example.com", "POST", False),
        ("staging_hosts", "sso.example.com", "POST", True),
        ("staging_hosts", "analytics.example.com", "POST", False),
        ("staging_hosts", "telemetry.example.com", "POST", False),
    ]
    assert setup.refused_hosts_text(classify_refused(blocked)) == [
        "POST to sso.example.com refused: add sso.example.com to [app] auth_hosts",
        "ignored: 3 background writes to telemetry.example.com, analytics.example.com"
        " (telemetry and the like are never sent)",
    ]
    assert not [x for x in setup.refused_hosts_text(classify_refused(blocked[:1])) if "auth_hosts" in x]


def test_cookies_show_only_the_apps_and_sign_in_hosts_and_skip_nonces() -> None:
    """A work PC's login printed "earliest cookie expiry: 12:21 (in 0 h 0 min)": a sign-in nonce, or another
    host's cookie. Per host of the app and its sign-in hosts, the earliest expiry; nonces counted, not shown."""
    now = time.mktime((2026, 12, 10, 12, 20, 0, 0, 0, -1))
    jar = [
        ("app.staging.example.com", now + 9 * 3600 + 50 * 60),  # 22:10
        (".staging.example.com", now + 30 * 3600),  # sent to the app too; later
        ("app.staging.example.com", now + 60),  # a nonce: ends within 2 minutes
        ("login.example.com", -1),
        ("login.example.com", now + 30),  # a nonce
        ("telemetry.example.com", now + 5),  # not the app's: never shown
    ]
    text = setup.cookie_hosts_text(summarize_cookies(jar, ["app.staging.example.com", "login.example.com"], now), now)
    assert text == (
        "cookies: app.staging.example.com earliest 22:10; login.example.com session only"
        " (2 cookies ending within 2 min skipped)"
    )
    later = setup.cookie_hosts_text(
        summarize_cookies([("app.staging.example.com", now + 36 * 3600)], ["app.staging.example.com"], now), now
    )
    assert later == "cookies: app.staging.example.com earliest 2026-12-12 00:20 (0 cookies ending within 2 min skipped)"
    assert (
        setup.cookie_hosts_text(summarize_cookies([], ["app.staging.example.com"], now), now)
        == "cookies: app.staging.example.com none (0 cookies ending within 2 min skipped)"
    )


def test_auth_status_passes_only_when_signed_in_everywhere() -> None:
    now = time.mktime((2026, 12, 10, 18, 0, 0, 0, 0, -1))
    empty = CookieReport(hosts=(CookieHostSummary(host="app.staging.example.com"),), skipped_nonces=0)
    good = AuthStatus(
        checks=(AuthCheck(origin=APP, status=200, verdict=SIGNED_IN, detail="HTTP 200"),),
        cookies=empty,
        checked_at=now,
    )
    text, ok = setup.auth_status(good, "/me")
    assert ok and f"{APP}: signed in (HTTP 200)\ncookies: app.staging.example.com none" in text
    failed = AuthStatus(
        checks=(AuthCheck(origin=APP, status=404, verdict=CHECK_FAILED, detail="404"),),
        cookies=empty,
        warm_until=now,
        checked_at=now,
    )
    text, ok = setup.auth_status(failed, "/me")
    assert not ok and f"{APP}: check failed: 404" in text
    assert "; argus keeps the profile warm until 18:00" in text and "kept warm" not in text
    assert "next: argus auth login," in text


def test_a_login_with_no_checks_is_not_signed_in() -> None:
    """Empty [auth] origins means nothing was checked: never a pass."""
    status = AuthStatus()
    assert not status.signed_in and not LoginResult(status=status).ok


def test_the_login_reply_says_what_ran_in_the_background_and_the_checks_real_verdict() -> None:
    now = time.mktime((2026, 12, 10, 22, 21, 0, 0, 0, -1))
    cookies = CookieReport(hosts=(CookieHostSummary(host="app.staging.example.com", has_cookies=True),))
    good = AuthStatus(
        checks=(AuthCheck(origin=APP, status=200, verdict=SIGNED_IN, detail="HTTP 200"),),
        cookies=cookies,
        warm_until=now,
        checked_at=now,
    )
    text = setup.signed_in(LoginResult(status=good), "/me")
    lines = text.splitlines()
    assert lines[0] == "window closed; visiting the app's origins in the background (no new window)"
    assert f"{APP}: signed in (HTTP 200)" in lines
    assert "argus keeps the profile warm until 22:21" in lines and lines[-1] == "next: argus auth status"
    assert "headless" not in text
    bad = AuthStatus(
        checks=(AuthCheck(origin=APP, status=404, verdict=CHECK_FAILED, detail="404"),),
        cookies=cookies,
        checked_at=now,
    )
    text = setup.signed_in(LoginResult(status=bad, suggested_check_path="/api/me"), "/me")
    assert f"{APP}: check failed: 404" in text and "signed in as" not in text
    assert 'suggested: [auth] check_path = "/api/me"' in text
    assert text.splitlines()[-1].startswith("next: set [auth] check_path")
    assert "POST check" in setup.signed_in(
        LoginResult(status=bad), "/me"
    )  # nothing to suggest: how to pick one by hand
    browser = setup.signed_in(LoginResult(status=bad), "")  # no check_path: the browser's page load was the check
    assert "landed on a sign-in page" in browser and browser.splitlines()[-1].startswith("next: argus auth login")


# ---------------------------------------------------------------- the profile folder


def test_a_profile_folder_is_made_private_and_a_wider_one_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "data" / "profiles"
    made = profile_dir(root, "admin")
    assert made == root / "admin" and made.is_dir()
    assert all(os.stat(d).st_mode & 0o777 == 0o700 for d in (root, made))
    assert profile_dir(root, "admin") == made  # an existing private folder is taken as it is
    made.chmod(0o755)
    with pytest.raises(ProfileError, match="0700"):
        profile_dir(root, "admin")
    made.chmod(0o700)
    root.chmod(0o750)
    with pytest.raises(ProfileError, match="0700"):
        profile_dir(root, "admin")


def test_a_profile_folder_refuses_a_symlink_and_a_name_that_is_not_one_folder(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    root.mkdir(mode=0o700)
    (tmp_path / "elsewhere").mkdir(mode=0o700)
    (root / "admin").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ProfileError):
        profile_dir(root, "admin")
    for name in ("../admin", "a/b", ".hidden", ""):
        with pytest.raises(ProfileError):
            profile_dir(root, name)


def test_the_guard_denies_reading_a_profile(ws: test_guard.Ws) -> None:
    """A profile sits under the data dir, which the guard's secrets.deny_paths fences by default and `admin setup`
    writes into guard_policy.json; the Read rules setup proposes cover it too."""
    cookies = Path(ws.env["HOME"]) / ".local" / "share" / "argus" / "profiles" / "admin" / "Default" / "Cookies"
    cookies.parent.mkdir(parents=True)
    cookies.write_bytes(b"x")
    assert ws.pre("Read", {"file_path": str(cookies)}) == "deny"
    assert ws.bash("cat ~/.local/share/argus/profiles/admin/Default/Cookies") == "deny"
    assert ws.bash("sqlite3 ~/.local/share/argus/profiles/admin/Default/Cookies .dump") == "deny"
    data = Path(ws.env["HOME"]) / "xdg"
    cfg = parse_config(BASE)
    ws.write_policy(json.loads(pol.guard_policy(cfg, None, data)[0]))
    (data / "profiles" / "admin").mkdir(parents=True)
    assert ws.pre("Read", {"file_path": str(data / "profiles" / "admin" / "Preferences")}) == "deny"
    rules = admin.settings_rules(cfg, ws.root / ".argus", data)
    assert f"Read(/{data.resolve()}/**)" in rules["deny"]


# ---------------------------------------------------------------- doctor: one sign-in row


def _say(replies: dict[str, tuple[str, str, int]]) -> object:
    def ask(path: str, request: bytes, tries: int = 1) -> tuple[str, str, int] | None:
        req = json.loads(request)
        if req["op"] == "ping":
            return "pong\n", "", 0
        assert req["op"] == "auth status" and req["v"] == cli.version() and req["argv"][0] == "--json"
        assert req["argv"] == ["--json"]
        return replies["login"]

    return ask


def test_doctor_checks_login_live_through_the_daemon(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    call(ctx)
    ctx.vault.put("login", b"{}")
    origin = "http://127.0.0.1:8123"
    admin_row = AuthStatus(checks=(AuthCheck(origin=origin, status=200, verdict=SIGNED_IN, detail="HTTP 200"),))
    ops_row = AuthStatus(
        checks=(AuthCheck(origin=origin, status=302, verdict=SIGNED_OUT, detail="HTTP 302 to sign-in"),)
    )
    for row, code, label, detail in [
        (admin_row, 0, "PASS", "checked live"),
        (ops_row, 1, "WARN", "signed out (HTTP 302"),
    ]:
        monkeypatch.setattr(cli, "ask", _say({"login": (encode_json(row).decode() + "\n", "", code)}))
        result = line(call(ctx, doctor=True).out, "sign-in")
        assert result.startswith(label) and detail in result


def test_doctor_without_a_daemon_says_stored_not_checked(ctx: Ctx) -> None:
    call(ctx)
    ctx.vault.put("login", b"{}")
    r = call(ctx, doctor=True)
    assert line(r.out, "sign-in").startswith("PASS") and "stored, not checked" in line(r.out, "sign-in")


def test_doctor_says_stored_not_checked_when_the_daemon_has_no_browser(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    call(ctx)
    ctx.vault.put("login", b"{}")
    no_chrome = ("", "argus: no system Chrome or Edge is installed\nnext: argus admin doctor\n", 3)
    monkeypatch.setattr(cli, "ask", _say({"login": no_chrome}))
    detail = line(call(ctx, doctor=True).out, "sign-in")
    assert detail.startswith("PASS") and "stored, not checked: no system Chrome" in detail


def test_doctor_flags_a_profile_folder_wider_than_0700(ctx: Ctx) -> None:
    call(ctx)
    ctx.vault.put("login", b"{}")
    (ctx.profile).mkdir(parents=True, mode=0o755)
    os.chmod(ctx.profile, 0o755)  # noqa: S103 (the mode under test)
    detail = line(call(ctx, doctor=True).out, "sign-in")
    assert detail.startswith("WARN") and "0700" in detail


def test_a_check_that_gets_no_answer_says_so_and_how_to_recover() -> None:
    """A Playwright timeout is CHECK_FAILED (it proves nothing), told in words, not as a raw fetch error."""

    class _Silent:
        async def request(self, *_: object, **__: object) -> object:
            raise PlaywrightTimeout("APIRequestContext.fetch: Timeout 10000ms exceeded.")

    auth = AuthConfig(origins=("https://app.staging.example.com",), check_path="/api/me")
    (c,) = asyncio.run(auth_mod._checks(cast(Net, _Silent()), auth))
    assert (
        c.verdict == CHECK_FAILED
        and c.detail == "no answer from /api/me in 10 s: the session may be fine; check again with argus auth status"
    )


def test_a_page_load_that_ends_off_staging_or_on_a_sign_in_url_is_signed_out() -> None:
    from argus.core.config import GuardPolicy
    from argus.integrations.auth import landed
    from argus.integrations.netlayer import NetConfig

    cfg = NetConfig(policy=GuardPolicy(version=1, staging_hosts=("app.staging.example.com",)), api_origins=None)
    app = "https://app.staging.example.com"
    assert landed(cfg, app, f"{app}/dashboard").verdict == SIGNED_IN
    assert landed(cfg, app, f"{app}/login?next=/").verdict == SIGNED_OUT
    assert landed(cfg, app, "https://sso.example.net/authorize?code=abc").verdict == SIGNED_OUT  # an unlearned IdP
    assert landed(cfg, app, "chrome-error://chromewebdata/").verdict == CHECK_FAILED  # no verdict either way
    assert "abcdef123456" not in landed(cfg, app, "https://sso.example.net/x?access_token=abcdef123456").detail


chromium = offline_browser.chromium


@pytest.mark.asyncio
async def test_workspace_login_owns_one_profile_across_checks_and_expiry(ctx: Ctx, chromium: MagicMock) -> None:
    (ctx.argus_dir / "config.toml").write_text(f'[app]\nbase_url="{APP}"\n')
    call(ctx)
    launch = chromium.start.return_value.chromium.launch_persistent_context
    page = launch.return_value.new_page.return_value
    page.url = APP
    waiter = AsyncMock()
    rt = browser.runtime_for(ctx, waiter=waiter)
    pool = await rt.pool()

    async def sign_in_window(_page: Page) -> None:
        assert (await rt.auth.status()).state == "in progress"
        with pytest.raises(auth_mod.AuthInProgress):
            await rt.auth.login()
        assert not pool.warm()

    waiter.side_effect = sign_in_window
    with pytest.raises(auth_mod.NotSignedIn):
        rt.auth.state()
    assert (await browser.auth_status(ctx, Args([]))).exit == 1
    assert (await browser.auth_login(ctx, Args([]))).exit == 0
    assert ctx.vault.names() == ["login"] and pool.warm() and pool.leases() == []
    assert all(args.args[0] == ctx.profile for args in launch.await_args_list)
    status = await browser.auth_status(ctx, Args(["--json"]))
    row = json.loads(status.out)
    assert status.exit == 0 and row["state"] == "checked" and row["checks"][0]["origin"] == APP
    assert launch.await_count == 2
    used = pool.used
    await rt.keep_warm(used + auth_mod.KEEP_ALIVE_S + 1)
    assert pool.used == used and pool.warm() and pool.leases() == []
    before = ctx.vault.get("login")
    page.url = "https://login.example.com"
    assert not await rt.auth.refresh()
    assert not pool.warm() and ctx.vault.get("login") == before
    assert (await browser.auth_status(ctx, Args([]))).exit == 1
    assert pool.warm() and launch.await_count == 3
    await rt.keep_warm(rt.auth.warm_until() + 1)
    assert not pool.warm()


@pytest.mark.asyncio
async def test_browser_session_resets_failures_and_releases_expired_leases(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    (ctx.argus_dir / "config.toml").write_text(f'[app]\nbase_url="{APP}"\n')
    call(ctx)
    ctx.vault.put("login", b'{"cookies":[],"origins":[]}')
    conn = ctx.db()
    run, _ = test_leases._run(conn, {"/items": 1.0})
    claim = test_leases._claim(conn, run, db.now_ms())
    lease = claim.lease_id
    driver = MagicMock(spec=RuntimeDriver)
    session = MagicMock(
        last_steps=[],
        evidence=[],
        probe=AsyncMock(
            side_effect=[
                SessionError("unknown probe"),
                "name the call",
                SessionError("unknown probe"),
                SessionError("unknown probe"),
            ]
        ),
    )
    settle = AsyncMock()
    driver.open_session.return_value = session, settle
    rt = BrowserRuntime(MagicMock(), MagicMock(spec=AuthPort), conn, ctx.cas, ctx, breaker=2, driver=driver)
    with pytest.raises(LeaseRefused, match="unknown probe"):
        await rt.probe(lease, "unknown")
    assert "name the call" in await rt.probe(lease, "network_fault")
    rt.command_s = 0
    session.snapshot = AsyncMock()

    async def stalled(*_: object) -> str:
        await asyncio.Event().wait()
        return ""

    session.snapshot.side_effect = stalled
    with pytest.raises(LeaseRefused, match="did not finish"):
        await rt.command(lease, "snapshot")
    rt.command_s = 5
    session.snapshot.side_effect = None
    await rt.command(lease, "snapshot")
    with pytest.raises(LeaseRefused, match="unknown probe"):
        await rt.probe(lease, "unknown")
    failing = asyncio.create_task(rt.probe(lease, "unknown"))
    queued = asyncio.create_task(rt.command(lease, "snapshot"))
    with pytest.raises(LeaseRefused, match="unknown probe"):
        await failing
    with pytest.raises(LeaseRefused, match="in a row"):
        await queued
    leases.release(conn, lease, reason="test")
    assert await rt.drop_dead(db.now_ms()) == [lease]
    assert not rt.sessions and not rt.fails
    driver.release_lease.assert_awaited_once_with(lease)
    settle.assert_awaited_once()
    with pytest.raises(LeaseRefused, match="not live"):
        await rt.command(lease, "snapshot")
    await rt.close()


@pytest.mark.asyncio
async def test_verify_restore_uses_fresh_lease_and_reports_refusals(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    (ctx.argus_dir / "config.toml").write_text(f'[app]\nbase_url="{APP}"\n')
    call(ctx)
    pool = MagicMock(ensure_started=AsyncMock(), lease=AsyncMock(), release=AsyncMock(), started=False)
    rt = BrowserRuntime(pool, MagicMock(spec=AuthPort), ctx.db(), ctx.cas, ctx)
    ctx.browser = rt
    with pytest.raises(Usage):
        await browser.seed_verify_restore(ctx, Args(["run", "x"]))
    pool.lease.assert_not_called()
    with pytest.raises(Refused):
        await browser.seed_verify_restore(ctx, Args(["run", "1"]))
    pool.release.assert_awaited_once()
    await rt.close()


@pytest.mark.asyncio
async def test_auth_learns_hosts_and_preserves_vault_on_refusal(ctx: Ctx) -> None:
    (ctx.argus_dir / "config.toml").write_text(f'[app]\nbase_url="{APP}"\n')
    call(ctx)
    driver = MagicMock(spec=auth_mod.AuthDriver, started=True, used=100)
    driver.active_leases.return_value = 0
    driver.warm.return_value = True
    driver.auth_hosts.return_value = ("login.example.com",)
    auth = auth_mod.Auth(driver, ctx.vault, ctx)
    state: StorageState = {"cookies": [], "origins": []}
    check = AuthCheck(APP, 200, SIGNED_IN, "ok")
    driver.check.return_value = ([check], state, None)

    async def login(
        origins: object,
        waiter: object,
        save: auth_mod.SaveState,
        *,
        blocked: list[Block],
        seen: list[str],
        learned: list[str],
    ) -> StorageState:
        learned.append("login.example.com")
        seen.append("/api/me")
        save({"cookies": [], "origins": []})
        return {"cookies": [], "origins": []}

    driver.sign_in.side_effect = login
    result = await auth.login()
    assert result.learned == ("login.example.com",) and "login.example.com" in ctx.vault.hosts()
    driver.refresh_net_cfg.assert_called_once()
    assert (await auth.status()).checks == (check,)
    driver.keep_alive.side_effect = [(state, [check], {}), ValueError("offline")]
    assert await auth.refresh()
    saved = ctx.vault.get("login")
    assert not await auth.refresh() and ctx.vault.get("login") == saved
    await auth.keep_warm(auth.warm_until() + 1)
    driver.close_profile.assert_awaited_once()

    async def refuse(*args: object, blocked: list[Block], **kwargs: object) -> None:
        blocked.append(
            Block(rule="deny.http", url="https://id.example.com/", method="GET", resource="document", entry="GET /")
        )
        raise auth_mod.AuthRefused("closed")

    driver.sign_in.side_effect = refuse
    with pytest.raises(auth_mod.AuthRefused) as err:
        await auth.login()
    assert err.value.refused.hosts
    assert ctx.vault.get("login") == saved
