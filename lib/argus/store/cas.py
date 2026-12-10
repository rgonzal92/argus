"""Content-addressed evidence: .argus/cas/<hash[:2]>/<hash>.zst, keyed by the BLAKE3 hash of the raw bytes."""

import os
import re
import sqlite3
import tempfile
from pathlib import Path

import msgspec
import zstandard

from argus.core.fingerprint import content_hash
from argus.store.db import now_ms

GRACE_MS = 3_600_000  # a blob younger than this may belong to a transaction still in flight
_HASH = re.compile(r"[0-9a-f]{64}")


class GcResult(msgspec.Struct, frozen=True):
    kept: int
    removed: int
    bytes_freed: int


class CAS:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, h: str) -> Path:
        if not _HASH.fullmatch(h):
            raise ValueError("not a CAS hash")
        return self.root / h[:2] / f"{h}.zst"

    def put(self, data: bytes) -> str:
        h = content_hash(data)
        dest = self.path(h)
        try:
            os.utime(dest)  # restart the gc grace: the new reference may not be committed yet
            return h
        except FileNotFoundError:
            pass
        atomic_write(dest, zstandard.ZstdCompressor(level=6).compress(data))
        return h

    def get(self, h: str) -> bytes:
        data = zstandard.ZstdDecompressor().decompress(self.path(h).read_bytes())
        if content_hash(data) != h:
            raise ValueError(f"CAS blob {h[:12]} is corrupt")
        return data

    def gc(self, conn: sqlite3.Connection, retention_days: int, now: int | None = None) -> GcResult:
        """Mark every referenced blob, sweep the rest, then tidy the database files."""
        t = now or now_ms()
        live = referenced(conn, t - retention_days * 86_400_000)
        kept = removed = freed = 0
        for shard in self.root.iterdir() if self.root.is_dir() else ():
            if not shard.is_dir() or len(shard.name) != 2:
                continue
            for p in shard.iterdir():
                h = p.name.split(".", 1)[0]
                st = p.stat()
                if h in live or st.st_mtime_ns // 1_000_000 > t - GRACE_MS:
                    kept += 1
                    continue
                p.unlink(missing_ok=True)
                removed += 1
                freed += st.st_size
        conn.execute("PRAGMA optimize")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return GcResult(kept=kept, removed=removed, bytes_freed=freed)


_REFERENCED = """
WITH kept_runs AS (
  SELECT run_id FROM runs
   WHERE status NOT IN ('REPORTED', 'ABORTED') OR coalesce(closed_ms, updated_ms) >= :cutoff
  UNION
  SELECT s.run_id FROM bug_sightings s JOIN bugs b USING (bug_id)
   WHERE b.status IN ('SUSPECTED', 'CONFIRMED', 'FILED', 'REGRESSED')
)
SELECT evidence_cas FROM bug_sightings
UNION SELECT request_cas FROM api_calls
UNION SELECT image_cas FROM visual_baselines
UNION SELECT dossier_cas FROM runs WHERE run_id IN kept_runs
UNION SELECT result_cas FROM run_pages WHERE run_id IN kept_runs
UNION SELECT evidence_cas FROM coverage_obligations WHERE run_id IN kept_runs
UNION SELECT j.value FROM run_events e, json_each(e.payload, '$.cas') j WHERE e.run_id IN kept_runs
"""


def referenced(conn: sqlite3.Connection, cutoff_ms: int) -> set[str]:
    """Blobs that must survive: any bug's sightings, current baselines and request shapes, and everything
    from a Run that is still open, closed inside the retention window, or holds a sighting of a live bug."""
    return {r[0] for r in conn.execute(_REFERENCED, {"cutoff": cutoff_ms}) if isinstance(r[0], str)}


def atomic_write(dest: Path, data: bytes) -> Path:
    """Write a file whole or not at all (a 0600 temp file renamed over it), creating parent folders."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return dest
