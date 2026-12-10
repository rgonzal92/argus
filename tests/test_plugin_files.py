"""The Claude Code plugin files (spec section 4.2): manifest shapes, skill and agent frontmatter, agent tool lists
inside the guard's fences, and every `argus <family> <verb>` the plugin or the engine tells a model to run being
a real op of the CLI."""

import ast
import json
import re
from pathlib import Path

import pytest

from argus.surface import cli
from conftest import ROOT

PLUGIN = ROOT / ".claude-plugin"
SKILLS = ROOT / "skills"
AGENTS = ROOT / "agents"
ENGINE = ROOT / "lib" / "argus" / "engine"
SKILL_NAMES = {"inbox", "verify", "explore", "map", "bug", "publish", "feedback", "reverify", "triage"}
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
    an f-string) and dispatcher.brief."""
    next_step = _strings(_function(ENGINE / "fsm.py", "next_step"))
    brief = _strings(_function(ENGINE / "dispatcher.py", "brief"))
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
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:[.-][0-9A-Za-z.]+)?", manifest["version"])


def test_marketplace_lists_the_plugin_at_the_repo_root() -> None:
    market = json.loads((PLUGIN / "marketplace.json").read_text(encoding="utf-8"))
    assert market["name"] and market["owner"]["name"]
    assert [(p["name"], p["source"]) for p in market["plugins"]] == [("argus", "./")]


def test_skills_are_the_planned_set_with_frontmatter() -> None:
    assert {p.parent.name for p in SKILLS.glob("*/SKILL.md")} == SKILL_NAMES
    for path in SKILLS.glob("*/SKILL.md"):
        meta = frontmatter(path)
        assert meta.get("name") == path.parent.name, path
        assert meta.get("description"), path
        assert len(path.read_text(encoding="utf-8").splitlines()) <= SKILL_MAX_LINES, path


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
