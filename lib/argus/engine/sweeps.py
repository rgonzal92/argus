"""Freeze the Coordinator's Sweep calls in Run history until their inputs change or a reply consumes them."""

import json
import sqlite3
from collections.abc import Sequence
from contextlib import suppress
from typing import NamedTuple

import msgspec

from argus.core import observability
from argus.core.config import GrafanaConfig
from argus.core.enums import ObligationKind, ObligationStatus, RunStatus
from argus.core.fingerprint import content_hash
from argus.core.models import EnvReport, GrafanaSource, JsonValue, RunRecord, encode_json
from argus.engine import build_change, fsm, obligations, triage, unverified
from argus.engine.ports import SWEEP_RECORDED as SWEEP_RECORDED
from argus.engine.ports import CodeFacts
from argus.store import coverage, db, events, fixtures, grafana, run_pages, runs

PLANNED = "sweep.planned"


class Plan(NamedTuple):
    id: str
    calls: list[observability.LogQuery]
    left: list[str]
    commands: list[str]


def commands(config: GrafanaConfig, uid: str, calls: list[observability.LogQuery]) -> list[str]:
    name = config.mcp_name(config.tools.query_loki)
    return [f"{name} {encode_json(observability.bind_loki(q, config.tools, uid)).decode()}" for q in calls]


def open_run(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    obligations.refresh_sweep(conn, run_id)
    run = runs.get(conn, run_id)
    if (
        not run
        or run.status not in (RunStatus.EXPLORING, RunStatus.AWAITING_CLOSE_DECISION)
        or fsm.busy(conn, run)
        or not coverage.for_run(conn, run_id, status=ObligationStatus.OPEN, kind=ObligationKind.BACKEND_SWEEP)
    ):
        raise ValueError("no open Sweep")
    return run


def prepare(
    conn: sqlite3.Connection,
    run_id: str,
    config: GrafanaConfig,
    facts: CodeFacts,
    *,
    source: GrafanaSource | None = None,
    manual: EnvReport | None = None,
) -> Plan | None:
    """Print the saved calls, or request datasource discovery when no Loki source is known."""
    with db.write(conn):
        run = open_run(conn, run_id)
        build_change.recheck(conn, run, manual)
        if source:
            grafana.put_sources(conn, [source])
        source = grafana.source(conn, "loki")
        return _pending(conn, run, source, config, facts) if source else None


def _pending(
    conn: sqlite3.Connection,
    run: RunRecord,
    source: GrafanaSource,
    config: GrafanaConfig,
    facts: CodeFacts,
    *,
    submit: str | None = None,
) -> Plan:
    """Inside the write that prints or consumes a plan. Only printing can start a new one."""
    run_id = run.run_id
    pages = run_pages.for_run(conn, run_id)
    services = sorted({s for pid in {p.page_id for p in pages} for s in facts.services(pid)})
    spans = events.trace_spans(conn, run_id)
    records = fixtures.remote_records(conn, run_id)
    key = content_hash(encode_json(("sweep-v2", config, source.datasource_uid, services, spans, records, run.build)))
    plans = events.of_type(conn, PLANNED, run_id=run_id)
    if plans:
        last = plans[-1]
        invalid = any(
            e.event_type == SWEEP_RECORDED
            or (e.event_type == fsm.TRANSITION_EVENT and e.payload.get("transition") in ("T12", "T15"))
            or e.event_type == build_change.CHANGED
            for e in events.for_run(conn, run_id, last.seq)
        )
        if not invalid and last.payload["key"] == key and (submit is None or submit == str(last.seq)):
            return Plan(
                str(last.seq),
                msgspec.convert(last.payload["calls"], type=list[observability.LogQuery]),
                msgspec.convert(last.payload["left"], type=list[str]),
                msgspec.convert(last.payload["commands"], type=list[str]),
            )
    if submit is not None:
        raise ValueError("missing or stale --plan-id; print the Sweep again")
    now = db.now_ms()
    spans.extend((rid, start, end if end is not None else now) for rid, start, end, _ in records)
    calls, left = observability.sweep(config.service_label, services, spans, now) if services else ([], [])
    printed = commands(config, source.datasource_uid, calls)
    seq = events.append(
        conn,
        run_id,
        "coordinator",
        PLANNED,
        {
            "key": key,
            "calls": msgspec.to_builtins(calls),
            "left": left,
            "commands": printed,
        },
    )
    return Plan(str(seq), calls, left, printed)


_RECORD = frozenset({"level", "msg", "message"})  # a structured log record's fields: never a reply envelope's


def _log_lines(reply: JsonValue) -> list[str]:
    """Extract log lines from one Grafana MCP Loki reply: plain text (its lines), or JSON as an object or as text:
    a list, an MCP content item, the tool's {data: [entries]} (an empty or null `data` holds no lines), a line
    entry, pairs, or Loki streams. A dict with a log record's level, msg or message is that record, whatever other
    keys it has. JSON of any other shape is no reply: ValueError, never one "log line" a bug is filed from."""
    if isinstance(reply, str):
        try:
            doc = json.loads(reply)
        except ValueError:
            return [line for line in reply.splitlines() if line.strip()]
        return _log_lines(doc)
    if isinstance(reply, list):
        return [line for r in reply for line in _log_lines(r)]
    if not isinstance(reply, dict):
        raise ValueError("--results: invalid scalar Loki reply")
    if reply.get("isError") or reply.get("status") == "error":
        raise ValueError("log query failed")
    if reply.get("type") == "text" and not isinstance(reply.get("text"), str):
        raise ValueError("missing log text")
    if _RECORD & reply.keys():
        return [json.dumps(reply, separators=(",", ":"), ensure_ascii=False)]
    if isinstance(line := reply.get("line"), str):
        return [line]
    if isinstance(pairs := reply.get("values"), list):
        if any(not isinstance(v, list) or len(v) != 2 or not isinstance(v[1], str) for v in pairs):
            raise ValueError("invalid Loki entry")
        return [str(v[1]) for v in pairs]
    if "data" in reply and isinstance(data := reply["data"], list | None):  # Go writes an empty list as null
        return _log_lines(data or [])
    text = "text" if reply.get("type") == "text" else None  # an MCP content item
    if key := next((k for k in ("content", "result", "streams") if k in reply), text):
        return _log_lines(reply[key])
    if isinstance(data := reply.get("data"), dict) and "result" in data:
        return _log_lines(data["result"])
    keys = sorted(reply)[:8]
    raise ValueError(f"--results: not a Loki reply: an object with keys {keys}; give each call's reply as returned")


def parse_loki_results(data: bytes) -> list[list[str]] | None:
    """Decode `run close --sweep --results -`: null (no log source), or a JSON list of raw MCP replies."""
    raw = json.loads(data)
    if raw is not None and not isinstance(raw, list):
        raise ValueError("--results takes null or a JSON list, one reply per call")
    return None if raw is None else [_log_lines(r) for r in raw]


def record(
    conn: sqlite3.Connection,
    run_id: str,
    results: Sequence[Sequence[str]] | None,
    *,
    facts: CodeFacts,
    config: GrafanaConfig,
    plan_id: str | None,
    no_source: bool = False,
    manual: EnvReport | None = None,
) -> tuple[ObligationStatus, int]:
    """Resolve a printed Sweep exactly once. A null reply explicitly reports no log source."""
    if results is None and plan_id is not None:
        raise ValueError("null takes no --plan-id")
    if results is not None and not plan_id:
        raise ValueError("print the Sweep first and supply --plan-id")
    lines = sum(1 for group in results or () for line in group if line.strip())
    findings = triage.sweep_findings(conn, run_id, results, facts=facts) if lines else []
    if lines and not findings:
        raise ValueError(f"{run_id}: error lines without their findings")
    planned = left_out = 0
    with db.write(conn):
        run = open_run(conn, run_id)
        source = grafana.source(conn, "loki")
        if results is None:
            if source:
                raise ValueError("a Loki source is available; print the Sweep first")
        else:
            if not source:
                raise ValueError("no Loki source")
            plan = _pending(conn, run, source, config, facts, submit=plan_id)
            planned, left_out = len(plan.calls), len(plan.left)
            if len(results) != planned:
                raise ValueError(
                    f"{len(results)} replies, but {planned} calls were planned: give one reply per call, in order"
                )
        found: list[str] = []
        if results is None:
            outcome = ObligationStatus.UNVERIFIED if no_source else ObligationStatus.OPEN
        elif not lines:
            outcome = ObligationStatus.UNVERIFIED if left_out or planned == 0 else ObligationStatus.VERIFIED
        else:
            outcome = ObligationStatus.FAILED
            for page_id, obs, own, via, tid in sorted(findings, key=lambda f: f.own_change is not True):  # own 1st
                found.append(
                    triage.observe(
                        conn,
                        run_id,
                        obs,
                        own_change=own,
                        via=via,
                        page_id=page_id,
                        trace_id=tid,
                        actor=triage.SWEEP_ACTOR,
                    )
                )
            found = list(dict.fromkeys(found))
        swept = len({i for i, _, _ in events.trace_spans(conn, run_id) + fixtures.remote_spans(conn, run_id) if i})
        if outcome is not ObligationStatus.OPEN:  # an own-change bug, when the sweep found one
            bug_id = found[0] if found else None
            why = (
                unverified.NO_LOG_SOURCE
                if no_source
                else unverified.partial(swept - left_out, left_out)
                if left_out and not lines
                else unverified.NOTHING_TO_QUERY
                if planned == 0 and not lines
                else None
            )
            obligations.swept(conn, run_id, outcome, why=why, bug_id=bug_id)
        payload: dict[str, JsonValue] = {
            "outcome": outcome.value,
            "queries": len(results or ()),
            "lines": lines,
            "left_out": left_out,
            "swept": swept - left_out if planned else 0,
        }
        if plan_id:
            payload["plan_id"] = plan_id
        events.append(conn, run_id, "coordinator", SWEEP_RECORDED, payload | {"bug_ids": list(found)})
        fsm.advance(conn, run_id, manual=manual)
        return outcome, left_out


def prepare_from_grafana(
    conn: sqlite3.Connection,
    run_id: str,
    config: GrafanaConfig,
    facts: CodeFacts,
    *,
    grafana_reply: JsonValue = None,
    manual: EnvReport | None = None,
) -> tuple[Plan | None, bool]:
    source = None
    if grafana_reply is not None:
        with suppress(ValueError):
            source = observability.grafana_sources(grafana_reply, config.service_label, kinds=("loki",))[0][0]
    plan = prepare(conn, run_id, config, facts, source=source, manual=manual)
    missing = plan is None and grafana_reply is not None
    if missing:
        record(conn, run_id, None, facts=facts, config=config, plan_id=None, no_source=True, manual=manual)
    return plan, missing


def outcome_note(conn: sqlite3.Connection, run_id: str) -> tuple[str, int]:
    """The last sweep's PARTIAL line when the call cap cut it short and nothing failed; else ''."""
    swept = events.of_type(conn, SWEEP_RECORDED, run_id=run_id)
    p = swept[-1].payload if swept else {}
    left, done = p.get("left_out"), p.get("swept")
    if p.get("outcome") != "UNVERIFIED" or not isinstance(left, int) or not isinstance(done, int) or not left:
        return "", left if isinstance(left, int) else 0
    return unverified.partial(done, left), left
