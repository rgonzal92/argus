"""What a lease learns from the first-party JSON that flows by. Pure: plain JSON values in, findings out; the
Monitor reads each body once and feeds it here.

Silent write. The watcher keeps the flat scalar fields of every `{id, …}` object it sees, anywhere inside a read
reply or a write's payload (a GraphQL call's `variables` included; a REST body with no id is the record its URL
ends on). For a 2xx write it notes only the fields whose sent value differs from the value read before. A later
read flags the write when that set is not empty and every field in it still holds the old value. A save that
changed nothing raises nothing. It needs a later read of the same record: an explorer reloads after a save.

Reply contract. A 2xx reply of a REST operation that lacks, or holds null for, a field its OpenAPI document
requires (codemap `response_required`) is schema drift.
"""

import base64
import contextlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Sequence

from argus.core.enums import SignalKind
from argus.core.models import JsonValue
from argus.core.sanitize import sensitive_key

Fields = dict[str, JsonValue]
Finding = tuple[SignalKind, str, str]  # (kind, signal key, message)
DEPTH = 8
SEEN_CAP = 200  # records one reply batch may add to observed_entities
TENANT = re.compile(r"(tenant|org(ani[sz]ation)?)(_?id)?|tid", re.IGNORECASE)
ROLE = re.compile(r"roles?", re.IGNORECASE)  # not "groups": a directory group is no app role


def claims(bearer: str) -> JsonValue:
    """The payload of a JWT bearer header, read and never verified: the server did that. {} for an opaque token."""
    parts = bearer.rpartition(" ")[2].split(".")
    with contextlib.suppress(ValueError):
        if len(parts) == 3:
            found: JsonValue = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            return found
    return {}


def identity(doc: JsonValue, depth: int = 0) -> tuple[set[str], set[str]]:
    """(tenants, roles) a who-am-I reply, a token payload or a write's body names. Objects are walked; lists are
    not: a list of organizations names none of them as the session's."""
    tenants, roles = set[str](), set[str]()
    for key, value in doc.items() if isinstance(doc, dict) and depth < DEPTH else ():
        if isinstance(value, dict):
            inner = identity(value, depth + 1)
            tenants |= inner[0]
            roles |= inner[1]
        elif TENANT.fullmatch(key) and isinstance(value, (str, int)):
            tenants.add(str(value))
        elif ROLE.fullmatch(key):
            roles |= {v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str)}
    return tenants, roles


def records(doc: JsonValue, depth: int = 0, under: str = "") -> Iterator[tuple[str, Fields, str]]:
    """(id, flat scalar fields, the key it was kept under) of every object with a string or whole-number `id`, at
    any depth up to DEPTH."""
    inner: list[tuple[str, JsonValue]] = [(under, v) for v in doc] if isinstance(doc, list) else []
    if isinstance(doc, dict):
        rid = doc.get("id")
        if isinstance(rid, (str, int)) and not isinstance(rid, bool):
            yield str(rid), {k: v for k, v in doc.items() if k != "id" and not isinstance(v, (dict, list))}, under
        inner = list(doc.items())
    for key, value in inner if depth < DEPTH else ():
        yield from records(value, depth + 1, key)


def traits(fields: Fields) -> Fields:
    """The fields of a record worth keeping to find it again by a precondition's words ("a disabled rule", "a unit
    in Manual mode"): booleans and short one-word values. Never a name, free text, or a key that reads as secret."""
    return {
        k: v
        for k, v in fields.items()
        if not sensitive_key(k)
        and "name" not in k.lower()
        and (isinstance(v, bool) or (isinstance(v, str) and re.fullmatch(r"[A-Za-z][A-Za-z_-]{1,23}", v)))
    }


def _named(doc: JsonValue, depth: int = 0) -> Iterator[tuple[str, str, bool]]:
    """(key, value, is a record's id) of each scalar field, and of each key that holds a record or a list of them
    (the first one's id). Keys are compared without case, '_' and '-'."""
    for key, value in doc.items() if isinstance(doc, dict) and depth < DEPTH else ():
        first = value[0] if isinstance(value, list) and value else value
        rid = first.get("id") if isinstance(first, dict) else first
        if isinstance(rid, (str, int)) and not isinstance(rid, bool):
            yield re.sub(r"[_-]", "", key.lower()), str(rid), isinstance(first, dict)
        yield from _named(first, depth + 1)


def paths(routes: Iterable[str], doc: JsonValue) -> dict[str, str]:
    """route -> a real path, for each route with exactly one ':name' part that `doc` holds a value for: a field
    called as the name ('unitId' for ':unitId'; never a bare 'id', which any record has), else the id of a record
    kept under a key that ends as the segment before it does ('units' or 'adminUnits' for '/units/:id') or that
    the name is called after ('unit' for ':unitId'). A value that is not one plain path
    segment is no value. Nothing is made up: the id comes from the app's own reply."""
    scalars, listed, out = dict[str, str](), dict[str, str](), dict[str, str]()
    for key, value, record in _named(doc):
        (listed if record else scalars).setdefault(key, value)
    for route in routes:
        segs = route.split("/")
        at = [i for i, s in enumerate(segs) if s.startswith(":")]
        if len(at) != 1:
            continue
        name, before = (re.sub(r"[_-]", "", segs[i].lower().lstrip(":")) for i in (at[0], at[0] - 1))
        mine = (v for k, v in listed.items() if (before and k.endswith(before)) or k + "id" == name)
        found = (scalars.get(name) if name != "id" else None) or next(mine, None)
        if found and re.fullmatch(r"[\w.~-]+", found):
            out[route] = "/".join([*segs[: at[0]], found, *segs[at[0] + 1 :]])
    return out


class Watch:
    """One lease's memory of the records it read and the writes it sent."""

    def __init__(self, contract: Callable[[str, str], Sequence[str]] = lambda method, path: ()) -> None:
        self._contract = contract
        self._read: dict[str, Fields] = {}
        self._sent: dict[str, tuple[str, Fields]] = {}  # record id -> (the write's call, changed field -> old value)
        self.seen: dict[tuple[str, str], Fields] = {}  # (key, record id) -> traits, new since the Monitor took them

    def saw(self, method: str, path: str, call: str, write: bool, sent: JsonValue, got: JsonValue) -> list[Finding]:
        """One 2xx exchange: `sent` is the request's JSON (None without one), `got` the reply's."""
        missing = [f for f in self._contract(method, path) if not isinstance(got, dict) or got.get(f) is None]
        out: list[Finding] = [
            (SignalKind.SCHEMA_DRIFT, f"{call}: no {f}", f"{call} answered 2xx without the required field {f}")
            for f in missing
        ]
        tail = path.rstrip("/").rsplit("/", 1)[-1]  # a bare REST list is the records of the segment its URL ends on
        if write:
            for rid, fields, _ in list(records(sent)) or [(tail, sent if isinstance(sent, dict) else {}, "")]:
                before = self._read.get(rid, {})
                changed = {k: before[k] for k, v in fields.items() if k in before and before[k] != v}
                if changed and fields.keys() <= before.keys() | {"id"}:  # the same kind of record, not just the same id
                    self._sent[rid] = (call, changed)
            return out
        for rid, fields, under in records(got, under=tail):
            if under and (kept := traits(fields)) and len(self.seen) < SEEN_CAP:
                self.seen[under, rid] = kept
            sender, changed = self._sent.get(rid, ("", {}))
            shown = changed and changed.keys() <= fields.keys() and self._sent.pop(rid)  # else the read tells nothing
            if shown and all(fields[k] == old for k, old in changed.items()):
                names = ", ".join(sorted(changed))
                why = f"{sender} answered 2xx but did not save {names}"
                out.append((SignalKind.SILENT_WRITE, f"{sender}: {names}", why))
            self._read.setdefault(rid, {}).update(fields)
        return out
