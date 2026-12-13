"""TypeScript and TSX extraction (spec 9.2, dimensions 1-4)."""

import json
import os
import re
from pathlib import Path
from typing import Any

import msgspec
from ast_grep_py import SgNode, SgRoot

from argus.codemap import graphql
from argus.codemap.facts import FileFacts, NodeFact, file_key, nest, rest_key
from argus.core.config import CodemapNames

DOCUMENT_KEYS = ("query", "mutation", "subscription", "document")
SCOPES = ("method_definition", "function_declaration", "arrow_function", "function_expression")
GQL_HOOKS = {"useQuery", "useMutation", "useLazyQuery", "useSubscription", "useSuspenseQuery"}
GENERATED_HOOK = re.compile(r"^use(\w+?)(Query|LazyQuery|SuspenseQuery|Mutation|Subscription)$")
HTTP_VERBS = {"get", "post", "put", "patch", "delete"}
OVERLAYS = {"Dialog", "Drawer", "Menu", "Popover", "Modal", "Window", "Popup"}
OPEN_PROPS = {"open", "show", "visible", "isOpen"}
STORE_INIT = {"makeAutoObservable", "makeObservable"}
STORAGE = ("localStorage", "sessionStorage")
RESOLVE_EXTS = (".tsx", ".ts", ".jsx", ".js", "/index.tsx", "/index.ts", "/index.jsx", "/index.js", ".json")
JSX = ("jsx_element", "jsx_self_closing_element")


class TsContext(msgspec.Struct, frozen=True):
    repo_id: str
    root: str  # absolute repo root
    base_url: str = "."
    aliases: tuple[tuple[str, tuple[str, ...]], ...] = ()  # ('@x/*', ('src/*',))
    names: CodemapNames = CodemapNames()


def _strip_jsonc(text: str) -> str:
    text = re.sub(r'("(?:[^"\\]|\\.)*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
    return re.sub(r",(\s*[}\]])", r"\1", text)


def _compiler_options(path: Path, depth: int = 0) -> dict[str, Any]:
    """compilerOptions of a tsconfig over those of the relative configs it extends (5 levels), child winning."""
    data = json.loads(_strip_jsonc(path.read_text(encoding="utf-8")))
    if not isinstance(data, dict):
        return {}
    ext = data.get("extends")
    opts: dict[str, Any] = {}
    for parent in ([ext] if isinstance(ext, str) else ext or []) if depth < 5 else []:
        p = path.parent / str(parent)
        p = p if p.is_file() else p.with_name(p.name + ".json")
        if str(parent).startswith(".") and p.is_file():
            opts |= _compiler_options(p, depth + 1)
    own = data.get("compilerOptions") or {}
    if "baseUrl" in own:
        own = own | {"baseUrl": str(path.parent / own["baseUrl"])}
    return opts | own


def ts_context(root: Path, repo_id: str, names: CodemapNames) -> TsContext:
    """Path aliases from tsconfig.json or tsconfig.base.json at the repo root, following `extends`."""
    for name in ("tsconfig.json", "tsconfig.base.json"):
        p = root / name
        if p.is_file():
            try:
                opts = _compiler_options(p)
            except ValueError:
                break
            paths = tuple((k, tuple(v)) for k, v in (opts.get("paths") or {}).items())
            base_url = os.path.relpath(opts.get("baseUrl", root), root)
            return TsContext(repo_id=repo_id, root=str(root), base_url=base_url, aliases=paths, names=names)
    return TsContext(repo_id=repo_id, root=str(root), names=names)


# ('@<spec>', exported name, through lazy()). The spec is resolved at resolve time, relative to the file
# that imports it, so a target that appears, moves or goes away needs no re-parse of its importers.
Imported = tuple[str, str, bool]


def parse(text: str, rel_path: str) -> SgNode:
    """Parse TypeScript or TSX source once into an ast-grep root node."""
    return SgRoot(text, "tsx" if rel_path.endswith((".tsx", ".jsx", ".js")) else "typescript").root()


def string_literal(node: SgNode | None) -> str | None:
    """The value of a string literal, or of a template literal (substitutions become ':p')."""
    if node is None:
        return None
    if node.kind() == "string":
        return "".join(c.text() for c in node.children() if c.kind() == "string_fragment")
    if node.kind() == "template_string":
        return "".join(
            ":p" if c.kind() == "template_substitution" else c.text() for c in node.children() if c.is_named()
        )
    return None


def callee(call: SgNode) -> SgNode | None:
    """A call's function. The grammar parses `await f<T>(x)` as a call of `await f`: the `await` is dropped."""
    fn = call.field("function")
    return next((c for c in fn.children() if c.is_named()), None) if fn and fn.kind() == "await_expression" else fn


def call_args(call: SgNode) -> list[SgNode]:
    a = call.field("arguments")
    return [c for c in a.children() if c.is_named()] if a else []


def spec_paths(spec: str, rel_path: str, ctx: TsContext) -> list[str]:
    """The repo-relative files an import spec may name, in the order tried; [] for an external package.
    A bundler query (`./icon.svg?raw`) names the file before it."""
    spec = spec.split("?", 1)[0]
    candidates: list[str] = []
    if spec.startswith("."):
        candidates.append(os.path.normpath(os.path.join(os.path.dirname(rel_path), spec)))
    else:
        for pattern, targets in ctx.aliases:
            prefix = pattern.rstrip("*")
            if spec == pattern or (pattern.endswith("*") and spec.startswith(prefix)):
                rest = spec[len(prefix) :] if pattern.endswith("*") else ""
                candidates += [os.path.normpath(os.path.join(ctx.base_url, t.replace("*", rest))) for t in targets]
    return [c + ext for c in candidates for ext in ("", *RESOLVE_EXTS) if ext or os.path.splitext(c)[1]]


def resolve_spec(spec: str, rel_path: str, ctx: TsContext, files: set[str]) -> tuple[str | None, str | None]:
    """(repo-relative file, None) when found, (None, reason) when it should exist and does not,
    (None, None) for an external package. Indexed `files` are checked first; the disk only for files
    the map does not index (JSON, styles, assets, a git-ignored generated client)."""
    paths = spec_paths(spec, rel_path, ctx)
    if not paths:
        return None, None
    found = next((p for p in paths if p in files), None)
    found = found or next((p for p in paths if os.path.isfile(os.path.join(ctx.root, p))), None)
    if found:
        return found, None
    return None, "missing_file" if spec.startswith(".") else "unknown_alias"


def read_imports(root: SgNode, facts: FileFacts) -> dict[str, Imported]:
    """Imported names, plus the file's import specs and re-exports recorded on `facts`."""
    out: dict[str, Imported] = {}
    for imp in root.find_all(kind="import_statement"):
        spec = string_literal(imp.field("source")) or ""
        facts.imports.append(spec)
        clause = next((c for c in imp.children() if c.kind() == "import_clause"), None)
        for c in clause.children() if clause else []:
            if c.kind() == "identifier":
                out[c.text()] = ("@" + spec, "default", False)
            elif c.kind() == "named_imports":
                for s in c.find_all(kind="import_specifier"):
                    ids = [i.text() for i in s.children() if i.kind() == "identifier"]
                    out[ids[-1]] = ("@" + spec, ids[0], False)
    for exp in root.find_all(kind="export_statement"):
        if (
            source := string_literal(exp.field("source"))
        ) is None:  # import X from './X'; export { X }, or export default X
            pairs = [
                (s.field("name"), s.field("alias") or s.field("name")) for s in exp.find_all(kind="export_specifier")
            ]
            named = [(n.text(), a.text()) for n, a in pairs if n is not None and a is not None]
            value = exp.field("value")
            if value is not None:
                named.append((value.text() if value.kind() == "identifier" else "default", "default"))
                if value.kind() == "regex" and (pattern := _pattern(value)):
                    facts.patterns["default"] = pattern
            for local, as_name in named:
                if local not in out:
                    facts.exports[as_name] = local
                else:
                    facts.reexports[as_name] = [out[local][0][1:], out[local][1]]
            continue
        facts.imports.append(source)
        clause = next((c for c in exp.children() if c.kind() == "export_clause"), None)
        if clause is not None:  # export { X, Y as Z, default as W } from '…'
            for s in clause.find_all(kind="export_specifier"):
                name, alias = s.field("name"), s.field("alias")
                if name is not None:
                    facts.reexports[(alias or name).text()] = [source, name.text()]
        elif not any(c.kind() == "namespace_export" for c in exp.children()):  # export * from '…'
            facts.reexports.setdefault("*", []).append(source)
    for call in root.find_all(kind="call_expression"):
        if call.field("function") and call.field("function").kind() == "import":  # type: ignore[union-attr]
            args = call_args(call)
            dyn = string_literal(args[0]) if args else None
            if dyn is None or ":p" in dyn:
                facts.unresolved.append((args[0].text() if args else "import()", "dynamic_import"))
                facts.tally("import", False)
                lazy = (a.field("function") for a in call.ancestors() if a.kind() == "call_expression")
                facts.tally("route-lazy", False, n=any(f is not None and f.text().endswith("lazy") for f in lazy))
                continue
            facts.imports.append(dyn)
            decl = next((a for a in call.ancestors() if a.kind() == "variable_declarator"), None)
            if decl and decl.field("name"):
                out[decl.field("name").text()] = ("@" + dyn, "default", True)  # type: ignore[union-attr]
    return out


def _jsx(node: SgNode | None, tsx: bool) -> list[SgNode]:
    """JSX elements under a node; the plain TypeScript grammar has no JSX kinds at all."""
    if node is None or not tsx:
        return []
    return [e for k in JSX for e in ([node] if node.kind() == k else []) + node.find_all(kind=k)]


def _wrapped(call: SgNode) -> list[SgNode]:
    """The arguments of a higher-order call, those of the calls among them included."""
    return [w for a in call_args(call) for w in (_wrapped(a) if a.kind() == "call_expression" else [a])]


def _styled(node: SgNode) -> SgNode | None:
    """The call or member applied to `styled` in `styled('div')(…)`, `styled(Base)`…`` or `styled.div.attrs(…)`…``."""
    while node.kind() in ("call_expression", "member_expression"):
        inner = node.field("function") or node.field("object")
        if inner is None:
            return None
        if inner.kind() == "identifier" and inner.text() == "styled":
            return node
        node = inner
    return None


def _calls_hook(node: SgNode) -> bool:
    callees = (c.field("function") for c in node.find_all(kind="call_expression"))
    return any(f is not None and re.match(r"use[A-Z]", f.text()) for f in callees)


def _tag(el: SgNode) -> str:
    head = el if el.kind() == "jsx_self_closing_element" else el.find(kind="jsx_opening_element")
    name = head.field("name") if head else None
    return name.text() if name else ""


def _jsx_attrs(el: SgNode) -> dict[str, SgNode | None]:
    head = el if el.kind() == "jsx_self_closing_element" else el.find(kind="jsx_opening_element")
    out: dict[str, SgNode | None] = {}
    for a in head.children() if head else []:
        if a.kind() == "jsx_attribute":
            kids = [c for c in a.children() if c.is_named()]
            out[kids[0].text()] = kids[1] if len(kids) > 1 else None
    return out


class _File:
    def __init__(self, root: SgNode, rel: str, tsx: bool, ctx: TsContext) -> None:
        self.rel, self.ctx, self.facts = rel, ctx, FileFacts(nodes=[], unresolved=[])
        self.key = file_key(ctx.repo_id, rel)
        self.tsx, self.root = tsx, root
        self.imports = read_imports(self.root, self.facts)
        self.local_components: set[str] = set()

    def comp_target(self, name: str) -> tuple[str, bool] | None:
        """('comp:<file>#<export>', through_lazy) for a JSX tag; None for unknown tags. An imported tag's
        file is '@<spec>'; one from an external package is dropped when it is resolved."""
        base = name.split(".")[0]
        if base in self.imports:
            tgt, exported, lazy = self.imports[base]
            return f"comp:{tgt}#{exported}", lazy
        if base in self.local_components:
            return f"comp:{self.key}#{base}", False
        return None

    def line(self, n: SgNode) -> int:
        return n.range().start.line + 1

    # ---------------------------------------------------------------- top-level declarations
    def declarations(self) -> None:
        tops: list[tuple[SgNode, bool]] = []
        defaults: set[str] = set()
        anonymous = []

        for child in self.root.children():
            if child.kind() == "export_statement":
                for s in [] if child.field("source") else child.find_all(kind="export_specifier"):
                    if (alias := s.field("alias")) and alias.text() == "default" and (local := s.field("name")):
                        defaults.add(local.text())  # export { Page as default }
                is_default = any(c.text() == "default" for c in child.children())
                inner = [c for c in child.children() if c.is_named()]
                for c in inner:
                    if c.kind() == "identifier" and is_default:
                        defaults.add(c.text())
                    elif c.kind() == "call_expression" and is_default:  # observer(X), a(b(X)), connect(m)(X)
                        wrapped = _wrapped(c)
                        defaults |= {a.text() for a in wrapped if a.kind() == "identifier"}
                        tops += [(a, True) for a in wrapped if a.kind() == "function_expression" and a.field("name")]
                        if (
                            len(wrapped) == 1
                            and wrapped[0].kind() in ("arrow_function", "function_expression")
                            and not wrapped[0].field("name")
                            and _jsx(wrapped[0], self.tsx)
                        ):
                            anonymous.append(wrapped[0])
                        if (f := c.field("function")) is not None and f.text() == "gql":
                            self._gql(c, ["default"])
                    elif is_default and c.kind() in ("arrow_function", "function_expression") and _jsx(c, self.tsx):
                        anonymous.append(c)
                    else:
                        tops.append((c, is_default))
            else:
                tops.append((child, False))
        for node, is_default in tops:
            for name, body in self._named(node):
                if node.kind() == "lexical_declaration" and node.children()[0].kind() == "const":
                    if (parent := node.parent()) and parent.kind() == "export_statement":
                        self.facts.exports[name] = name
                    if body.kind() == "regex" and (pattern := _pattern(body)):
                        self.facts.patterns[name] = pattern
                tsx = self.tsx and (_jsx(body, True) or _calls_hook(body))
                if (name[:1].isupper() or (is_default and name == "default")) and (tsx or _styled(body) is not None):
                    self.local_components.add(name)
                    if is_default:
                        defaults.add(name)
        for body in anonymous:
            comp = self.facts.node("component", "default", self.line(body), default=True)
            self.facts.tally("component-def")
            self._component_body(comp, body)
        for node, _ in tops:
            k = node.kind()
            if k == "class_declaration":
                self._class(node)
            elif k in ("type_alias_declaration", "enum_declaration"):
                self._type(node)
            for name, body in self._named(node):
                if name in self.local_components:
                    comp = self.facts.node("component", name, self.line(body), default=name in defaults)
                    self.facts.tally("component-def")
                    self._component_body(comp, body)
                    base = call_args(styled) if (styled := _styled(body)) and styled.kind() == "call_expression" else []
                    if base and (target := self.comp_target(base[0].text())):  # styled(Base): renders Base
                        comp.refs.append(("renders", target[0], ""))
                elif body.kind() == "call_expression" and (f := body.field("function")) and f.text() == "gql":
                    self._gql(body, [name, "default"] if name in defaults else [name])
                elif name.lower().endswith("store") and body.kind() != "new_expression":
                    self.facts.node("store", name, self.line(body))
                    self._function_body(name, body)
                elif not name[:1].isupper():
                    if (
                        not self._function_body(name, body)
                        and (parent := node.parent())
                        and parent.kind() == "export_statement"
                        and body.kind() in ("arrow_function", "function_declaration", "function_expression")
                    ):
                        self.facts.node("service", name, self.line(body), helper=True)
                    self._wrapper(name, body)

    def _named(self, node: SgNode) -> list[tuple[str, SgNode]]:
        if node.kind() in ("function_declaration", "function_expression") and node.field("name"):
            return [(node.field("name").text(), node)]  # type: ignore[union-attr]
        if node.kind() in ("class", "class_declaration") and self.tsx:
            name = node.field("name")
            heritage = next((c for c in node.children() if c.kind() == "class_heritage"), None)
            if heritage and re.match(r"extends\s+(?:React\.)?(?:Pure)?Component\b", heritage.text()):
                return [
                    (name.text() if name else "default", m)
                    for m in (node.field("body") or node).children()
                    if m.kind() == "method_definition" and (m.field("name") or m).text() == "render" and _jsx(m, True)
                ]
        if node.kind() in ("lexical_declaration", "variable_declaration"):
            return [
                (d.field("name").text(), d.field("value"))  # type: ignore[union-attr,misc]
                for d in node.find_all(kind="variable_declarator")
                if d.parent() == node and d.field("value") is not None and d.field("name") is not None
            ]
        return []

    def _wrapper(self, hook: str, body: SgNode) -> None:
        """A hook that passes a document to a GraphQL hook re-exports it under its own name, for `?hook:` refs."""
        for call in body.find_all(kind="call_expression") if GENERATED_HOOK.match(hook) else []:
            fn, args = call.field("function"), call_args(call)
            if fn is not None and fn.text() in GQL_HOOKS and args and args[0].kind() == "identifier":
                doc = args[0].text()
                spec, name, _ = self.imports.get(doc, ("@./" + os.path.basename(self.rel), doc, False))
                self.facts.reexports[hook] = [spec[1:], name]
                return

    def _type(self, node: SgNode) -> None:
        name = (node.field("name") or node).text()
        if node.kind() == "enum_declaration":
            body = node.find(kind="enum_body")
            values = [
                (string_literal(a.find(kind="string")) or a.text())
                for a in (body.children() if body else [])
                if a.kind() in ("enum_assignment", "property_identifier")
            ]
            values = [v.split("=")[0].strip() for v in values]
        else:
            union = node.field("value")
            if union is None or union.kind() != "union_type":
                return
            values = [
                v
                for lt in union.find_all(kind="literal_type")
                if (v := string_literal(lt.find(kind="string"))) is not None
            ]
        if values:
            self.facts.node("validator", name, self.line(node)).constraints.append(("", "enum", "|".join(values)))
            self.facts.tally("ts-type")

    def _gql(self, call: SgNode, const: list[str]) -> None:
        tpl = call.find(kind="template_string")
        self.facts.tally("gql-document", False, n=tpl is None)
        text = "" if tpl is None else tpl.text().strip("`")
        for sub in [] if tpl is None else tpl.children():  # ${FRAGMENT} is no GraphQL; its newlines keep the lines
            if sub.kind() == "template_substitution":
                text = text.replace(sub.text(), "\n" * sub.text().count("\n"), 1)
        for op in [] if tpl is None else graphql.parse(text, self.line(tpl)).operations:
            add_operation(self.facts, op, const=const)

    # ---------------------------------------------------------------- bodies
    def _class(self, node: SgNode) -> None:
        """Methods, constructor and arrow properties are read like a function body. A MobX store (a class that calls
        makeObservable or makeAutoObservable) is a `store` node that calls the REST paths they send to."""
        name = node.field("name")
        init = any((f := c.field("function")) and f.text() in STORE_INIT for c in node.find_all(kind="call_expression"))
        store = (
            self.facts.node("store", name.text(), self.line(node))
            if name is not None and (init or name.text().endswith("Store"))
            else None
        )
        self.facts.tally("store-mobx", n=store is not None)
        for key in self._function_body(None, node):
            if store is not None:
                store.refs.append(("calls_operation", f"node:{self.key}#api_client#{key}", ""))
        if store is not None:
            store.refs += [
                ("calls_operation", f"?client:{c}", "")
                for x in node.find_all(kind="call_expression")
                if (c := _client_call(x))
            ]
        cls = name.text() if name is not None and name.text().endswith("Client") else ""
        for m in node.find_all(kind="method_definition") if cls else ():  # a generated client: callers name methods
            self._function_body(None, m, client=f"{cls}.{(m.field('name') or m).text()}")

    def _function_body(self, fn: str | None, body: SgNode, **more: str) -> list[str]:
        """The REST paths called in a function's body (an `api_client` node each); `fn` names the function, so a
        component calling it imported reaches them; `more` adds attrs (a generated client's `client`)."""
        keys: list[str] = []
        for call in body.find_all(kind="call_expression"):
            if key := self._rest(call):
                self.facts.node("api_client", key, self.line(call), **({"fn": fn} if fn else {}), **more).refs.append(
                    ("served_by", f"?rest:{key}", "")
                )
                self.facts.tally("rest-call")
                keys += [key] if key not in keys else []
        return keys

    def _bound(self, call: SgNode, node: SgNode) -> SgNode:
        """What a name was first given in the function around a call (a generated client's `let url_ = this.baseUrl
        + "/api/items/{id}"`); anything else as it is."""
        scope = next((a for a in call.ancestors() if a.kind() in SCOPES), None) if node.kind() == "identifier" else None
        for decl in scope.find_all(kind="variable_declarator") if scope is not None else ():
            name, value = decl.field("name"), decl.field("value")
            if name is not None and value is not None and name.text() == node.text():
                return value
        return node

    def _rest(self, call: SgNode) -> str | None:
        fn, args = callee(call), call_args(call)
        first = self._bound(call, args[0]) if args else None
        path = string_literal(first)
        if first is not None and path is None:  # a base URL plus a literal path
            found = (string_literal(lit) or "" for lit in first.find_all(kind="string"))
            path = next((p for p in found if p.startswith("/")), None)
        fetch = fn is not None and fn.text().rsplit(".", 1)[-1] == "fetch"
        if fn is None or not path or not path.startswith("/"):
            self.facts.tally("rest-call", False, n=fn is not None and fn.text() == "fetch")
            return None
        if fetch:
            pairs = self._bound(call, args[1]).find_all(kind="pair") if len(args) > 1 else []
            method = next(
                (string_literal(p.field("value")) for p in pairs if (k := p.field("key")) and k.text() == "method"),
                None,
            )
            return rest_key(method or "GET", path)
        if first is not args[0]:
            return None  # only fetch takes a bound URL: `x.get(key)` with a path-like value is anything
        verb = fn.field("property") if fn.kind() == "member_expression" else None
        return rest_key(verb.text(), path) if verb is not None and verb.text() in HTTP_VERBS else None

    def _component_body(self, comp: NodeFact, body: SgNode) -> None:
        names = self.ctx.names
        uses = set()
        identifiers = body.find_all(kind="identifier")
        shadowed = {
            n.text()
            for n in identifiers
            if (up := n.parent())
            and up.kind() in ("required_parameter", "optional_parameter", "formal_parameters", "variable_declarator")
            and (up.field("name") == n or up.kind() != "variable_declarator")
        }
        for ident in identifiers:
            local = ident.text()
            if local in shadowed or local not in self.imports:
                continue
            spec, sym, lazy = self.imports[local]
            parent = ident.parent()
            if (
                not lazy
                and parent
                and parent.kind() in ("arguments", "member_expression", "jsx_expression", "pair", "return_statement")
            ):
                uses.add((spec[1:], sym))
        if uses:
            comp.attrs["schema_imports"] = sorted(uses)
        for el in _jsx(body, self.tsx):
            tag = _tag(el)
            if not tag[:1].isupper() or tag == "Route":
                continue
            attrs = _jsx_attrs(el)
            if tag.split(".")[-1] in OVERLAYS and any(
                v is not None and v.kind() == "jsx_expression" for k, v in attrs.items() if k in OPEN_PROPS
            ):
                self.facts.node("overlay", f"{comp.name}.{tag}", self.line(el))
                self.facts.tally("overlay")
            if tag in names.guard_components:
                value = next((string_literal(v) for v in attrs.values() if string_literal(v)), "")
                guard = self.facts.node("guard", f"{tag}:{value}", self.line(el))
                comp.refs.append(("guards", f"node:{self.key}#guard#{guard.name}", ""))
                self.facts.tally("guard", bool(value))
            target = self.comp_target(tag)
            self.facts.tally("component-use", target is not None)
            if target:
                variant = ",".join(
                    sorted(k if (s := string_literal(v)) is None else f"{k}={s}" for k, v in attrs.items())
                )
                comp.refs.append(("renders", target[0], variant))
        for call in body.find_all(kind="call_expression"):
            self._component_call(comp, call)
        for member in body.find_all(kind="member_expression"):
            obj, prop = member.field("object"), member.field("property")
            if obj is None or prop is None:
                continue
            if obj.kind() == "identifier" and obj.text().endswith("Store") and obj.text() != "Store":
                comp.refs.append(("reads_store", f"?store:{obj.text()[0].upper()}{obj.text()[1:]}", ""))
                self.facts.tally("store-read")
            elif (
                obj.text() in names.flag_accessors
                or (
                    obj.kind() == "call_expression"
                    and (f := obj.field("function")) is not None
                    and f.text() in names.flag_accessors
                )
            ) and ((up := member.parent()) is None or up.kind() != "call_expression"):
                flag = self.facts.node("flag", prop.text(), self.line(member))
                comp.refs.append(("guards", f"node:{self.key}#flag#{flag.name}", ""))
                self.facts.tally("flag-read")
        for sub in body.find_all(kind="subscript_expression"):  # a computed name: store[key], flags[key]
            o = (sub.field("object") or sub).text()
            self.facts.tally(
                "store-read" if o.endswith("Store") else "flag-read",
                False,
                n=o in names.flag_accessors or o.endswith("Store"),
            )
        for branch in body.find_all(kind="if_statement"):
            cons = branch.field("consequence")
            if cons is not None and (cons.kind() == "throw_statement" or cons.find(kind="throw_statement")):
                cond = branch.field("condition")
                comp.constraints.append(("", "guard_branch", (cond.text() if cond else "").strip("()")))
                self.facts.tally("guard-branch")

    def _component_call(self, comp: NodeFact, call: SgNode) -> None:
        fn, args = callee(call), call_args(call)
        if fn is None:
            return
        text = fn.text()
        lit = string_literal(args[0]) if args else None
        if called := _client_call(call):  # sync.resolve_all: the REST calls of that method of the generated client
            comp.refs.append(("calls_operation", f"?client:{called}", ""))
            return
        if text in GQL_HOOKS:  # useLazyQuery(X.y) names no document, and no operation 'Lazy' either
            doc = args[0] if args else None
            if doc is not None and doc.kind() == "object":  # the object form: useQuery({ query: ItemsDocument })
                doc = next((v for k, v in self._pairs(doc).items() if k in DOCUMENT_KEYS), None)
            self.facts.tally("gql-hook", doc is not None and doc.kind() == "identifier")
            if doc is not None and doc.kind() == "identifier":
                src = self.imports.get(doc.text(), (self.key, doc.text(), False))
                comp.refs.append(("calls_operation", f"opconst:{src[0]}#{src[1]}", ""))
            return
        if GENERATED_HOOK.match(text):  # sync.resolve_all: the document a wrapper passes, else a known operation <Name>
            src = self.imports.get(text, (self.key, text, False))
            comp.refs.append(("calls_operation", f"?hook:{src[0]}#{src[1]}", ""))
            self.facts.tally("gql-hook")
            return
        if text in self.ctx.names.guard_hooks:
            self.facts.tally("guard", bool(lit))
        if text in self.ctx.names.guard_hooks and lit:
            guard = self.facts.node("guard", f"{text}:{lit}", self.line(call))
            comp.refs.append(("guards", f"node:{self.key}#guard#{guard.name}", ""))
            return
        if text in self.ctx.names.flag_accessors:
            if not args and (up := call.parent()) is not None and up.kind() == "member_expression":
                return
            self.facts.tally("flag-read", bool(lit))
            if lit:
                flag = self.facts.node("flag", lit, self.line(call))
                comp.refs.append(("guards", f"node:{self.key}#flag#{flag.name}", ""))
            return
        if fn.kind() == "member_expression" and args:
            obj, prop = fn.field("object"), fn.field("property")
            o, p = (obj.text() if obj else ""), (prop.text() if prop else "")
            rule = "query-param" if p == "get" and "param" in o.lower() else ""
            rule = rule or ("storage-key" if o in STORAGE and p in ("getItem", "setItem", "removeItem") else "")
            self.facts.tally(rule, lit is not None, n=bool(rule))
            if rule == "query-param" and lit is not None:
                self.facts.node("query_param", lit, self.line(call))
            elif rule and lit is not None:
                self.facts.node("storage_key", f"{o.removesuffix('Storage')}:{lit}", self.line(call))
        if key := self._rest(call):
            self.facts.node("api_client", key, self.line(call)).refs.append(("served_by", f"?rest:{key}", ""))
            self.facts.tally("rest-call")
            comp.refs.append(("calls_operation", f"node:{self.key}#api_client#{key}", ""))
        elif fn.kind() == "identifier" and text in self.imports:
            tgt, exported, _ = self.imports[text]
            comp.refs.append(("calls_operation", f"?fn:{tgt}#{exported}", ""))

    def zod(self) -> None:
        """schema-zod: each `field: z.<type>()...` member of an object (a `z.object({...})` or a plain record of
        rules) gives `schema_constraints` rows, read the way the back-end rules are: `min`/`max` (`min_length`/
        `max_length` on a string), `regex`, `type` email or url, `enum`, `nullable`. They go on the file's
        components that name the schema. Imported rules are linked after extraction."""
        comps = {n.name: n for n in self.facts.nodes if n.kind == "component"}
        users_of: dict[str, set[str]] = {}  # once per constant: a scan of the file's identifiers for each field is n^2
        for pair in self.root.find_all(kind="pair"):
            chain, key = _zod_chain(pair.field("value")), pair.field("key")
            if not chain or key is None or chain[0][0] in ("object", "array"):
                continue
            if key.kind() == "computed_property_name":
                self.facts.tally("schema-zod", False)
                continue
            field, base = key.text().strip("'\""), chain[0][0]
            rows = [
                (field, *r) for m, args in chain if (r := _zod_rule(base, m, args, self.facts.patterns, self.imports))
            ]
            # A conditional or factory may select different schemas at runtime.
            top = next((a for a in pair.ancestors() if a.kind() in ("variable_declarator", "export_statement")), None)
            if top is None or (value := top.field("value")) is None:
                continue
            if value.kind() != "object" and not _zod_chain(value):
                self.facts.tally("schema-zod", False)
                continue
            const = binding.text() if (binding := top.field("name")) else "default"
            if comps and const not in users_of:  # no component in the file: no owner, no scan
                users_of[const] = {
                    n.field("name").text()  # type: ignore[union-attr]
                    for i in self.root.find_all(kind="identifier")
                    if i.text() == const
                    for n in i.ancestors()
                    if n.kind() in ("function_declaration", "variable_declarator") and n.field("name") is not None
                }
            owners = [c for name, c in comps.items() if name in users_of.get(const, ())]
            if top.kind() == "export_statement" or (
                (decl := top.parent())
                and decl.children()[0].kind() == "const"
                and (scope := decl.parent())
                and scope.kind() in ("program", "export_statement")
            ):
                self.facts.schemas.setdefault(const, []).extend(rows)
            for owner in owners:
                owner.constraints.extend(rows)
            self.facts.tally("schema-zod", bool(owners) or const in self.facts.exports.values())

    # ---------------------------------------------------------------- routes
    def routes(self) -> None:
        constants = {
            ident.text(): value
            for d in self.root.find_all(kind="variable_declarator")
            if (ident := d.field("name"))
            and (value := d.field("value"))
            and (decl := d.parent())
            and decl.text().startswith("const ")
        }
        routers = [
            call
            for call in self.root.find_all(kind="call_expression")
            if (fn := callee(call))
            and fn.text() in ("useRoutes", "createBrowserRouter", "createHashRouter", "createMemoryRouter")
            and call_args(call)
        ]
        names = {call_args(call)[0].text() for call in routers}
        self.facts.routers = [(spec[1:], sym) for key, (spec, sym, _) in self.imports.items() if key in names]
        for el in _jsx(self.root, self.tsx):
            if _tag(el) == "Route":
                self._route(el, _jsx_attrs(el), constants, True)
        for obj in self.root.find_all(kind="object"):
            pairs = self._pairs(obj)
            if "path" not in pairs or not ({"element", "Component"} & pairs.keys()):
                continue
            parents = obj.ancestors()
            name = next((n.text() for d in parents if d.kind() == "variable_declarator" and (n := d.field("name"))), "")
            external = not (name in names or any(c in routers for c in parents))
            if external and not (name and any(d.kind() == "export_statement" for d in parents)):
                continue
            self._route(obj, dict(pairs), constants, False, name if external else "")

    def _route(
        self, at: SgNode, attrs: dict[str, SgNode | None], constants: dict[str, SgNode], jsx: bool, exported: str = ""
    ) -> None:
        rule = "route-jsx" if jsx else "route-object"
        parents = [
            a
            for a in at.ancestors()
            if (a.kind() == "jsx_element" and _tag(a) == "Route" if jsx else a.kind() == "object")
        ]
        prefix = [_path((_jsx_attrs(a) if jsx else self._pairs(a)).get("path"), constants) for a in reversed(parents)]
        part = _path(attrs.get("path"), constants)
        target = attrs.get("element") or attrs.get("Component")
        inner = next(iter(_jsx(target, self.tsx)), None)
        tag = _tag(inner) if inner else (target.text().strip("{}") if target else "")
        component = self.comp_target(tag) if tag else None
        self.facts.tally(rule, part is not None and (component is not None or not tag))
        parent = nest(*(p or "" for p in prefix))
        path = nest(parent, part or "")
        if (any(prefix) and parent != path) or None in prefix:
            self.facts.tally("route-nesting")
        if None in prefix or part is None:
            self.facts.tally("route-nesting", False, n=None in prefix)
            return
        node = self.facts.node("route", path, self.line(at))
        if exported:
            node.attrs["route_export"] = exported
        if component:
            if part or "index" in attrs:
                node.attrs.setdefault("owners", []).append(component[0])
            node.refs.append(("imports" if component[1] else "renders", component[0], ""))
            self.facts.tally("route-lazy", n=component[1])
        if prefix and parent != path:
            node.refs.append(("renders", f"node:{self.key}#route#{parent}", ""))

    def _pairs(self, obj: SgNode) -> dict[str, SgNode]:
        return {
            key.text(): value
            for p in obj.children()
            if p.kind() == "pair" and (key := p.field("key")) and (value := p.field("value"))
        }


_ZOD_RULES = {"regex": "regex", "email": "type", "url": "type", "optional": "nullable", "nullable": "nullable"}


def _zod_chain(node: SgNode | None) -> list[tuple[str, list[SgNode]]]:
    """`z.string().min(1).max(60)` as [('string', []), ('min', [1]), ('max', [60])]; [] unless it starts at `z`."""
    out: list[tuple[str, list[SgNode]]] = []
    while node is not None and node.kind() == "call_expression" and (f := node.field("function")) is not None:
        prop = f.field("property") if f.kind() == "member_expression" else None
        if prop is None:
            return []
        out.append((prop.text(), call_args(node)))
        node = f.field("object")
    return out[::-1] if node is not None and node.text() == "z" else []


def _pattern(node: SgNode) -> str | None:
    return next((c.text() for c in node.children() if c.kind() == "regex_pattern"), None)


def _zod_rule(
    base: str, method: str, args: list[SgNode], patterns: dict[str, str], imports: dict[str, Imported]
) -> tuple[str, str] | None:
    """One link of a Zod chain as (rule, value), named like the back end's rules; None for what is no limit."""
    first = args[0].text() if args else ""
    if method in ("min", "max") and first:
        return (f"{method}_length" if base == "string" else method, first)
    if method == "enum" and args:
        return ("enum", "|".join(v for s in args[0].find_all(kind="string") if (v := string_literal(s)) is not None))
    if method == "nonempty":
        return ("min_length", "1")
    if method == "regex":  # the pattern without its slashes and flags, as the probes compile it
        if not args:
            return None
        if args[0].kind() == "identifier" and first in imports:
            spec, sym, lazy = imports[first]
            return None if lazy else ("pattern_ref", spec[1:] + "#" + sym)
        body = patterns.get(first) if args[0].kind() == "identifier" else _pattern(args[0])
        return ("regex", body) if body else None
    rule = _ZOD_RULES.get(method)
    return (rule, method if rule == "type" else first) if rule else None


def _client_call(call: SgNode) -> str | None:
    """'ItemsClient.getItem' for `itemsClient.getItem(…)` or `this.itemsClient.getItem(…)`: a receiver named
    `<Name>Client`, read as an instance of the class of that name. shortcut: a receiver named otherwise (`api`,
    `client`) or a client called inside a plain function is not linked; type it if real code shows the gap."""
    fn = call.field("function")
    obj, prop = (
        (fn.field("object"), fn.field("property"))
        if fn is not None and fn.kind() == "member_expression"
        else (None, None)
    )
    name = obj.text().rpartition(".")[2] if obj is not None else ""
    return (
        f"{name[0].upper()}{name[1:]}.{prop.text()}"
        if prop is not None and len(name) > 6 and name.endswith("Client")
        else None
    )


def _path(node: SgNode | None, constants: dict[str, SgNode], depth: int = 0) -> str | None:
    if node is None:
        return ""
    if depth > 12:
        return None
    kind = node.kind()
    if kind == "identifier" and node.text() in constants:
        return _path(constants[node.text()], constants, depth + 1)
    if (
        kind == "member_expression"
        and (key := node.field("property"))
        and (obj := node.field("object"))
        and (source := constants.get(obj.text()))
        and source.kind() == "object"
    ):
        return next(
            (
                _path(p.field("value"), constants, depth + 1)
                for p in source.children()
                if (k := p.field("key")) and k.text() == key.text()
            ),
            None,
        )
    if kind in ("string", "string_fragment"):
        return node.text() if kind == "string_fragment" else string_literal(node)
    if kind in ("jsx_expression", "template_string", "template_substitution", "parenthesized_expression") or (
        kind == "binary_expression" and any(c.text() == "+" for c in node.children())
    ):
        parts = [_path(c, constants, depth + 1) for c in node.children() if c.is_named()]
        return None if None in parts else "".join(p or "" for p in parts)
    return None


def add_operation(facts: FileFacts, op: graphql.Operation, **attrs: Any) -> None:
    facts.tally("gql-document", bool(op.name))  # an anonymous operation has no name to call it by
    if not op.name:
        return
    node = facts.node("operation", op.name, op.line, op_type=op.kind, root_fields=list(op.root_fields), **attrs)
    node.refs += [("served_by", f"?gqlfield:{f}", "") for f in op.root_fields]
    node.refs += [("validates", f"?input:{t.strip('[]!')}", "") for t in op.variables.values()]
    for var, typ in op.variables.items():
        if typ.endswith("!"):
            node.constraints.append((var, "required", ""))


def extract(text: str, rel_path: str, ctx: TsContext, *, root: SgNode | None = None) -> FileFacts:
    tsx = rel_path.endswith((".tsx", ".jsx", ".js"))
    f = _File(root if root is not None else parse(text, rel_path), rel_path, tsx, ctx)
    f.declarations()
    f.routes()
    if f.imports.get("z", ("",))[0] == "@zod":
        f.zod()
    f.facts.tally("import", n=len(f.facts.imports))
    for call in f.root.find_all(kind="call_expression"):  # a store set up outside a class declaration
        init = (fn := call.field("function")) is not None and fn.text() in STORE_INIT
        f.facts.tally(
            "store-mobx", False, n=init and not any(a.kind() == "class_declaration" for a in call.ancestors())
        )
    return f.facts
