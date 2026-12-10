"""`env check`: the deployed Build and service health. assess() judges the answers; env_report() reads them over
plain HTTP(S) with the system's trust store and no cookies, with no browser and no event loop, so the `--no-daemon`
path can use it too. The pre-pass and the daemon's `env check` read them through a persona's session instead
(surface/browser.py), since a single sign-on app redirects every cookie-less request to sign-in."""

import json
import ssl
import urllib.request
from email.message import Message
from typing import IO
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

import msgspec
import truststore

from argus.core.config import EnvConfig, host_allowed
from argus.engine.ports import EnvReport
from argus.surface.context import Ctx, Refused

OFF = "build tracking (Build-change drift) is off for this Run"


class Answer(msgspec.Struct, frozen=True, kw_only=True):
    """One env check request's outcome."""

    url: str
    status: int | None = None  # None: no reply (unreachable, refused, timed out)
    body: bytes = b""
    error: str = ""  # why no reply came
    location: str = ""  # a redirect's target, absolute
    sign_in: bool = False  # the redirect goes to a sign-in URL (told only on the session's path)


class _Stay(urllib.request.HTTPRedirectHandler):
    """A redirect (to a sign-in page, say) is the answer to report, not one to follow."""

    def redirect_request(
        self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str, headers: Message, newurl: str
    ) -> urllib.request.Request | None:
        raise HTTPError(req.full_url, code, f"redirected to {newurl}", headers, fp)


def _get(url: str, timeout_s: float) -> Answer:
    try:
        tls = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        opener = urllib.request.build_opener(_Stay, urllib.request.HTTPSHandler(context=tls))
        with opener.open(url, timeout=timeout_s) as r:  # a config-checked URL
            return Answer(url=url, status=r.status, body=r.read())
    except HTTPError as e:
        return Answer(
            url=url, status=e.code, location=urljoin(url, e.headers.get("location") or "") if e.headers else ""
        )
    except (OSError, ValueError) as e:
        return Answer(url=url, error=str(e)[:200])


def _json(a: Answer) -> object:
    try:
        return json.loads(a.body) if a.body.lstrip()[:1] in (b"{", b"[") else None
    except ValueError:
        return None


def _judge(a: Answer, session: bool) -> tuple[str, str]:
    """('ok' | 'failed' | 'warn' | 'down', why). Down: no reply, or a redirect to sign-in with the session. Without
    a session any redirect is only a warning: a single sign-on app redirects every such request."""
    if a.status is None:
        return "down", f"{a.url}: {a.error}"
    if 300 <= a.status < 400:
        if a.sign_in:
            return "down", f"{a.url}: HTTP {a.status} to sign-in with the session: sign in again"
        if not session:
            return "warn", f"{a.url}: HTTP {a.status} redirected to {a.location}: not checked, no session here"
        return "failed", f"{a.url}: HTTP {a.status} to {a.location}"
    return ("ok", "") if 200 <= a.status < 300 else ("failed", f"{a.url}: HTTP {a.status}")


def assess(env: EnvConfig, version: Answer | None, health: Answer | None, *, session: bool) -> EnvReport:
    """The Build at env.build_key of the version answer's JSON. Unhealthy (the Run holds): a request with no reply,
    a redirect to sign-in with the session, a health answer that is not 2xx or whose JSON says "ok": false. A
    version answer without a Build is a warning (the Build is unknown: build tracking is off), as is a skipped
    path (None) and, without a session, any redirect."""
    down, warn, build, why = list[str](), list[str](), None, "env.version_path is empty"
    if version is not None:
        level, why = _judge(version, session)
        doc = _json(version) if level == "ok" else None
        for key in env.build_key.split("."):
            doc = doc.get(key) if isinstance(doc, dict) else None
        build = None if doc is None or isinstance(doc, (dict, list)) else str(doc)
        what = f"JSON with no {env.build_key!r}" if _json(version) is not None else "a page, not JSON"
        why = why or ("" if build else f"{version.url}: HTTP {version.status} with {what}")
        if level == "down":
            down.append(why)
    if health is not None:
        level, said = _judge(health, session)
        if level == "ok" and isinstance(doc := _json(health), dict) and doc.get("ok") is False:
            level, said = "failed", f'{health.url}: "ok": false'
        if said:
            (warn if level == "warn" else down).append(said)
    fix = "" if version is None else '; set [env] version_path to the app\'s version endpoint, or "" to skip it'
    warn = ([] if build else [f"build unknown ({why}): {OFF}{fix}"]) + warn
    return EnvReport(build=build, healthy=not down, detail="; ".join(down)[:400], warning="; ".join(warn)[:400])


def env_report(base_url: str, env: EnvConfig, *, timeout_s: float = 5.0) -> EnvReport:
    """`env check` with no session (the `--no-daemon` path): a failure is reported, never raised."""
    version = _get(urljoin(base_url, env.version_path), timeout_s) if env.version_path else None
    health = _get(urljoin(base_url, env.health_path), timeout_s) if env.health_path else None
    return assess(env, version, health, session=False)


def checked_base(ctx: Ctx) -> str:
    """app.base_url, refused unless a guard_policy.json staging host admits it."""
    base = ctx.config.app.base_url
    if not base or not any(host_allowed(h, urlsplit(base).netloc) for h in ctx.policy.staging_hosts):
        raise Refused(f"app.base_url {base!r} is not in guard_policy.json staging_hosts", next_step="argus admin setup")
    return base
