"""Reading JSON documents by dotted path and filling a restore recipe's '{baseline}' placeholders: pure, so the
seed and probe code in integrations/ share it."""

import re
from typing import cast

import msgspec

from argus.core.models import JsonValue, encode_json

_BASELINE = re.compile(r"\{baseline(?:\.([^{}]+))?\}")
_FILL = re.compile(r"\{id\}|" + _BASELINE.pattern)  # one pass: a filled id is never read again
MISSING = object()


class SeedError(Exception):
    """A record could not be created, or its id was not in the response."""


def raw_at(doc: object, path: str) -> object:
    """The JSON value at a dotted path ('.' is the whole document; a number indexes a list), or MISSING."""
    for part in () if path == "." else path.split("."):
        if isinstance(doc, dict) and part in doc:
            doc = doc[part]
        elif isinstance(doc, list) and part.isascii() and part.isdigit() and int(part) < len(doc):
            doc = doc[int(part)]
        else:
            return MISSING
    return doc


def value_at(doc: object, path: str) -> str | None:
    """The scalar at a dotted path ('data.createItem.id'; a number indexes a list) as text, or None."""
    doc = raw_at(doc, path)
    return str(doc) if isinstance(doc, str | int) and not isinstance(doc, bool) and str(doc) else None


def _baseline(baseline: object, m: re.Match[str], scalar: bool = False) -> JsonValue:
    if baseline is MISSING:  # filling '{id}' only (a seed recipe's teardown, a read): the text stays as written
        return m[0]
    got = baseline if m[1] is None else raw_at(baseline, m[1])
    if got is MISSING or (scalar and (got is None or isinstance(got, dict | list))):
        raise SeedError(f"the baseline has no {'scalar ' if scalar else ''}value for {m[0]}")
    return cast(JsonValue, got)


def resolve_baseline(value: JsonValue, baseline: object, target_id: str) -> JsonValue:
    """`value` with '{id}' and each '{baseline}' or '{baseline.<dotted path>}' filled from the captured baseline
    (`MISSING`: none to fill from); config lets a restore recipe use the per-field form only, so a probe knows
    which fields its restore writes back. A string that is one placeholder takes the baseline value with its JSON type
    (5 stays 5); one inside text must be a scalar. A missing value raises SeedError."""
    if isinstance(value, list):
        return [resolve_baseline(v, baseline, target_id) for v in value]
    if isinstance(value, dict):
        return {k: resolve_baseline(v, baseline, target_id) for k, v in value.items()}
    if not isinstance(value, str):
        return value
    if m := _BASELINE.fullmatch(value):
        return _baseline(baseline, m)
    return _FILL.sub(
        lambda m: (
            target_id
            if m[0] == "{id}"
            else got
            if isinstance(got := _baseline(baseline, m, scalar=True), str)
            else encode_json(got).decode()
        ),
        value,
    )


def parse_json(raw: bytes) -> JsonValue:
    try:
        doc: JsonValue = msgspec.json.decode(raw)
    except msgspec.DecodeError:
        return None
    return doc


def leaf_keys(doc: JsonValue) -> list[str]:
    """The keys of the scalar values in `doc`, lower-cased, at any depth, once per occurrence."""
    if isinstance(doc, dict):
        return [
            k
            for key, v in doc.items()
            for k in ((leaf_keys(v) or [key.lower()]) if isinstance(v, dict | list) else [key.lower()])
        ]
    return [k for v in doc for k in leaf_keys(v)] if isinstance(doc, list) else []


def restored_keys(doc: JsonValue) -> frozenset[str]:
    """Lower-cased object keys whose string value carries a '{baseline...}' placeholder, at any depth."""
    if isinstance(doc, dict):
        return frozenset().union(
            *(({k.lower()} if isinstance(v, str) and _BASELINE.search(v) else restored_keys(v)) for k, v in doc.items())
        )
    return frozenset().union(*(restored_keys(v) for v in doc)) if isinstance(doc, list) else frozenset()
