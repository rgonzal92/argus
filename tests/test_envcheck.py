"""integrations/envcheck.py: how an env check's answers are judged (assess), and the cookie-less check over a local
server: a redirect is reported, never followed. Build detection is independent of service health.
Neither path is requested unless set."""

import pytest

from argus.core.config import EnvConfig
from argus.integrations.envcheck import OFF, Answer, assess, env_report
from redirect_server import serving

V, H = "https://app.staging.example.com/version", "https://app.staging.example.com/health"
OK = Answer(url=H, status=200, body=b'{"ok": true}')
SET = EnvConfig(version_path="/version", health_path="/health")


def test_a_redirect_without_a_session_is_not_checked_and_not_followed() -> None:
    """A single sign-on app redirects every cookie-less request to sign-in (a work PC, e5ca044): no hold."""
    with serving("127.0.0.1") as srv:
        r = env_report(srv.origin, EnvConfig(version_path="/r302?to=/login", health_path="/health"))
    assert (r.build, r.healthy, r.detail) == (None, True, "")
    assert f"redirected to {srv.origin}/login" in r.warning and "no session" in r.warning and OFF in r.warning
    assert [h.path for h in srv.hits] == ["/r302?to=/login", "/health"]  # /login was not requested


def test_a_version_without_the_build_key_is_a_warning_not_a_hold() -> None:
    with serving("127.0.0.1") as srv:  # every path answers 200 'ok', which holds no Build
        r = env_report(srv.origin, SET)
    assert (r.build, r.healthy) == (None, True)
    assert f"{srv.origin}/version: HTTP 200 with a page, not JSON" in r.warning and OFF in r.warning
    assert "set [env] version_path" in r.warning


def test_no_env_path_is_requested_by_default() -> None:
    """Most apps have neither path: an unset one is not guessed, and its absence warns of nothing."""
    with serving("127.0.0.1") as srv:
        r = env_report(srv.origin, EnvConfig())
    assert srv.hits == [] and (r.build, r.healthy, r.detail, r.warning) == (None, True, "", "")
    assert "version_path" in r.build_error


@pytest.mark.parametrize(
    ("version", "reason"),
    [
        (Answer(url=V, body=b"{", status=200), "JSON"),
        (Answer(url=V, body=b'{"meta":{}}', status=200), "missing"),
        (Answer(url=V, body=b'{"meta":{"id":"  "}}', status=200), "empty"),
        (Answer(url=V, body=b'{"meta":{"id":""}}', status=200), "empty"),
        (Answer(url=V, body=b'{"meta":{"id":false}}', status=200), "invalid"),
        (Answer(url=V, body=b'{"meta":{"id":null}}', status=200), "invalid"),
        (Answer(url=V, body=b'{"meta":{"id":{}}}', status=200), "invalid"),
        (Answer(url=V, status=503), "503"),
        (Answer(url=V, error="sensitive detail"), "reply"),
        (Answer(url=V, status=302, sign_in=True), "sign in"),
    ],
)
def test_build_failure_gives_a_safe_reason_for_verify(version: Answer, reason: str) -> None:
    report = assess(EnvConfig(version_path="/version", build_key="meta.id"), version, OK, session=True)
    assert report.build is None and reason in report.build_error
    assert "sensitive detail" not in report.build_error and V not in report.build_error


@pytest.mark.parametrize("build", [0, 1.5])
def test_numeric_builds_are_preserved(build: float) -> None:
    response = Answer(url=V, status=200, body=f'{{"build":{build}}}'.encode())
    report = assess(SET, response, OK, session=True)
    assert report.build == str(build) and not report.build_error


def test_only_an_unhealthy_app_holds() -> None:
    env = SET
    good = assess(env, Answer(url=V, status=200, body=b'{"build": "7"}'), OK, session=True)
    assert (good.build, good.healthy, good.detail, good.warning) == ("7", True, "", "")
    missing = assess(env, Answer(url=V, status=404, body=b"<h1>Not found</h1>"), OK, session=True)
    assert (missing.build, missing.healthy) == (None, True) and "HTTP 404" in missing.warning
    moved = assess(env, Answer(url=V, status=302, location="https://app.staging.example.com/home"), OK, session=True)
    assert (moved.build, moved.healthy) == (None, True) and OFF in moved.warning
    signed_out = Answer(url=V, status=302, location="https://login.example.com/authorize", sign_in=True)
    out = assess(env, signed_out, OK, session=True)
    assert not out.healthy and out.signed_out and "to sign-in with the session" in out.detail
    assert not any(r.signed_out for r in (good, missing, moved))
    down = assess(env, Answer(url=V, error="connection refused"), None, session=True)
    assert not down.healthy and not down.signed_out and "connection refused" in down.detail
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


def test_a_sign_in_redirect_is_told_however_long_the_other_reasons_are() -> None:
    """The report's text is cut at 400 characters: a sign-in told after a long reason is still told."""
    long = Answer(url=V, error="refused " * 80)  # its reason comes first, and fills the 400
    out = assess(
        SET, long, Answer(url=H, status=302, location="https://login.example.com/a", sign_in=True), session=True
    )
    assert out.signed_out and "sign-in" not in out.detail and len(out.detail) == 400


def test_a_404_on_a_health_path_is_a_warning_not_a_hold() -> None:
    """A 404 says the path is wrong, not that the app is sick: it never holds a Run, set or not."""
    version, gone = Answer(url=V, status=200, body=b'{"build": "7"}'), Answer(url=H, status=404)
    for env in (SET, EnvConfig(health_path="/status/health")):
        r = assess(env, version, gone, session=True)
        assert (r.build, r.healthy, r.detail, r.no_reply) == ("7", True, "", False)
        assert r.warning == f'{H}: HTTP 404: health not checked; set [env] health_path to the app\'s health path, or ""'
    assert not assess(SET, version, Answer(url=H, status=503), session=True).healthy
