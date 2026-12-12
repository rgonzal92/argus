"""What argus saw of the app while it ran, kept for later Runs: the records API replies listed (a few traits each,
never a name or free text) and the roles a persona's own session named. Nothing here is made up or configured."""

import re
import sqlite3
from collections.abc import Iterable

import msgspec

from argus.store.db import now_ms

KEEP_MS = 14 * 86_400_000


def record(conn: sqlite3.Connection, rows: Iterable[tuple[str, str, str]]) -> None:
    """Upsert (kind, record id, traits as JSON) and drop what was not seen for KEEP_MS; the caller holds the write."""
    now = now_ms()
    conn.executemany(
        "INSERT INTO observed_entities(kind, remote_id, fields, seen_ms) VALUES (?,?,?,?)"
        " ON CONFLICT(kind, remote_id) DO UPDATE SET fields = excluded.fields, seen_ms = excluded.seen_ms",
        [(*row, now) for row in rows],
    )
    conn.execute("DELETE FROM observed_entities WHERE seen_ms < ?", (now - KEEP_MS,))


def candidates(conn: sqlite3.Connection, text: str, limit: int = 3) -> list[str]:
    """Up to `limit` records seen in the app's own replies that the words of `text` (a criterion's preconditions)
    point at, best first, newest first on a tie, each as 'kind id traits'. A word counts when the record's kind or
    traits hold it; a plural 's' is dropped and words under four letters are ignored. A candidate is a place to
    start, never proof: the explorer checks the item before it relies on it."""
    words = {w.rstrip("s") for w in re.findall(r"[a-z]{4,}", text.lower())}
    rows = conn.execute("SELECT kind, remote_id, fields FROM observed_entities ORDER BY seen_ms DESC, remote_id")
    scored = [
        (sum(w in f"{kind} {fields}".lower() for w in words), f"{kind} {rid} {fields}") for kind, rid, fields in rows
    ]
    return [said for score, said in sorted(scored, key=lambda s: -s[0]) if score][:limit]


def roles(conn: sqlite3.Connection, persona: str) -> list[str]:
    """The roles the persona's session has named so far (a token's claims, a who-am-I reply)."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (f"roles:{persona}",)).fetchone()
    return msgspec.json.decode(row[0], type=list[str]) if row else []


def add_roles(conn: sqlite3.Connection, persona: str, found: Iterable[str]) -> None:
    """Add to the persona's observed roles, never take one away; the caller holds the write."""
    value = msgspec.json.encode(sorted({*roles(conn, persona), *found})).decode()
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (f"roles:{persona}", value),
    )
