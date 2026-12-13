"""What argus saw of the app while it ran, kept for later Runs: the records API replies listed (a few traits each,
never a name or free text). Nothing here is made up or configured."""

import heapq
import re
import sqlite3
from collections.abc import Iterable

from argus.store.db import now_ms
from argus.store.research import live

KEEP_MS = 14 * 86_400_000


def record(conn: sqlite3.Connection, rows: Iterable[tuple[str, str, str]], run_id: str | None = None) -> None:
    """Upsert (kind, record id, traits as JSON) and drop what was not seen for KEEP_MS; the caller holds the write."""
    now, scope = now_ms(), live(conn, run_id)
    conn.executemany(
        "INSERT INTO observed_entities(kind, remote_id, fields, seen_ms,scope) VALUES (?,?,?,?,?)"
        " ON CONFLICT(kind, remote_id,scope) DO UPDATE SET fields = excluded.fields, "
        "seen_ms = excluded.seen_ms",
        [(*row, now, scope) for row in rows],
    )
    conn.execute("DELETE FROM observed_entities WHERE seen_ms < ?", (now - KEEP_MS,))


def candidates(conn: sqlite3.Connection, text: str, limit: int = 3, run_id: str | None = None) -> list[str]:
    """Up to `limit` records seen in the app's own replies that the words of `text` (a criterion's preconditions)
    point at, best first, newest first on a tie, each as 'kind id traits'. A word counts when the record's kind or
    traits hold it; a plural 's' is dropped and words under four letters are ignored. A candidate is a place to
    start, never proof: the explorer checks the item before it relies on it."""
    words = {w.rstrip("s") for w in re.findall(r"[a-z]{4,}", text.lower())}
    rows = conn.execute(
        "SELECT kind, remote_id, fields FROM observed_entities WHERE scope=? OR ? IS NULL "
        "ORDER BY seen_ms DESC, remote_id",
        (live(conn, run_id), run_id),
    )
    if not words:
        return []

    def scored() -> Iterable[tuple[int, str]]:
        for kind, rid, fields in rows:
            text = f"{kind} {fields}".lower()
            if score := sum(word in text for word in words):
                yield score, f"{kind} {rid} {fields}"

    return [said for _, said in heapq.nlargest(limit, scored(), key=lambda item: item[0])]
