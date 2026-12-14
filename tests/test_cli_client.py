"""The thin client's main(): argv and exit codes, the in-process fallback when no daemon serves, what it forwards,
and what it loads. Fake handlers are put in cli.OPS with monkeypatch."""

import binascii
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import test_daemon
from argus.surface import cli
from argus.surface.context import Args, Ctx, Reply, Usage
from conftest import ROOT
from test_daemon import running

runtime = test_daemon.runtime  # a fixture: a short XDG_RUNTIME_DIR

ALLOWED = {
    "binascii",
    "socket",
    "struct",
    "json",
    "os",
    "pwd",
    "sys",
    "zlib",
    "time",
    "importlib",
}  # pwd: the real home


def echo(ctx: Ctx, args: Args) -> str:
    loud = args.flag("--loud")
    words = " ".join(args.finish())
    return f"{words.upper() if loud else words} from {ctx.workspace.name}\n"


def stdin_hex(ctx: Ctx, args: Args) -> Reply:
    args.finish()
    try:
        return Reply(out=args.stdin().hex() + "\n")
    except Usage:
        return Reply(out="no stdin\n")


def results_hex(ctx: Ctx, args: Args) -> Reply:
    given, rest = args.opt("--results"), args.finish()
    return Reply(out=f"{given} {' '.join(rest)} {args.stdin().hex() if given == '-' else 'no stdin'}\n")


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: Path) -> Path:
    (tmp_path / "ws" / ".argus").mkdir(parents=True)
    (tmp_path / "ws" / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "ws" / "sub")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("ARGUS_NO_DAEMON", raising=False)
    monkeypatch.setitem(cli.OPS, "test echo", ("test_cli_client:echo", 0))
    monkeypatch.setitem(cli.OPS, "test stdin", ("test_cli_client:stdin_hex", cli.READS_STDIN))
    monkeypatch.setitem(cli.OPS, "test nostdin", ("test_cli_client:stdin_hex", 0))
    monkeypatch.setitem(cli.OPS, "test body", ("test_cli_client:results_hex", cli.READS_STDIN))
    return tmp_path / "ws"


def test_a_symlinked_workspace_names_the_same_daemon(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    assert cli.socket_path(str(tmp_path / "link")) == cli.socket_path(str(tmp_path / "real"))
    assert cli.socket_path(str(tmp_path / "real" / "..")) == cli.socket_path(str(tmp_path))


def test_no_daemon_runs_the_handler_in_process(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["test", "echo", "--no-daemon", "hi", "--loud"]) == 0
    assert capsys.readouterr().out == "HI from ws\n"


def test_the_environment_variable_also_skips_the_daemon(
    ws: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARGUS_NO_DAEMON", "1")
    assert cli.main(["test", "echo", "hi"]) == 0
    assert capsys.readouterr().out == "hi from ws\n"
    assert not (ws / ".argus" / "daemon.log").exists()  # no daemon was started


def test_an_unusable_socket_folder_falls_back_in_process(
    ws: Path, runtime: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (runtime / "argus").mkdir(mode=0o700)
    (runtime / "argus").chmod(0o755)
    assert cli.main(["test", "echo", "hi"]) == 0
    assert capsys.readouterr().out == "hi from ws\n"


def test_a_running_daemon_serves_the_op(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with running(ws) as (d, _):
        d.version = cli.version()
        assert cli.main(["test", "echo", "hi"]) == 0
    assert capsys.readouterr().out == "hi from ws\n"


def test_auth_login_says_what_to_do_before_its_window_opens(
    ws: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply comes once the window is closed: what to do in the window is printed before the request."""
    monkeypatch.setitem(cli.OPS, "auth login", ("test_cli_client:echo", cli.DAEMON_ONLY))
    with running(ws) as (d, _):
        d.version = cli.version()
        assert cli.main(["auth", "login", "admin"]) == 0
    out = capsys.readouterr().out
    assert out == cli.LOGIN_HINT + "admin from ws\n"
    first, wait = cli.LOGIN_HINT.splitlines()
    assert first == "a browser window opens: sign in, wait for the app to load, then close the window"
    assert "waits up to 10 minutes" in wait and "in the background" in wait, "a Bash call ends before the sign-in"


@pytest.mark.parametrize("via_daemon", [False, True])
def test_stdin_is_forwarded_only_for_a_dash_on_a_stdin_op(
    ws: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, via_daemon: bool
) -> None:
    raw = b"\x00\xff caf\xc3\xa9\n"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    flag = [] if via_daemon else ["--no-daemon"]
    with running(ws) as (d, _):
        d.version = cli.version()
        assert cli.main(["test", "nostdin", "-", *flag]) == 0
        assert cli.main(["test", "stdin", *flag]) == 0
        assert cli.main(["test", "stdin", "-", *flag]) == 0
    assert capsys.readouterr().out == f"no stdin\nno stdin\n{raw.hex()}\n"


def test_a_daemon_only_op_without_the_daemon_exits_3(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--no-daemon", "probe", "--lease", "L1", "double_submit"]) == 3
    err = capsys.readouterr().err
    assert err.startswith("argus: probe runs on the daemon only")
    assert "next:" in err


def test_daemon_stop_without_a_daemon_succeeds(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["admin", "daemon-stop"]) == 0
    assert capsys.readouterr().out == "no argus daemon is running\n"
    assert not (ws / ".argus" / "daemon.log").exists()


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "unknown command: (none)"),
        (["nope"], "unknown command: nope"),
        (["run"], "unknown command: run"),
        (["--no-daemon"], "unknown command: (none)"),
        (["bug publish", "--mint", "draft_1", "--sha", "0"], "unknown command: bug publish --mint"),
        (["test", "echo", "--no-daemon", "--bogus"], "unknown option --bogus"),
        (["test", "echo", "--no-daemon", "--loud=yes"], "--loud takes no value"),
    ],
)
def test_usage_errors_exit_2(ws: Path, capsys: pytest.CaptureFixture[str], argv: list[str], message: str) -> None:
    assert cli.main(argv) == 2
    assert capsys.readouterr().err.startswith(f"argus: {message}")


def test_outside_a_workspace_it_says_where_to_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runtime: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(cli.OPS, "test echo", ("test_cli_client:echo", 0))
    assert cli.main(["test", "echo"]) == 3
    assert "no .argus/ folder" in capsys.readouterr().err


def _loaded(code: str, cwd: Path | None = None) -> set[str]:
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=cwd).stdout
    return set(out.split())


def test_the_client_loads_only_its_allowed_modules() -> None:
    baseline = _loaded(f"import sys, {', '.join(sorted(ALLOWED))}; print(*sys.modules)")
    with_cli = _loaded("import sys, argus.surface.cli; print(*sys.modules)")
    assert with_cli - baseline == {"argus", "argus.surface", "argus.surface.cli"}


def test_a_no_daemon_op_loads_no_asyncio_or_playwright(ws: Path) -> None:
    # sys.modules after the op, not -X importtime: importtime does not report a module that importlib.import_module
    # loads itself (only the ones it imports in turn), and cli loads the handler's module that way.
    code = "import sys; from argus.surface import cli; rc = cli.main(['ping', '--no-daemon']); print(rc, *sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ws).stdout
    pong, rc, *imported = out.split()
    assert (pong, rc) == ("pong", "0")
    assert "argus.surface.cmd_misc" in imported
    assert not {m for m in imported if m.split(".")[0] in {"asyncio", "playwright"}}


SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    "files",
    [
        {".git/HEAD": "ref: refs/heads/main\n", ".git/refs/heads/main": SHA + "\n"},
        {
            ".git/HEAD": "ref: refs/heads/main\n",
            ".git/packed-refs": f"# pack-refs\n{SHA[::-1]} refs/heads/x\n{SHA} refs/heads/main\n",
        },
        {".git/HEAD": SHA + "\n"},
        {
            ".git": "gitdir: {root}/main/.git/worktrees/wt\n",
            "main/.git/worktrees/wt/HEAD": "ref: refs/heads/feat\n",
            "main/.git/worktrees/wt/commondir": "../..\n",
            "main/.git/refs/heads/feat": SHA + "\n",
        },
    ],
    ids=["loose", "packed", "detached", "worktree"],
)
def test_head_reads_the_commit_without_git(tmp_path: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text.format(root=tmp_path))
    assert cli.head(str(tmp_path)) == SHA
    assert cli.head(str(tmp_path / "nowhere")) == ""


def test_the_version_follows_this_checkout() -> None:
    root = Path(cli.__file__).parents[3]
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True).stdout
    assert cli.head(str(root)) == head.strip()
    assert len(cli.version()) == 8


def test_a_daemon_log_over_one_mib_is_rotated_before_a_daemon_starts(
    ws: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    log = ws / ".argus" / "daemon.log"
    log.write_bytes(b"x" * ((1 << 20) + 1))
    spawned: list[list[str]] = []
    monkeypatch.setattr(os, "posix_spawn", lambda path, argv, env, **kw: spawned.append(argv))
    monkeypatch.setattr(cli, "ask", lambda path, request, tries=1: None)  # no daemon answers: run in process
    assert cli.main(["test", "echo", "hi"]) == 0
    assert capsys.readouterr().out == "hi from ws\n" and len(spawned) == 1
    assert (ws / ".argus" / "daemon.log.1").stat().st_size == (1 << 20) + 1 and not log.exists()
    log.write_bytes(b"small")
    assert cli.main(["test", "echo", "hi"]) == 0
    assert log.read_bytes() == b"small"  # under the limit: left alone


# ---------------------------------------------------------------- --version, help, <op> --help


def _package_version() -> str:
    line = next(ln for ln in (ROOT / "pyproject.toml").read_text().splitlines() if ln.startswith("version = "))
    return line.split('"')[1]


@pytest.mark.parametrize("argv", [["--version"], ["--version", "--no-daemon"], ["--no-daemon", "--version"]])
def test_version_prints_the_package_version_and_the_commit(
    ws: Path, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    head = cli.head(str(ROOT))
    assert out == f"argus {_package_version()} (commit {head[:12]})\n" == cli.about() + "\n"
    assert not (ws / ".argus" / "daemon.log").exists()  # answered by the client: no daemon was started


@pytest.mark.parametrize("argv", [["help"], ["--help"], ["-h"], ["--no-daemon", "help"]])
def test_help_lists_every_op_once(ws: Path, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    assert cli.main(argv) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == cli.about()
    for op in cli.OPS:
        assert sum(ln.split("  ")[1:2] == [op] for ln in lines) == 1, op
    assert any("argus <command> --help" in ln for ln in lines)


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_an_op_help_prints_its_usage_without_running_it(
    ws: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    for argv in (["map", "sync", flag], ["--no-daemon", "map", "sync", "--full", flag]):
        assert cli.main(argv) == 0
        out = capsys.readouterr().out
        assert out.startswith(f"usage: argus map sync {cli.USAGE['map sync'][0]}\n")
        assert cli.USAGE["map sync"][1] in out
    assert not (ws / ".argus" / "argus.db").exists()  # the store was never opened
    assert not (ws / ".argus" / "daemon.log").exists()  # nor a daemon started
    assert cli.main(["test", "echo", flag]) == 0
    assert "from ws" not in capsys.readouterr().out  # the handler never ran
    assert cli.main(["test", "echo", "--no-daemon", "--", flag]) == 0  # after --, it is an argument
    assert capsys.readouterr().out == f"{flag} from ws\n"


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_a_group_help_lists_the_usage_of_each_of_its_ops(
    ws: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    """`argus run --help` was an unknown command, and its next step was the list of every op."""
    for argv in (["run", flag], ["--no-daemon", "run", flag]):
        assert cli.main(argv) == 0
        out = capsys.readouterr().out
        mine = [op for op in cli.OPS if op.startswith("run ")]
        assert [ln.split()[2:4] for ln in out.splitlines() if ln.startswith("usage: ")] == [op.split() for op in mine]
        assert f"usage: argus run brief <lease>\n{cli.USAGE['run brief'][1]}\n" in out and "argus bug" not in out
    assert not (ws / ".argus" / "daemon.log").exists()


def test_only_run_plan_help_includes_research_example() -> None:
    help_text = cli.usage("run plan")
    example = json.loads(help_text[help_text.index("\n[\n") : help_text.index("\n]\n") + 2])
    assert example[0]["sources"] == [["web", "routes.ts", 12]]
    assert all("one-based line" not in cli.usage(op) for op in (None, "run", "run status"))


def test_an_incomplete_command_points_at_its_groups_help(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for argv, said in ((["bug"], "unknown command: bug"), (["bug", "frob", "--help"], "unknown command: bug frob")):
        assert cli.main(argv) == 2
        assert capsys.readouterr().err == f"argus: {said}\nnext: argus bug --help\n"
    assert cli.main(["nope", "--help"]) == 2
    assert capsys.readouterr().err == "argus: unknown command: nope --help\nnext: argus help\n"


def test_op_help_works_outside_a_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], runtime: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["run", "close", "--abort", "--help"]) == 0
    assert capsys.readouterr().out.startswith("usage: argus run abort ")


def test_op_help_loads_no_handler_module(ws: Path) -> None:
    code = (
        "import sys; from argus.surface import cli; rc = cli.main(['map', 'sync', '--help']); print(rc, *sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ws).stdout
    rc, *imported = out.splitlines()[-1].split()
    assert rc == "0"
    assert {m for m in imported if m.startswith("argus")} == {"argus", "argus.surface", "argus.surface.cli"}
    assert not {m for m in imported if m.split(".")[0] in {"asyncio", "playwright"}}


@pytest.mark.parametrize("where", ["socket", "connect"])
def test_a_sandbox_that_blocks_the_socket_is_one_line_and_a_next_step(
    ws: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """Claude Code's Bash sandbox refuses the daemon's socket: a traceback said nothing of that, and a restart,
    which the next step once named, changes nothing."""
    monkeypatch.setenv("HOME", str(ws.parent))

    class _Refused:
        def __init__(self, *_: object) -> None:
            if where == "socket":
                raise PermissionError(1, "Operation not permitted")

        def __enter__(self) -> "_Refused":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def connect(self, _: str) -> None:
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr("argus.surface.cli.socket.socket", _Refused)
    assert cli.main(["run", "status"]) == 3
    err = capsys.readouterr().err
    assert err.startswith("argus: Claude Code's Bash sandbox blocks the daemon's socket: no sandbox.excludedCommands")
    assert err.count("\n") == 2 and "\nnext: " in err and "restart" not in err and "Traceback" not in err


def _settings_files(ws: Path, docs: tuple[object, object, object]) -> None:
    """Write Claude Code's local, shared and user settings files (None: no file; a str: its text as it is)."""
    paths = [ws / cli._SETTINGS[0], ws / cli._SETTINGS[1], ws.parent / cli._SETTINGS[1]]
    for path, doc in zip(paths, docs, strict=True):
        path.unlink(missing_ok=True)
        if doc is not None:
            path.parent.mkdir(exist_ok=True)
            path.write_text(doc if isinstance(doc, str) else json.dumps({"sandbox": doc}), encoding="utf-8")


@pytest.mark.parametrize(
    ("docs", "state"),
    [
        ((None, None, None), (False, False)),
        (({"enabled": True}, None, None), (True, False)),
        (({"enabled": False}, None, {"enabled": True}), (False, False)),  # the local file outranks the user's
        ((None, {"enabled": True}, {"enabled": False}), (True, False)),
        (({"enabled": True}, None, {"excludedCommands": ["argus", "argus *"]}), (True, True)),  # the lists are one
        (({"excludedCommands": ["argus"]}, None, {"enabled": True}), (True, False)),  # bare `argus` takes no arguments
        (("{ not json", {"excludedCommands": 5}, "[]"), (False, False)),
    ],
)
def test_the_sandbox_state_is_read_from_the_three_settings_files_by_rank(
    ws: Path, monkeypatch: pytest.MonkeyPatch, docs: tuple[object, object, object], state: tuple[bool, bool]
) -> None:
    monkeypatch.setenv("HOME", str(ws.parent))
    _settings_files(ws, docs)
    assert cli.sandbox_state(str(ws)) == state


@pytest.mark.parametrize(
    ("excluded", "why", "step"),
    [
        (False, "no sandbox.excludedCommands entry lets argus out", "`! argus admin setup --write-settings`"),
        (True, "this Bash call still ran sandboxed", "run argus alone in the Bash call"),
    ],
)
def test_a_blocked_socket_names_the_missing_exclusion_or_the_call_shape(
    ws: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], excluded: bool, why: str, step: str
) -> None:
    def refuse(*_: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setenv("HOME", str(ws.parent))
    monkeypatch.setattr("argus.surface.cli.socket.socket", refuse)
    _settings_files(ws, ({"enabled": True, "excludedCommands": ["argus *"] * excluded}, None, None))
    assert cli.main(["admin", "setup", "--write-settings"]) == 3, "even an op that needs no daemon is stopped"
    reason, next_step = capsys.readouterr().err.splitlines()
    assert reason.startswith("argus: Claude Code's Bash sandbox blocks the daemon's socket: ") and why in reason
    assert next_step.startswith("next: ") and step in next_step


@pytest.mark.parametrize("via_daemon", [False, True])
def test_a_file_argument_reaches_the_handler_as_standard_input(
    ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], via_daemon: bool
) -> None:
    """No call needs a pipe: '@<path>' names a file, and an inline value is the body itself."""
    (tmp_path / "results.json").write_bytes(b'[{"data": []}]')
    flag = [] if via_daemon else ["--no-daemon"]
    with running(ws) as (d, _):
        d.version = cli.version()
        assert cli.main(["test", "body", "--results", f"@{tmp_path / 'results.json'}", *flag]) == 0
        assert cli.main(["test", "body", "--results", "null", *flag]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [f"-  {b'[{"data": []}]'.hex()}", f"-  {b'null'.hex()}"]


def test_the_client_refuses_a_file_inside_the_vault_and_prints_none_of_it(
    ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (ws / ".argus" / "vault").mkdir()
    (ws / ".argus" / "vault" / "admin.bin").write_bytes(b"SECRET-COOKIE")
    (tmp_path / "data" / "argus").mkdir(parents=True)
    (tmp_path / "data" / "argus" / "vault.key").write_bytes(b"SECRET-KEY")
    for path in (ws / ".argus" / "vault" / "admin.bin", tmp_path / "data" / "argus" / "vault.key"):
        assert cli.main(["test", "body", "--no-daemon", "--results", f"@{path}"]) == 2
        err = capsys.readouterr().err
        assert "argus reads no file of its own folders" in err and "SECRET" not in err


def test_the_client_refuses_a_symlink_to_a_secret(ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (ws / ".argus" / "guard_policy.json").write_text("{}")
    (tmp_path / "innocent.json").symlink_to(ws / ".argus" / "guard_policy.json")
    assert cli.main(["test", "body", "--no-daemon", "--results", f"@{tmp_path / 'innocent.json'}"]) == 2
    assert "argus reads no file of its own folders" in capsys.readouterr().err


def test_a_missing_file_or_two_bodies_are_refused(ws: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["test", "body", "--no-daemon", "--results", f"@{tmp_path / 'none.json'}"]) == 2
    assert "No such file" in capsys.readouterr().err
    assert cli.bodies("bug attach-logs", ["bug_1", "[]"], str(ws)) == (["bug_1", "-"], b"[]")
    with pytest.raises(ValueError, match="one body per call"):
        cli.bodies("bug attach-logs", ["bug_1", "[]", "{}"], str(ws))


def test_a_body_flag_takes_its_value_after_an_equals_sign_too(ws: Path, tmp_path: Path) -> None:
    """`--paste=@file` is the same call as `--paste @file`: the handlers read both forms of an option."""
    (tmp_path / "ticket.txt").write_bytes(b"AC1: shows the count")
    for flag in ("--paste", "--results", "--resolve", "--grafana"):
        named = cli.bodies("plan hydrate", ["run_1", f"{flag}=@{tmp_path / 'ticket.txt'}"], str(ws))
        assert named == (["run_1", flag, "-"], b"AC1: shows the count")
    assert cli.bodies("plan hydrate", ["run_1", "--paste=a=b"], str(ws)) == (["run_1", "--paste", "-"], b"a=b")
    assert cli.bodies("plan hydrate", ["run_1", "--paste=-"], str(ws)) == (["run_1", "--paste", "-"], None)  # stdin
    assert cli.bodies("plan hydrate", ["run_1", "--pastel=@x"], str(ws)) == (["run_1", "--pastel=@x"], None)
    with pytest.raises(ValueError, match="No such file"):
        cli.bodies("plan hydrate", [f"--paste=@{tmp_path / 'none.txt'}"], str(ws))


def test_an_at_sign_outside_a_body_is_not_read_as_a_file(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A waiver reason or other word that starts with '@' is left as it is."""
    assert cli.main(["test", "body", "--no-daemon", "@team agreed"]) == 0
    assert capsys.readouterr().out == "None @team agreed no stdin\n"


def test_large_binary_input_fits_one_daemon_request(ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = bytes(range(256)) * 32768
    source = tmp_path / "body"
    source.write_bytes(body)
    requests: list[bytes] = []

    def capture(path: str, request: bytes, tries: int = 1) -> tuple[str, str, int]:
        requests.append(request)
        return "ok", "", 0

    monkeypatch.setattr(cli, "ask", capture)
    assert cli.main(["test", "body", "--results", f"@{source}"]) == 0
    [request] = requests
    assert len(request) < 16 << 20
    assert binascii.a2b_base64(json.loads(request)["stdin"]) == body
