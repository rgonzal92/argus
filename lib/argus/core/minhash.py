"""MinHash over character shingles, 64 values packed into 128 bytes: the tier-3 rerank of bug search.

One-permutation hashing: each shingle is hashed once and kept as the minimum of one of 64 bins, so a
signature costs one hash per shingle rather than 64. Empty bins borrow from the next filled bin
(rotation densification), so short texts still compare correctly.
"""

import hashlib
import re
import struct

NUM_BINS = 64
SHINGLE = 5
_VALUE_MASK = 0xFFFF
_PACK = struct.Struct(f">{NUM_BINS}H")
_SPACE = re.compile(r"\s+")


def shingles(text: str, k: int = SHINGLE) -> set[int]:
    t = _SPACE.sub(" ", text.lower()).strip().ljust(k)
    return {
        int.from_bytes(hashlib.blake2b(t[i : i + k].encode(), digest_size=8).digest())
        for i in range(len(t) - k + 1)
    }


def signature(text: str) -> bytes:
    bins: list[int | None] = [None] * NUM_BINS
    for h in shingles(text):
        i, v = h % NUM_BINS, (h >> 6) & _VALUE_MASK
        cur = bins[i]
        if cur is None or v < cur:
            bins[i] = v
    out = [0] * NUM_BINS
    for i in range(NUM_BINS):
        for step in range(NUM_BINS):
            found = bins[(i + step) % NUM_BINS]
            if found is not None:
                out[i] = (found + step * 0x9E37) & _VALUE_MASK  # the offset keeps borrowed values distinct
                break
    return _PACK.pack(*out)


def similarity(a: bytes, b: bytes) -> float:
    """Estimated Jaccard similarity of the two texts' shingle sets: 0.0 to 1.0."""
    same: int = sum(1 for x, y in zip(_PACK.unpack(a), _PACK.unpack(b), strict=True) if x == y)
    return same / NUM_BINS
