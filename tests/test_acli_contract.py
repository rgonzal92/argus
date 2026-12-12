"""argus's acli commands against the `--help` output of acli itself (tests/fixtures/acli). The fixtures were
captured on the work laptop (each file's first line says when and how), so an acli release that renames a command
or a flag argus passes fails here, once its help is captured again, not at a publish."""

import re
from pathlib import Path
from typing import NamedTuple

import pytest

from argus.core import policy
from argus.integrations import jira
from conftest import ROOT

FIXTURES = ROOT / "tests" / "fixtures" / "acli"
_FLAG = re.compile(r"(?<!\S)--?[a-zA-Z][\w-]*")


class Help(NamedTuple):
    path: list[str]  # the command's words after `acli`, from its Usage line
    commands: set[str]  # its subcommands (a group), from Available Commands
    flags: set[str]  # every long and short flag it accepts


def parse_help(text: str) -> Help:
    """A cobra-style `--help`: the Usage line, the Available Commands list and the Flags sections."""
    lines = [line for line in text.splitlines() if not line.startswith("#")]  # the capture header, example titles
    path: list[str] = []
    commands: set[str] = set()
    flags: set[str] = set()
    section = ""
    for line in lines:
        if line and not line[0].isspace():
            section = line.strip().rstrip(":")
        elif section == "Usage" and line.strip().startswith("acli "):
            path = [w for w in line.split()[1:] if not w.startswith("[")]
        elif section == "Available Commands" and line.strip():
            commands.add(line.split()[0])
        elif section.endswith("Flags") and line.strip():
            flags |= set(_FLAG.findall(re.split(r"\s{2,}", line.strip())[0]))  # the words before the description
    return Help(path, commands, flags)


def _help(name: str) -> Help:
    return parse_help((FIXTURES / f"{name}.help").read_text(encoding="utf-8"))


def _split(argv: list[str], path: list[str]) -> list[str]:
    """The flags of argv after its command path, which must be the whole path: no subcommand word follows it."""
    assert argv[: len(path)] == path, f"{argv} does not run {' '.join(path)}"
    rest = argv[len(path) :]
    assert rest and rest[0].startswith("-"), f"{rest[:1]} after {' '.join(path)} is not a flag"
    return [w for w in rest if w.startswith("-")]


@pytest.mark.parametrize("name", ["workitem_comment", "workitem_comment_create", "workitem_create", "workitem_view"])
def test_each_fixture_parses(name: str) -> None:
    found = _help(name)
    assert found.path[:2] == ["jira", "workitem"] and "--help" in found.flags


def test_comment_is_a_group_whose_only_flag_is_help() -> None:
    group = _help("workitem_comment")
    assert group.path == ["jira", "workitem", "comment"]
    assert group.commands == {"create", "delete", "list", "update", "visibility"}
    assert group.flags == {"-h", "--help"}  # so the old `comment --key ... --from-json` form cannot run


def test_the_comment_publish_runs_comment_create_with_flags_it_has(tmp_path: Path) -> None:
    argv = jira._comment_argv("DEMO-7", tmp_path / "body.txt")
    leaf = _help("workitem_comment_create")
    assert leaf.path[-1] in _help("workitem_comment").commands
    flags = _split(argv, leaf.path)
    assert flags and set(flags) <= leaf.flags, f"{flags} not all in {sorted(leaf.flags)}"
    assert argv == [
        "jira",
        "workitem",
        "comment",
        "create",
        "--key",
        "DEMO-7",
        "--body-file",
        str(tmp_path / "body.txt"),
    ]
    assert "--from-json" not in leaf.flags


def test_the_comment_publish_never_edits_or_opens_an_editor(tmp_path: Path) -> None:
    """--edit-last would rewrite an older comment, and --editor waits on a terminal: neither is ever passed."""
    argv = jira._comment_argv("DEMO-7", tmp_path / "body.txt")
    assert not {"--edit-last", "--editor", "-e"} & set(argv)


def test_the_policy_read_list_admits_argus_reads_and_none_of_its_writes(tmp_path: Path) -> None:
    """guard_policy.json's acli_read_commands (core.policy.JIRA, spec 11.3) against the argv argus itself runs."""
    reads = [["jira", *r.split()] for r in policy.JIRA["acli_read_commands"]]

    def listed(argv: list[str]) -> bool:
        return any(argv[: len(r)] == r for r in reads)

    assert listed(jira._view_argv("DEMO-7")) and listed(jira._search_argv("project = DEMO"))
    assert listed(jira._all_argv("DEMO-7")) and listed(jira._comments_argv("DEMO-7"))
    assert not listed(jira._comment_argv("DEMO-7", tmp_path / "b.txt"))
    assert not listed(jira._create_argv(tmp_path / "b.json"))
    assert "workitem comment list" in policy.JIRA["acli_read_commands"]  # a leaf of the comment group
    assert {c.split()[-1] for c in policy.JIRA["acli_read_commands"] if c.startswith("workitem comment ")} <= (
        _help("workitem_comment").commands
    )


def test_the_bug_publish_runs_create_with_flags_it_has(tmp_path: Path) -> None:
    leaf = _help("workitem_create")
    flags = _split(jira._create_argv(tmp_path / "bug.json"), leaf.path)
    assert flags == ["--from-json"] and set(flags) <= leaf.flags
    assert "--generate-json" in leaf.flags  # what generates the create JSON's template (custom fields, B21)


def test_the_view_read_passes_flags_view_has() -> None:
    leaf = _help("workitem_view")
    assert leaf.path == ["jira", "workitem", "view"]
    for argv in (jira._view_argv("DEMO-7"), jira._view_argv("DEMO-7", ["customfield_10001"]), jira._all_argv("DEMO-7")):
        assert argv[:3] == leaf.path and {w for w in argv if w.startswith("-")} <= leaf.flags
