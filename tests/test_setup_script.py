"""scripts/wsl2_setup.sh in a temporary HOME, on a PATH holding only a fake `uv` and the few system tools it needs;
the fake `uv sync` puts a recording `argus` in the checkout's venv. The script syncs with native TLS and no
browser download, links the CLI, makes a private browsers folder, runs no argus command (the doctor needs a
workspace's .argus/, which a fresh install has not got: it is a next step), leaves shell rc files alone, and gives
the same result when run twice."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from conftest import ROOT

SCRIPT = ROOT / "scripts" / "wsl2_setup.sh"
SH = shutil.which("sh") or "/bin/sh"
RC_FILES = (".bashrc", ".profile", ".bash_profile", ".zshrc", ".config/fish/config.fish")
TOOLS = ("python3", "dirname", "basename", "mkdir", "chmod", "ln", "cp")  # what the script and the fakes run
RECORD = """#!/bin/sh
printf '%s|%s|%s|%s\\n' "$(basename "$0") $*" "$PWD" "${PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD-}" "${UV_NATIVE_TLS-}" \\
  >> "$CALLS"
"""
FAKE_UV = RECORD + 'mkdir -p .venv/bin\ncp "$FAKE_ARGUS" .venv/bin/argus\n'  # `uv sync` makes the venv's argus
INSTALLED = {
    ".local",
    ".local/bin",
    ".local/bin/argus",
    ".local/share",
    ".local/share/argus",
    ".local/share/argus/browsers",
}


def _tree(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """A HOME with rc files, a checkout, and a PATH holding only the fake uv and the system tools needed."""
    home, repo, fake = tmp_path / "home", tmp_path / "repo", tmp_path / "bin"
    for d in (home, repo, fake):
        d.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "argus"\n', encoding="utf-8")
    for tool in TOOLS:
        real = shutil.which(tool)
        assert real, tool
        (fake / tool).symlink_to(real)
    for path, text in ((fake / "uv", FAKE_UV), (tmp_path / "argus", RECORD)):
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    for rc in RC_FILES:
        (home / rc).parent.mkdir(parents=True, exist_ok=True)
        (home / rc).write_text("# untouched\n", encoding="utf-8")
    return {
        "HOME": str(home),
        "PATH": str(fake),
        "ARGUS_REPO": str(repo),
        "CALLS": str(tmp_path / "calls.txt"),
        "FAKE_ARGUS": str(tmp_path / "argus"),
    }


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run([SH, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60, check=False)


def test_setup_is_idempotent_and_stays_in_its_lane(env: dict[str, str]) -> None:
    home, repo = Path(env["HOME"]), env["ARGUS_REPO"]
    rc_before = {rc: (home / rc).stat().st_mtime_ns for rc in RC_FILES}
    first = _run(env)
    assert first.returncode == 0, first.stderr
    tree = _tree(home)
    second = _run(env)
    assert second.returncode == 0, second.stderr
    assert _tree(home) == tree
    assert tree - {*RC_FILES, ".config", ".config/fish"} == INSTALLED
    calls = Path(env["CALLS"]).read_text(encoding="utf-8").splitlines()
    assert [c for c in calls if c.startswith("uv ")] == [f"uv sync --frozen --native-tls --no-build|{repo}|1|true"] * 2
    assert [c for c in calls if not c.startswith("uv ")] == []  # no argus command: no workspace yet
    link = home / ".local" / "bin" / "argus"
    assert link.is_symlink() and os.readlink(link) == f"{repo}/.venv/bin/argus"
    browsers = home / ".local" / "share" / "argus" / "browsers"
    assert browsers.is_dir() and stat.S_IMODE(browsers.stat().st_mode) == 0o700
    assert {rc: (home / rc).stat().st_mtime_ns for rc in RC_FILES} == rc_before
    assert all((home / rc).read_text(encoding="utf-8") == "# untouched\n" for rc in RC_FILES)
    assert "not on your PATH" in first.stderr
    steps = first.stdout.split("next steps:")[1]
    assert "argus admin doctor" in steps and "argus auth login <persona>" in steps
    assert steps.index("argus admin setup") < steps.index("argus admin doctor") < steps.index("argus auth login")


def test_a_loose_browsers_folder_is_made_private(env: dict[str, str]) -> None:
    browsers = Path(env["HOME"]) / ".local" / "share" / "argus" / "browsers"
    browsers.mkdir(parents=True)
    browsers.chmod(0o755)
    assert _run(env).returncode == 0
    assert stat.S_IMODE(browsers.stat().st_mode) == 0o700


def test_setup_refuses_without_uv(env: dict[str, str]) -> None:
    (Path(env["PATH"]) / "uv").unlink()
    done = _run(env)
    assert done.returncode != 0 and "uv" in done.stderr
    assert not (Path(env["HOME"]) / ".local").exists()


def test_setup_refuses_a_folder_that_is_not_the_repo(env: dict[str, str]) -> None:
    env["ARGUS_REPO"] = env["HOME"]
    done = _run(env)
    assert done.returncode != 0 and "pyproject.toml" in done.stderr
    assert not Path(env["CALLS"]).exists()


@pytest.mark.parametrize("script", ["scripts/wsl2_setup.sh", "hooks/gate.sh"])
def test_shell_scripts_pass_shellcheck(script: str) -> None:
    checker = shutil.which("shellcheck")
    if checker is None:
        pytest.skip("shellcheck is not installed")
    if not (ROOT / script).exists():
        pytest.skip(f"{script} is not in this checkout")
    done = subprocess.run([checker, str(ROOT / script)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout
