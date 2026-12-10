"""`env check`: the deployed Build and service health, read over plain HTTP(S) with the system's trust store. No
browser and no event loop, so the `--no-daemon` path can use it too."""

import json
import ssl
import urllib.request
from urllib.parse import urljoin

import truststore

from argus.core.config import EnvConfig
from argus.engine.ports import EnvReport


def _get(url: str, timeout_s: float) -> tuple[object, str]:
    """A JSON object or array body (None for any other body), or why the request failed."""
    try:
        tls = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with urllib.request.urlopen(url, timeout=timeout_s, context=tls) as r:  # noqa: S310  (a config-checked URL)
            body = r.read()
        return (json.loads(body) if body.lstrip()[:1] in (b"{", b"[") else None), ""
    except (OSError, ValueError) as e:  # HTTPError is an OSError; a broken JSON body a ValueError
        return None, f"{url}: {e}"[:200]


def env_report(base_url: str, env: EnvConfig, *, timeout_s: float = 5.0) -> EnvReport:
    """The Build at env.build_key of the version path's JSON; healthy when both paths answer 2xx and the health
    JSON, if any, does not say "ok": false. A failure is reported in `detail`, never raised."""
    doc, error = _get(urljoin(base_url, env.version_path), timeout_s)
    for key in env.build_key.split("."):
        doc = doc.get(key) if isinstance(doc, dict) else None
    health, down = _get(urljoin(base_url, env.health_path), timeout_s)
    ok = not (error or down) and not (isinstance(health, dict) and health.get("ok") is False)
    build = None if doc is None or isinstance(doc, (dict, list)) else str(doc)
    return EnvReport(build=build, healthy=ok, detail=error or down)
