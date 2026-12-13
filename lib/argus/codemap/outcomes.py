"""Read a small set of display expressions from a cited renderer without running application code."""

import re
from typing import Any

from ast_grep_py import SgNode

from argus.codemap.typescript import parse
from argus.core.sanitize import mask


def _tree(node: SgNode, names: dict[str, str], depth: int = 0) -> Any:
    if depth > 16:
        raise ValueError
    children = [c for c in node.children() if c.is_named()]
    kind = node.kind()
    text = node.text()
    if kind == "string" and re.fullmatch(r"""['"][^'"\\]+['"]""", text) and mask(text) == text:
        return ["literal", text[1:-1]]
    if kind in ("true", "false"):
        return ["literal", kind == "true"]
    if kind == "member_expression" and (m := re.fullmatch(r"(?:(\w+)\.)?(settings\.)?(\w+)", text)):
        owner = "record" if m[1] and m[1] != "settings" else "agency"
        if names.setdefault(m[3], owner) != owner:
            raise ValueError
        return ["read", m[3]]
    if kind in ("parenthesized_expression", "jsx_expression") and len(children) == 1:
        return _tree(children[0], names, depth + 1)
    if kind == "subscript_expression" and children[0].kind() == "object":
        entries = {}
        for pair in children[0].children():
            if pair.is_named():
                key, value = pair.field("key"), pair.field("value")
                if not key or not value or key.text().strip("'\"") in entries:
                    raise ValueError
                entries[key.text().strip("'\"")] = _tree(value, names, depth + 1)
        return ["map", entries, _tree(children[1], names, depth + 1)]
    if kind in ("binary_expression", "unary_expression", "ternary_expression"):
        op = "?" if kind == "ternary_expression" else "".join(c.text() for c in node.children() if not c.is_named())
        if op in ("?", "!", "===", "!==", "&&", "||"):
            return [op, *(_tree(c, names, depth + 1) for c in children)]
    raise ValueError


def _owns(node: SgNode, start: int, component: str) -> bool:
    return any(
        a.kind() in ("variable_declarator", "function_declaration")
        and (name := a.field("name"))
        and name.text() == component
        and a.range().start.line + 1 == start
        for a in node.ancestors()
    )


def selectors(data: bytes, path: str, lines: set[int], start: int, component: str, key: str) -> set[str]:
    return {
        m[1]
        for node in parse(data.decode(), path).find_all(kind="binary_expression")
        if node.range().start.line + 1 in lines
        and _owns(node, start, component)
        and (
            m := re.fullmatch(
                r"""searchParams\.get\(['"]""" + re.escape(key) + r"""['"]\)\s*===\s*['"]([\w.-]+)['"]""", node.text()
            )
        )
    }


def rendered(data: bytes, path: str, lines: set[int], start: int, component: str, field: str) -> list[dict[str, Any]]:
    root = parse(data.decode(), path)
    results = []
    for node in root.find_all(kind="jsx_expression"):
        parent = node.parent()
        if not parent or parent.kind() != "jsx_element" or node.range().start.line + 1 not in lines:
            continue
        if not _owns(node, start, component):
            continue
        attrs = parent.children()[0].text()
        labels = re.findall(r"""(?:data-testid|aria-label|id)=["']([^"']+)["']""", attrs)
        if (field and field not in labels) or len([c for c in parent.children() if c.is_named()]) != 3:
            continue
        names: dict[str, str] = {}
        try:
            expr = _tree(node, names)
        except (ValueError, IndexError):
            continue
        results.append(
            {
                "expr": expr,
                "field": field or next(iter(labels), ""),
                "settings": sorted(names),
                "record_settings": sorted(k for k, v in names.items() if v == "record"),
            }
        )
    return results
