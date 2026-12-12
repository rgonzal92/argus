"""Canonical guard_policy.json generation and policy drift checks (spec section 11.3). Pure: callers read and write."""

import json
from pathlib import Path
from typing import Any

from argus.core.config import DenyConfig, GuardPolicy, WorkspaceConfig
from argus.core.observability import MAX_LIMIT, MAX_RANGE_MS

APPROVAL_TTL_MS = 300_000
BREAKER_MAX_FAILURES = 5
FIELD_EXPORT = "jira_fields.json"  # Jira's field list saved in .argus/: doctor checks [jira.fields] ids against it

MASK_PATTERNS = (  # a header's whole value up to its quote (Basic b64, every cookie), and base64 bearer tokens
    r"""(?i)(authorization|cookie|set-cookie|x-api-key)["']?\s*[:=]\s*["']?[^'"\n]*""",
    r"(?i)bearer\s+[a-z0-9._~+/=-]+",
)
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
    "workitem create --generate-json",  # generates a template, no Jira write; ends in an option: those words only
]
JIRA: dict[str, list[str]] = {
    "acli_read_commands": _ACLI_READS,
    "mcp_tool_patterns": ["mcp__*jira*", "mcp__*atlassian*"],
    "mcp_read_tools": [],
}


def build_policy_doc(cfg: WorkspaceConfig, data_dir: Path, *, reviewed_ms: int = 0) -> dict[str, Any]:
    """The complete guard_policy.json document for `cfg` and `data_dir`."""
    tools, deny = cfg.grafana.tools, cfg.deny
    return {
        "version": 1,
        "staging_hosts": list(cfg.app.staging_hosts),
        "auth_hosts": list(cfg.app.auth_hosts or ()),  # learned ones live in the vault folder, never here
        "deny": {
            "reviewed_ms": reviewed_ms,
            "seed_digest": cfg.seed.digest,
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
            "max_limit": MAX_LIMIT,
            "range_keys": [tools.start, tools.end],
            "max_range_s": MAX_RANGE_MS // 1000,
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
    """(guard_policy.json text, its deny.reviewed_ms). A review is kept only while the deny entries and the
    discovered seed recipes are unchanged."""
    same = (
        previous is not None
        and previous.deny.seed_digest == cfg.seed.digest
        and all(getattr(previous.deny, f) == getattr(cfg.deny, f) for f in DenyConfig.__struct_fields__)
    )
    reviewed = reviewed_ms if reviewed_ms is not None else previous.deny.reviewed_ms if previous and same else 0
    doc = build_policy_doc(cfg, data_dir, reviewed_ms=reviewed)
    return json.dumps(doc, indent=2) + "\n", reviewed


def policy_diff_sections(existing_text: str, cfg: WorkspaceConfig, data_dir: Path) -> list[str]:
    """The top-level sections where `existing_text` disagrees with `cfg` and `data_dir` (keeping reviewed_ms):
    their names only, never a value; empty when it agrees, ['malformed'] when it is no JSON object."""
    try:
        current = json.loads(existing_text)
    except ValueError:
        return ["malformed"]
    if not isinstance(current, dict):
        return ["malformed"]
    stamp = current["deny"].get("reviewed_ms") if isinstance(current.get("deny"), dict) else None
    reviewed = stamp if isinstance(stamp, int) and not isinstance(stamp, bool) else 0
    want = build_policy_doc(cfg, data_dir, reviewed_ms=reviewed)
    return sorted(k for k in want.keys() | current.keys() if want.get(k) != current.get(k))
