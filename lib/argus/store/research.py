"""Source-backed facts. Live observations belong to the lease, never this cache."""

import json
import re
import sqlite3
from typing import Literal

import msgspec

from argus.core.fingerprint import content_hash
from argus.core.models import Struct


class Agency(Struct, frozen=True):
    storage: tuple[Literal["sessionStorage", "localStorage"], ...]
    key: str
    path: str
    field: str
    user_key: str = ""
    operation: str = ""
    header: str = ""
    subscription: str = ""


class Serving(Struct, frozen=True):
    mode: Literal["shell", "module", "popup", "frame", "overlay"] = "shell"
    entry: str = ""
    mount: str = ""
    tabs: dict[str, tuple[str, ...]] = msgspec.field(default_factory=dict)
    entities: dict[str, str] = msgspec.field(default_factory=dict)
    alternative: str = ""


def criterion(ticket: str | None, ref: str, text: str) -> str:
    return json.dumps([ticket, ref.split("@")[0], text]) if ticket else text


def key(conn: sqlite3.Connection, run_id: str, ref: str, text: str) -> str:
    return criterion(conn.execute("SELECT ticket_key FROM runs WHERE run_id=?", (run_id,)).fetchone()[0], ref, text)


def live(conn: sqlite3.Connection, run_id: str | None) -> str:
    row = conn.execute(
        """SELECT r.build,i.agency,r.tenant FROM runs r LEFT JOIN investigation i USING(run_id)
    WHERE r.run_id=?""",
        (run_id,),
    ).fetchone()
    return scope(json.dumps([row[1] or run_id, row[0] or run_id, row[2]])) if row else ""


def issue(conn: sqlite3.Connection, run_id: str) -> str:
    row = conn.execute("SELECT blocked FROM investigation WHERE run_id=?", (run_id,)).fetchone()
    return (row and row[0]) or ""


def agency(conn: sqlite3.Connection) -> Agency | None:
    rows = [n for k, n, _ in facts(conn, "") if k == "tenant"]
    return msgspec.json.decode(rows[0], type=Agency) if len(rows) == 1 else None


def serving(conn: sqlite3.Connection, route: str) -> Serving | None:
    rows = [n for k, n, _ in facts(conn, "route:" + route) if k == "serving"]
    return msgspec.json.decode(rows[0], type=Serving) if len(rows) == 1 else None


def scope(text: str) -> str:
    return content_hash(("v2:" + text).encode())


STALE = """EXISTS(SELECT 1 FROM json_each(research.sources) s
    LEFT JOIN repos p ON p.repo_id=s.value->>0
    LEFT JOIN indexed_files f ON f.repo_id=p.repo_id AND f.rel_path=s.value->>1
    WHERE p.head_sha IS NOT s.value->>3 OR f.blake3_hash IS NOT s.value->>4)"""


def facts(conn: sqlite3.Connection, text: str, *, stale: bool = False) -> list[tuple[str, str, str]]:
    rows = conn.execute(f"SELECT kind,note,sources FROM research WHERE scope=? AND {STALE}=?", (scope(text), stale))
    return [(k, n, scope(src)[:12]) for k, n, src in rows]


def notes(conn: sqlite3.Connection, text: str) -> list[str]:
    return [
        f"{k}: {note if k != 'tenant' else 'startup selection'} ({source})" for k, note, source in facts(conn, text)
    ]


def requires_updates(conn: sqlite3.Connection, text: str) -> bool:
    return bool(
        re.search(r"\b(live updates?|real[- ]?time|graphql subscription)\b", " ".join([text, *notes(conn, text)]), re.I)
    )


def needs_live(conn: sqlite3.Connection, text: str) -> bool:
    kinds = {k for k, _, _ in facts(conn, text)}
    return (
        "rule" in kinds
        or bool(facts(conn, text, stale=True))
        or ("independent" not in kinds and bool(conn.execute("SELECT 1 FROM repos").fetchone()))
    )
