"""Source-backed facts. Live observations belong to the lease, never this cache."""

import json
import sqlite3

from argus.core.fingerprint import content_hash


def scope(text: str) -> str:
    return content_hash(text.encode())


def facts(conn: sqlite3.Connection, text: str, *, stale: bool = False) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        """SELECT kind,note,sources FROM research r WHERE scope=? AND
    EXISTS(SELECT 1 FROM json_each(r.sources) s
    LEFT JOIN repos p ON p.repo_id=s.value->>0
    LEFT JOIN indexed_files f ON f.repo_id=p.repo_id AND f.rel_path=s.value->>1
    WHERE p.head_sha IS NOT s.value->>3 OR f.blake3_hash IS NOT s.value->>4)=?""",
        (scope(text), stale),
    )
    return [
        (k, n, ", ".join(f"{repo}:{path}:{line}@{sha}" for repo, path, line, sha, _ in json.loads(src)))
        for k, n, src in rows
    ]


def notes(conn: sqlite3.Connection, text: str) -> list[str]:
    return [f"{k}: {note} ({source})" for k, note, source in facts(conn, text)]


def needs_live(conn: sqlite3.Connection, text: str) -> bool:
    return any(k == "rule" for k, _, _ in facts(conn, text)) or bool(facts(conn, text, stale=True))
