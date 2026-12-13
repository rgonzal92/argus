"""Loki LogQL query plans and MCP tool argument binding; stays inside the guard's Grafana fence (limit <= 50, <= 1h)."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime

import msgspec

from argus.core.config import _LABEL, GrafanaTools
from argus.core.models import GrafanaSource, JsonValue

MAX_LIMIT = 50
MAX_RANGE_MS = 3_600_000
MAX_IDS_PER_QUERY = 50
MAX_SWEEP_CALLS = 4
SWEEP_PAD_MS = (300_000, 60_000)  # before, after: a pre-pass trace is stamped when its page check ends, not at its call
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


def sweep(
    service_label: str, services: list[str], spans: Sequence[tuple[str, int, int]], now_ms: int
) -> tuple[list[LogQuery], list[str]]:
    """The pre-close sweep: error lines naming any of the Run's trace or fixture ids, over only the time in which
    they were captured. Each (id, first ms, last ms) span is padded, spans an hour apart or less share one window of at
    most one hour (an hour with no capture gets none), and each window's ids go in batches of at most 50. Past
    MAX_SWEEP_CALLS queries, those covering the most ids are kept, in time order. Returns (queries, ids left out)."""
    before, after = SWEEP_PAD_MS
    padded = sorted((a - before, min(b + after, now_ms), i) for i, a, b in spans if i)  # '' would match every line
    windows: list[tuple[int, int, set[str]]] = []
    first = 0
    for a, b, i in padded:
        while first < len(windows) and a >= windows[first][0] + MAX_RANGE_MS:
            first += 1
        index = first
        while a < b:
            if index == len(windows):
                windows.append((a, a, set()))
            start, end, ids = windows[index]
            ids.add(i)
            a = min(b, start + MAX_RANGE_MS)
            windows[index] = (start, max(end, a), ids)
            index += 1
    if not windows:
        return [], []
    selector = stream_selector(service_label, services)
    plans = []
    for start, end, ids in windows:
        uniq = sorted(ids)
        for batch in (uniq[k : k + MAX_IDS_PER_QUERY] for k in range(0, len(uniq), MAX_IDS_PER_QUERY)):
            ids_pattern = f"(^|[^A-Za-z0-9_-])({_re2_alt(batch)})([^A-Za-z0-9_-]|$)"
            q = f"{selector} |~ {_quote(ERROR_PATTERN)} |~ {_quote(ids_pattern)}"
            plans.append((batch, LogQuery(q, start, end, 40)))
    kept = sorted(sorted(range(len(plans)), key=lambda k: -len(plans[k][0]))[:MAX_SWEEP_CALLS])
    covered = {i for k in kept for i in plans[k][0]} - {
        i for k, (batch, _) in enumerate(plans) if k not in kept for i in batch
    }
    return [plans[k][1] for k in kept], sorted({i for _, _, i in padded} - covered)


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


def _named(name: str, uid: str) -> str:
    return f"{name!r} (uid {uid})" if name else f"uid {uid}"


def grafana_sources(
    doc: object, service_label: str, picks: Sequence[str] = (), kinds: Sequence[str] = ("loki", "tempo")
) -> list[tuple[GrafanaSource, str]]:
    """Select one source of each kind in `kinds` from a list_datasources reply; other kinds are not looked at, so
    two Tempo sources cannot hide a single Loki one."""
    items = doc.get("datasources") if isinstance(doc, dict) else doc
    usable = [d for d in items if isinstance(d, dict) and d.get("uid")] if isinstance(items, list) else []
    found = {(str(d["uid"]), str(d.get("name") or "")): d["type"] for d in usable if d.get("type") in kinds}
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
