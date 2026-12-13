"""surface/cli.py, the parts the other streams build on: the OPS table, argv -> op, and resolve(op). The client
itself must stay standard-library only, so the test pins its imports."""

import ast
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from argus.surface import cli, context
from argus.surface.context import Args, Ctx, Reply
from conftest import ROOT

CLI = ROOT / "lib" / "argus" / "surface" / "cli.py"
ALLOWED_IMPORTS = {"binascii", "socket", "struct", "json", "os", "pwd", "sys", "zlib", "time", "importlib"}
BROWSER_VERBS = ("goto", "snapshot", "click", "fill", "select", "press", "wait", "eval", "screenshot")
DAEMON_ONLY = {
    "seed setup",
    "seed verify-restore",
    "seed teardown",
    "run prepass",
    "run abort",
    *(f"browser {v}" for v in BROWSER_VERBS),
    "probe",
    "bug reverify",
    "auth login",
    "auth status",
    "admin daemon-stop",
    "browser batch",
}
READS_STDIN = {
    "plan hydrate",
    "run plan",
    "run close",
    "map sync",
    "bug attach-logs",
    "ci triage",
    "admin setup",
    "browser batch",
}
BODY_WORD = {"browser batch", "bug attach-logs"}
UNBOOKED = {  # no store work, the browser's own booking, or a booking of its own
    *(f"browser {v}" for v in BROWSER_VERBS),
    *("browser batch", "probe", "ping", "run claim-page", "run brief", "map explain"),
    *("admin quota", "admin gc", "admin clean-diag", "admin setup", "admin doctor", "admin daemon-stop"),
}
EVERY_OP = DAEMON_ONLY | {
    "env check",
    "plan hydrate",
    "run start",
    "run plan",
    "run claim-page",
    "run brief",
    "run record-page",
    "run close",
    "run status",
    "run report",
    "run compile-spec",
    "inbox",
    "map sync",
    "map impact",
    "map dossier",
    "map explain",
    "bug search",
    "bug show",
    "bug attach-logs",
    "bug update",
    "bug publish",
    "bug reconcile",
    "ci triage",
    "nav stats",
    "feedback analyze",
    "admin quota",
    "admin gc",
    "admin clean-diag",
    "admin setup",
    "admin doctor",
    "ping",
}


def test_the_ops_table_covers_every_command_once() -> None:
    assert set(cli.OPS) == EVERY_OP
    assert {op for op in cli.OPS if cli.daemon_only(op)} == DAEMON_ONLY
    assert {op for op in cli.OPS if cli.reads_stdin(op)} == READS_STDIN


def test_every_op_has_a_one_line_usage() -> None:
    assert set(cli.USAGE) == set(cli.OPS)
    assert all(summary and "\n" not in synopsis + summary for synopsis, summary in cli.USAGE.values())


def test_every_target_names_a_surface_function() -> None:
    pattern = re.compile(r"argus\.surface\.(cmd_run|cmd_misc|browser|admin|daemon):[a-z][a-z0-9_]*")
    bad = [op for op, (target, flags) in cli.OPS.items() if not pattern.fullmatch(target) or flags & ~31]
    assert not bad
    browser_ops = {op for op, (target, _) in cli.OPS.items() if target.startswith("argus.surface.browser:")}
    assert browser_ops == DAEMON_ONLY - {"admin daemon-stop"}  # the browser lives on the daemon only
    assert len({target for target, _ in cli.OPS.values()}) == len(cli.OPS)


def test_each_fact_about_a_command_is_a_flag_of_its_row() -> None:
    def having(flag: int) -> set[str]:
        return {op for op, (_, flags) in cli.OPS.items() if flags & flag}

    assert having(cli.DAEMON_ONLY) == DAEMON_ONLY and having(cli.READS_STDIN) == READS_STDIN
    assert having(cli.BODY_WORD) == BODY_WORD <= READS_STDIN
    assert having(cli.UNBOOKED) == UNBOOKED
    assert having(cli.DAEMON_FORM) == {"env check"}  # the daemon checks through the Workspace session
    assert not having(cli.DAEMON_FORM) & DAEMON_ONLY  # a second form is for an op that also runs without the daemon


def test_the_daemon_runs_an_ops_daemon_form() -> None:
    from argus.surface import browser, cmd_run

    assert cli.resolve("env check") is cmd_run.env_check
    assert cli.resolve("env check", daemon=True) is browser.env_check
    assert cli.resolve("run status", daemon=True) is cmd_run.run_status


@pytest.mark.parametrize(
    ("argv", "op", "rest"),
    [
        (["run", "status", "--events"], "run status", ["--events"]),
        (["inbox"], "inbox", []),
        (["probe", "--lease", "L1", "double_submit"], "probe", ["--lease", "L1", "double_submit"]),
        (["run", "close", "run_1", "--abort"], "run abort", ["run_1"]),
        (["run", "close", "--abort", "run_1"], "run abort", ["run_1"]),
        (["run", "close", "run_1", "--", "--abort"], "run close", ["run_1", "--", "--abort"]),
        (["run", "abort", "run_1"], "run abort", ["run_1"]),
        (["browser", "fill", "--lease", "L1", "e3", "hello"], "browser fill", ["--lease", "L1", "e3", "hello"]),
        (["admin", "gc"], "admin gc", []),
    ],
)
def test_argv_splits_into_an_op_and_its_arguments(argv: list[str], op: str, rest: list[str]) -> None:
    assert cli.split(argv) == (op, rest)


@pytest.mark.parametrize("argv", [[], ["run"], ["run", "nope"], ["nope"], ["--no-daemon"], ["status", "run"]])
def test_an_unknown_command_is_refused(argv: list[str]) -> None:
    with pytest.raises(ValueError, match="unknown command"):
        cli.split(argv)


def test_a_two_word_command_given_as_one_word_is_no_command() -> None:
    """`argus "bug publish" --mint ...` ran the mint, and the guard, which reads a command by its words, saw none."""
    two = [op for op in cli.OPS if " " in op]
    assert "bug publish" in two and "admin setup" in two and "run close" in two
    for op in two:
        for argv in ([op], [op, "x"], [op, *op.split()]):
            with pytest.raises(ValueError, match="unknown command"):
                cli.split(argv)


def test_resolve_imports_the_handler_on_demand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(cli.OPS, "test echo", ("tests_surface_echo:echo", 0))
    monkeypatch.setitem(cli.OPS, "test value", ("argus.surface.context:STORE_FILE", 0))
    monkeypatch.setitem(sys.modules, "tests_surface_echo", _echo_module())
    fn = cli.resolve("test echo")
    assert callable(fn)
    assert context.invoke(fn, Ctx(ROOT), ["hi"]) == Reply(out="hi\n")
    with pytest.raises(TypeError, match="not callable"):
        cli.resolve("test value")
    with pytest.raises(KeyError):
        cli.resolve("no such op")


def _echo_module() -> object:
    def echo(ctx: Ctx, args: Args) -> str:
        return " ".join(args.finish())

    module = type(sys)("tests_surface_echo")
    module.echo = echo  # type: ignore[attr-defined]
    return module


def test_the_client_imports_only_allowed_standard_library_modules() -> None:
    imported = set()
    for node in ast.walk(ast.parse(CLI.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
    assert imported <= ALLOWED_IMPORTS, imported - ALLOWED_IMPORTS


def test_importing_the_client_loads_nothing_else_of_argus() -> None:
    code = "import sys, argus.surface.cli; print(' '.join(sorted(sys.modules)))"
    loaded = set(
        subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split()
    )
    assert {m for m in loaded if m.startswith("argus")} == {"argus", "argus.surface", "argus.surface.cli"}
    assert not loaded & {"msgspec", "sqlite3", "asyncio", "playwright", "typing"}


def test_a_file_in_the_default_data_folder_stays_unreadable_whatever_xdg_data_home_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """XDG_DATA_HOME is the caller's to set: `XDG_DATA_HOME=/nope argus ... @<keyfile>` must not read the key."""
    home = tmp_path / "home"
    key = home / ".local" / "share" / "argus" / "vault.key"
    key.parent.mkdir(parents=True)
    key.write_bytes(b"secret")
    monkeypatch.setattr("pwd.getpwuid", lambda uid: SimpleNamespace(pw_dir=str(home)))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "elsewhere"))
    with pytest.raises(OSError, match="own folders"):
        cli._readable(str(key), str(tmp_path / "ws"))
    (other := tmp_path / "note.txt").write_bytes(b"fine")
    assert cli._readable(str(other), str(tmp_path / "ws")) == b"fine"
