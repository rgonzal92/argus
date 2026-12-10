"""Stand-in for Loki behind the Grafana MCP server: evaluates the LogQL subset argus generates
(one stream selector, then `|=` and `|~` line filters) against the twin's in-memory log records."""

import re
from typing import Any

_SELECTOR = re.compile(r'^\{(\w+)(=~|=)"((?:[^"\\]|\\.)*)"\}')
_STAGE = re.compile(r'\s*\|([=~])\s*"((?:[^"\\]|\\.)*)"')


def _unquote(s: str) -> str:
    return re.sub(r"\\(.)", r"\1", s)


def query_loki(logs: list[dict[str, Any]], logql: str, start_ms: int, end_ms: int, limit: int) -> list[str]:
    """Matching lines, newest first. Raises ValueError for LogQL outside the supported subset."""
    m = _SELECTOR.match(logql)
    if not m:
        raise ValueError(f"unsupported selector: {logql}")
    label, op, value = m.group(1), m.group(2), _unquote(m.group(3))
    stages, rest = [], logql[m.end() :]
    while rest.strip():
        s = _STAGE.match(rest)
        if not s:
            raise ValueError(f"unsupported pipeline: {rest}")
        stages.append((s.group(1), _unquote(s.group(2))))
        rest = rest[s.end() :]
    out = []
    for rec in sorted(logs, key=lambda r: -int(r["ts_ms"])):
        labelled = str(rec.get(label, ""))
        if not (labelled == value if op == "=" else re.fullmatch(value, labelled)):
            continue
        if not start_ms <= int(rec["ts_ms"]) <= end_ms:
            continue
        line = str(rec["line"])
        if all(needle in line if kind == "=" else re.search(needle, line) for kind, needle in stages):
            out.append(line)
    return out[:limit]
