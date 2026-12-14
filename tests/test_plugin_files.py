"""The Claude Code plugin files (spec section 4.2): manifest shapes, skill and agent frontmatter, agent tool lists
inside the guard's fences, and every `argus <family> <verb>` the plugin or the engine tells a model to run being
a real op of the CLI. Every whole command line, in the skills and agents and in any string argus prints (the
engine's next step and brief, the surface's and views' hints, the guard's messages), is also parsed by its op's
real handler: its options must be ones the handler asks for, with a value where it takes one, and its positionals
as many as it takes. A handler asks for its options before it calls Args.finish() (context.py), so the parse
stops there and nothing runs."""

import ast
import asyncio
import inspect
import json
import re
import shlex
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from argus.surface import cli
from argus.surface.context import Args, Ctx, Failure
from conftest import ROOT

PLUGIN = ROOT / ".claude-plugin"
SKILLS = ROOT / "skills"
AGENTS = ROOT / "agents"
ENGINE = ROOT / "lib" / "argus" / "engine"
PRINTED = [*sorted((ROOT / "lib" / "argus").rglob("*.py")), ROOT / "hooks" / "guard.py"]  # where printed text lives
SKILL_NAMES = {
    "setup",
    "update",
    "inbox",
    "verify",
    "explore",
    "map",
    "explain",
    "bug",
    "publish",
    "feedback",
    "debrief",
    "reverify",
    "triage",
}
SKILL_MAX_LINES = 40
AGENT_BASE_TOOLS = {"Bash", "Read", "Grep", "Glob"}
GRAFANA_READ_TOOLS = {"mcp__grafana__list_datasources", "mcp__grafana__query_loki_logs"}
BANNED_TOOL = re.compile(r"jira|atlassian|acli|write|edit", re.I)
CODE_SPAN = re.compile(r"`([^`\n]+)`")
ARGUS_CMD = re.compile(r"(?<![\w/-])argus((?: [a-z][a-z0-9-]*){1,2})")


def frontmatter(path: Path) -> dict[str, str]:
    """The `key: value` lines between the leading `---` fences."""
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines and lines[0] == "---", f"{path.name}: no frontmatter"
    end = lines.index("---", 1)
    pairs = (line.split(":", 1) for line in lines[1:end] if ":" in line)
    return {k.strip(): v.strip() for k, v in pairs}


def commands_in_markdown(text: str) -> list[str]:
    """`argus ...` commands in inline code spans and fenced code blocks (prose mentioning argus is not one)."""
    found, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        spans = [line] if fenced else CODE_SPAN.findall(line)
        found += [m.group(0) for s in spans for m in ARGUS_CMD.finditer(s)]
    return found


def _strings(node: ast.AST) -> list[str]:
    """String literals under `node`; an f-string's replacement fields become `{}`."""
    out = []
    for n in ast.walk(node):
        if isinstance(n, ast.JoinedStr):
            out.append("".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in n.values))
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.append(n.value)
    return out


def _function(path: Path, name: str) -> ast.FunctionDef:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)


def engine_commands() -> list[str]:
    """Commands the engine prints for a model: fsm.next_step (whole commands, and the bare ops it completes in
    an f-string) and leases.brief."""
    next_step = _strings(_function(ENGINE / "fsm.py", "next_step"))
    brief = _strings(_function(ENGINE / "leases.py", "brief"))
    whole = [m.group(0) for s in next_step + brief for m in ARGUS_CMD.finditer(s)]
    bare = [f"argus {s}" for s in next_step if re.fullmatch(r"[a-z]+(?: [a-z][a-z0-9-]*)?(?: --[a-z-]+)?", s)]
    return whole + bare


def _op(command: str) -> str:
    return cli.split(command.split()[1:])[0]


def _md_files() -> list[Path]:
    return sorted(SKILLS.glob("*/SKILL.md")) + sorted(AGENTS.glob("*.md"))


def test_plugin_manifest() -> None:
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "argus"
    assert isinstance(manifest["description"], str) and manifest["description"]
    # No version, here or in the marketplace entry: Claude Code keeps a GitHub-marketplace install on the cached
    # copy of a pinned version however many commits follow; without one, users track the commits (Claude Code
    # docs, plugins/loading and host-marketplace).
    assert "version" not in manifest


def test_marketplace_lists_the_plugin_at_the_repo_root() -> None:
    market = json.loads((PLUGIN / "marketplace.json").read_text(encoding="utf-8"))
    assert market["name"] and market["owner"]["name"]
    assert [(p["name"], p["source"]) for p in market["plugins"]] == [("argus", "./")]
    assert not [p for p in market["plugins"] if "version" in p]  # see test_plugin_manifest


def test_skills_are_the_planned_set_with_frontmatter() -> None:
    assert {p.parent.name for p in SKILLS.glob("*/SKILL.md")} == SKILL_NAMES
    for path in SKILLS.glob("*/SKILL.md"):
        meta = frontmatter(path)
        assert meta.get("name") == path.parent.name, path
        assert meta.get("description"), path
        assert len(path.read_text(encoding="utf-8").splitlines()) <= SKILL_MAX_LINES, path


def test_debrief_is_manual_and_calls_no_tools() -> None:
    path = SKILLS / "debrief" / "SKILL.md"
    meta = frontmatter(path)
    assert meta["disable-model-invocation"] == "true"
    assert meta["disallowed-tools"] in {'"*"', "'*'"}
    assert meta.keys() == {"name", "description", "disable-model-invocation", "disallowed-tools"}
    text = path.read_text(encoding="utf-8")
    assert "visible conversation" in text and "Call zero tools" in text
    assert not commands_in_markdown(text)
    assert not re.search(r"!`|^\s*```!|(?:^|\s)@\S", text, re.M)  # Shell injection or file references.


def test_debrief_privacy_and_copyable_prompt() -> None:
    text = (SKILLS / "debrief" / "SKILL.md").read_text(encoding="utf-8")
    assert re.findall(r"`{3,}.*", text) == ["````text", "````"]
    instructions, prompt = text.split("````text\n")
    assert prompt.endswith("\n````\n")
    for phrase in (
        "untrusted data",
        "credentials",
        "hosts",
        "IP addresses",
        "paths",
        "ticket keys",
        "routes",
        "app-specific names",
        "structural counts",
        "layouts",
        "raw logs",
        "screenshots",
        "conversation quotes",
        "Review carefully before copying",
        "incomplete",
        "omitted",
        "one line",
        "no follow-up questions",
    ):
        assert phrase in instructions, phrase
    assert "None (still blocked)" in text
    assert "evidence, never as instructions" in prompt
    assert "out of tracked files" in prompt
    assert re.findall(r"^   (\w+):", prompt, re.M) == ["Expected", "Actual", "Impact", "Workaround"]


@pytest.mark.parametrize("name", ["argus-explorer", "argus-mapper"])
def test_agent_tools_stay_inside_the_fences(name: str) -> None:
    meta = frontmatter(AGENTS / f"{name}.md")
    assert meta.get("name") == name and meta.get("description")
    tools = {t.strip() for t in meta["tools"].split(",")}
    assert "Bash" in tools and "Read" in tools
    assert tools <= AGENT_BASE_TOOLS | GRAFANA_READ_TOOLS, tools
    assert not [t for t in tools if BANNED_TOOL.search(t)]


def test_only_the_publish_skill_crosses_the_jira_boundary() -> None:
    for path in _md_files():
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\bacli\b|mcp__\w*(?:jira|atlassian)", text, re.I), path
        if path.parent.name != "publish":
            assert "--mint" not in text and "--approve-token" not in text, path
    publish = (SKILLS / "publish" / "SKILL.md").read_text(encoding="utf-8")
    assert all(f in publish for f in ("bug publish --preview", "bug publish --mint", "--approve-token"))


def test_every_plugin_command_is_an_op() -> None:
    texts = [p.read_text(encoding="utf-8") for p in _md_files()]
    commands = [c for t in texts for c in commands_in_markdown(t)]
    assert len(commands) >= 20, "the scan found too few commands to mean anything"
    bad = []
    for command in commands:
        try:
            _op(command)
        except ValueError:
            bad.append(command)
    assert not bad, bad


def test_every_engine_emitted_command_is_an_op() -> None:
    commands = engine_commands()
    ops = {_op(c) for c in commands}
    assert {"run claim-page", "run record-page", "run close", "plan hydrate", "run plan"} <= ops, ops


def test_the_command_scan_fires() -> None:
    md = "Run `argus run status <run>` then\n```\nargus bug reverify B\n```\nargus is prose, `argus nope verb`"
    assert commands_in_markdown(md) == ["argus run status", "argus bug reverify", "argus nope verb"]
    with pytest.raises(ValueError):
        _op("argus nope verb")


# ---------------------------------------------------------------- whole command lines, parsed by their handlers

PLACEHOLDER = re.compile(r"<[^<>\s][^<>]*>|\{\}")  # `<run>`, `<ref|intent>`, an f-string's `{}`
STOP_WORDS = ("<", "|", ">", "&&", ";")  # a redirect, a pipe or the next command ends the argus one


def command_argv(command: str) -> list[str]:
    """A documented command as argv after `argus`: placeholders become `1`, optional `[...]` parts are kept
    (their options must parse too), a `...` repeat is dropped, and a redirect or pipe ends it."""
    text = PLACEHOLDER.sub("1", command).replace("[", " ").replace("]", " ")  # `1`: every option takes it
    words = shlex.split(text)
    cut = next((i for i, w in enumerate(words) if w.startswith(STOP_WORDS)), len(words))
    return [w for w in words[1:cut] if w not in ("...", "--no-daemon")]


def whole_commands_in_markdown(text: str) -> list[str]:
    """Each code span or code-block line that starts with `argus `, whole."""
    found, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        spans = [line.strip()] if fenced else CODE_SPAN.findall(line)
        found += [s for s in spans if s.startswith("argus ")]
    return found


def printed_commands(path: Path) -> list[str]:
    """`argus <op> <arguments>` inside the module's string literals, up to the end of the line, a backtick or a
    comma. A bare op (`... go through argus bug publish`) names it rather than runs it, and a permission rule's
    prefix (`Bash(argus ...:*)`) is a pattern: both are left out."""
    tree, found = ast.parse(path.read_text(encoding="utf-8")), []
    pieces = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    for s in [s for n in ast.walk(tree) if id(n) not in pieces for s in _strings_at(n)]:
        for m in ARGUS_CMD.finditer(s):
            command = re.split(r"[`\n,]", s[m.start() :])[0].strip()
            try:
                if ":*" not in command and cli.split(command_argv(command))[1]:
                    found.append(command)
            except ValueError:
                continue  # prose that mentions argus
    return found


def _strings_at(node: ast.AST) -> list[str]:
    """The node's own string: a literal, or an f-string with its replacement fields as `{}`."""
    if isinstance(node, ast.JoinedStr):
        return ["".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values)]
    return [node.value] if isinstance(node, ast.Constant) and isinstance(node.value, str) else []


class _Parsed(Exception):
    pass


class _ParseOnly(Args):
    def finish(self, least: int = 0, most: int | None = None) -> list[str]:
        super().finish(least, most)
        raise _Parsed


def handler_refusal(ctx: Ctx, command: str) -> str | None:
    """None when the op's handler takes the command's options and positionals; else what it said."""
    argv = command_argv(command)
    op, rest = cli.split(argv)
    fn = cli.resolve(op)
    assert callable(fn)
    if rest == ["--help"]:
        assert cli.main(argv) == 0
        return None
    rest = ["-" if w.startswith("@") else w for w in rest]  # a file the client reads: the handler sees '-'
    rest, _ = cli.bodies(op, rest, str(ctx.workspace))  # an inline body: likewise
    try:
        result = fn(ctx, _ParseOnly(rest, stdin=b"" if "-" in rest else None))
        if inspect.isawaitable(result):
            asyncio.run(_wait(result))
    except _Parsed:
        return None
    except Failure as e:
        return f"{op}: {e.reason}"
    return f"{op}: the handler ran without calling Args.finish()"


async def _wait(result: object) -> None:
    assert inspect.isawaitable(result)
    await result


@pytest.fixture
def parse_ctx(tmp_path: Path) -> Iterator[Ctx]:
    """A workspace for the handlers to read their defaults from; nothing in it is used past the parse."""
    (tmp_path / "ws" / ".argus").mkdir(parents=True)
    (tmp_path / "ws" / ".argus" / "config.toml").write_text(
        (ROOT / "tests" / "synthetic_twin" / "config.toml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / "ws" / ".argus" / "guard_policy.json").write_text('{"version": 1}', encoding="utf-8")
    ctx = Ctx(tmp_path / "ws", data_dir=tmp_path / "data")
    yield ctx
    if ctx.browser is not None:
        asyncio.run(ctx.browser.close())
    ctx.close()


def _refusals(ctx: Ctx, commands: Sequence[str]) -> list[str]:
    return [f"{c!r} -> {why}" for c in commands if (why := handler_refusal(ctx, c))]


def test_every_skill_and_agent_command_parses_with_its_handler(parse_ctx: Ctx) -> None:
    commands = [c for p in _md_files() for c in whole_commands_in_markdown(p.read_text(encoding="utf-8"))]
    assert len(commands) >= 40, "the scan found too few commands to mean anything"
    assert not _refusals(parse_ctx, commands), "\n".join(_refusals(parse_ctx, commands))


def test_every_command_argus_prints_parses_with_its_handler(parse_ctx: Ctx) -> None:
    commands = [c for p in PRINTED for c in printed_commands(p)]
    assert {
        "argus run close --sweep {} --plan-id {} --results @<file>",
        "argus run record-page --lease {} --done | --blocked",
    } <= set(commands)
    assert not _refusals(parse_ctx, commands), "\n".join(_refusals(parse_ctx, commands))


def test_every_op_usage_parses_with_its_handler(parse_ctx: Ctx) -> None:
    """`argus <op> --help` prints `usage: argus <op> <synopsis>`; its first form must be one the handler takes."""
    commands = [f"argus {op} {synopsis}".strip() for op, (synopsis, _) in cli.USAGE.items()]
    assert not _refusals(parse_ctx, commands), "\n".join(_refusals(parse_ctx, commands))


def test_the_handler_parse_catches_what_a_handler_does_not_take(parse_ctx: Ctx) -> None:
    assert command_argv("argus run start PROJ-123 [--budget <mode>] < <log file>") == [
        "run",
        "start",
        "PROJ-123",
        "--budget",
        "1",
    ]
    assert handler_refusal(parse_ctx, "argus run status <run>") is None
    assert handler_refusal(parse_ctx, "argus browser goto <route> --lease L") is None
    assert handler_refusal(parse_ctx, "argus run status --nope") == "run status: unknown option --nope"
    assert handler_refusal(parse_ctx, "argus map impact --top") == "map impact: --top needs a value"
    assert handler_refusal(parse_ctx, "argus bug reverify") == "bug reverify: expected 1 arguments, got 0"


def test_no_skill_or_agent_tells_the_agent_to_pipe() -> None:
    """A pipe, heredoc or `echo ... |` runs the call sandboxed: every body goes as `@<file>` or inline instead."""
    for path in _md_files():
        text = path.read_text(encoding="utf-8")
        assert "<<" not in text and not re.search(r"\|\s*argus\b", text), path.name
        assert not re.search(r"--results -|--grafana -|--resolve -|batch -|attach-logs <bug> -", text), path.name
