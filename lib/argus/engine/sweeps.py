"""Freeze the Coordinator's Sweep calls in Run history until their inputs change or a reply consumes them."""

import sqlite3
from typing import NamedTuple

import msgspec

from argus.core import observability
from argus.core.config import GrafanaConfig
from argus.core.enums import ObligationKind, ObligationStatus, RunStatus
from argus.core.fingerprint import content_hash
from argus.core.models import RunRecord, encode_json
from argus.engine import fsm
from argus.engine.ports import SWEEP_RECORDED, CodeFacts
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
    run = runs.get(conn, run_id)
    if (
        not run
        or run.status not in (RunStatus.EXPLORING, RunStatus.AWAITING_CLOSE_DECISION)
        or fsm.busy(conn, run)
        or not coverage.for_run(conn, run_id, status=ObligationStatus.OPEN, kind=ObligationKind.BACKEND_SWEEP)
    ):
        raise ValueError("no open Sweep")
    return run


def pending(
    conn: sqlite3.Connection, run_id: str, config: GrafanaConfig, facts: CodeFacts, *, submit: str | None = None
) -> Plan:
    """Inside the write that prints or consumes a plan. Only printing can start a new one."""
    run = open_run(conn, run_id)
    source = grafana.source(conn, "loki")
    if not source:
        raise ValueError("no Loki source")
    pages = run_pages.for_run(conn, run_id)
    services = sorted({s for pid in {p.page_id for p in pages} for s in facts.services(pid)})
    spans = events.trace_spans(conn, run_id) + fixtures.remote_spans(conn, run_id)
    key = content_hash(encode_json((config, source.datasource_uid, services, spans, run.build)))
    plans = events.of_type(conn, PLANNED, run_id=run_id)
    if plans:
        last = plans[-1]
        invalid = any(
            e.event_type == SWEEP_RECORDED
            or (e.event_type == fsm.TRANSITION_EVENT and e.payload.get("transition") in ("T12", "T15"))
            or e.event_type == "env.build_changed"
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
    calls, left = observability.sweep(config.service_label, services, spans, db.now_ms()) if services else ([], [])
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
