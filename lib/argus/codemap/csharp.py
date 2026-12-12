"""C# extraction: GraphQL resolvers, REST controllers, typed HTTP clients (hand-written or NSwag-generated), mediator
handlers, FluentValidation validators, [Authorize] guards and if-throw guard branches (spec 9.2)."""

import re

from ast_grep_py import SgNode, SgRoot

from argus.codemap.facts import FileFacts, NodeFact, graphql_field, rest_key, route_join

RESOLVER_ATTRS = {"ExtendObjectType", "ObjectType", "QueryType", "MutationType", "SubscriptionType"}
RESOLVER_SUFFIXES = ("Queries", "Mutations", "Subscriptions", "Resolver", "Resolvers")
HTTP_ATTRS = {"HttpGet": "GET", "HttpPost": "POST", "HttpPut": "PUT", "HttpDelete": "DELETE", "HttpPatch": "PATCH"}
CLIENT_CALL = re.compile(r"^(Get|Post|Put|Delete|Patch)(?:AsJson|FromJson|String|Stream|ByteArray)?Async$")
VERB = re.compile(r'HttpMethod(?:\(\s*"((?i:GET|POST|PUT|DELETE|PATCH))"\s*\)|\.(Get|Post|Put|Delete|Patch)\b)')
URL_BUILDER = re.compile(r'\b(\w+)\s*=\s*new\s+(?:System\.Text\.)?StringBuilder\(\s*(?:@?"([^"]*)")?')
SEND_VAR = re.compile(r"\bSend\(\s*([a-z_]\w*)\s*[,)]")
SEND = re.compile(r"\bSend\(\s*new\s+(\w+(?:\.\w+)*)")  # Send(new GetLoan.Query(id)): a nested type
MEDIATR = re.compile(r"\b(?:MediatR|I?Mediator|ISender)\b")  # a file that uses a mediator: its every Send( counts
RULE_FOR = re.compile(r"^RuleFor(?:Each)?\(\s*\w+\s*=>\s*\w+\.([\w.]+)\s*\)")
# FluentValidation calls that shape how a rule reports or when it runs, not what it checks: neither match nor miss
FLUENT_MODIFIERS = frozenset(
    {
        "WithMessage",
        "WithErrorCode",
        "WithName",
        "WithState",
        "WithSeverity",
        "When",
        "Unless",
        "WhenAsync",
        "UnlessAsync",
        "Cascade",
        "OverridePropertyName",
        "DependentRules",
        "Configure",
        "ApplyConditionTo",
    }
)
_STRING = re.compile(r'^\$?@?"(.*)"$', re.S)


def _attrs(node: SgNode) -> list[tuple[str, str]]:
    """(name, first string argument) of each attribute directly on a declaration. The name is the last part of a
    qualified one, without type arguments: 'ExtendObjectType' for [HotChocolate.Types.ExtendObjectType<Query>]."""
    out = []
    for lst in (c for c in node.children() if c.kind() == "attribute_list"):
        for a in (c for c in lst.children() if c.kind() == "attribute"):
            name = a.field("name")
            lit = a.find(kind="string_literal")  # [HttpGet("")] has a literal with no content: '', not '""'
            content = lit.find(kind="string_literal_content") if lit else None
            args = a.find(kind="attribute_argument_list")
            arg = (content.text() if content else "") if lit else (args.text().strip("()") if args else "")
            out.append((re.sub(r"<.*", "", name.text()).rsplit(".", 1)[-1] if name else "", arg))
    return out


def _string(node: SgNode | None) -> str | None:
    """A string or interpolated string; interpolations become ':p'."""
    if node is None:
        return None
    m = _STRING.match(node.text().strip())
    return re.sub(r"\{[^}]*\}", ":p", m.group(1)) if m else None


def _type_name(text: str) -> str:
    """'IItemsClient' for 'Toolshed.Lending.Client.IItemsClient?'."""
    return text.rstrip("?").rsplit(".", 1)[-1]


def _first_arg(call: SgNode, literal: bool = False) -> SgNode | None:
    """The call's first argument, or with `literal` its first string literal (AppendFormat(provider, "…", x))."""
    args = call.field("arguments")
    kids = args.children() if args else []
    return next((a for a in kids if a.kind() == "argument" and (not literal or re.match(r'[$@]*"', a.text()))), None)


def _built_url(m: SgNode, builder: str, init: str | None = None) -> str | None:
    """The path a method appends (Append, AppendFormat) to its StringBuilder, after the literal it was created with,
    as NSwag clients build it, in source order: a literal as is, the base URL (`_baseUrl`, `BaseUrl`) not at all,
    anything else (an escaped parameter) as ':p'. None without a literal. The query is cut later, by rest_key."""
    appends: list[tuple[int, SgNode | None]] = []
    for call in m.find_all(kind="invocation_expression"):
        fn = call.field("function")
        name = fn.field("name") if fn is not None and fn.kind() == "member_access_expression" else None
        # `b.Append(x)`, and a chain on several lines: `b\n    .Append(x)\n    .AppendFormat(y, z)`
        if name is not None and name.text() in ("Append", "AppendFormat") and re.match(rf"{builder}\s*\.", call.text()):
            appends.append(
                (name.range().start.index, _first_arg(call, name.text() == "AppendFormat"))
            )  # a chain is found outermost first
    parts: list[str | None] = [] if init is None else [init]
    for _, arg in sorted(appends, key=lambda a: a[0]):
        text = arg.text() if arg else ""
        char = re.fullmatch(r"'(.)'", text)
        if char or not re.search(r"base_?url", text, re.I):
            parts.append(char.group(1) if char else _string(arg))
    return "".join(p if p is not None else ":p" for p in parts) if any(p is not None for p in parts) else None


def _request(m: SgNode) -> tuple[str, str | None] | None:
    """(verb, path) of a method that sends an HttpRequestMessage it creates, None if it creates none. The verb is
    HttpMethod("GET") or HttpMethod.Get, '' if neither; the path is the message's literal URI argument or what the
    method appends to a StringBuilder (NSwag's urlBuilder_), None if neither is static."""
    news = [
        n
        for n in m.find_all(kind="object_creation_expression")
        if (t := n.field("type")) is not None and t.text().endswith("HttpRequestMessage")
    ]
    if not news:
        return None
    text = m.text()
    verb = VERB.search(text)
    builder = URL_BUILDER.search(text)
    path = _built_url(m, builder.group(1), builder.group(2)) if builder else None
    for new in news:
        arg_list = new.field("arguments")
        args = [a for a in arg_list.children() if a.kind() == "argument"] if arg_list else []
        if path is None and len(args) == 2:  # new HttpRequestMessage(HttpMethod.Get, $"api/items/{id}")
            path = _string(args[1])
    return ((verb.group(1) or verb.group(2)).upper() if verb else "", path)


def _bases(cls: SgNode) -> list[tuple[str, list[str]]]:
    bl = next((c for c in cls.children() if c.kind() == "base_list"), None)
    out = []
    for b in bl.children() if bl else []:
        if b.kind() == "generic_name":
            ident = b.find(kind="identifier")
            targs = b.find(kind="type_argument_list")
            out.append(
                (ident.text() if ident else "", [t.text() for t in (targs.children() if targs else []) if t.is_named()])
            )
        elif b.is_named():
            out.append((b.text(), []))
    return out


def _guard_branches(node: NodeFact, body: SgNode) -> None:
    for branch in body.find_all(kind="if_statement"):
        named = [c for c in branch.children() if c.is_named()]
        if len(named) >= 2 and (named[1].kind() == "throw_statement" or named[1].find(kind="throw_statement")):
            node.constraints.append(("", "guard_branch", named[0].text()))


def _authorize(facts: FileFacts, node: NodeFact, attrs: list[tuple[str, str]], line: int, key: str) -> None:
    for name, arg in attrs:
        if name == "Authorize":
            guard = facts.node("guard", f"Authorize:{arg}" if arg else "Authorize", line)
            node.refs.append(("guards", f"node:{key}#guard#{guard.name}", ""))
            facts.tally("guard")


def _sends(node: NodeFact, body: SgNode) -> None:
    """`Send(new X(…))`, and `Send(x)` for an x this method takes as a parameter of type X or builds with `new X(`."""
    text = body.text()
    node.refs += [("invokes", f"cmd:{m}", "") for m in SEND.findall(text)]
    for var in dict.fromkeys(SEND_VAR.findall(text)):
        typed = re.search(rf"\b{var}\s*=\s*new\s+([\w.]+)\s*[({{]|\b([A-Z][\w.]*)\s+{var}\s*[,)]", text)
        node.refs += [("invokes", f"cmd:{typed[1] or typed[2]}", "")] if typed else []


def _typed_client(type_text: str) -> bool:
    return (name := _type_name(type_text)).endswith("Client") and name != "HttpClient"


def _client_vars(cls: SgNode) -> dict[str, str]:
    """Variable name -> type for fields and parameters (constructor, primary constructor, or method injection as in
    `[Service] IItemsClient items`) whose type is a typed HTTP client, its namespace and `?` dropped. HttpClient
    itself is not one: what it calls is read where it is called, in a *Client class."""
    out = {}
    for decl in cls.find_all(kind="variable_declaration"):
        kids = [c for c in decl.children() if c.is_named()]
        if kids and _typed_client(kids[0].text()):
            for d in (c for c in kids[1:] if c.kind() == "variable_declarator"):
                ident = d.find(kind="identifier")
                if ident:
                    out[ident.text()] = _type_name(kids[0].text())
    for p in cls.find_all(kind="parameter"):
        kinds = ("identifier", "generic_name", "qualified_name", "nullable_type")
        ids = [c for c in p.children() if c.kind() in kinds]
        if len(ids) >= 2 and _typed_client(ids[-2].text()):
            out[ids[-1].text()] = _type_name(ids[-2].text())
    return out


def _client_calls(m: SgNode, clients: dict[str, str], h: NodeFact, soft: str = "") -> None:
    """An `invokes` ref per call of a typed client's method in a resolver or controller action; `soft` ('?') for a
    controller, whose `…Client` fields are as often SDK clients (blob, queue, mail) as typed HTTP clients."""
    for call in m.find_all(kind="invocation_expression"):
        fn = call.field("function")
        if fn is not None and fn.kind() == "member_access_expression":
            target = fn.field("expression")
            method = fn.field("name")
            var = target.text().removeprefix("this.") if target else ""
            if method and var in clients:
                h.refs.append(("invokes", f"{soft}csclient:{clients[var]}.{method.text().removesuffix('Async')}", ""))


def _route(prefix: str, template: str, controller: str, action: str) -> str:
    """An action's path: its template under the controller's, unless it starts at the root ('/', '~/'), with the
    [controller] and [action] tokens, in any case, filled in."""
    path = template.lstrip("~") if template.startswith(("/", "~")) else route_join(prefix.lstrip("~"), template)
    return re.sub(r"(?i)\[action\]", action, re.sub(r"(?i)\[controller\]", controller, path))


def _outer(cls: SgNode) -> tuple[str, set[str]]:
    """('Outer.', the types Outer declares) for a class nested in Outer, as in a vertical slice
    (`static class CreateLoan { record Command; class Validator; class Handler }`); ('', set()) otherwise."""
    outer = next((a for a in cls.ancestors() if a.kind() == "class_declaration"), None)
    body = outer.field("body") if outer else None
    if outer is None or body is None or (name := outer.field("name")) is None:
        return "", set()
    kinds = ("class_declaration", "record_declaration", "struct_declaration", "interface_declaration")
    return name.text() + ".", {n.text() for c in body.children() if c.kind() in kinds and (n := c.field("name"))}


def _methods(cls: SgNode) -> list[tuple[SgNode, str, bool]]:
    body = cls.field("body") or next((c for c in cls.children() if c.kind() == "declaration_list"), None)
    out = []
    for m in (c for c in (body.children() if body else []) if c.kind() == "method_declaration"):
        name = m.field("name")
        public = any(c.kind() == "modifier" and c.text() == "public" for c in m.children())
        if name:
            out.append((m, name.text(), public))
    return out


def _annotations(facts: FileFacts, root: SgNode) -> None:
    """DataAnnotations ([Required], [StringLength], [MaxLength], [MinLength], [Range], [RegularExpression],
    [EmailAddress], [Url]) on a property, or on a record's positional parameter: constraints of a validator node
    named like the type, which a handler taking that type is linked to. Counted under cs-fluent."""
    for decl in [*root.find_all(kind="property_declaration"), *root.find_all(kind="parameter")]:
        owner = next((a for a in decl.ancestors() if a.kind() in ("class_declaration", "record_declaration")), None)
        up, field = decl.parent(), decl.field("name")
        type_name = owner.field("name") if owner is not None else None
        if owner is None or field is None or type_name is None:
            continue
        if decl.kind() == "parameter" and (up is None or up.parent() != owner):
            continue  # a method's parameter is no field of the type
        for attr, arg in _attrs(decl):
            rules = _ANNOTATIONS.get(attr.removesuffix("Attribute"))
            args = [arg] if attr.startswith("Regular") else [a.strip() for a in arg.split(",")]
            if rules is None:
                continue
            read = all(i < len(args) for _, i in rules if isinstance(i, int))  # [Range(typeof(T), "1", "2")]: a miss
            facts.tally("cs-fluent", read)
            if not read:
                continue
            typed = _outer(owner)[0] + type_name.text()
            v = facts.node("validator", typed, owner.range().start.line + 1, target=typed)
            v.constraints += [(field.text(), k, args[i] if isinstance(i, int) else i) for k, i in rules]
            if attr.startswith("StringLength") and (least := re.search(r"MinimumLength\s*=\s*(\d+)", arg)):
                v.constraints.append((field.text(), "min_length", least[1]))


def extract(text: str, rel_path: str, key: str) -> FileFacts:
    facts = FileFacts(nodes=[], unresolved=[])
    root = SgRoot(text, "csharp").root()
    _annotations(facts, root)
    for cls in root.find_all(kind="class_declaration"):
        name_node = cls.field("name")
        if name_node is None:
            continue
        cname, line = name_node.text(), cls.range().start.line + 1
        attrs, bases = _attrs(cls), _bases(cls)
        base_map = dict(bases)
        outer, nested = _outer(cls)  # a nested slice's Validator and Handler are named, and match, by their slice
        args = base_map.get("AbstractValidator") or base_map.get("IRequestHandler") or [""]
        message = outer + args[0] if args[0] in nested else args[0]
        if "AbstractValidator" in base_map:
            v = facts.node("validator", outer + cname, line, target=message)
            _rules(facts, v, cls)
            _guard_branches(v, cls)
        elif "IRequestHandler" in base_map:
            h = facts.node("handler", outer + cname, line, command=message)
            h.refs.append(("validates", f"?validatorfor:{h.attrs['command']}", ""))
            _guard_branches(h, cls)
            _authorize(facts, h, attrs, line, key)
        elif any(a == "Route" for a, _ in attrs) or cname.endswith("Controller"):
            prefix = next((arg for a, arg in attrs if a == "Route"), "")
            ctrl, clients = cname.removesuffix("Controller"), _client_vars(cls)
            for m, mname, public in _methods(cls):
                mattrs = _attrs(m)
                verbs = [(HTTP_ATTRS[a], arg) for a, arg in mattrs if a in HTTP_ATTRS]
                facts.tally("cs-controller", bool(verbs), n=bool(verbs) or public)  # an action with no verb: missed
                if not verbs:
                    continue
                route = next((arg for a, arg in mattrs if a == "Route"), "")  # [HttpGet] [Route("{id}")]
                keys = list(dict.fromkeys(rest_key(v, _route(prefix, t or route, ctrl, mname)) for v, t in verbs))
                extra = {"rest_extra": keys[1:]} if keys[1:] else {}  # rest stays one string: impact matches it
                h = facts.node("handler", f"{cname}.{mname}", m.range().start.line + 1, rest=keys[0], **extra)
                _client_calls(m, clients, h, "?")
                _sends(h, m)
                _guard_branches(h, m)
                _authorize(facts, h, attrs + mattrs, h.line, key)
        elif any(a in RESOLVER_ATTRS for a, _ in attrs) or cname.endswith(RESOLVER_SUFFIXES):
            clients = _client_vars(cls)
            for m, mname, public in _methods(cls):
                mattrs = _attrs(m)
                if not public or any(a == "GraphQLIgnore" for a, _ in mattrs):
                    continue
                field = next((arg for a, arg in mattrs if a == "GraphQLName" and arg), graphql_field(mname))
                h = facts.node("handler", f"{cname}.{mname}", m.range().start.line + 1, graphql_field=field)
                facts.tally("cs-resolver")
                _client_calls(m, clients, h)
                _sends(h, m)
                _guard_branches(h, m)
                _authorize(facts, h, attrs + mattrs, h.line, key)
        elif cname.endswith("Client"):
            for m, mname, _ in _methods(cls):
                sends = [(m, *req)] if (req := _request(m)) else []  # NSwag: SendAsync of a message it builds
                for call in m.find_all(kind="invocation_expression"):
                    fn = call.field("function")
                    member = fn is not None and fn.kind() == "member_access_expression"
                    called = fn.field("name") if fn is not None and member else fn
                    match = CLIENT_CALL.match(re.sub(r"<.*>$", "", called.text())) if called else None
                    path = _string(_first_arg(call))
                    if match and (member or path is not None):  # a call of the class's own GetAsync: only a literal
                        sends.append((call, match.group(1), path))
                for at, verb, path in sends:
                    facts.tally("cs-rest-client", bool(verb) and path is not None)
                    if verb and path is not None:
                        rk = rest_key(verb, path)
                        node = facts.node(
                            "api_client",
                            rk,
                            at.range().start.line + 1,
                            cs_method=f"{cname}.{mname.removesuffix('Async')}",
                        )
                        node.refs.append(("served_by", f"rest:{rk}", ""))
    sent = sum(r[1].startswith("cmd:") for n in facts.nodes for r in n.refs)
    facts.tally("cs-mediator", n=sent)
    # Send(command) has no type to follow; outside a mediator file only a `*mediator*.Send(` is one (not HttpClient's)
    calls = re.findall(r"\bSend\(" if MEDIATR.search(text) else r"(?i)\b\w*mediator\w*\.Send\(", text)
    facts.tally("cs-mediator", False, n=max(0, len(calls) - sent))
    facts.tally("guard-branch", n=sum(c[1] == "guard_branch" for n in facts.nodes for c in n.constraints))
    return facts


_RULES: dict[str, list[tuple[str, int | None]]] = {
    "NotEmpty": [("required", None)],
    "NotNull": [("required", None)],
    "IsInEnum": [("enum", None)],
    "Length": [("min_length", 0), ("max_length", 1)],
    "MinimumLength": [("min_length", 0)],
    "MaximumLength": [("max_length", 0)],
    "InclusiveBetween": [("min", 0), ("max", 1)],
    "GreaterThanOrEqualTo": [("min", 0)],
    "LessThanOrEqualTo": [("max", 0)],
    "Matches": [("regex", 0)],
}
_ANNOTATIONS: dict[str, list[tuple[str, int | str]]] = {  # attribute -> (rule, argument index or fixed value)
    "Required": [("required", "")],
    "StringLength": [("max_length", 0)],
    "MaxLength": [("max_length", 0)],
    "MinLength": [("min_length", 0)],
    "Range": [("min", 0), ("max", 1)],
    "RegularExpression": [("regex", 0)],
    "EmailAddress": [("type", "email")],
    "Url": [("type", "url")],
}
_EXCLUSIVE = {"GreaterThan": ("min", ">"), "LessThan": ("max", "<"), "ExclusiveBetween": ("min", ">")}
_FIXED = {"EmailAddress": ("type", "email"), "CreditCard": ("type", "credit_card")}


def _chain(stmt: SgNode) -> list[tuple[str, list[str]]]:
    """(method, argument texts) of each call chained on the statement's first call, in source order."""
    calls = []
    node = next((c for c in stmt.children() if c.is_named()), None)
    while node is not None and (fn := node.field("function")) is not None and fn.kind() == "member_access_expression":
        arg_list = node.field("arguments")  # node is a call: only an invocation_expression has a 'function'
        args = [a.text().strip().strip('"') for a in arg_list.children() if a.kind() == "argument"] if arg_list else []
        calls.append((name.text() if (name := fn.field("name")) is not None else "", args))
        node = fn.field("expression")
    return calls[::-1]


def _rules(facts: FileFacts, v: NodeFact, cls: SgNode) -> None:
    """RuleFor(x => x.Field) and RuleForEach chains, one constraint per rule; a nested member is 'Address.Zip'.
    Modifiers (FLUENT_MODIFIERS) are skipped; SetValidator(new X()) is a match and a ref to validator X. A rule the
    catalog does not know, or a RuleFor whose lambda is not a member, is a miss."""
    for stmt in cls.find_all(kind="expression_statement"):
        text = re.sub(r"\s+", " ", stmt.text().strip().rstrip(";"))
        m = RULE_FOR.match(text)
        if not m:
            facts.tally("cs-fluent", False, n=text.startswith(("RuleFor(", "RuleForEach(")))
            continue
        field = m.group(1)
        for rule, args in (c for c in _chain(stmt) if c[0] not in FLUENT_MODIFIERS):
            if rule == "SetValidator" and (child := re.match(r"new\s+([\w.]+)", args[0] if args else "")):
                v.refs.append(("validates", f"?validator:{child.group(1)}", ""))
            facts.tally("cs-fluent", rule in _RULES or rule in _EXCLUSIVE or rule in _FIXED or rule == "SetValidator")
            if rule in _FIXED:
                v.constraints.append((field, *_FIXED[rule]))
            if rule in _EXCLUSIVE:
                kind, sign = _EXCLUSIVE[rule]
                v.constraints.append((field, kind, sign + (args[0] if args else "")))
                if rule == "ExclusiveBetween" and len(args) > 1:
                    v.constraints.append((field, "max", "<" + args[1]))
            for kind, idx in _RULES.get(rule, []):
                v.constraints.append((field, kind, args[idx] if idx is not None and idx < len(args) else ""))
