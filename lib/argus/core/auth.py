"""Playwright-free Persona sign-in status structs and pure cookie/refusal classifiers (spec section 8.1)."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from argus.core.models import Struct

AuthVerdict = Literal["signed in", "signed out", "check failed"]
PersonaState = Literal["checked", "not signed in", "in progress"]

SIGNED_IN: Literal["signed in"] = "signed in"
SIGNED_OUT: Literal["signed out"] = "signed out"
CHECK_FAILED: Literal["check failed"] = "check failed"
NONCE_S = 120  # a cookie ending within 2 min is a sign-in nonce, not the session


class AuthCheck(Struct, frozen=True):
    origin: str
    status: int | None
    verdict: AuthVerdict
    detail: str


class CookieHostSummary(Struct, frozen=True):
    host: str
    earliest_expiry: float | None = None
    has_cookies: bool = False


class CookieReport(Struct, frozen=True):
    hosts: tuple[CookieHostSummary, ...] = ()
    skipped_nonces: int = 0


class SessionSummary(Struct, frozen=True):
    cookies: dict[str, tuple[int, float | None]]
    local_storage: dict[str, int]


class RefusedHost(Struct, frozen=True):
    host: str
    methods: tuple[str, ...]
    rules: tuple[str, ...]
    suggest_auth_host: bool = False


class RefusedSummary(Struct, frozen=True):
    hosts: tuple[RefusedHost, ...] = ()
    background_count: int = 0
    background_hosts: tuple[str, ...] = ()


class PersonaAuthStatus(Struct, frozen=True):
    """One persona's sign-in status: rendered by views/setup.py and emitted by `auth status --json`."""

    name: str
    state: PersonaState = "checked"
    checks: tuple[AuthCheck, ...] = ()
    cookies: CookieReport | None = None
    warm_until: float | None = None
    checked_at: float = 0.0

    @property
    def signed_in(self) -> bool:
        return self.state == "checked" and bool(self.checks) and all(c.verdict == SIGNED_IN for c in self.checks)


class LoginResult(Struct, frozen=True):
    status: PersonaAuthStatus
    refused: RefusedSummary = RefusedSummary()
    suggested_check_path: str | None = None
    learned: tuple[str, ...] = ()  # sign-in hosts this login learned (app.auth_hosts unset)

    @property
    def ok(self) -> bool:
        return self.status.signed_in


def summarize_storage(cookies: Sequence[Mapping[str, Any]], origins: Sequence[Mapping[str, Any]]) -> SessionSummary:
    jar: dict[str, tuple[int, float | None]] = {}
    for c in cookies:
        domain, ends = str(c.get("domain", "")), float(c.get("expires", -1))
        n, first = jar.get(domain, (0, None))
        jar[domain] = (n + 1, first if ends <= 0 else min(ends, first or ends))
    stored = {str(o.get("origin", "")): len(o.get("localStorage", [])) for o in origins}
    return SessionSummary(cookies=jar, local_storage=stored)


def summarize_cookies(jar: Sequence[tuple[str, float]], hosts: Sequence[str], now: float) -> CookieReport:
    """Per host of the app's origins and [app] auth_hosts, the earliest expiry of non-nonce cookies sent to it."""

    def sent(domain: str, host: str) -> bool:
        d = domain.lstrip(".").lower()
        return host == d or host.endswith(f".{d}")

    rows, nonces = list[CookieHostSummary](), set[int]()
    for host in dict.fromkeys(h.lower() for h in hosts):
        mine = [(i, e) for i, (d, e) in enumerate(jar) if sent(d, host)]
        nonces |= {i for i, e in mine if 0 < e < now + NONCE_S}
        ends = [e for i, e in mine if i not in nonces and e > 0]
        kept = any(i not in nonces for i, _ in mine)
        rows.append(CookieHostSummary(host=host, earliest_expiry=min(ends) if ends else None, has_cookies=kept))
    return CookieReport(hosts=tuple(rows), skipped_nonces=len(nonces))


def classify_refused(blocked: Sequence[tuple[str, str, str, bool]]) -> RefusedSummary:
    """Classify refused sign-in requests (rule, host, method, is_nav_or_auth) into actionable hosts vs telemetry."""
    quiet = [h for r, h, _, nav in blocked if r == "staging_hosts" and not nav]
    loud = [(r, h, m) for r, h, m, nav in blocked if r != "staging_hosts" or nav]
    hosts = [
        RefusedHost(
            host=host,
            methods=tuple(sorted({m for _, h, m in loud if h == host})),
            rules=(rules := tuple(sorted({r for r, h, _ in loud if h == host}))),
            suggest_auth_host="staging_hosts" in rules,
        )
        for host in dict.fromkeys(h for _, h, _ in loud)
    ]
    return RefusedSummary(hosts=tuple(hosts), background_count=len(quiet), background_hosts=tuple(dict.fromkeys(quiet)))


def expiry_text(cookies: Mapping[str, tuple[int, float | None]], now: float) -> str:
    ends = [e for _, e in cookies.values() if e is not None]
    if not ends:
        return "session cookie (it ends when the browser closes)" if cookies else "no cookies"
    left = min(ends) - now
    when = datetime.fromtimestamp(min(ends)).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    return f"{when} ({'expired' if left <= 0 else f'in {left // 3600:.0f} h {left % 3600 // 60:.0f} min'})"


def session_text(summary: SessionSummary, now: float) -> str:
    jar = (
        "; ".join(
            f"{d} {n} ({'session' if e is None else expiry_text({d: (n, e)}, now)})"
            for d, (n, e) in sorted(summary.cookies.items())
        )
        or "none"
    )
    kept = "; ".join(f"{o} {n} keys" for o, n in sorted(summary.local_storage.items())) or "none"
    return f"cookies: {jar}; localStorage: {kept}; earliest cookie expiry: {expiry_text(summary.cookies, now)}"
