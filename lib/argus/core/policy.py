"""Canonical guard_policy.json generation, policy drift checks, Claude Code permission rules, Grafana datasource
selection and Jira field export validation (spec section 11.3). Pure: callers read and write files."""

import json
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from argus.core.config import DenyConfig, GuardPolicy, WorkspaceConfig
from argus.core.models import DoctorCheck, GrafanaSource

APPROVAL_TTL_MS = 300_000
MAX_GRAFANA_LIMIT = 50
MAX_GRAFANA_RANGE_S = 3600
BREAKER_MAX_FAILURES = 5
FIELD_EXPORT = "jira_fields.json"  # Jira's field list saved in .argus/: doctor checks [jira.fields] ids against it

MASK_PATTERNS = ("(?i)(authorization|cookie|set-cookie|x-api-key)\\s*[:=]\\s*\\S+", "(?i)bearer\\s+[a-z0-9._-]+")
# The only `acli jira` commands the guard lets run raw: leaf reads, so no word after one is a subcommand.
_ACLI_READS = [
    "workitem view",
    "workitem search",
    "workitem list-watchers",
    "workitem comment list",
    "workitem link list",
    "workitem attachment list",
    "project list",
    "project view",
    "auth status",
    "workitem create --generate-json",  # prints a template; ends in an option: those words only
]
JIRA: dict[str, list[str]] = {
    "acli_read_commands": _ACLI_READS,
    "mcp_tool_patterns": ["mcp__*jira*", "mcp__*atlassian*"],
    "mcp_read_tools": [],
}


def deny_entries(d: DenyConfig) -> tuple[object, ...]:
    return (d.routes, d.graphql_operations, d.http)


def build_policy_doc(cfg: WorkspaceConfig, data_dir: Path, *, reviewed_ms: int = 0) -> dict[str, Any]:
    """The complete guard_policy.json document for `cfg` and `data_dir`."""
    tools, deny = cfg.grafana.tools, cfg.deny
    return {
        "version": 1,
        "staging_hosts": list(cfg.app.staging_hosts),
        "auth_hosts": list(cfg.app.auth_hosts),
        "deny": {
            "reviewed_ms": reviewed_ms,
            "routes": list(deny.routes),
            "graphql_operations": list(deny.graphql_operations),
            "http": [{"method": h.method, "path": h.path} for h in deny.http],
        },
        "jira": JIRA,
        "grafana": {
            "mcp_tool_patterns": [f"mcp__*{cfg.grafana.server}*"],
            "read_tools": [tools.list_datasources, tools.query_loki],
            "bounded_tools": [tools.query_loki],
            "limit_key": tools.limit,
            "max_limit": MAX_GRAFANA_LIMIT,
            "range_keys": [tools.start, tools.end],
            "max_range_s": MAX_GRAFANA_RANGE_S,
        },
        "secrets": {
            "deny_paths": [".argus/vault/", ".argus/approvals/", f"{data_dir}/"],
            "mask_patterns": list(MASK_PATTERNS),
        },
        "approvals": {"dir": ".argus/approvals", "ttl_s": APPROVAL_TTL_MS // 1000},
        "breaker": {"max_consecutive_failures": BREAKER_MAX_FAILURES},
    }


def guard_policy(
    cfg: WorkspaceConfig, previous: GuardPolicy | None, data_dir: Path, *, reviewed_ms: int | None = None
) -> tuple[str, int]:
    """(guard_policy.json text, its deny.reviewed_ms). A review is kept only while the deny entries are unchanged."""
    same = previous is not None and deny_entries(previous.deny) == deny_entries(cfg.deny)
    reviewed = reviewed_ms if reviewed_ms is not None else previous.deny.reviewed_ms if previous and same else 0
    doc = build_policy_doc(cfg, data_dir, reviewed_ms=reviewed)
    return json.dumps(doc, indent=2) + "\n", reviewed


def policy_matches(existing_text: str, cfg: WorkspaceConfig, data_dir: Path) -> bool:
    """Whether `existing_text` agrees with `cfg` and `data_dir` across every policy section (keeping reviewed_ms)."""
    try:
        current = json.loads(existing_text)
    except ValueError:
        return False
    if not isinstance(current, dict):
        return False
    deny = current.get("deny")
    stamp = deny.get("reviewed_ms") if isinstance(deny, dict) else None
    reviewed = stamp if isinstance(stamp, int) and not isinstance(stamp, bool) else 0
    return current == build_policy_doc(cfg, data_dir, reviewed_ms=reviewed)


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


def jira_fields(mapped: Mapping[str, str], export: object) -> tuple[bool, str]:
    """[jira.fields] (role -> id) against Jira's field list, a JSON list of {id, name}: each id must be in it."""
    items = export if isinstance(export, list) else []
    names = {d["id"]: str(d.get("name", "")) for d in items if isinstance(d, dict) and isinstance(d.get("id"), str)}
    if not names:
        return False, "not checked: expected a JSON list of {id, name}"
    if missing := [f"{r} = {f}" for r, f in mapped.items() if f not in names]:
        return False, f"not in Jira's field list: {', '.join(missing)}"
    return True, ", ".join(f"{r} = {f} ({names[f]})" for r, f in mapped.items())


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
    PERSONA_SIGN_INS = "persona sign-ins"
    SOCKET_DIR = "socket dir"
    DAEMON = "daemon"
    PYTHON3_FOR_HOOKS = "python3 for hooks"
    PERMISSION_MODE = "permission mode"
    GIT_IGNORE = "git ignore"
    GUARD_SCRIPT = "guard script"
    GUARD_SELF_TEST = "guard self-test"
    PLUGIN_COPY = "plugin copy"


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
        f"save Jira's field list (<site>/rest/api/3/field, signed in) as .argus/{FIELD_EXPORT}",
    ),
    CheckKind.VAULT_KEY: ("FAIL", "must be mode 0600 and yours"),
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
}


def doctor_check(kind: CheckKind, ok: bool, detail: str, *, name: str = "") -> DoctorCheck:
    """Build one typed `admin doctor` outcome from its `CheckKind` rule."""
    fail_status, hint = _CHECK_RULES[kind]
    shown = detail if ok else f"{detail}: {hint}"
    return DoctorCheck(name=name or kind.value, status="PASS" if ok else fail_status, detail=shown)
