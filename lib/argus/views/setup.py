"""Text for `admin setup`, `admin doctor` and `admin clean-diag`: the setup summary, the doctor report, the latency
table (spec section 12.4) and CLEAN_DIAG.json. Pure: callers build policy and run checks."""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

import msgspec

from argus.core.models import DoctorCheck, GrafanaSource

# Spec 12.4: (path, roadmap budget, wall-clock ceiling tests/test_latency_budgets.py asserts, measurement key).
BENCH_ROWS = (
    ("Hook, project without argus (shell pre-gate)", "n/a", "5 ms", "gate"),
    ("Hook, argus project", "10 ms", "30 ms", "guard"),
    ("Thin CLI round trip", "15 ms", "40 ms", "thin"),
    ("--no-daemon store command", "40 ms", "120 ms", "no_daemon"),
    ("Daemon: decode and dispatch one request", "2 ms", "n/a", "decode"),
    ("Impact query", "5 ms", "n/a", "impact"),
    ("Locator cache hit", "5 ms", "n/a", "locator"),
    ("Bug search, three tiers", "1.5 ms", "n/a", "bug_search"),
)


def _named(name: str, uid: str) -> str:
    return f"{name!r} (uid {uid})" if name else f"uid {uid}"


def grafana_stored(found: Sequence[tuple[GrafanaSource, str]]) -> str:
    return "grafana sources stored: " + ", ".join(f"{s.kind} {_named(name, s.datasource_uid)}" for s, name in found)


def setup_report(
    policy: Path,
    reviewed_ms: int,
    rules: Mapping[str, list[str]],
    settings: Path,
    wrote: bool,
    *,
    stored: Sequence[GrafanaSource] = (),
    excluded: Path | None = None,
) -> str:
    """The Grafana step is next only while no source is stored; `excluded` is the git exclude file .argus/ was
    just added to."""
    review = "reviewed" if reviewed_ms else "NOT reviewed: check [deny], then argus admin setup --deny-reviewed"
    how = "merged into" if wrote else "proposed for (not written; --write-settings merges them, never removes)"
    lines = [f"wrote {policy} (deny list {review})", f"permission rules {how} {settings}:"]
    lines += [f"  {kind} {rule}" for kind, found in rules.items() for rule in found]
    lines += [f"added .argus/ to {excluded}: git ignores argus's files here"] if excluded else []
    if stored:
        return "\n".join([*lines, "grafana sources kept: " + ", ".join(f"{s.kind} {s.datasource_uid}" for s in stored)])
    return "\n".join(
        [*lines, f"next: call {rules['allow'][1]} with {{}}, pipe its reply to argus admin setup --grafana -"]
    )


def doctor_report(checks: Sequence[DoctorCheck], *, version: str = "") -> tuple[str, bool]:
    """('doctor: N PASS, ...', the argus version, and one line per check, whether any check FAILed)."""
    tally = ", ".join(f"{sum(c.status == s for c in checks)} {s}" for s in ("PASS", "WARN", "FAIL"))
    lines = [f"doctor: {tally}", *([version] if version else []), *(f"{c.status} {c.name}: {c.detail}" for c in checks)]
    return "\n".join(lines), any(c.status == "FAIL" for c in checks)


def bench_table(measured: Mapping[str, float | None]) -> str:
    """The spec 12.4 table with this machine's means; asserts nothing."""
    rows = [
        "| Path | Roadmap budget | Measured here (mean) | Wall-clock ceiling the test asserts |",
        "|---|---|---|---|",
    ]
    for path, budget, ceiling, key in BENCH_ROWS:
        ms = measured.get(key)
        rows.append(f"| {path} | {budget} | {'n/a' if ms is None else f'{ms:.2f} ms'} | {ceiling} |")
    return "\n".join(rows)


def clean_diag_text(counts: Mapping[str, int]) -> str:
    return json.dumps(dict(counts), indent=2, sort_keys=True) + "\n"


# ---------------------------------------------------------------- sign-in (`auth login`, `auth status`)

SIGNED_IN, CHECK_FAILED = "signed in", "check failed"  # browser_pool's verdicts (views cannot import it)
IN_PROGRESS = "sign-in in progress: close the browser window to finish"


def login_next(persona: str) -> str:
    return f"argus auth login {persona}, sign in in its window, then close the window when the app has loaded"


class SignIn(msgspec.Struct, frozen=True, kw_only=True):
    """One persona's sign-in: its checks as (origin, verdict, detail), or `state` when it has none."""

    name: str
    checks: tuple[tuple[str, str, str], ...] = ()
    cookies: str = ""  # cookie_hosts
    warm_until: str = ""  # until when argus keeps its browser profile warm, when it does
    state: str = ""  # IN_PROGRESS, or 'not signed in'


def expiry_text(cookies: Mapping[str, tuple[int, float | None]], now: float) -> str:
    """The earliest expiry of a sign-in's cookies (domain -> (count, earliest expiry or None)), local time."""
    ends = [e for _, e in cookies.values() if e is not None]
    if not ends:
        return "session cookie (it ends when the browser closes)" if cookies else "no cookies"
    left = min(ends) - now
    when = datetime.fromtimestamp(min(ends)).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    return f"{when} ({'expired' if left <= 0 else f'in {left // 3600:.0f} h {left % 3600 // 60:.0f} min'})"


NONCE_S = 120  # a cookie ending this soon is a sign-in nonce, not the session


def cookie_hosts(jar: Sequence[tuple[str, float]], hosts: Sequence[str], now: float) -> str:
    """Per host of the app's origins and [app] auth_hosts, the earliest expiry of the cookies sent to it (jar: each
    cookie's domain and expiry, -1 for a session cookie), local time. Cookies ending within NONCE_S are counted,
    not shown; other hosts' cookies (telemetry, analytics) are left out."""

    def sent(domain: str, host: str) -> bool:
        d = domain.lstrip(".").lower()
        return host == d or host.endswith(f".{d}")

    def when(t: float) -> str:
        day = datetime.fromtimestamp(t).date() != datetime.fromtimestamp(now).date()
        return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M" if day else "%H:%M")

    parts, nonces = [], set[int]()
    for host in dict.fromkeys(h.lower() for h in hosts):
        mine = [(i, e) for i, (d, e) in enumerate(jar) if sent(d, host)]
        nonces |= {i for i, e in mine if 0 < e < now + NONCE_S}
        ends = [e for i, e in mine if i not in nonces and e > 0]
        kept = any(i not in nonces for i, _ in mine)
        parts.append(f"{host} {f'earliest {when(min(ends))}' if ends else 'session only' if kept else 'none'}")
    skipped = f" ({len(nonces)} cookies ending within 2 min skipped)"  # sign-in nonces; 0 says it was checked
    return f"cookies: {'; '.join(parts)}{skipped}"


def session_text(cookies: Mapping[str, tuple[int, float | None]], storage: Mapping[str, int], now: float) -> str:
    """The masked summary of a sign-in argus logs: per cookie domain its count and earliest expiry, the origins with
    localStorage and their key counts. Never a value or a name."""
    jar = [
        f"{domain} {n} ({'session' if e is None else expiry_text({domain: (n, e)}, now)})"
        for domain, (n, e) in sorted(cookies.items())
    ]
    kept = [f"{origin} {n} keys" for origin, n in sorted(storage.items())]
    return (
        f"cookies: {'; '.join(jar) or 'none'}; localStorage: {'; '.join(kept) or 'none'}; "
        f"earliest cookie expiry: {expiry_text(cookies, now)}"
    )


def refused_hosts(blocked: Sequence[tuple[str, str, str, bool]]) -> list[str]:
    """What sign-in's network layer refused, as (rule, host, method, whether it was a navigation, a form submission
    or a sign-in call): one line per host, the host only. Such a write refused for not being on a staging host is
    a sign-in host missing from [app] auth_hosts (every host of a single sign-on chain must be listed); the other
    writes refused so (telemetry beacons and the like) are counted on one line."""
    quiet = [h for r, h, _, nav in blocked if r == "staging_hosts" and not nav]
    loud = [(r, h, m) for r, h, m, nav in blocked if r != "staging_hosts" or nav]
    lines = []
    for host in dict.fromkeys(h for _, h, _ in loud):
        rules = {r for r, h, _ in loud if h == host}
        methods = ", ".join(sorted({m for _, h, m in loud if h == host}))
        if "staging_hosts" in rules:
            lines.append(f"{methods} to {host} refused: add {host} to [app] auth_hosts")
        else:
            lines.append(f"{methods} to {host} refused by {', '.join(sorted(rules))}")
    if quiet:
        to = ", ".join(dict.fromkeys(quiet))
        lines.append(f"ignored: {len(quiet)} background writes to {to} (telemetry and the like are never sent)")
    return lines


NO_SUGGESTION = (
    "no check to suggest: no GET the app made while you signed in answered differently without a session. Pick an"
    " authenticated GET that answers 2xx only signed in (a current-user endpoint); for a GraphQL-only app, a POST"
    " check: check_method, check_body and check_expect (see [auth] in config.example.toml)"
)


def _checks(p: SignIn) -> list[str]:
    return [f"{p.name} {o}: {v} ({d})" if v != CHECK_FAILED else f"{p.name} {o}: {v}: {d}" for o, v, d in p.checks]


def signed_in(p: SignIn, refused: Sequence[str], suggested: str | None) -> str:
    """`auth login`'s reply, once the window is closed and every origin visited: the [auth] check's real verdict per
    origin and, when it is not signed in, a check_path that answers differently with and without the session."""
    if all(v == SIGNED_IN for _, v, _ in p.checks):
        hint, step = [], f"argus auth status {p.name}"
    else:
        hint = ["the [auth] check did not say signed in: check_path or check_method may not fit this app"]
        hint += [f'suggested: [auth] check_path = "{suggested}"'] if suggested else [NO_SUGGESTION]
        step = f"set [auth] check_path in .argus/config.toml, then argus auth status {p.name}"
    return "\n".join(
        [
            "window closed; visiting the app's origins in the background (no new window)",
            f"saved {p.name}'s sign-in: the state is in the vault, the browser profile in argus's data folder",
            *_checks(p),
            p.cookies,
            *([f"argus keeps the profile warm until {p.warm_until}"] if p.warm_until else []),
            *refused,
            *hint,
            f"next: {step}",
        ]
    )


def auth_status(rows: Sequence[SignIn]) -> tuple[str, bool]:
    """`auth status`: per persona, each origin's check, its cookies per host and until when argus keeps its profile
    warm, or why it has no check; and whether every persona is signed in on every origin."""
    lines, ok = [], True
    for p in rows:
        if p.state:
            lines += [f"{p.name}: {p.state}"] + ([] if p.state == IN_PROGRESS else [f"next: {login_next(p.name)}"])
            ok = False
            continue
        warm = f"; argus keeps the profile warm until {p.warm_until}" if p.warm_until else ""
        lines += [*_checks(p), f"{p.name}: {p.cookies}{warm}"]
        if any(v != SIGNED_IN for _, v, _ in p.checks):
            ok = False
            lines.append(f"next: {login_next(p.name)}, or check [auth] check_path and check_method if it is signed in")
    return "\n".join(lines or ["no personas: add [[auth.personas]] to .argus/config.toml"]) + "\n", ok
