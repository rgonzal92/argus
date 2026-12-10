"""`env check`: the deployed Build and service health, read over plain HTTP(S) with the system's trust store. No
browser and no event loop, so the `--no-daemon` path can use it too."""

import json
import ssl
import urllib.request
from email.message import Message
from typing import IO
from urllib.error import HTTPError
from urllib.parse import urljoin

import truststore

from argus.core.config import EnvConfig
from argus.engine.ports import EnvReport


class _Stay(urllib.request.HTTPRedirectHandler):
    """A redirect (to a sign-in page, say) is the answer to report, not one to follow."""

    def redirect_request(
        self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str, headers: Message, newurl: str
    ) -> urllib.request.Request | None:
        raise HTTPError(req.full_url, code, f"redirected to {newurl}", headers, fp)


def _get(url: str, timeout_s: float) -> tuple[object, str]:
    """A JSON object or array body (None for any other body), or why the request failed."""
    try:
        tls = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        opener = urllib.request.build_opener(_Stay, urllib.request.HTTPSHandler(context=tls))
        with opener.open(url, timeout=timeout_s) as r:  # a config-checked URL
            body = r.read()
        return (json.loads(body) if body.lstrip()[:1] in (b"{", b"[") else None), ""
    except (OSError, ValueError) as e:  # HTTPError is an OSError; a broken JSON body a ValueError
        return None, f"{url}: {e}"[:200]


def env_report(base_url: str, env: EnvConfig, *, timeout_s: float = 5.0) -> EnvReport:
    """The Build at env.build_key of the version path's JSON; healthy when both paths answer 2xx without a
    redirect, the version JSON holds a Build, and the health JSON, if any, does not say "ok": false. No Build is
    unhealthy, as a version path that fails is: a Run's evidence is tied to its Build. A failure is reported in
    `detail`, never raised."""
    doc, error = _get(version := urljoin(base_url, env.version_path), timeout_s)
    for key in env.build_key.split("."):
        doc = doc.get(key) if isinstance(doc, dict) else None
    build = None if doc is None or isinstance(doc, (dict, list)) else str(doc)
    error = error or ("" if build else f"no {env.build_key!r} in {version}"[:200])
    health, down = _get(urljoin(base_url, env.health_path), timeout_s)
    ok = not (error or down) and not (isinstance(health, dict) and health.get("ok") is False)
    return EnvReport(build=build, healthy=ok, detail=error or down)
