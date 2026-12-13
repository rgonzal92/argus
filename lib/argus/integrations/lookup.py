"""Read-only traffic. Proof and failures live longer than the browser event queues."""

import json
import re
from collections import Counter
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from graphql import FieldNode, FragmentDefinitionNode, GraphQLError, OperationDefinitionNode, VariableNode, parse
from playwright.async_api import WebSocketRoute

from argus.store.research import Agency, scope


def unique(pairs: list[tuple[str, Any]], *, complete: bool = False) -> dict[str, Any]:
    if len(dict(pairs)) != len(pairs) or (complete and ("hasNextPage", True) in pairs):
        raise ValueError("duplicate field or incomplete page")
    return dict(pairs)


def operation(
    doc: Any, mutations: frozenset[str], kind: str = "query", field: str = "", root_name: str = ""
) -> str | None:
    if (
        not isinstance(doc, dict)
        or set(doc) - {"query", "operationName", "variables"}
        or not isinstance(doc.get("query"), str)
        or not isinstance(doc.get("variables", {}), dict)
    ):
        return None
    try:
        defs = parse(doc["query"], max_tokens=20000, allow_empty_selection_sets=False).definitions
    except (GraphQLError, RecursionError):
        return None
    names = []
    for node in defs:
        if isinstance(node, FragmentDefinitionNode):
            continue
        if not isinstance(node, OperationDefinitionNode) or node.operation.value != kind:
            return None
        names.append(node.name.value if node.name else "")
    if not names or len(set(names)) != len(names) or mutations.intersection(names) or (len(names) > 1 and "" in names):
        return None
    selected = doc.get("operationName", names[0] if len(names) == 1 else None)
    if not isinstance(selected, str) or selected not in names:
        return None
    if field or root_name:
        node = next(
            n for n in defs if isinstance(n, OperationDefinitionNode) and (n.name.value if n.name else "") == selected
        )
        if (
            (field and sum(v.variable.name.value == field for v in node.variable_definitions or ()) != 1)
            or len(node.selection_set.selections) != 1
            or not isinstance(first := node.selection_set.selections[0], FieldNode)
            or first.alias
            or first.directives
            or (root_name and first.name.value != root_name)
            or (
                field
                and (
                    sum(arg.name.value == field for arg in first.arguments or ()) != 1
                    or not any(
                        arg.name.value == field
                        and isinstance(arg.value, VariableNode)
                        and arg.value.name.value == field
                        for arg in first.arguments or ()
                    )
                )
            )
        ):
            return None
    return selected


def payload(method: str, url: str, body: bytes | None) -> dict[str, Any]:
    if method == "POST":
        return json.loads((body or b"").decode(), object_pairs_hook=unique) if not urlsplit(url).query else {}
    doc = unique(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    if "variables" in doc:
        doc["variables"] = json.loads(doc["variables"], object_pairs_hook=unique)
    return doc


def allowed(method: str, url: str, body: bytes | None, party: bool, mutations: frozenset[str]) -> bool:
    parts = urlsplit(url)
    gql = parts.path.rstrip("/").lower().endswith("/graphql")
    if (
        method in ("GET", "HEAD", "OPTIONS")
        and not body
        and not any(
            k in ("operationName", "extensions", "variables")
            or (k == "query" and re.search(r"[{}]|\b(?:mutation|subscription|query)\b", v, re.I))
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        )
        and (not gql or method == "OPTIONS")
    ):
        return True
    try:
        return (
            party
            and gql
            and method in ("GET", "POST")
            and (method == "POST" or not body)
            and operation(payload(method, url, body), mutations) is not None
        )
    except (ValueError, RecursionError):
        return False


def _record_ids(data: Any) -> set[str]:
    if isinstance(data, dict) and type(data.get("id")) in (int, str):
        rid = scope(str(data["id"]))
        return {rid} | {
            scope(json.dumps([rid, k, str(v).casefold() if k == "__typename" else str(v)]))
            for k, v in data.items()
            if (k == "__typename" or k.endswith("Id")) and type(v) in (int, str)
        }
    children = data if isinstance(data, list) else ()
    return {rid for row in children for rid in _record_ids(row)}


class Lookup:
    def __init__(self) -> None:
        self.failures: Counter[str] = Counter()
        self.agency: Agency | None = None
        self.expected, self.blocked_sockets, self.proven = "", 0, False
        self.traits: dict[str, dict[str, set[str]]] = {}
        self.pages: dict[str, str] = {}
        self.used: set[str] = set()
        self.cursors: dict[str, set[str]] = {}
        self.streams: dict[WebSocketRoute, dict[str, set[str]]] = {}

    def observed(self, kind: str, rid: str, values: dict[str, Any]) -> None:
        if len(self.traits) < 200 or scope(rid) in self.traits:
            self.traits.setdefault(scope(rid), {})[kind] = {scope(kind + "=" + str(v)) for v in values.values()}

    def invalidate_records(self) -> None:
        for subs in self.streams.values():
            subs.update({key: set() for key in subs})

    def live(self, records: tuple[str, ...], *, fresh: bool = False, required: tuple[str, ...] = ()) -> list[str]:
        return [
            rid
            for rid in records
            if (not fresh or rid not in self.used)
            and any(
                rid in ids and all(key in ids for key in required)
                for subs in self.streams.values()
                for ids in subs.values()
            )
        ]

    def fail(self, why: str) -> None:
        self.failures[why] += 1

    def _page(self, doc: dict[str, Any], data: Any) -> None:
        if not isinstance(data, dict):
            raise ValueError
        params = dict(doc.get("variables", {}))
        cursor = params.pop("after", None)
        key = scope(json.dumps(doc | {"variables": params}, sort_keys=True))
        info = [v.get("pageInfo") for v in data.values() if isinstance(v, dict) and "pageInfo" in v]
        if not info and not cursor and key not in self.pages and "pageInfo" not in doc.get("query", ""):
            return
        if len(info) != 1 or not isinstance(info[0], dict) or self.pages.get(key) != cursor:
            raise ValueError
        page = info[0]
        if page.get("hasNextPage") is False:
            self.pages.pop(key, None)
            self.cursors.pop(key, None)
        elif (
            page.get("hasNextPage") is True and isinstance(end := page.get("endCursor"), str) and end and end != cursor
        ):
            seen = self.cursors.setdefault(key, set())
            if end in seen:
                raise ValueError
            seen.add(end)
            self.pages[key] = end
        else:
            raise ValueError

    def observe(
        self, method: str, url: str, body: bytes | None, status: int, response: bytes, headers: dict[str, str]
    ) -> None:
        if self.agency and urlsplit(url).path == self.agency.path and not 200 <= status < 300:
            self.proven = False
        if not 200 <= status < 300 or status == 206:
            self.fail("permission denied" if status in (401, 403) else f"incomplete read HTTP {status}")
            return
        a, path = self.agency, urlsplit(url).path
        try:
            if path.rstrip("/").lower().endswith("/graphql"):
                reply = json.loads(response, object_pairs_hook=unique)
                if (
                    not isinstance(reply, dict)
                    or reply.get("errors")
                    or reply.get("data") is None
                    or reply.get("hasNext")
                ):
                    completed = (
                        isinstance(reply, dict)
                        and "data" in reply
                        and reply.get("errors")
                        and not reply.get("hasNext")
                        and not any(
                            term in str(reply["errors"]).lower()
                            for term in ("forbidden", "unauthor", "permission", "access denied", "unauthenticat")
                        )
                    )
                    self.fail("GraphQL response error" if completed else "GraphQL errors or incomplete data")
                    return
                request = payload(method, url, body)
                if b"pageInfo" in response or self.pages or "pageInfo" in request.get("query", ""):
                    self._page(request, reply["data"])
            if a and path == a.path:
                doc = payload(method, url, body) if a.operation else {}
                if a.operation and (
                    operation(
                        doc,
                        frozenset(),
                        field="" if a.header else a.field,
                        root_name=(root := a.root or a.operation[:1].lower() + a.operation[1:]),
                    )
                    != a.operation
                    or not path.rstrip("/").lower().endswith("/graphql")
                    or not isinstance(reply["data"], dict)
                    or reply["data"].get(root) is None
                ):
                    return
                value = (
                    headers.get(a.header.lower())
                    if a.header
                    else (doc["variables"] if a.operation else unique(parse_qsl(urlsplit(url).query))).get(a.field)
                )
                selected = reply["data"][root] if a.operation else json.loads(response, object_pairs_hook=unique)
                rows = selected if isinstance(selected, list) else [selected]
                if (
                    type(value) not in (int, str)
                    or not rows
                    or str(value) != self.expected
                    or any(not isinstance(row, dict) or str(row.get(a.field)) != self.expected for row in rows)
                ):
                    self.proven = False
                    self.fail("conflicting agency")
                else:
                    self.proven = True
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            if a and path == a.path:
                self.proven = False
            self.fail("incomplete response")

    async def socket(self, ws: WebSocketRoute, mutations: frozenset[str], denied: Any) -> None:
        a = self.agency
        if not a or not a.subscription or urlsplit(ws.url).path != a.path or denied(None):
            self.blocked_sockets += 1
            if a and a.subscription:
                self.fail("live updates unavailable")
            await ws.close()
            return
        server, subscriptions = ws.connect_to_server(), dict[str, set[str]]()
        self.streams[ws] = subscriptions

        async def disconnected(code: int | None, reason: str | None) -> None:
            self.streams.pop(ws, None)
            await server.close(code=code)

        async def closed(code: int | None, reason: str | None) -> None:
            if self.streams.pop(ws, None):
                self.fail("live updates unavailable")
            await ws.close(code=code)

        async def send(message: str | bytes) -> None:
            try:
                msg = json.loads(message, object_pairs_hook=unique)
                doc = msg.get("payload")
                if (
                    isinstance(message, str)
                    and not denied(message.encode())
                    and (
                        msg in ({"type": "connection_init"}, {"type": "ping"}, {"type": "pong"})
                        or (
                            isinstance(msg.get("id"), str)
                            and (
                                (set(msg) == {"type", "id"} and msg["type"] == "complete")
                                or (
                                    set(msg) == {"type", "id", "payload"}
                                    and msg["type"] == "subscribe"
                                    and msg["id"]
                                    and msg["id"] not in subscriptions
                                    and operation(doc, mutations, "subscription", a.field) is not None
                                    and doc["query"] == a.subscription
                                    and type(doc["variables"][a.field]) in (int, str)
                                    and str(doc["variables"][a.field]) == self.expected
                                )
                            )
                        )
                    )
                ):
                    if msg["type"] == "subscribe":
                        subscriptions[msg["id"]] = set()
                    if msg["type"] == "complete":
                        subscriptions.pop(msg["id"], None)
                    server.send(message)
                    return
            except (ValueError, AttributeError, KeyError, RecursionError):
                pass
            self.fail("unsafe live updates blocked")
            await ws.close()

        def receive(message: str | bytes) -> None:
            try:
                msg = json.loads(message, object_pairs_hook=lambda pairs: unique(pairs, complete=True))
                kind = msg.get("type")
                if kind in ("next", "error", "complete") and msg.get("id") not in subscriptions:
                    self.fail("unknown live response")
                if kind == "complete":
                    subscriptions.pop(msg.get("id", ""), None)
                if (
                    kind not in ("connection_ack", "ping", "pong", "next", "complete")
                    or (msg.get("payload") or {}).get("errors")
                    or (
                        kind == "next"
                        and ((msg.get("payload") or {}).get("data") is None or msg["payload"].get("hasNext"))
                    )
                ):
                    self.fail("subscription error")
                elif kind == "next" and msg.get("id") in subscriptions:
                    data = msg["payload"]["data"]
                    root = re.search(r"\{\s*(\w+)", a.subscription)
                    subscriptions[msg["id"]] = set()
                    if not root or not isinstance(data, dict) or list(data) != [root[1]]:
                        raise ValueError
                    rows = data[root[1]]
                    rows = rows if isinstance(rows, list) else [rows]
                    if any(not isinstance(row, dict) or str(row.get(a.field)) != self.expected for row in rows):
                        raise ValueError
                    subscriptions[msg["id"]] = _record_ids(rows)
                    self.used.difference_update(subscriptions[msg["id"]])
            except (ValueError, TypeError, AttributeError, RecursionError):
                self.fail("unknown live response")
            ws.send(message)

        ws.on_close(disconnected)
        ws.on_message(send)
        server.on_message(receive)
        server.on_close(closed)
