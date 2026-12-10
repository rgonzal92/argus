"""The shipped config.example.toml parses with the real config loader and covers every section."""

from pathlib import Path

import msgspec

from argus.core.config import WorkspaceConfig, parse_config

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.toml"


def test_the_example_config_parses_and_sets_every_section() -> None:
    text = EXAMPLE.read_text()
    cfg = parse_config(text)
    assert cfg.source_repos and cfg.auth.personas and cfg.seed.recipes and cfg.deny.http
    sections = {f.encode_name for f in msgspec.structs.fields(WorkspaceConfig)}
    missing = {s for s in sections if f"[{s}" not in text and f"[[{s}" not in text and f"\n{s} =" not in text}
    assert not missing, f"config.example.toml does not show: {sorted(missing)}"


def test_the_commented_jira_fields_example_parses_when_uncommented() -> None:
    text = EXAMPLE.read_text()
    lines = text.splitlines()
    start = lines.index("# [jira.fields]")
    block = []
    for line in lines[start:]:
        if not line.startswith("# "):
            break
        block.append(line)
    text = text.replace("\n".join(block), "\n".join(line[2:] for line in block), 1)
    fields = parse_config(text).jira.fields.mapped()
    assert set(fields) == {"acceptance_criteria", "steps_to_reproduce", "environment", "severity", "build"}
