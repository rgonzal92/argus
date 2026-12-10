"""surface/envcheck.py over a local server: a redirect is reported, never followed."""

from argus.core.config import EnvConfig
from argus.surface.envcheck import env_report
from redirect_server import serving


def test_a_redirect_is_unhealthy_and_not_followed() -> None:
    with serving("127.0.0.1") as srv:
        r = env_report(srv.origin, EnvConfig(version_path="/r302?to=/login", health_path="/health"))
    assert (r.build, r.healthy) == (None, False) and f"HTTP Error 302: redirected to {srv.origin}/login" in r.detail
    assert [h.path for h in srv.hits] == ["/r302?to=/login", "/health"]  # /login was not requested


def test_a_version_without_the_build_key_is_unhealthy() -> None:
    with serving("127.0.0.1") as srv:  # every path answers 200 'ok', which holds no Build
        r = env_report(srv.origin, EnvConfig())
    assert (r.build, r.healthy) == (None, False) and f"no 'build' in {srv.origin}/version" in r.detail
