"""What an extractor returns for one file. Refs are resolved later, across all files and repos.

A ref is (edge kind, target, variant). Edges point from the dependent node to what it depends on, so
impact walks them backwards. A target that starts with '?' is a guess: when it resolves to nothing it
is dropped instead of being recorded as an unresolved edge.
"""

import re
from typing import Any

import msgspec

Ref = tuple[str, str, str]
Constraint = tuple[str, str, str]  # field, rule, value
LIST_ATTRS = ("fn", "cs_method", "client")  # several callers can share one REST path, so these accumulate


class NodeFact(msgspec.Struct):
    kind: str
    name: str
    line: int
    attrs: dict[str, Any] = {}
    refs: list[Ref] = []
    constraints: list[Constraint] = []


class FileFacts(msgspec.Struct):
    nodes: list[NodeFact] = []
    unresolved: list[tuple[str, str]] = []  # (what the source wrote, reason), for imports no file can satisfy
    routers: list[tuple[str, str]] = []
    imports: list[str] = []  # every import spec, resolved later against the files indexed then
    reexports: dict[str, list[str]] = {}  # exported name -> [spec, original name]; '*' -> [specs]
    counts: dict[str, int] = {}  # 'rule.<name>.matches' | 'rule.<name>.missed' -> times (sync.rule_counts)
    patterns: dict[str, str] = {}
    schemas: dict[str, list[Constraint]] = {}
    exports: dict[str, str] = {}  # public name -> local constant for validation rules
    pw_refs: dict[str, list[str]] = {}  # a tests repo's page object: 'routes' | 'test_ids' | 'operations' -> values
    pw_seed: dict[str, list[Any]] = {}  # a tests repo's file: 'opens' | 'paths' | 'locators' (pwtest.harvest)

    def tally(self, rule: str, matched: bool = True, n: int = 1) -> None:
        """Count `n` matches, or misses, of a section 9.2 rule in this file."""
        key = f"rule.{rule}.{'matches' if matched else 'missed'}"
        if n:
            self.counts[key] = self.counts.get(key, 0) + n

    def node(self, kind: str, name: str, line: int, **attrs: Any) -> NodeFact:
        """The node of this kind and name, created on first use, so repeated hits merge."""
        n = next((n for n in self.nodes if n.kind == kind and n.name == name), None)
        if n is None:
            n = NodeFact(kind=kind, name=name, line=line, attrs={}, refs=[], constraints=[])
            self.nodes.append(n)
        for k, v in attrs.items():
            if k not in LIST_ATTRS:
                n.attrs[k] = v
            elif v not in n.attrs.setdefault(k, []):
                n.attrs[k].append(v)
        return n


def file_key(repo_id: str, rel_path: str) -> str:
    return f"{repo_id}:{rel_path}"


_PARAM = re.compile(r"^(?::\w+|\{[^}]*\}|\$\{[^}]*\})$")
_INLINE_PARAM = re.compile(r"\$?\{[^}]*\}")


def rest_key(method: str, path: str) -> str:
    """'DELETE /api/members/:p' for '/api/members/${id}', 'api/members/{id:int}' and the like; a parameter inside a
    segment too: 'api/v{version:apiVersion}/items' is '/api/v:p/items'."""
    p = re.sub(r"^\w+://[^/]+", "", path.strip()).split("?", 1)[0]
    segs = [":p" if _PARAM.match(s) else _INLINE_PARAM.sub(":p", s).lower() for s in p.strip("/").split("/") if s]
    return f"{method.upper()} /{'/'.join(segs)}"


def ver_wildcard(key: str) -> str:
    """A REST key with its version segments as parameters: 'GET /api/v1/items' -> 'GET /api/v:p/items', the key of
    a `[Route("api/v{version:apiVersion}/items")]` controller."""
    return re.sub(r"/v\d+(?=/|$)", "/v:p", key)


def graphql_field(method_name: str) -> str:
    """The schema field a C# resolver method serves, by the usual convention: drop 'Get' and 'Async'."""
    name = re.sub(r"Async$", "", method_name)
    name = re.sub(r"^Get(?=[A-Z])", "", name)
    return name[:1].lower() + name[1:]


def route_join(*parts: str) -> str:
    segs = [s for p in parts for s in p.split("/") if s]
    return "/" + "/".join(segs)


def nest(*parts: str) -> str:
    """A nested route's path, outermost part first: a part that starts with '/' already holds its parents' (React
    Router's absolute child path), so it is not joined to them again."""
    start = max((i for i, p in enumerate(parts) if p.startswith("/")), default=0)
    return route_join(*parts[start:])
