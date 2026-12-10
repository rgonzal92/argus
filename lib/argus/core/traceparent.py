"""W3C Trace Context `traceparent` header: parse, validate and create."""

import re
import secrets

import msgspec

_V00 = re.compile(r"([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
_ZERO_TRACE = "0" * 32
_ZERO_PARENT = "0" * 16


class TraceParent(msgspec.Struct, frozen=True):
    version: str
    trace_id: str
    parent_id: str
    flags: str

    @property
    def sampled(self) -> bool:
        return bool(int(self.flags, 16) & 1)

    def header(self) -> str:
        return f"{self.version}-{self.trace_id}-{self.parent_id}-{self.flags}"


def parse(value: str) -> TraceParent | None:
    """None for anything a conforming receiver must ignore."""
    v = value.strip()
    m = _V00.match(v)
    if not m:
        return None
    version, trace_id, parent_id, flags = m.groups()
    rest = v[m.end() :]
    if version == "ff" or trace_id == _ZERO_TRACE or parent_id == _ZERO_PARENT:
        return None
    if version == "00" and rest:  # version 00 has exactly four fields
        return None
    if rest and not rest.startswith("-"):  # a later version may only append fields
        return None
    return TraceParent(version, trace_id, parent_id, flags)


def _nonzero_hex(nbytes: int) -> str:
    while (h := secrets.token_hex(nbytes)) == "0" * (2 * nbytes):  # pragma: no cover - vanishingly rare
        pass
    return h


def new(sampled: bool = True) -> TraceParent:
    return TraceParent("00", _nonzero_hex(16), _nonzero_hex(8), "01" if sampled else "00")
