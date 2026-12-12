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

from collections.abc import Callable, Iterator, Sequence

from argus.core.enums import SignalKind
from argus.core.models import JsonValue

Fields = dict[str, JsonValue]
Finding = tuple[SignalKind, str, str]  # (kind, signal key, message)
DEPTH = 8


def records(doc: JsonValue, depth: int = 0) -> Iterator[tuple[str, Fields]]:
    """(id, flat scalar fields) of every object with a string or whole-number `id`, at any depth up to DEPTH."""
    if isinstance(doc, dict):
        rid = doc.get("id")
        if isinstance(rid, (str, int)) and not isinstance(rid, bool):
            yield str(rid), {k: v for k, v in doc.items() if k != "id" and not isinstance(v, (dict, list))}
        doc = list(doc.values())
    for value in doc if isinstance(doc, list) and depth < DEPTH else ():
        yield from records(value, depth + 1)


class Watch:
    """One lease's memory of the records it read and the writes it sent."""

    def __init__(self, contract: Callable[[str, str], Sequence[str]] = lambda method, path: ()) -> None:
        self._contract = contract
        self._read: dict[str, Fields] = {}
        self._sent: dict[str, tuple[str, Fields]] = {}  # record id -> (the write's call, changed field -> old value)

    def saw(self, method: str, path: str, call: str, write: bool, sent: JsonValue, got: JsonValue) -> list[Finding]:
        """One 2xx exchange: `sent` is the request's JSON (None without one), `got` the reply's."""
        missing = [f for f in self._contract(method, path) if not isinstance(got, dict) or got.get(f) is None]
        out: list[Finding] = [
            (SignalKind.SCHEMA_DRIFT, f"{call}: no {f}", f"{call} answered 2xx without the required field {f}")
            for f in missing
        ]
        if write:
            tail = path.rstrip("/").rsplit("/", 1)[-1]
            for rid, fields in list(records(sent)) or [(tail, sent if isinstance(sent, dict) else {})]:
                before = self._read.get(rid, {})
                changed = {k: before[k] for k, v in fields.items() if k in before and before[k] != v}
                if changed and fields.keys() <= before.keys() | {"id"}:  # the same kind of record, not just the same id
                    self._sent[rid] = (call, changed)
            return out
        for rid, fields in records(got):
            sender, changed = self._sent.pop(rid, ("", {}))
            if changed and all(k in fields and fields[k] == old for k, old in changed.items()):
                names = ", ".join(sorted(changed))
                out.append(
                    (SignalKind.SILENT_WRITE, f"{sender}: {names}", f"{sender} answered 2xx but did not save {names}")
                )
            self._read.setdefault(rid, {}).update(fields)
        return out
