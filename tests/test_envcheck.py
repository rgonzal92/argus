"""surface/envcheck.py: how an env check's answers are judged (assess), and the cookie-less check over a local
server: a redirect is reported, never followed. Only an unhealthy app holds a Run; an unknown Build is a warning."""

from argus.core.config import EnvConfig
from argus.surface.envcheck import OFF, Answer, assess, env_report
from redirect_server import serving

V, H = "https://app.staging.example.com/version", "https://app.staging.example.com/health"
OK = Answer(url=H, status=200, body=b'{"ok": true}')


def test_a_redirect_without_a_session_is_not_checked_and_not_followed() -> None:
    """A single sign-on app redirects every cookie-less request to sign-in (a work PC, e5ca044): no hold."""
    with serving("127.0.0.1") as srv:
        r = env_report(srv.origin, EnvConfig(version_path="/r302?to=/login", health_path="/health"))
    assert (r.build, r.healthy, r.detail) == (None, True, "")
    assert f"redirected to {srv.origin}/login" in r.warning and "no session" in r.warning and OFF in r.warning
    assert [h.path for h in srv.hits] == ["/r302?to=/login", "/health"]  # /login was not requested


def test_a_version_without_the_build_key_is_a_warning_not_a_hold() -> None:
    with serving("127.0.0.1") as srv:  # every path answers 200 'ok', which holds no Build
        r = env_report(srv.origin, EnvConfig())
    assert (r.build, r.healthy) == (None, True)
    assert f"{srv.origin}/version: HTTP 200 with a page, not JSON" in r.warning and OFF in r.warning
    assert "set [env] version_path" in r.warning


def test_an_empty_path_skips_its_request() -> None:
    with serving("127.0.0.1") as srv:
        r = env_report(srv.origin, EnvConfig(version_path="", health_path=""))
    assert srv.hits == [] and (r.build, r.healthy) == (None, True) and "version_path is empty" in r.warning


def test_only_an_unhealthy_app_holds() -> None:
    env = EnvConfig()
    good = assess(env, Answer(url=V, status=200, body=b'{"build": "7"}'), OK, session=True)
    assert (good.build, good.healthy, good.detail, good.warning) == ("7", True, "", "")
    missing = assess(env, Answer(url=V, status=404, body=b"<h1>Not found</h1>"), OK, session=True)
    assert (missing.build, missing.healthy) == (None, True) and "HTTP 404" in missing.warning
    moved = assess(env, Answer(url=V, status=302, location="https://app.staging.example.com/home"), OK, session=True)
    assert (moved.build, moved.healthy) == (None, True) and OFF in moved.warning
    signed_out = Answer(url=V, status=302, location="https://login.example.com/authorize", sign_in=True)
    out = assess(env, signed_out, OK, session=True)
    assert not out.healthy and "to sign-in with the session" in out.detail
    down = assess(env, Answer(url=V, error="connection refused"), None, session=True)
    assert not down.healthy and "connection refused" in down.detail
    sick = assess(env, Answer(url=V, status=200, body=b'{"build": "7"}'), Answer(url=H, status=500), session=True)
    assert (sick.build, sick.healthy) == ("7", False) and "HTTP 500" in sick.detail
    said = assess(
        env,
        Answer(url=V, status=200, body=b'{"build": "7"}'),
        Answer(url=H, status=200, body=b'{"ok": false}'),
        session=True,
    )
    assert not said.healthy and '"ok": false' in said.detail
    assert down.no_reply and not (sick.no_reply or said.no_reply or out.no_reply or good.no_reply)


def test_a_404_on_the_health_path_nobody_chose_is_a_warning_not_a_hold() -> None:
    """Most apps have no /health: the default held every Run at its first env check."""
    version, gone = Answer(url=V, status=200, body=b'{"build": "7"}'), Answer(url=H, status=404)
    r = assess(EnvConfig(), version, gone, session=True)
    assert (r.build, r.healthy, r.detail, r.no_reply) == ("7", True, "", False)
    assert r.warning == f'{H}: HTTP 404: health not checked; set [env] health_path to the app\'s health path, or ""'
    chosen = assess(EnvConfig(health_path="/status/health"), version, gone, session=True)
    assert not chosen.healthy and "HTTP 404" in chosen.detail, "a path somebody set must answer"
    assert not assess(EnvConfig(), version, Answer(url=H, status=503), session=True).healthy
