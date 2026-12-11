"""Loki LogQL query plans and MCP tool argument binding; stays inside the guard's Grafana fence (limit <= 50, <= 1h)."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime

import msgspec

from argus.core.config import _LABEL, GrafanaTools
from argus.core.models import JsonValue

MAX_LIMIT = 50
MAX_RANGE_MS = 3_600_000
MAX_IDS_PER_QUERY = 50
ERROR_PATTERN = "(?i)(error|exception|fatal|panic)"
_RE2_META = re.compile(r"[\\^$.|?*+()\[\]{}]")
_TRACE_ID = re.compile(
    r"(?i)\btrace[_-]?id\"?\s*[:=]\s*\"?([0-9a-f]{32})\b"
)  # TraceId:<id>, trace_id=<id>, "traceId":"<id>"
_CONTINUES = re.compile(r"\s|Caused by:|--- End of")  # a stack frame, a .NET scope line, a chained exception


class LogQuery(msgspec.Struct, frozen=True):
    logql: str
    start_ms: int
    end_ms: int
    limit: int
    direction: str = "backward"

    def __post_init__(self) -> None:
        if not 0 < self.limit <= MAX_LIMIT:
            raise ValueError(f"limit must be 1..{MAX_LIMIT}")
        if not 0 < self.end_ms - self.start_ms <= MAX_RANGE_MS:
            raise ValueError("range must be positive and at most one hour")

    @property
    def start_rfc3339(self) -> str:
        return rfc3339(self.start_ms)

    @property
    def end_rfc3339(self) -> str:
        return rfc3339(self.end_ms)


def rfc3339(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _quote(value: str) -> str:
    """A LogQL string literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


def _re2_alt(values: list[str]) -> str:
    return "|".join(_RE2_META.sub(r"\\\g<0>", v) for v in values)


def extract_trace_id(text: str) -> str | None:
    """The W3C trace id a plain-text log record names inline (a .NET scope prefix, a Spring MDC field), lowercase."""
    m = _TRACE_ID.search(text)
    return m.group(1).lower() if m else None


def group_log_records(lines: Sequence[str]) -> list[tuple[str | None, str]]:
    """(trace id, text) per log record. An indented line, 'Caused by:' or '--- End of' continues the record above
    it, so a .NET or Java stack trace stays with the line that names its trace; with no record above, it starts one."""
    records: list[list[str]] = []
    for line in lines:
        if records and _CONTINUES.match(line):
            records[-1].append(line)
        else:
            records.append([line])
    return [(extract_trace_id(text), text) for text in ("\n".join(r) for r in records)]


def stream_selector(service_label: str, services: list[str]) -> str:
    if not _LABEL.fullmatch(service_label) or not services:
        raise ValueError("a valid label and at least one service are required")
    if len(services) == 1:
        return "{" + f"{service_label}={_quote(services[0])}" + "}"
    return "{" + f"{service_label}=~{_quote(_re2_alt(sorted(set(services))))}" + "}"


def logs_for_trace(service_label: str, service: str, trace_id: str, at_ms: int, window_s: int = 15) -> LogQuery:
    if not re.fullmatch(r"[0-9a-f]{32}", trace_id):
        raise ValueError("trace_id must be 32 lowercase hex digits")
    q = f"{stream_selector(service_label, [service])} |= {_quote(trace_id)}"
    return LogQuery(q, at_ms - window_s * 1000, at_ms + window_s * 1000, 40)


def sweep(service_label: str, services: list[str], ids: list[str], start_ms: int, end_ms: int) -> list[LogQuery]:
    """The pre-close sweep: error lines mentioning any of the Run's trace or fixture ids, split into
    one-hour windows and batches of at most 50 ids."""
    uniq = sorted(set(ids) - {""})  # an empty alternative would match every error line
    if not uniq or end_ms <= start_ms:
        return []
    selector = stream_selector(service_label, services)
    batches = [uniq[i : i + MAX_IDS_PER_QUERY] for i in range(0, len(uniq), MAX_IDS_PER_QUERY)]
    plans = []
    for t in range(start_ms, end_ms, MAX_RANGE_MS):
        for batch in batches:
            q = f"{selector} |~ {_quote(ERROR_PATTERN)} |~ {_quote(_re2_alt(batch))}"
            plans.append(LogQuery(q, t, min(t + MAX_RANGE_MS, end_ms), 40))
    return plans


def bind_loki(q: LogQuery, t: GrafanaTools, datasource_uid: str | None = None) -> dict[str, JsonValue]:
    """Bind a LogQuery to the workspace's Grafana MCP Loki tool parameter names."""
    base: dict[str, JsonValue] = {t.datasource: datasource_uid} if datasource_uid else {}
    return base | {
        t.logql: q.logql,
        t.start: q.start_rfc3339,
        t.end: q.end_rfc3339,
        t.limit: q.limit,
        t.direction: q.direction,
    }
