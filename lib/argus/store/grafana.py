"""The Loki and Tempo datasources `admin setup --grafana` read from the Grafana MCP server's datasource list."""

import json
import sqlite3
from collections.abc import Sequence

import msgspec

from argus.store.db import now_ms

_COLS = "kind, datasource_uid, label_keys, service_label, cached_ms"


class GrafanaSource(msgspec.Struct, frozen=True, kw_only=True):
    kind: str  # 'loki' or 'tempo'
    datasource_uid: str
    label_keys: tuple[str, ...] = ()
    service_label: str  # the label that carries the service name
    cached_ms: int = 0


def put_sources(conn: sqlite3.Connection, found: Sequence[GrafanaSource], *, ts_ms: int | None = None) -> None:
    """Store each source, replacing the one of its kind; kinds not in `found` are kept. Run it inside a write."""
    ts = ts_ms or now_ms()
    conn.executemany(
        f"INSERT INTO grafana_sources({_COLS}) VALUES (?,?,?,?,?) ON CONFLICT(kind) DO UPDATE SET"
        " datasource_uid = excluded.datasource_uid, label_keys = excluded.label_keys,"
        " service_label = excluded.service_label, cached_ms = excluded.cached_ms",
        [(s.kind, s.datasource_uid, json.dumps(list(s.label_keys)), s.service_label, ts) for s in found],
    )


def _source(r: sqlite3.Row) -> GrafanaSource:
    return GrafanaSource(
        kind=r[0], datasource_uid=r[1], label_keys=tuple(json.loads(r[2])), service_label=r[3], cached_ms=r[4]
    )


def source(conn: sqlite3.Connection, kind: str) -> GrafanaSource | None:
    row = conn.execute(f"SELECT {_COLS} FROM grafana_sources WHERE kind = ?", (kind,)).fetchone()
    return _source(row) if row else None


def sources(conn: sqlite3.Connection) -> list[GrafanaSource]:
    return [_source(r) for r in conn.execute(f"SELECT {_COLS} FROM grafana_sources ORDER BY kind")]
