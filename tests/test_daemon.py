"""argusd (spec section 12.1): who may talk to it, its frames, one daemon per workspace, reload on a new code
version, idle exit and SIGTERM. Handlers for the tests live here and are put in cli.OPS with monkeypatch."""

import asyncio
import binascii
import json
import os
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from argus.store import db
from argus.surface import cli, daemon
from argus.surface.context import Args, BrowserLifecycle, Ctx, Reply

V = "test-version"
GATE = threading.Event()


def slow(ctx: Ctx, args: Args) -> str:
    """Blocks until the test opens GATE, so a request stays in flight."""
    assert GATE.wait(10)
    return "slow done\n"


def nap(ctx: Ctx, args: Args) -> str:
    time.sleep(0.1)
    return " ".join(args.finish()) + "\n"


async def anap(ctx: Ctx, args: Args) -> str:
    await asyncio.sleep(0.1)
    return "async " + " ".join(args.finish()) + "\n"


def stdin_len(ctx: Ctx, args: Args) -> Reply:
    args.finish(1, 1)
    return Reply(out=args.stdin().hex())


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A short XDG_RUNTIME_DIR: a Unix socket path must fit in 108 bytes."""
    path = Path(tempfile.mkdtemp(prefix="ar-"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(path))
    yield path
    shutil.rmtree(path)


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: Path) -> Path:
    (tmp_path / "ws" / ".argus").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    for name, fn in (("slow", "slow"), ("nap", "nap"), ("anap", "anap"), ("stdin", "stdin_len")):
        monkeypatch.setitem(cli.OPS, f"test {name}", (f"test_daemon:{fn}", cli.READS_STDIN))
    GATE.clear()
    assert len(cli.socket_path(str(tmp_path / "ws")).encode()) < 108
    return tmp_path / "ws"


def frame(payload: dict[str, object] | bytes) -> bytes:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return struct.pack(">I", len(body)) + body


def ask(path: str, data: bytes) -> dict[str, object] | None:
    """Send raw bytes, read one reply frame; None when the daemon closes without a reply."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(15)
        s.connect(path)
        f = s.makefile("rb")
        try:
            s.sendall(data)
            head = f.read(4)
        except (BrokenPipeError, ConnectionResetError):  # closed before our request was sent, or with it unread
            return None
        if not head:
            return None
        reply: dict[str, object] = json.loads(f.read(struct.unpack(">I", head)[0]))
        return reply


def request(op: str, *argv: str, v: str = V, stdin: str | None = None) -> bytes:
    return frame({"v": v, "op": op, "argv": list(argv), "cwd": "/", "stdin": stdin})


def wait_for(cond: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def listening(path: str) -> bool:
    with socket.socket(socket.AF_UNIX) as s:
        try:
            s.connect(path)
        except OSError:
            return False
        return True


def recorded(ctx: Ctx, args: Args) -> Reply:
    args.finish(0, 0)
    return Reply(out="recorded\n", meta={"lease": "L1", "run": "R1", "ac_macros": {f"ac:DEMO-7:AC-{1}": None}})


class FakeRuntime:
    """BrowserLifecycle test double attached directly to ctx.browser."""

    def __init__(self, *, broken: bool = False) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.lock = asyncio.Lock()
        self.warming = False  # a profile kept warm keeps the daemon up
        self.broken = broken
        self.stopped = asyncio.Event()  # bound to the daemon's loop on first use
        self.closed = False

    def record_lock(self, lease_id: str) -> asyncio.Lock:
        return self.lock

    async def recheck(self, lease_id: str) -> None:
        assert self.lock.locked()
        self.calls.append(("recheck", lease_id))
        if self.broken:
            raise ValueError("browser evidence changed")

    def reached(self, lease_id: str, *, require_complete: bool = False) -> tuple[int | None, str] | None:
        return None

    async def finish(self, lease_id: str, ac_macros: dict[str, str | None], *, source_run: str) -> None:
        self.calls.append(("finish", lease_id, list(ac_macros), source_run))
        if self.broken:
            raise RuntimeError("the browser is gone")

    async def drop_dead(self, now: int) -> list[str]:
        self.calls.append(("drop_dead",))
        if self.broken:
            raise RuntimeError("the browser is gone")
        return []

    async def keep_warm(self, now: float | None = None) -> None:
        self.calls.append(("keep_warm",))
        if self.broken:
            raise RuntimeError("the browser is gone")

    def warm(self, now: float | None = None) -> bool:
        return self.warming

    async def stop_sessions(self) -> None:
        self.calls.append(("stop_sessions",))
        self.stopped.set()

    async def close(self) -> None:
        self.calls.append(("shutdown",))
        self.closed = True


async def hung_command(ctx: Ctx, args: Args) -> str:
    """A browser command that never ends on its own: it ends when the runtime's sessions are stopped."""
    assert isinstance(ctx.browser, FakeRuntime)
    await ctx.browser.stopped.wait()
    return "ended by the stop\n"


BROWSER = cli.OPS["browser goto"][0].partition(":")[0]


@contextmanager
def running(
    ws: Path,
    *,
    expected_uid: int | None = None,
    idle_s: float = 900.0,
    browser: BrowserLifecycle | None = None,
) -> Iterator[tuple[daemon.Daemon, list[int]]]:
    """A daemon serving in a thread of this process, so monkeypatched OPS reach it."""
    d = daemon.Daemon(ws, version=V, expected_uid=expected_uid, idle_s=idle_s)
    d.ctx.browser = browser
    result: list[int] = []
    t = threading.Thread(target=lambda: result.append(asyncio.run(d.serve())), daemon=True)
    t.start()
    wait_for(lambda: listening(d.path) or not t.is_alive())
    try:
        yield d, result
    finally:
        if t.is_alive() and listening(d.path):
            ask(d.path, request("admin daemon-stop"))
        t.join(10)
        assert not t.is_alive()


def test_peer_uid_reads_so_peercred() -> None:
    a, b = socket.socketpair(socket.AF_UNIX)
    with a, b:
        assert daemon.peer_uid(a) == daemon.peer_uid(b) == os.getuid()


def test_the_socket_and_its_folder_are_private(ws: Path, runtime: Path) -> None:
    with running(ws) as (d, _):
        assert d.path == cli.socket_path(str(ws))
        assert Path(d.path).parent == runtime / "argus"
        assert os.stat(d.path).st_mode & 0o777 == 0o600
        assert os.stat(runtime / "argus").st_mode & 0o777 == 0o700
        assert ask(d.path, request("test nap", "hi")) == {"ok": True, "out": "hi\n", "err": "", "exit": 0}


def test_a_peer_with_another_uid_gets_no_reply(ws: Path) -> None:
    with running(ws, expected_uid=os.getuid() + 1, idle_s=0.5) as (d, result):
        assert ask(d.path, request("test nap", "hi")) is None
        assert ask(d.path, request("admin daemon-stop")) is None  # refused too; it stops when idle
        assert listening(d.path)
    assert result == [0]


def test_twenty_clients_are_served_concurrently(ws: Path) -> None:
    with running(ws) as (d, _), ThreadPoolExecutor(20) as pool:
        start = time.monotonic()
        ops = [("test nap", "test anap")[i % 2] for i in range(20)]
        replies = list(pool.map(lambda i: ask(d.path, request(ops[i], str(i))), range(20)))
        elapsed = time.monotonic() - start
    want = [f"{'async ' if i % 2 else ''}{i}\n" for i in range(20)]
    assert [r and r["out"] for r in replies] == want
    assert elapsed < 20 * 0.1  # slower than this only when served one at a time


def test_each_reply_books_its_tokens_except_ping(ws: Path) -> None:
    db.connect(ws / ".argus" / "argus.db").close()
    with running(ws) as (d, _):
        for op in ("test nap", "test anap", "ping"):  # a worker-thread op, an event-loop op, and an unbooked op
            assert ask(d.path, request(op, "two"))
    with closing(sqlite3.connect(ws / ".argus" / "argus.db")) as conn:
        rows = conn.execute("SELECT est_tokens FROM token_ledger WHERE kind = 'cli_output'").fetchall()
    assert len(rows) == 2 and all(n > 0 for (n,) in rows)


def test_stdin_bytes_survive_the_frame(ws: Path) -> None:
    raw = bytes(range(256))
    with running(ws) as (d, _):
        reply = ask(d.path, request("test stdin", "-", stdin=binascii.b2a_base64(raw, newline=False).decode()))
    assert reply and reply["out"] == raw.hex() + "\n"


def test_relative_paths_are_the_clients_not_the_daemons(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A daemon started from ws/sub serves a client in ws: `ci triage report.txt` names ws/report.txt."""
    (ws / "sub").mkdir()
    (ws / "report.txt").write_text("no failures here\n")
    monkeypatch.chdir(ws / "sub")
    with running(ws) as (d, _):
        read = ask(d.path, frame({"v": V, "op": "ci triage", "argv": ["report.txt"], "cwd": str(ws)}))
    assert read and read["ok"] and "no CI report" not in str(read["err"]), read


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (struct.pack(">I", 16 * 1024 * 1024 + 1), "over the 16 MiB limit"),
        (frame(b"{not json"), "malformed request"),
        (frame({"op": "ping"}), "malformed request"),
        (frame({"v": V, "op": "ping", "argv": "x", "cwd": "/"}), "malformed request"),
        (request("no such op"), "unknown command"),
    ],
)
def test_bad_frames_get_an_error_reply(ws: Path, data: bytes, why: str) -> None:
    with running(ws) as (d, _):
        reply = ask(d.path, data)
        assert reply is not None
        assert reply["exit"] == 1
        assert why in str(reply["err"])
        assert ask(d.path, request("test nap", "still")) == {"ok": True, "out": "still\n", "err": "", "exit": 0}


def test_a_stale_socket_is_replaced(ws: Path, runtime: Path) -> None:
    path = cli.socket_path(str(ws))
    (runtime / "argus").mkdir(mode=0o700)
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(path)  # a socket file nobody listens on, as a killed daemon leaves
    assert not listening(path)
    with running(ws) as (d, _):
        assert ask(d.path, request("test nap", "x")) == {"ok": True, "out": "x\n", "err": "", "exit": 0}
    assert not os.path.exists(path)


def test_two_daemons_racing_leave_one_serving(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daemon, "LOCK_WAIT_S", 0.3)
    daemons = [daemon.Daemon(ws, version=V) for _ in range(2)]
    results: dict[int, int] = {}
    start = threading.Barrier(2)

    def serve(i: int) -> None:
        start.wait()
        results[i] = asyncio.run(daemons[i].serve())

    threads = [threading.Thread(target=serve, args=(i,), daemon=True) for i in range(2)]
    for t in threads:
        t.start()
    wait_for(lambda: len(results) == 1)  # the one without the lock gives up, and leaves the socket alone
    winner = daemons[1 - next(iter(results))]
    assert list(results.values()) == [0]
    assert ask(winner.path, request("test nap", "one")) == {"ok": True, "out": "one\n", "err": "", "exit": 0}
    assert ask(winner.path, request("admin daemon-stop")) == {
        "ok": True,
        "out": "argus daemon stopping\n",
        "err": "",
        "exit": 0,
    }
    for t in threads:
        t.join(10)
    assert results == {0: 0, 1: 0}
    assert not os.path.exists(winner.path)


def test_a_folder_with_the_wrong_mode_is_refused(ws: Path, runtime: Path) -> None:
    (runtime / "argus").mkdir(mode=0o755)
    os.chmod(runtime / "argus", 0o755)  # noqa: S103 (the mode under test)
    with pytest.raises(PermissionError, match="0700"):
        asyncio.run(daemon.Daemon(ws, version=V).serve())
    assert daemon.main([str(ws)]) == 1
    assert list((runtime / "argus").iterdir()) == []


def test_it_exits_when_idle(ws: Path) -> None:
    with running(ws, idle_s=0.3) as (d, result):
        assert ask(d.path, request("test nap", "x"))
        wait_for(lambda: bool(result), timeout=5)
    assert result == [0]
    assert not os.path.exists(d.path)


def test_a_stop_drains_an_old_version_without_restarting(
    ws: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-process daemon is 'old'. The client's request gets 75; the old daemon stops accepting, finishes the
    request in flight and exits. A stop should leave it down."""
    monkeypatch.chdir(ws)
    monkeypatch.setattr(os, "posix_spawn", lambda *a, **kw: pytest.fail("stop must not launch a new daemon"))
    in_flight: list[dict[str, object] | None] = []
    with running(ws) as (old, result):
        t = threading.Thread(target=lambda: in_flight.append(ask(old.path, request("test slow"))))
        t.start()
        wait_for(lambda: old.busy > 0)
        threading.Timer(0.3, GATE.set).start()
        assert cli.main(["admin", "daemon-stop"]) == 0
        t.join(10)
    assert result == [0]
    assert in_flight == [{"ok": True, "out": "slow done\n", "err": "", "exit": 0}]
    assert capsys.readouterr().out == "argus daemon stopping\n"
    wait_for(lambda: not os.path.exists(old.path))


def test_sigterm_stops_it_gracefully(ws: Path) -> None:
    proc = subprocess.Popen([sys.executable, "-m", "argus.surface.daemon", str(ws)])
    path = cli.socket_path(str(ws))
    wait_for(lambda: listening(path))
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(10) == 0
    assert not os.path.exists(path)
    assert (ws / ".argus" / "argus.db").exists()  # the new daemon migrated the store


def test_a_recorded_lease_harvests_and_drops_its_session_and_the_hub_closes_on_exit(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = FakeRuntime()
    monkeypatch.setitem(cli.OPS, "test record", ("test_daemon:recorded", 0))
    with running(ws, idle_s=0.4, browser=rt) as (d, _):  # the watchdog ticks every idle_s / 4
        reply = ask(d.path, request("test record"))
        assert reply and reply["out"] == "recorded\n"
        assert ("finish", "L1", [f"ac:DEMO-7:AC-{1}"], "R1") in rt.calls
        wait_for(lambda: ("drop_dead",) in rt.calls)
    assert rt.closed and d.ctx.browser is None  # on the way out, after the drain


def test_a_stop_closes_the_browser_sessions_before_it_waits_for_requests_in_flight(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = FakeRuntime()
    monkeypatch.setitem(cli.OPS, "test hang", ("test_daemon:hung_command", 0))
    in_flight: list[dict[str, object] | None] = []
    with running(ws, browser=rt) as (d, result):
        t = threading.Thread(target=lambda: in_flight.append(ask(d.path, request("test hang"))))
        t.start()
        wait_for(lambda: d.busy > 0)
        assert ask(d.path, request("admin daemon-stop"))
        t.join(10)
    assert result == [0] and in_flight == [{"ok": True, "out": "ended by the stop\n", "err": "", "exit": 0}]
    chores = [c for c in rt.calls if c not in (("drop_dead",), ("keep_warm",))]
    assert chores == [("stop_sessions",), ("shutdown",)] and rt.closed


def test_it_stays_up_while_a_profile_is_kept_warm_then_exits_when_idle(ws: Path) -> None:
    rt = FakeRuntime()
    rt.warming = True
    with running(ws, idle_s=0.2, browser=rt) as (d, result):  # the watchdog ticks every idle_s / 4
        wait_for(lambda: rt.calls.count(("keep_warm",)) >= 6)  # well past idle_s: still serving
        assert not result and listening(d.path)
        rt.warming = False  # the profile cooled down
        wait_for(lambda: bool(result), timeout=5)
    assert result == [0] and rt.closed


def test_a_daemon_without_a_browser_op_never_loads_the_browser(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, BROWSER, raising=False)
    monkeypatch.setitem(cli.OPS, "test record", ("test_daemon:recorded", 0))
    with running(ws, idle_s=0.2) as (d, _):
        assert ask(d.path, request("test record"))
        time.sleep(0.1)  # a watchdog tick or two
        assert d.ctx.browser is None
    assert BROWSER not in sys.modules


def test_a_failing_hub_chore_neither_loses_the_reply_nor_stops_the_daemon(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = FakeRuntime(broken=True)
    monkeypatch.setitem(cli.OPS, "test record", ("test_daemon:recorded", 0))
    with running(ws, idle_s=0.4, browser=rt) as (d, result):
        wait_for(lambda: rt.calls.count(("drop_dead",)) >= 2)  # the watchdog went on after a failed reap
        reply = ask(d.path, request("test record"))
        assert reply and reply["out"] == "recorded\n" and listening(d.path)
    assert result == [0]


def test_a_chore_failure_goes_to_the_log_masked(capsys: pytest.CaptureFixture[str]) -> None:
    async def chore() -> None:
        raise RuntimeError("the app said Authorization: Bearer abc.def.ghi")

    asyncio.run(daemon._tend("finish lease L1", chore()))
    err = capsys.readouterr().err
    assert "argusd: finish lease L1: RuntimeError" in err and "abc.def" not in err


def test_a_stop_skips_the_watchdogs_browser_chores(ws: Path) -> None:
    rt = FakeRuntime()
    with running(ws, browser=rt) as (d, result):  # the first watchdog tick is 30 s away
        assert ask(d.path, request("admin daemon-stop"))
        wait_for(lambda: bool(result))
    assert rt.calls == [("stop_sessions",), ("shutdown",)]


def test_a_store_it_cannot_open_leaves_ping_and_stop_and_refuses_the_rest(
    ws: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def older(path: Path, **kw: object) -> sqlite3.Connection:
        raise db.SchemaError("argus.db holds a table from an older argus: repos")

    monkeypatch.setattr(db, "connect", older)
    with running(ws) as (d, result):
        assert ask(d.path, request("ping")) == {"ok": True, "out": "pong\n", "err": "", "exit": 0}
        reply = ask(d.path, request("test nap", "x"))
        assert reply and reply["exit"] == 3 and "older argus" in str(reply["err"]) and "next: " in str(reply["err"])
        stopped = ask(d.path, request("admin daemon-stop"))
        assert stopped and stopped["out"] == "argus daemon stopping\n" and stopped["exit"] == 0
        wait_for(lambda: bool(result))
    assert result == [0] and "older argus" in capsys.readouterr().err


def test_old_wire_format_requests_reload_before_decoding_input(ws: Path) -> None:
    with running(ws) as (d, _):
        reply = ask(d.path, request("test stdin", "-", v="old", stdin="plain text"))
        assert reply and reply["exit"] == 75


def test_record_page_rechecks_under_lock(ws: Path) -> None:
    rt = FakeRuntime()
    with running(ws, browser=rt) as (d, _):
        for flag in ("--verified", "--failed", "--no-match"):
            rt.broken = True
            reply = ask(d.path, request("run record-page", "--lease", "L", "--done", flag, "1"))
            assert reply and "browser evidence changed" in str(reply["err"])
            assert not rt.lock.locked()
        rt.broken = False
        reply = ask(d.path, request("run record-page", "--lease", "L", "--done", "--verified", "1"))
        assert reply and "--checked" in str(reply["err"])
        reply = ask(d.path, request("run record-page", "L", "--release"))
        assert reply and not reply["ok"]
        assert rt.calls.count(("recheck", "L")) == 4
