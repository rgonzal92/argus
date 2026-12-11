"""A small GraphQL reader (ast-grep has no GraphQL grammar): operations from documents, and input and
enum types from SDL. It tokenizes and skips everything else; it does not validate."""

import re

import msgspec

_TOKEN = re.compile(
    r'(?P<block>"""(?:[^"\\]|\\.|"(?!""))*""")|(?P<str>"(?:[^"\\\n]|\\.)*")|(?P<comment>#[^\n]*)'
    r"|(?P<name>[_A-Za-z][_0-9A-Za-z]*)|(?P<num>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|(?P<spread>\.\.\.)"
    r"|(?P<punct>[!$&()\:=@\[\]{|}])|(?P<nl>\n)|(?P<skip>[^\S\n]+|.)"  # a newline inside a run of blanks still counts
)
_OPS = {"query", "mutation", "subscription"}
_SKIPPED_DEFS = {"type", "interface", "schema", "fragment"}
_TOP_KEYWORDS = _OPS | _SKIPPED_DEFS | {"input", "enum", "scalar", "union", "directive", "extend"}


class Operation(msgspec.Struct, frozen=True):
    kind: str
    name: str
    line: int
    variables: dict[str, str]  # $name -> type text, e.g. 'UpdateLoanLimitsInput!'
    root_fields: tuple[str, ...]


class InputType(msgspec.Struct, frozen=True):
    name: str
    line: int
    fields: dict[str, str]


class GraphQLFile(msgspec.Struct, frozen=True):
    operations: tuple[Operation, ...] = ()
    inputs: tuple[InputType, ...] = ()
    enums: dict[str, tuple[str, ...]] = {}


def _tokens(text: str, first_line: int) -> list[tuple[str, int]]:
    out, line = [], first_line
    for m in _TOKEN.finditer(text):
        kind = m.lastgroup
        if kind == "nl":
            line += 1
        elif kind in ("name", "punct", "spread", "num", "str"):
            out.append((m.group(), line))
        elif kind == "block":
            out.append(('""', line))
            line += m.group().count("\n")
    return out


class _Reader:
    def __init__(self, toks: list[tuple[str, int]]) -> None:
        self.t, self.i = toks, 0

    def peek(self) -> str:
        return self.t[self.i][0] if self.i < len(self.t) else ""

    def take(self) -> str:
        tok = self.peek()
        self.i += 1
        return tok

    def line(self) -> int:
        return self.t[min(self.i, len(self.t) - 1)][1] if self.t else 0

    def skip_group(self, open_: str, close: str) -> None:
        depth = 0
        while self.i < len(self.t):
            tok = self.take()
            depth += (tok == open_) - (tok == close)
            if depth == 0:
                return

    def type_text(self) -> str:
        text = ""
        while self.peek() and (self.peek() in "[]!" or re.fullmatch(r"[_A-Za-z]\w*", self.peek())):
            text += self.take()
            if text and text[-1] not in "[" and self.peek() not in "]!":
                break
        return text

    def directives(self) -> None:
        """Skip `@name` and `@name(args)`, any number."""
        while self.peek() == "@":
            self.i += 2
            if self.peek() == "(":
                self.skip_group("(", ")")

    def default(self) -> None:
        """Skip `= value`, a list or object value whole, and the directives after it."""
        if self.peek() == "=":
            self.take()
            if self.peek() in ("[", "{"):
                self.skip_group(self.peek(), "]" if self.peek() == "[" else "}")
            else:
                self.take()
        self.directives()

    def to_body(self) -> None:
        """Skip a definition's header (implements, directives, arguments) up to its `{` or the next definition."""
        while self.peek() not in ("{", "") and self.peek() not in _TOP_KEYWORDS:
            if self.peek() == "(":
                self.skip_group("(", ")")
            else:
                self.take()


def _root_fields(r: _Reader) -> tuple[str, ...]:
    """First-level field names of a selection set; aliases resolve to the real field, directives are skipped, and
    the fields of an inline fragment (`... on Query { a }`, `... @include(if: $x) { a }`) are of its level."""
    fields: list[str] = []
    levels: list[bool] = []  # per open brace: whether it opens a field level (an inline fragment's does not)
    inline = False
    while r.i < len(r.t):
        r.directives()
        tok = r.take()
        if tok == "{":
            levels.append(not inline)
            inline = False
        elif tok == "}":
            levels = levels[:-1]
            if not levels:
                break
        elif tok == "(":
            r.i -= 1
            r.skip_group("(", ")")
        elif tok == "...":
            typed = r.peek() == "on"
            inline = typed or r.peek() in ("@", "{")
            r.i += 2 if typed else 0 if inline else 1  # 'on Type', or a named fragment's name
        elif sum(levels) == 1 and re.fullmatch(r"[_A-Za-z]\w*", tok):
            if r.peek() == ":":
                r.take()
                tok = r.take()
            fields.append(tok)
    return tuple(dict.fromkeys(fields))


def parse(text: str, first_line: int = 1) -> GraphQLFile:
    r = _Reader(_tokens(text, first_line))
    ops: list[Operation] = []
    inputs: list[InputType] = []
    enums: dict[str, tuple[str, ...]] = {}
    while r.i < len(r.t):
        tok, line = r.peek(), r.line()
        if tok in _OPS or tok == "{":
            kind = r.take() if tok in _OPS else "query"
            name = r.take() if re.fullmatch(r"[_A-Za-z]\w*", r.peek()) else ""
            variables: dict[str, str] = {}
            if r.peek() == "(":
                r.take()
                while r.peek() not in (")", ""):
                    if r.take() == "$":
                        var = r.take()
                        r.take()  # ':'
                        variables[var] = r.type_text()
                        r.default()
                r.take()
            r.directives()
            ops.append(Operation(kind=kind, name=name, line=line, variables=variables, root_fields=_root_fields(r)))
        elif tok == "input" or tok == "enum":
            r.take()
            name = r.take()
            r.to_body()
            if r.peek() != "{":
                continue
            r.take()
            if tok == "enum":
                values = []
                while r.peek() not in ("}", ""):
                    if re.fullmatch(r"[_A-Za-z]\w*", v := r.take()):
                        values.append(v)
                    r.directives()
                enums[name] = tuple(dict.fromkeys((*enums.get(name, ()), *values)))
                r.take()
            else:
                fields: dict[str, str] = {}
                while r.peek() not in ("}", ""):
                    field = r.take()
                    if r.peek() == ":":
                        r.take()
                        fields[field] = r.type_text()
                    r.default()
                r.take()
                inputs.append(InputType(name=name, line=line, fields=fields))
        elif tok in _SKIPPED_DEFS:  # type, interface, schema, fragment: bodies are not needed
            r.take()
            if tok != "schema" and r.peek():
                r.take()
            r.to_body()
            if r.peek() == "{":
                r.skip_group("{", "}")
        elif tok == "(":
            r.skip_group("(", ")")
        else:
            r.take()
    return GraphQLFile(operations=tuple(ops), inputs=tuple(inputs), enums=enums)
