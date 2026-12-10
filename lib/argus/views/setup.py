"""Text for `admin setup`, `admin doctor` and `admin clean-diag`: guard_policy.json (spec section 11.3), the Claude
Code permission rules, the doctor report, the latency table (spec section 12.4) and CLEAN_DIAG.json. Pure: the
callers read and write the files."""

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from argus.core.config import DenyConfig, GuardPolicy, WorkspaceConfig
from argus.store.approvals import TTL_MS
from argus.store.grafana import GrafanaSource

MASK_PATTERNS = ("(?i)(authorization|cookie|set-cookie|x-api-key)\\s*[:=]\\s*\\S+", "(?i)bearer\\s+[a-z0-9._-]+")
# The only `acli jira` commands the guard lets run raw: leaf reads, so no word after one is a subcommand.
_ACLI_READS = ["workitem view", "workitem search", "workitem list-watchers", "workitem comment list"]
_ACLI_READS += ["workitem link list", "workitem attachment list", "project list", "project view", "auth status"]
JIRA = {
    "acli_read_commands": _ACLI_READS,
    "mcp_tool_patterns": ["mcp__*jira*", "mcp__*atlassian*"],
    "mcp_read_tools": [],
}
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
FIELD_EXPORT = "jira_fields.json"  # Jira's field list as the user saved it, in .argus/: doctor checks ids against it
CHECKS = {  # doctor check, in report order -> (status when it fails, what to do)
    "python": ("FAIL", "3.12 or newer is needed"),
    "sqlite": ("FAIL", "SQLite 3.38+ with the FTS5 trigram tokenizer is needed"),
    "wheels": ("FAIL", "missing: run uv sync --frozen"),
    "workspace": ("FAIL", "a Windows drive (DrvFS): move the workspace into the Linux filesystem"),
    "config": ("FAIL", "fix it, or run argus admin setup"),
    "policy": ("WARN", "guard_policy.json is stale: run argus admin setup"),
    "deny list": ("WARN", "check [deny] in config.toml, then argus admin setup --deny-reviewed"),
    "browser dir": ("FAIL", "must be empty: only the system browser channel is used"),
    "ms-playwright": ("WARN", "exists: Playwright's browser cache is never used, and left alone"),
    "browser channel": ("FAIL", "not installed: install it, or set [browser] channel"),
    "acli": ("WARN", "not on PATH: Jira reads fail"),
    "jira fields": ("WARN", f"save Jira's field list (<site>/rest/api/3/field, signed in) as .argus/{FIELD_EXPORT}"),
    "vault key": ("FAIL", "must be mode 0600 and yours"),
    "persona sign-ins": ("WARN", "not signed in: argus auth login <persona>, for each one listed"),
    "socket dir": ("FAIL", "must be mode 0700 and yours"),
    "daemon": ("WARN", "any argus command starts it"),
    "python3 for hooks": ("FAIL", "not on PATH: the guard cannot run"),
    "permission mode": ("WARN", "defaultMode bypassPermissions: the mint prompt may be skipped"),
    "git ignore": ("WARN", "run argus admin setup, which adds it to .git/info/exclude"),
    "guard script": ("WARN", "not found: the guard self-test is skipped"),
    "guard self-test": ("FAIL", "the guard let an explorer run a coordinator command (agent.scope)"),
}


def deny_entries(d: DenyConfig) -> tuple[object, ...]:
    return (d.routes, d.graphql_operations, d.http)


def guard_policy(
    cfg: WorkspaceConfig, previous: GuardPolicy | None, data_dir: Path, *, reviewed_ms: int | None = None
) -> tuple[str, int]:
    """(guard_policy.json text, its deny.reviewed_ms). A review is kept only while the deny entries are unchanged."""
    same = previous is not None and deny_entries(previous.deny) == deny_entries(cfg.deny)
    reviewed = reviewed_ms if reviewed_ms is not None else previous.deny.reviewed_ms if previous and same else 0
    tools, deny = cfg.grafana.tools, cfg.deny
    doc = {
        "version": 1,
        "staging_hosts": cfg.app.staging_hosts,
        "auth_hosts": cfg.app.auth_hosts,
        "deny": {"reviewed_ms": reviewed, "routes": deny.routes, "graphql_operations": deny.graphql_operations}
        | {"http": [{"method": h.method, "path": h.path} for h in deny.http]},
        "jira": JIRA,
        "grafana": {
            "mcp_tool_patterns": [f"mcp__*{cfg.grafana.server}*"],
            "read_tools": [tools.list_datasources, tools.query_loki],
        }
        | {"limit_key": tools.limit, "max_limit": 50, "range_keys": [tools.start, tools.end], "max_range_s": 3600},
        "secrets": {
            "deny_paths": [".argus/vault/", ".argus/approvals/", f"{data_dir}/"],
            "mask_patterns": MASK_PATTERNS,
        },
        "approvals": {"dir": ".argus/approvals", "ttl_s": TTL_MS // 1000},
        "breaker": {"max_consecutive_failures": 5},
    }
    return json.dumps(doc, indent=2) + "\n", reviewed


def settings_rules(cfg: WorkspaceConfig, argus_dir: Path, data_dir: Path) -> dict[str, list[str]]:
    """Commands of argus and the read-only Grafana tools run without a prompt; minting a Jira approval and
    rewriting the guard policy (`admin setup`) always ask. Read rules also bind Grep and Glob, so they deny the
    secret folders the guard fences ('//' starts an absolute path in a permission rule)."""
    g = cfg.grafana
    allow = ["Bash(argus:*)", g.mcp_name(g.tools.list_datasources), g.mcp_name(g.tools.query_loki)]
    secret = [argus_dir / "vault", argus_dir / "approvals", data_dir]
    deny = [f"Read(/{d.resolve()}/**)" for d in secret] + [f"Read(/{(argus_dir / 'guard_policy.json').resolve()})"]
    return {"allow": allow, "ask": ["Bash(argus bug publish --mint:*)", "Bash(argus admin setup:*)"], "deny": deny}


def merge_settings(existing: object, rules: Mapping[str, list[str]]) -> dict[str, Any]:
    """The settings with the rules added where missing; nothing is removed. ValueError for a malformed file."""
    perms = existing.get("permissions", {}) if isinstance(existing, dict) else None
    if not isinstance(perms, dict) or not all(isinstance(perms.get(k, []), list) for k in rules):
        raise ValueError("expected a JSON object whose permissions hold lists of rules")
    merged = {k: perms.get(k, []) + [r for r in rules[k] if r not in perms.get(k, [])] for k in rules}
    return {**existing, "permissions": perms | merged} if isinstance(existing, dict) else {}


def _named(name: str, uid: str) -> str:
    return f"{name!r} (uid {uid})" if name else f"uid {uid}"


def grafana_sources(doc: object, service_label: str, picks: Sequence[str] = ()) -> list[tuple[GrafanaSource, str]]:
    """The Loki and Tempo sources of a list_datasources reply (a list, or {"datasources": [...]}), each with its
    name. A kind with several sources needs exactly one of them picked by uid or name; ValueError otherwise, or
    for a pick that matches no Loki or Tempo source."""
    items = doc.get("datasources") if isinstance(doc, dict) else doc
    usable = [d for d in items if isinstance(d, dict) and d.get("uid")] if isinstance(items, list) else []
    found = {(str(d["uid"]), str(d.get("name") or "")): d["type"] for d in usable if d.get("type") in ("loki", "tempo")}
    if not found:
        raise ValueError("no Loki or Tempo datasource in the list")
    if unknown := [p for p in picks if not any(p in s for s in found)]:
        raise ValueError(f"{', '.join(unknown)} names no Loki or Tempo datasource in the list")
    out = []
    for kind in sorted(set(found.values())):
        every = [s for s, k in found.items() if k == kind]
        chosen = [s for s in every if set(s) & set(picks)] if len(every) > 1 else every
        if len(chosen) != 1:
            listed = "; ".join(_named(name, uid) for uid, name in every)
            raise ValueError(f"{len(every)} {kind} datasources, pick one with --uid <uid> or --name <name>: {listed}")
        out.append((GrafanaSource(kind=kind, datasource_uid=chosen[0][0], service_label=service_label), chosen[0][1]))
    return out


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


def doctor_report(found: Mapping[str, tuple[bool, str]], *, version: str = "") -> tuple[str, bool]:
    """('doctor: N PASS, ...', the argus version, and one line per check, whether any check FAILed)."""
    rows = [
        ("PASS", n, found[n][1]) if found[n][0] else (*CHECKS[n][:1], n, f"{found[n][1]}: {CHECKS[n][1]}")
        for n in CHECKS
        if n in found
    ]
    tally = ", ".join(f"{sum(r[0] == s for r in rows)} {s}" for s in ("PASS", "WARN", "FAIL"))
    lines = [f"doctor: {tally}", *([version] if version else []), *(f"{s} {n}: {d}" for s, n, d in rows)]
    return "\n".join(lines), any(r[0] == "FAIL" for r in rows)


def jira_fields(mapped: Mapping[str, str], export: object) -> tuple[bool, str]:
    """[jira.fields] (role -> id) against Jira's field list, a JSON list of {id, name}: each id must be in it."""
    items = export if isinstance(export, list) else []
    names = {d["id"]: str(d.get("name", "")) for d in items if isinstance(d, dict) and isinstance(d.get("id"), str)}
    if not names:
        return False, "not checked: expected a JSON list of {id, name}"
    if missing := [f"{r} = {f}" for r, f in mapped.items() if f not in names]:
        return False, f"not in Jira's field list: {', '.join(missing)}"
    return True, ", ".join(f"{r} = {f} ({names[f]})" for r, f in mapped.items())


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


def auth_status(found: Mapping[str, Sequence[tuple[str, bool, int]]]) -> str:
    """`auth status`: per persona, each origin's check (origin, signed in, HTTP status); none when not signed in."""
    lines = []
    for p, checks in found.items():
        lines += [f"{p} {origin}: {'signed in' if ok else 'signed out'} (HTTP {code})" for origin, ok, code in checks]
        lines += [] if checks else [f"{p}: not signed in\nnext: argus auth login {p}"]
    return "\n".join(lines) + "\n"
