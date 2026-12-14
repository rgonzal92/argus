"""`env check`: deployed Build and service health (cookie-less HTTP(S) and shared response assessment).
Imports no asyncio or playwright so the `--no-daemon` path can use `env_report` directly."""

import ssl
import urllib.request
from email.message import Message
from typing import IO
from urllib.error import HTTPError
from urllib.parse import urljoin

import msgspec
import truststore

from argus.core.config import EnvConfig
from argus.core.jsondoc import MISSING, parse_json, raw_at
from argus.core.models import EnvReport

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
    """The body's JSON object or array; None for anything else."""
    return doc if isinstance(doc := parse_json(a.body), dict | list) else None


SIGNED_OUT = "to sign-in with the session"


def _judge(a: Answer, session: bool) -> tuple[str, str]:
    """('ok' | 'failed' | 'warn' | 'down', why)."""
    if a.status is None:
        return "down", f"{a.url}: {a.error}"
    if 300 <= a.status < 400:
        if a.sign_in:
            return "down", f"{a.url}: HTTP {a.status} {SIGNED_OUT}: sign in again"
        if not session:
            return "warn", f"{a.url}: HTTP {a.status} redirected to {a.location}: not checked, no session here"
        return "failed", f"{a.url}: HTTP {a.status} to {a.location}"
    return ("ok", "") if 200 <= a.status < 300 else ("failed", f"{a.url}: HTTP {a.status}")


def _build(version: Answer, value: object) -> tuple[str | None, str]:
    if version.status is None:
        return None, "No reply from the version endpoint."
    if version.sign_in:
        return None, "The version endpoint requires you to sign in again with argus auth login."
    if not 200 <= version.status < 300:
        return None, f"The version endpoint returned HTTP {version.status}."
    if value is MISSING:
        return None, "The configured build field is missing from the version response."
    if value is ...:
        return None, "The version response must be a JSON object or array."
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return None, "The build field has an invalid value. Use a string or number."
    if not str(value).strip():
        return None, "The build field is empty."
    return str(value), ""


def assess(env: EnvConfig, version: Answer | None, health: Answer | None, *, session: bool) -> EnvReport:
    """Report Build detection separately from health. VERIFY requires both checks before testing."""
    down, warn, build = list[str](), list[str](), None
    out = any(a is not None and a.sign_in and a.status is not None and 300 <= a.status < 400 for a in (version, health))
    build_error = "The [env] version_path setting is empty."
    if env.manual_builds is not None:
        entries = sorted(env.manual_builds.items())
        missing = [name for name, value in entries if not value.strip()]
        if missing:
            build_error = "Fill in the blank versions in [env.manual_builds] for " + ", ".join(missing) + "."
        else:
            build = "manual: " + ", ".join(f"{name}={value}" for name, value in entries)
            build_error = ""
    elif version is not None:
        level, why = _judge(version, session)
        doc = _json(version) if level == "ok" else None
        value = raw_at(doc, env.build_key) if doc is not None else ...
        build, build_error = _build(version, value)
        what = f"JSON with no {env.build_key!r}" if value is MISSING else build_error
        if doc is None:
            what = "a page, not JSON"
        why = why or ("" if build else f"{version.url}: HTTP {version.status} with {what}")
        if level == "down":
            down.append(why)
        if not build:
            warn.append(
                f"build unknown ({why}): {OFF}. VERIFY requires a Build. Please set [env] version_path "
                "and check build_key or fill in [env.manual_builds]"
            )
    if health is not None:
        level, said = _judge(health, session)
        if level == "ok" and isinstance(doc := _json(health), dict) and doc.get("ok") is False:
            level, said = "failed", f'{health.url}: "ok": false'
        if health.status == 404:  # a wrong path says nothing about the app's health
            level, said = "warn", f'{said}: health not checked; set [env] health_path to the app\'s health path, or ""'
        if said:
            (warn if level == "warn" else down).append(said)
    silent = any(a is not None and a.status is None for a in (version, health))
    detail, warning = "; ".join(down)[:400], "; ".join(warn)[:400]
    if env.manual_builds and build_error:
        warning = f"{build_error} VERIFY requires a Build. {warning}".rstrip()
    return EnvReport(
        build, not down, detail=detail, warning=warning, no_reply=silent, signed_out=out, build_error=build_error
    )


def env_report(base_url: str, env: EnvConfig, *, timeout_s: float = 5.0) -> EnvReport:
    """`env check` with no session (the `--no-daemon` path): a failure is reported, never raised."""
    version = _get(urljoin(base_url, env.version_path), timeout_s) if env.version_path else None
    health = _get(urljoin(base_url, env.health_path), timeout_s) if env.health_path else None
    return assess(env, version, health, session=False)
