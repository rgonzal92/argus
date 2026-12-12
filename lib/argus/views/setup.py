"""Text for `admin setup`, `admin doctor` and `admin clean-diag`: the setup summary, the doctor report, the latency
table (spec section 12.4) and CLEAN_DIAG.json. Pure: callers build policy and run checks."""

import json
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from argus.core.auth import (
    CHECK_FAILED,
    SIGNED_IN,
    CookieReport,
    LoginResult,
    PersonaAuthStatus,
    RefusedSummary,
    expiry_text,
    session_text,
)
from argus.core.models import DoctorCheck, GrafanaSource
from argus.core.policy import FIELD_EXPORT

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
    hosts: Sequence[str],
) -> str:
    """The Grafana step is next only while no source is stored; `excluded` is the git exclude file .argus/ was
    just added to."""
    review = "reviewed" if reviewed_ms else "NOT reviewed: check [deny], then argus admin setup --deny-reviewed"
    how = "merged into" if wrote else "proposed for (not written; --write-settings merges them, never removes)"
    lines = [f"wrote {policy} (deny list {review})"]
    lines.append(f"argus writes only to {', '.join(hosts)} (app.staging_hosts, or base_url's host)")
    lines += [f"permission rules {how} {settings}:"]
    lines += [f"  {kind} {rule}" for kind, found in rules.items() for rule in found]
    held = "now holds" if wrote else "would get (with --write-settings)"
    lines += [f'sandbox.excludedCommands {held} "argus" and "argus *": the Bash sandbox, when on, lets argus out']
    lines += [f"added .argus/ to {excluded}: git ignores argus's files here"] if excluded else []
    if stored:
        return "\n".join([*lines, "grafana sources kept: " + ", ".join(f"{s.kind} {s.datasource_uid}" for s in stored)])
    return "\n".join(
        [
            *lines,
            f"next: call {rules['allow'][1]} with {{}}, save its reply to a file, then"
            " argus admin setup --grafana @<file>",
        ]
    )


class CheckKind(StrEnum):
    """Typed doctor check kinds: mypy rejects typos and doctor_report prints every check it receives."""

    PYTHON = "python"
    SQLITE = "sqlite"
    WHEELS = "wheels"
    WORKSPACE = "workspace"
    CONFIG = "config"
    POLICY = "policy"
    DENY_LIST = "deny list"
    BROWSER_DIR = "browser dir"
    MS_PLAYWRIGHT = "ms-playwright"
    BROWSER_CHANNEL = "browser channel"
    ACLI = "acli"
    JIRA_FIELDS = "jira fields"
    VAULT_KEY = "vault key"
    VAULT_DIR = "vault dir"
    DATA_DIR = "data dir"
    APPROVALS = "approvals"
    PERSONA_SIGN_INS = "persona sign-ins"
    SOCKET_DIR = "socket dir"
    DAEMON = "daemon"
    PYTHON3_FOR_HOOKS = "python3 for hooks"
    PERMISSION_MODE = "permission mode"
    GIT_IGNORE = "git ignore"
    GUARD_SCRIPT = "guard script"
    GUARD_SELF_TEST = "guard self-test"
    PLUGIN_COPY = "plugin copy"
    SANDBOX = "sandbox"
    SANDBOX_EXCLUSION = "sandbox exclusion"


_CHECK_RULES: dict[CheckKind, tuple[Literal["PASS", "WARN", "FAIL"], str]] = {
    CheckKind.PYTHON: ("FAIL", "3.12 or newer is needed"),
    CheckKind.SQLITE: ("FAIL", "SQLite 3.38+ with the FTS5 trigram tokenizer is needed"),
    CheckKind.WHEELS: ("FAIL", "missing: run uv sync --frozen"),
    CheckKind.WORKSPACE: ("FAIL", "a Windows drive (DrvFS): move the workspace into the Linux filesystem"),
    CheckKind.CONFIG: ("FAIL", "fix it, or run argus admin setup"),
    CheckKind.POLICY: ("WARN", "guard_policy.json is stale: run argus admin setup"),
    CheckKind.DENY_LIST: ("WARN", "check [deny] in config.toml, then argus admin setup --deny-reviewed"),
    CheckKind.BROWSER_DIR: ("FAIL", "must be empty: only the system browser channel is used"),
    CheckKind.MS_PLAYWRIGHT: ("PASS", "exists: Playwright's browser cache is never used, and left alone"),
    CheckKind.BROWSER_CHANNEL: ("FAIL", "not installed: install it, or set [browser] channel"),
    CheckKind.ACLI: ("WARN", "not on PATH: Jira reads fail"),
    CheckKind.JIRA_FIELDS: (
        "WARN",
        f"hydrate one ticket, or save Jira's field list (<site>/rest/api/3/field, signed in) as .argus/{FIELD_EXPORT}",
    ),
    CheckKind.VAULT_KEY: ("FAIL", "must be mode 0600 and yours"),
    CheckKind.VAULT_DIR: ("FAIL", "must be a real folder of yours that only you can open (0700)"),
    CheckKind.DATA_DIR: ("FAIL", "must be a real folder of yours that nobody else can write (no group or other w)"),
    CheckKind.APPROVALS: ("FAIL", "must be a real folder of yours that only you can open (0700)"),
    CheckKind.PERSONA_SIGN_INS: (
        "WARN",
        "argus auth login <persona>, sign in, then close the window when the app has loaded",
    ),
    CheckKind.SOCKET_DIR: ("FAIL", "must be mode 0700 and yours"),
    CheckKind.DAEMON: ("WARN", "any argus command starts it"),
    CheckKind.PYTHON3_FOR_HOOKS: ("FAIL", "not on PATH: the guard cannot run"),
    CheckKind.PERMISSION_MODE: ("WARN", "defaultMode bypassPermissions: the mint prompt may be skipped"),
    CheckKind.GIT_IGNORE: ("WARN", "run argus admin setup, which adds it to .git/info/exclude"),
    CheckKind.GUARD_SCRIPT: ("WARN", "not found: the guard self-test is skipped"),
    CheckKind.GUARD_SELF_TEST: ("FAIL", "the guard let an explorer run a coordinator command (agent.scope)"),
    CheckKind.PLUGIN_COPY: (
        "WARN",
        "differs from this checkout: claude plugin marketplace update argus && claude plugin update argus@argus,"
        " then /reload-plugins (or restart Claude Code)",
    ),
    CheckKind.SANDBOX: (
        "WARN",
        "Bash runs unconfined: sudo apt install bubblewrap socat, then argus admin setup --write-settings --sandbox",
    ),
    CheckKind.SANDBOX_EXCLUSION: (
        "FAIL",
        "argus cannot reach its daemon from Claude Code's Bash: have the human type"
        " `! argus admin setup --write-settings` once (it adds the sandbox exclusion; nothing else needs a retry)",
    ),
}


def doctor_check(kind: CheckKind, ok: bool, detail: str, *, name: str = "") -> DoctorCheck:
    """Build one typed `admin doctor` outcome from its `CheckKind` rule."""
    fail_status, hint = _CHECK_RULES[kind]
    shown = detail if ok else f"{detail}: {hint}"
    return DoctorCheck(name=name or kind.value, status="PASS" if ok else fail_status, detail=shown)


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

IN_PROGRESS = "sign-in in progress: close the browser window to finish"
NO_SUGGESTION = (
    "no check to suggest: no GET the app made while you signed in answered differently without a session. Pick an"
    " authenticated GET that answers 2xx only signed in (a current-user endpoint); for a GraphQL-only app, a POST"
    " check: check_method, check_body and check_expect (see [auth] in config.example.toml)"
)
__all__ = [
    "BENCH_ROWS",
    "IN_PROGRESS",
    "NO_SUGGESTION",
    "CheckKind",
    "auth_status",
    "bench_table",
    "clean_diag_text",
    "cookie_hosts_text",
    "doctor_check",
    "doctor_report",
    "expiry_text",
    "first_auth_problem",
    "grafana_stored",
    "login_next",
    "refused_hosts_text",
    "session_text",
    "setup_report",
    "signed_in",
]


def login_next(persona: str) -> str:
    return f"argus auth login {persona}, sign in in its window, then close the window when the app has loaded"


def cookie_hosts_text(report: CookieReport, now: float) -> str:
    """Format a CookieReport per host, local time, with the skipped-nonce count."""

    def when(t: float) -> str:
        day = datetime.fromtimestamp(t).date() != datetime.fromtimestamp(now).date()
        return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M" if day else "%H:%M")

    parts = []
    for h in report.hosts:
        exp = h.earliest_expiry
        val = f"earliest {when(exp)}" if exp else "session only" if h.has_cookies else "none"
        parts.append(f"{h.host} {val}")
    return f"cookies: {'; '.join(parts)} ({report.skipped_nonces} cookies ending within 2 min skipped)"


def refused_hosts_text(summary: RefusedSummary) -> list[str]:
    """Format a RefusedSummary into actionable host hints and one ignored-telemetry line."""
    lines: list[str] = []
    for h in summary.hosts:
        methods = ", ".join(h.methods)
        if h.suggest_auth_host:
            lines.append(f"{methods} to {h.host} refused: add {h.host} to [app] auth_hosts")
        else:
            lines.append(f"{methods} to {h.host} refused by {', '.join(h.rules)}")
    if summary.background_count:
        to = ", ".join(summary.background_hosts)
        n = summary.background_count
        lines.append(f"ignored: {n} background writes to {to} (telemetry and the like are never sent)")
    return lines


def _warm_clock(ts: float | None) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts is not None else ""


def _checks(p: PersonaAuthStatus) -> list[str]:
    return [
        f"{p.name} {c.origin}: {c.verdict}: {c.detail}"
        if c.verdict == CHECK_FAILED
        else f"{p.name} {c.origin}: {c.verdict} ({c.detail})"
        for c in p.checks
    ]


def first_auth_problem(p: PersonaAuthStatus | None, fallback: str = "no reply") -> str:
    """One-line reason a persona failed `auth status`, for `admin doctor`."""
    if p is None:
        return fallback
    if p.state == "in progress":
        return IN_PROGRESS
    if p.state != "checked":
        return p.state
    for line, c in zip(_checks(p), p.checks, strict=True):
        if c.verdict != SIGNED_IN:
            return line
    return fallback


BROWSER_CHECK = (
    "a page of the app still landed on a sign-in page: sign in until the app has loaded, or, if it was signed in,"
    " set [auth] check_path to an authenticated GET (see config.example.toml)"
)


def signed_in(result: LoginResult, check_path: str) -> str:
    """`auth login`'s reply: per-origin check results, cookies, Warm profile deadline, refused hosts and check hint."""
    p = result.status
    if result.ok:
        hint, step = [], f"argus auth status {p.name}"
    elif not check_path:
        hint, step = [BROWSER_CHECK], login_next(p.name)
    else:
        hint = ["the [auth] check did not say signed in: check_path or check_method may not fit this app"]
        sugg = result.suggested_check_path
        hint += [f'suggested: [auth] check_path = "{sugg}"'] if sugg else [NO_SUGGESTION]
        step = f"set [auth] check_path in .argus/config.toml, then argus auth status {p.name}"
    cookies = cookie_hosts_text(p.cookies, p.checked_at) if p.cookies is not None else ""
    warm = _warm_clock(p.warm_until)
    return "\n".join(
        [
            "window closed; visiting the app's origins in the background (no new window)",
            f"saved {p.name}'s sign-in: the state is in the vault, the browser profile in argus's data folder",
            *_checks(p),
            cookies,
            *([f"argus keeps the profile warm until {warm}"] if warm else []),
            *([f"learned sign-in hosts: {', '.join(result.learned)}"] if result.learned else []),
            *refused_hosts_text(result.refused),
            *hint,
            f"next: {step}",
        ]
    )


def auth_status(rows: Sequence[PersonaAuthStatus], check_path: str) -> tuple[str, bool]:
    """`auth status`: per persona, origin checks, cookies per host and Warm profile deadline; whether all ok."""
    lines, ok = [], True
    for p in rows:
        if p.state != "checked":
            shown = IN_PROGRESS if p.state == "in progress" else p.state
            lines += [f"{p.name}: {shown}"] + ([] if p.state == "in progress" else [f"next: {login_next(p.name)}"])
            ok = False
            continue
        warm = _warm_clock(p.warm_until)
        warm_s = f"; argus keeps the profile warm until {warm}" if warm else ""
        cookies = cookie_hosts_text(p.cookies, p.checked_at) if p.cookies is not None else ""
        lines += [*_checks(p), f"{p.name}: {cookies}{warm_s}"]
        if not p.signed_in:
            ok = False
            what = "check [auth] check_path and check_method" if check_path else "set [auth] check_path"
            lines.append(f"next: {login_next(p.name)}, or {what} if it is signed in")
    return "\n".join(lines or ["no personas: add [[auth.personas]] to .argus/config.toml"]) + "\n", ok
