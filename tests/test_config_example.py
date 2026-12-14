"""The shipped config.example.toml parses with the real config loader and covers every section."""

from pathlib import Path

import msgspec

from argus.core.config import WorkspaceConfig, parse_config

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.toml"


def test_the_example_config_parses_and_sets_every_section() -> None:
    text = EXAMPLE.read_text()
    cfg = parse_config(text)
    assert cfg.source_repos and cfg.seed.recipes and cfg.deny.http
    sections = {f.encode_name for f in msgspec.structs.fields(WorkspaceConfig)}
    missing = {s for s in sections if f"[{s}" not in text and f"[[{s}" not in text and f"\n{s} =" not in text}
    assert not missing, f"config.example.toml does not show: {sorted(missing)}"


def _uncommented(first: str) -> str:
    text = EXAMPLE.read_text()
    lines = text.splitlines()
    block = []
    for line in lines[lines.index(first) :]:
        if not line.startswith("# "):
            break
        block.append(line)
    return text.replace("\n".join(block), "\n".join(line[2:] for line in block), 1)


def test_the_commented_manual_builds_example_parses_when_uncommented() -> None:
    env = parse_config(_uncommented("# [env.manual_builds]")).env
    assert env.manual_builds == {"web": "1.4.2", "api": "2.1.0"} and not env.version_path


def test_the_commented_jira_fields_example_parses_when_uncommented() -> None:
    fields = parse_config(_uncommented("# [jira.fields]")).jira.fields.mapped()
    assert set(fields) == {"acceptance_criteria", "steps_to_reproduce", "environment", "severity", "build"}


def test_the_commented_route_params_example_parses_when_uncommented() -> None:
    cfg = parse_config(_uncommented("# [app.route_params]"))
    assert cfg.app.route_params == {"itemId": "1001", "tabId": "details", "/members/:id": {"id": "42"}}
    assert cfg.source_repos, "the block ends [app] only: what follows it still parses"


def test_the_commented_seed_restore_example_parses_when_uncommented() -> None:
    seed = parse_config(_uncommented("# [seed]")).seed
    assert seed.allowed_tenants == ("north",) and [r.kind for r in seed.restores] == ["item-limits"] and seed.recipes
