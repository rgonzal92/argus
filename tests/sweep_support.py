"""Exercise the Coordinator's Sweep path with local log replies."""

import sqlite3

from argus.core.config import GrafanaConfig
from argus.core.enums import ObligationStatus
from argus.core.models import GrafanaSource
from argus.engine import sweeps
from argus.engine.ports import CodeFacts
from argus.store import db, events
from test_prepass import FACTS


def trace(conn: sqlite3.Connection, run_id: str, n: int = 1) -> None:
    with db.write(conn):
        for index in range(n):
            events.append(conn, run_id, "prepass", "net.trace", {}, trace_id=f"{index:032x}", ts_ms=1000 + index)


CONFIG = GrafanaConfig()


def prepare(conn: sqlite3.Connection, run_id: str, facts: CodeFacts) -> sweeps.Plan:
    source = GrafanaSource(kind="loki", datasource_uid="test", service_label=CONFIG.service_label)
    plan = sweeps.prepare(conn, run_id, CONFIG, facts, source=source)
    assert plan
    return plan


def submit(
    conn: sqlite3.Connection,
    run_id: str,
    replies: list[list[str]] | None,
    facts: CodeFacts = FACTS,
    *,
    no_source: bool = False,
) -> ObligationStatus:
    plan_id = prepare(conn, run_id, facts).id if replies is not None else None
    return sweeps.record(conn, run_id, replies, facts=facts, config=CONFIG, plan_id=plan_id, no_source=no_source)[0]
