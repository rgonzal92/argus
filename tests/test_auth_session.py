"""Sign-in without a browser: the [auth] keys, how a sign-in check's reply is read, the masked summary of a sign-in
state, the persona profile folder's mode, the guard fencing that folder, and the doctor's per-persona row."""

import asyncio
import json
import os
import time
from pathlib import Path
from typing import cast

import pytest
from playwright.async_api import StorageState
from playwright.async_api import TimeoutError as PlaywrightTimeout

import test_admin
import test_guard
from argus.core import policy as pol
from argus.core.auth import (
    CHECK_FAILED,
    SIGNED_IN,
    SIGNED_OUT,
    AuthCheck,
    CookieHostSummary,
    CookieReport,
    LoginResult,
    PersonaAuthStatus,
    classify_refused,
    summarize_cookies,
)
from argus.core.config import AuthConfig, GuardPolicy, parse_config
from argus.core.models import encode_json
from argus.integrations import auth as auth_mod
from argus.integrations.auth import summarize, verdict
from argus.integrations.browser_pool import ProfileError, profile_dir
from argus.integrations.netlayer import Net
from argus.surface import admin, cli
from argus.surface.context import Ctx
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


def test_auth_status_passes_only_when_every_persona_is_signed_in_everywhere() -> None:
    now = time.mktime((2026, 12, 10, 18, 0, 0, 0, 0, -1))
    empty = CookieReport(hosts=(CookieHostSummary(host="app.staging.example.com"),), skipped_nonces=0)
    good = PersonaAuthStatus(
        name="admin",
        checks=(AuthCheck(origin=APP, status=200, verdict=SIGNED_IN, detail="HTTP 200"),),
        cookies=empty,
        checked_at=now,
    )
    text, ok = setup.auth_status([good], "/me")
    assert ok and f"admin {APP}: signed in (HTTP 200)\nadmin: cookies: app.staging.example.com none" in text
    failed = PersonaAuthStatus(
        name="ops",
        checks=(AuthCheck(origin=APP, status=404, verdict=CHECK_FAILED, detail="404"),),
        cookies=empty,
        warm_until=now,
        checked_at=now,
    )
    text, ok = setup.auth_status([good, failed], "/me")
    assert not ok and f"ops {APP}: check failed: 404" in text
    assert "; argus keeps the profile warm until 18:00" in text and "kept warm" not in text
    assert "next: argus auth login ops," in text
    assert setup.auth_status([], "") == ("no personas: add [[auth.personas]] to .argus/config.toml\n", True)


def test_a_persona_with_no_checks_is_not_signed_in() -> None:
    """Empty [auth] origins means nothing was checked: never a pass."""
    status = PersonaAuthStatus(name="admin")
    assert not status.signed_in and not LoginResult(status=status).ok


def test_the_login_reply_says_what_ran_in_the_background_and_the_checks_real_verdict() -> None:
    now = time.mktime((2026, 12, 10, 22, 21, 0, 0, 0, -1))
    cookies = CookieReport(hosts=(CookieHostSummary(host="app.staging.example.com", has_cookies=True),))
    good = PersonaAuthStatus(
        name="admin",
        checks=(AuthCheck(origin=APP, status=200, verdict=SIGNED_IN, detail="HTTP 200"),),
        cookies=cookies,
        warm_until=now,
        checked_at=now,
    )
    text = setup.signed_in(LoginResult(status=good), "/me")
    lines = text.splitlines()
    assert lines[0] == "window closed; visiting the app's origins in the background (no new window)"
    assert f"admin {APP}: signed in (HTTP 200)" in lines
    assert "argus keeps the profile warm until 22:21" in lines and lines[-1] == "next: argus auth status admin"
    assert "headless" not in text
    bad = PersonaAuthStatus(
        name="admin",
        checks=(AuthCheck(origin=APP, status=404, verdict=CHECK_FAILED, detail="404"),),
        cookies=cookies,
        checked_at=now,
    )
    text = setup.signed_in(LoginResult(status=bad, suggested_check_path="/api/me"), "/me")
    assert f"admin {APP}: check failed: 404" in text and "signed in as" not in text
    assert 'suggested: [auth] check_path = "/api/me"' in text
    assert text.splitlines()[-1].startswith("next: set [auth] check_path")
    assert "POST check" in setup.signed_in(
        LoginResult(status=bad), "/me"
    )  # nothing to suggest: how to pick one by hand
    browser = setup.signed_in(LoginResult(status=bad), "")  # no check_path: the browser's page load was the check
    assert "landed on a sign-in page" in browser and browser.splitlines()[-1].startswith("next: argus auth login admin")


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


# ---------------------------------------------------------------- doctor: one row per persona


def _say(replies: dict[str, tuple[str, str, int]]) -> object:
    def ask(path: str, request: bytes, tries: int = 1) -> tuple[str, str, int] | None:
        req = json.loads(request)
        if req["op"] == "ping":
            return "pong\n", "", 0
        assert req["op"] == "auth status" and req["v"] == cli.version() and req["argv"][0] == "--json"
        return replies[req["argv"][1]]

    return ask


def test_doctor_checks_each_persona_live_through_the_daemon(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    (ctx.argus_dir / "config.toml").write_text(
        test_admin.CONFIG.replace('{name = "admin"}', '{name = "admin"}, {name = "ops"}, {name = "qa"}')
    )
    call(ctx)
    for p in ("admin", "ops"):
        ctx.vault.put(p, b"{}")
    origin = "http://127.0.0.1:8123"
    admin_row = PersonaAuthStatus(
        name="admin", checks=(AuthCheck(origin=origin, status=200, verdict=SIGNED_IN, detail="HTTP 200"),)
    )
    ops_row = PersonaAuthStatus(
        name="ops", checks=(AuthCheck(origin=origin, status=302, verdict=SIGNED_OUT, detail="HTTP 302 to sign-in"),)
    )
    replies = {
        "admin": (encode_json([admin_row]).decode() + "\n", "", 0),
        "ops": (encode_json([ops_row]).decode() + "\n", "", 1),
    }
    monkeypatch.setattr(cli, "ask", _say(replies))
    r = call(ctx, doctor=True)
    assert line(r.out, "persona admin").startswith("PASS") and "checked live" in line(r.out, "persona admin")
    assert line(r.out, "persona ops").startswith("WARN") and "signed out (HTTP 302" in line(r.out, "persona ops")
    assert line(r.out, "persona qa").startswith("WARN") and "not signed in" in line(r.out, "persona qa")
    assert "every persona signed in" not in r.out


def test_doctor_without_a_daemon_says_stored_not_checked(ctx: Ctx) -> None:
    call(ctx)
    ctx.vault.put("admin", b"{}")
    r = call(ctx, doctor=True)
    assert line(r.out, "persona admin").startswith("PASS") and "stored, not checked" in line(r.out, "persona admin")


def test_doctor_says_stored_not_checked_when_the_daemon_has_no_browser(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    call(ctx)
    ctx.vault.put("admin", b"{}")
    no_chrome = ("", "argus: no system Chrome or Edge is installed\nnext: argus admin doctor\n", 3)
    monkeypatch.setattr(cli, "ask", _say({"admin": no_chrome}))
    detail = line(call(ctx, doctor=True).out, "persona admin")
    assert detail.startswith("PASS") and "stored, not checked: no system Chrome" in detail


def test_doctor_flags_a_profile_folder_wider_than_0700(ctx: Ctx) -> None:
    call(ctx)
    ctx.vault.put("admin", b"{}")
    (ctx.data_dir / "profiles" / "admin").mkdir(parents=True, mode=0o755)
    os.chmod(ctx.data_dir / "profiles" / "admin", 0o755)  # noqa: S103 (the mode under test)
    detail = line(call(ctx, doctor=True).out, "persona admin")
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
