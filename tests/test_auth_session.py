"""Sign-in without a browser: the [auth] keys, how a sign-in check's reply is read, the masked summary of a sign-in
state, the persona profile folder's mode, the guard fencing that folder, and the doctor's per-persona row."""

import json
import os
import time
from pathlib import Path

import pytest
from playwright.async_api import StorageState

import test_admin
import test_guard
from argus.core.config import AuthConfig, GuardPolicy, parse_config
from argus.integrations.browser_pool import (
    CHECK_FAILED,
    SIGNED_IN,
    SIGNED_OUT,
    ProfileError,
    profile_dir,
    summarize,
    verdict,
)
from argus.surface import cli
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
    text = setup.session_text(s.cookies, s.local_storage, time.time())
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
        ("staging_hosts", "sso.example.com", "POST"),
        ("staging_hosts", "sso.example.com", "PUT"),
        ("deny.graphql_operations", "app.staging.example.com", "POST"),
    ]
    assert setup.refused_hosts(blocked) == [
        "POST, PUT to sso.example.com refused: add sso.example.com to [app] auth_hosts",
        "POST to app.staging.example.com refused by deny.graphql_operations",
    ]


def test_auth_status_passes_only_when_every_persona_is_signed_in_everywhere() -> None:
    good = setup.SignIn(name="admin", checks=((APP, "signed in", "HTTP 200"),), expiry="no cookies")
    text, ok = setup.auth_status([good])
    assert ok and text == f"admin {APP}: signed in (HTTP 200)\nadmin: earliest cookie expiry: no cookies\n"
    failed = setup.SignIn(name="ops", checks=((APP, "check failed", "404"),), expiry="no cookies", warm_until="18:00")
    text, ok = setup.auth_status([good, failed])
    assert not ok and f"ops {APP}: check failed: 404" in text and "kept warm until 18:00" in text
    assert "next: argus auth login ops," in text
    assert setup.auth_status([]) == ("no personas: add [[auth.personas]] to .argus/config.toml\n", True)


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
    ws.write_policy(json.loads(setup.guard_policy(cfg, None, data)[0]))
    (data / "profiles" / "admin").mkdir(parents=True)
    assert ws.pre("Read", {"file_path": str(data / "profiles" / "admin" / "Preferences")}) == "deny"
    rules = setup.settings_rules(cfg, ws.root / ".argus", data)
    assert f"Read(/{data.resolve()}/**)" in rules["deny"]


# ---------------------------------------------------------------- doctor: one row per persona


def _say(replies: dict[str, tuple[str, str, int]]) -> object:
    def ask(path: str, request: bytes, tries: int = 1) -> tuple[str, str, int] | None:
        req = json.loads(request)
        if req["op"] == "ping":
            return "pong\n", "", 0
        assert req["op"] == "auth status" and req["v"] == cli.version()
        return replies[req["argv"][0]]

    return ask


def test_doctor_checks_each_persona_live_through_the_daemon(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    (ctx.argus_dir / "config.toml").write_text(
        test_admin.CONFIG.replace('{name = "admin"}', '{name = "admin"}, {name = "ops"}, {name = "qa"}')
    )
    call(ctx)
    for p in ("admin", "ops"):
        ctx.vault.put(p, b"{}")
    out = "ops http://127.0.0.1:8123: signed out (HTTP 302 to sign-in)\nops: earliest cookie expiry: no cookies\n"
    replies = {"admin": ("admin http://127.0.0.1:8123: signed in (HTTP 200)\n", "", 0), "ops": (out, "", 1)}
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
