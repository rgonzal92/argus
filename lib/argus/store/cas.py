"""Content-addressed evidence: .argus/cas/<hash[:2]>/<hash>.zst, keyed by the BLAKE3 hash of the raw bytes.

Blobs start as plain zstd. Once 100 samples exist, a trained dictionary is written as dicts/dict_v<N>.zstd
and used for new blobs. Each frame carries its dictionary id, so old and new blobs both read back.
"""

import os
import re
import sqlite3
import tempfile
from pathlib import Path

import msgspec
import zstandard

from argus.core.fingerprint import content_hash
from argus.store.db import now_ms

MIN_SAMPLES = 100
DICT_SIZE = 112_640
GRACE_MS = 3_600_000  # a blob younger than this may belong to a transaction still in flight
_HASH = re.compile(r"[0-9a-f]{64}")
_DICT_FILE = re.compile(r"dict_v(\d+)\.zstd")


class GcResult(msgspec.Struct, frozen=True):
    kept: int
    removed: int
    bytes_freed: int


class CAS:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.dict_dir = root / "dicts"
        self._dicts: dict[int, zstandard.ZstdCompressionDict] = {}
        self._latest: zstandard.ZstdCompressionDict | None = None
        self._load_dicts()

    def _load_dicts(self) -> None:
        versions = []
        for p in self.dict_dir.glob("dict_v*.zstd"):
            m = _DICT_FILE.fullmatch(p.name)
            if m:
                d = zstandard.ZstdCompressionDict(p.read_bytes())
                self._dicts[d.dict_id()] = d
                versions.append((int(m.group(1)), d))
        self._latest = max(versions, key=lambda v: v[0])[1] if versions else None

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
        dest.parent.mkdir(parents=True, exist_ok=True)
        cctx = (
            zstandard.ZstdCompressor(level=6, dict_data=self._latest)
            if self._latest
            else zstandard.ZstdCompressor(level=6)
        )
        _atomic_write(dest, cctx.compress(data))
        return h

    def get(self, h: str) -> bytes:
        blob = self.path(h).read_bytes()
        dict_id = zstandard.get_frame_parameters(blob).dict_id
        if dict_id and dict_id not in self._dicts:
            self._load_dicts()
            if dict_id not in self._dicts:
                raise ValueError(f"CAS blob {h[:12]} needs zstd dictionary {dict_id}, missing from {self.dict_dir}")
        dctx = zstandard.ZstdDecompressor(dict_data=self._dicts[dict_id]) if dict_id else zstandard.ZstdDecompressor()
        data = dctx.decompress(blob)
        if content_hash(data) != h:
            raise ValueError(f"CAS blob {h[:12]} is corrupt")
        return data

    def train_dictionary(self, samples: list[bytes]) -> int:
        """Write the next dictionary version and use it for new blobs. Returns the version number."""
        if len(samples) < MIN_SAMPLES:
            raise ValueError(f"dictionary training needs at least {MIN_SAMPLES} samples, got {len(samples)}")
        buffers: list[bytes | bytearray | memoryview[int]] = list(samples)
        d = zstandard.train_dictionary(DICT_SIZE, buffers)
        self.dict_dir.mkdir(parents=True, exist_ok=True)
        current = [int(m.group(1)) for p in self.dict_dir.iterdir() if (m := _DICT_FILE.fullmatch(p.name))]
        version = max(current, default=0) + 1
        # Link, never replace: a concurrent trainer that picked the same version moves on to the next one,
        # so no dictionary a blob was compressed with is ever overwritten.
        fd, tmp = tempfile.mkstemp(dir=self.dict_dir, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(d.as_bytes())
            while True:
                try:
                    os.link(tmp, self.dict_dir / f"dict_v{version}.zstd")
                    break
                except FileExistsError:
                    version += 1
        finally:
            os.unlink(tmp)
        self._dicts[d.dict_id()] = d
        self._latest = d
        return version

    def gc(self, conn: sqlite3.Connection, retention_days: int, now: int | None = None) -> GcResult:
        """Mark every referenced blob, sweep the rest, then tidy the database files."""
        t = now or now_ms()
        live = referenced(conn, t - retention_days * 86_400_000)
        kept = removed = freed = 0
        for shard in self.root.iterdir():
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


def _atomic_write(dest: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
