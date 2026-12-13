"""The schema-openapi rule (spec 9.2): an OpenAPI 3.x or Swagger 2.0 document in JSON, read with the standard library.

Each schema (`components.schemas`, Swagger's `definitions`) becomes a validator node named 'openapi:<Schema>', with a
constraint per property keyword: required, min and max (an exclusive bound as '>n' or '<n', in either the 3.0 boolean
or the 3.1 number form), min_length, max_length, regex (pattern), enum ('|'-joined), nullable and type (format). Each
operation becomes a handler node named 'openapi:<operationId>' ('openapi:<REST key>' without one) whose `openapi_rest`
attr is its REST key: sync.resolve_all serves a REST call with it only when no C# controller action has that key. Its
parameters' constraints are on it, and its request body's schema is a `validates` ref to that schema's validator. Its
`response_required` attr lists the top-level fields each success status requires: required and not nullable. The
'openapi:' prefix keeps a REST DTO apart from a GraphQL input of the same name. Every node is a match; nothing misses.
A file that is not JSON, or not an OpenAPI document, gives nothing; a malformed part of one gives less, never an
error. YAML documents are not read.
"""

import json
import os
from typing import Any
from urllib.parse import urlsplit

from argus.codemap.facts import Constraint, FileFacts, rest_key

VERBS = ("get", "post", "put", "patch", "delete")
_KEYWORDS = {  # keyword -> (rule, the sign of an exclusive bound)
    "minimum": ("min", ">"),
    "exclusiveMinimum": ("min", ">"),
    "maximum": ("max", "<"),
    "exclusiveMaximum": ("max", "<"),
    "minLength": ("min_length", ""),
    "maxLength": ("max_length", ""),
    "pattern": ("regex", ""),
}


def is_openapi(rel_path: str) -> bool:
    """A JSON file named like an OpenAPI document ('openapi.json', 'swagger.v1.json'), not a lock file."""
    name = os.path.basename(rel_path).lower()
    return name.endswith(".json") and ("openapi" in name or "swagger" in name) and "lock" not in name


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _exclusive(s: dict[str, Any], key: str) -> bool:
    """A 3.1 `exclusiveMinimum: 5`, or a 3.0 `minimum: 5` with `exclusiveMinimum: true`."""
    return key.startswith("exclusive") or s.get(f"exclusive{key[0].upper()}{key[1:]}") is True


def _constraints(field: str, s: dict[str, Any], required: bool) -> list[Constraint]:
    """The constraints one property or parameter schema puts on a field."""
    out = [
        (field, rule, (sign if _exclusive(s, k) else "") + str(s[k]))
        for k, (rule, sign) in _KEYWORDS.items()
        if s.get(k) is not None and not isinstance(s[k], bool)
    ]
    out += [(field, "required", "")] if required else []
    out += [(field, "enum", "|".join(str(v) for v in s["enum"] if v is not None))] if _list(s.get("enum")) else []
    out += [(field, "nullable", "")] if s.get("nullable") is True else []
    return out + ([(field, "type", s["format"])] if isinstance(s.get("format"), str) else [])


def _required(media: Any, schemas: dict[str, Any]) -> set[str]:
    schema = _obj(_obj(media).get("schema"))
    shape = _obj(schemas.get(str(schema.get("$ref") or "").rsplit("/", 1)[-1], schema))
    fields = set[str]()
    for name in _list(shape.get("required")):
        if isinstance(name, str):
            prop = _obj(_obj(shape.get("properties")).get(name))
            if prop.get("nullable") is not True and "null" not in _list(prop.get("type")):
                fields.add(name)
    return fields


def extract(text: str) -> FileFacts:
    facts = FileFacts(nodes=[], unresolved=[])
    try:
        doc = _obj(json.loads(text.lstrip("\ufeff")))  # .NET tools often write a BOM
    except ValueError:
        return facts
    if not {"openapi", "swagger"} & doc.keys() or not isinstance(doc.get("paths"), dict):
        return facts
    schemas = _obj(_obj(doc.get("components")).get("schemas")) or _obj(doc.get("definitions"))
    for name, schema in ((n, s) for n, s in schemas.items() if isinstance(s, dict)):
        v = facts.node("validator", f"openapi:{name}", 1)
        v.constraints += [(f, "required", "") for f in _list(schema.get("required")) if isinstance(f, str)]
        v.constraints += [c for f, p in _obj(schema.get("properties")).items() for c in _constraints(f, _obj(p), False)]
        facts.tally("schema-openapi")
    servers = [str(_obj(s).get("url") or "") for s in _list(doc.get("servers"))]  # OpenAPI 3; basePath: Swagger 2
    base = str(doc.get("basePath") or (urlsplit(servers[0]).path if len(servers) == 1 else "")).rstrip("/")
    for path, item in doc["paths"].items():
        for verb, op in ((v, o) for v, o in _obj(item).items() if v in VERBS and isinstance(o, dict)):
            key = rest_key(verb, base + path)
            h = facts.node("handler", f"openapi:{op.get('operationId') or key}", 1, openapi_rest=key)
            facts.tally("schema-openapi")
            params = [p for p in _list(item.get("parameters")) + _list(op.get("parameters")) if "name" in _obj(p)]
            content = _obj(_obj(op.get("requestBody")).get("content")).values()
            bodies = [p for p in params if p.get("in") == "body"] + [_obj(c) for c in content]  # Swagger 2, OpenAPI 3
            refs = [str(_obj(b.get("schema")).get("$ref") or "") for b in bodies]
            h.refs += [("validates", f"?validator:openapi:{r.rsplit('/', 1)[-1]}", "") for r in refs if r]
            required = {}
            for code, response in _obj(op.get("responses")).items():
                if code.startswith("2"):
                    media = list(_obj(_obj(response).get("content")).values()) or [response]
                    required[code.upper()] = sorted(set.intersection(*(_required(m, schemas) for m in media)))
            if any(required.values()):
                h.attrs["response_required"] = required
            h.constraints += [
                c
                for p in params
                if p.get("in") != "body"
                for c in _constraints(str(p["name"]), _obj(p.get("schema")) or p, p.get("required") is True)
            ]
    return facts
