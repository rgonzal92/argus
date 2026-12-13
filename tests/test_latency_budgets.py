"""Wall-clock latency ceilings (spec 12.4), each the best of 3 batches of 20 calls, as a person or Claude Code would
meet them: a hook through `sh hooks/gate.sh` (as hooks.json runs it) in a project with and without .argus/; the
installed `argus` script asking a running daemon for `ping`; `argus --no-daemon ping`; in process, the daemon
decoding one ping request and dispatching it to its handler; the median of 5 warm replays of a 3-step navigation
macro in the synthetic twin; and, in process, the best of 100 bug searches.

The ceilings are the spec's and are never raised here, but one: the macro's 400 ms was set on a static-HTML twin;
on Atlas Ops (a React shell with module iframes) its start-up alone takes ~200 ms, so it is re-baselined to 600 ms.
Every number measured is printed and written to argus-latency.txt in the session's pytest temp folder (one line per
path; the path is printed too), so a run shows what it measured, also when it passes."""

import asyncio
import json
import os
import shutil
import sqlite3
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import test_guard
import test_macros
import test_store
from argus.core.models import BugObservation
from argus.integrations.browser_pool import Lease
from argus.integrations.macros import replay
from argus.store import bugs, db
from argus.surface import cli, context
from argus.surface.daemon import Daemon
from conftest import ROOT
from synthetic_twin.app.server import Twin
from twin_browser import BROWSER, TwinStore

pytestmark = pytest.mark.skipif(
    "PYTEST_XDIST_WORKER" in os.environ, reason="Run timing checks serially with scripts/test.sh"
)


BATCHES, CALLS = 3, 20
ws = test_guard.ws  # a workspace with .argus/guard_policy.json and its own runtime folder (a fixture)
CLI = Path(sys.executable).parent / "argus"  # the installed thin client script


def best_ms(call: Callable[[], object]) -> float:
    """The mean of one call in the fastest of BATCHES batches of CALLS calls, in milliseconds."""
    call()  # warm the caches a first call fills
    means = []
    for _ in range(BATCHES):
        t0 = time.perf_counter()
        for _ in range(CALLS):
            call()
        means.append((time.perf_counter() - t0) * 1000 / CALLS)
    return min(means)


Report = Callable[[str, float, float], float]


@pytest.fixture
def report(tmp_path_factory: pytest.TempPathFactory) -> Report:
    """Print a measurement and add it to the session's report file (shared by xdist workers); returns the ms."""
    base = tmp_path_factory.getbasetemp()
    path = (base.parent if base.name.startswith("popen-gw") else base) / "argus-latency.txt"

    def write(what: str, ms: float, ceiling: float) -> float:
        line = f"{what}: {ms:.2f} ms (ceiling {ceiling:g} ms)"
        print(f"\nlatency {line} -> {path}")
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        return ms

    return write


def run(argv: list[str], *, cwd: Path, env: dict[str, str], stdin: str = "") -> Callable[[], None]:
    def call() -> None:
        done = subprocess.run(argv, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr

    return call


EVENT = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "argus run status"}}


def test_gate_and_guard_in_an_argus_project(ws: test_guard.Ws, report: Report) -> None:
    env = {k: v for k, v in ws.env.items() if k != "ARGUS_WS"}  # gate.sh finds the workspace itself
    event = json.dumps({**EVENT, "cwd": str(ws.root)})
    ms = best_ms(run(["sh", str(ROOT / "hooks" / "gate.sh")], cwd=ws.root, env=env, stdin=event))
    assert report("hook, argus project (gate.sh -> guard.py)", ms, 30) <= 30


def test_gate_outside_an_argus_project(tmp_path: Path, report: Report) -> None:
    assert not any((d / ".argus").exists() for d in (tmp_path, *tmp_path.parents))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}  # no CLAUDE_PROJECT_DIR
    event = json.dumps({**EVENT, "cwd": str(tmp_path)})
    ms = best_ms(run(["sh", str(ROOT / "hooks" / "gate.sh")], cwd=tmp_path, env=env, stdin=event))
    assert report("hook, project without argus (gate.sh)", ms, 5) <= 5


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, dict[str, str]]]:
    """A workspace with a daemon running, started by the client as a person's first command starts it."""
    runtime = Path(tempfile.mkdtemp(prefix="ar-"))  # short: a socket path must fit in 108 bytes
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))  # for cli.socket_path here
    (tmp_path / "ws" / ".argus").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if k != "ARGUS_NO_DAEMON"}
    env |= {"XDG_RUNTIME_DIR": str(runtime), "XDG_DATA_HOME": str(tmp_path / "data")}
    run([str(CLI), "ping"], cwd=tmp_path / "ws", env=env)()
    assert os.path.exists(cli.socket_path(str(tmp_path / "ws")))
    try:
        yield tmp_path / "ws", env
    finally:
        run([str(CLI), "admin", "daemon-stop"], cwd=tmp_path / "ws", env=env)()
        deadline = time.monotonic() + 10
        while os.path.exists(cli.socket_path(str(tmp_path / "ws"))) and time.monotonic() < deadline:
            time.sleep(0.02)
        shutil.rmtree(runtime, ignore_errors=True)


def test_thin_client_to_a_running_daemon(served: tuple[Path, dict[str, str]], report: Report) -> None:
    root, env = served
    ms = best_ms(run([str(CLI), "ping"], cwd=root, env=env))
    assert report("thin CLI round trip (argus ping, daemon running)", ms, 40) <= 40


def test_no_daemon_store_command(served: tuple[Path, dict[str, str]], report: Report) -> None:
    root, env = served
    ms = best_ms(run([str(CLI), "--no-daemon", "ping"], cwd=root, env=env))
    assert report("--no-daemon store command (argus --no-daemon ping)", ms, 120) <= 120


def test_daemon_decode_and_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: Report) -> None:
    """One ping request through Daemon._answer: frame read, msgspec decode, version check, resolve, the handler in
    a worker thread, the reply. The socket and the client are not in it."""
    (tmp_path / ".argus").mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    d = Daemon(tmp_path, version="v")
    body = json.dumps({"v": "v", "op": "ping", "argv": [], "cwd": str(tmp_path), "stdin": None}).encode()
    frame = struct.pack(">I", len(body)) + body

    async def measure() -> float:
        async def once() -> None:
            reader = asyncio.StreamReader()
            reader.feed_data(frame)
            reader.feed_eof()
            reply = await d._answer(reader)
            assert (reply.out, reply.exit) == ("pong\n", context.EXIT_OK)

        await once()
        means = []
        for _ in range(BATCHES):
            t0 = time.perf_counter()
            for _ in range(CALLS):
                await once()
            means.append((time.perf_counter() - t0) * 1000 / CALLS)
        return min(means)

    ms = asyncio.run(measure())
    d.ctx.close()
    assert report("daemon: decode and dispatch one request", ms, 2) <= 2


@BROWSER
async def test_warm_three_step_macro_replay(admin: Lease, twin: Twin, twin_store: TwinStore, report: Report) -> None:
    """Roadmap: verified macros replay in under 400 ms; 600 ms on Atlas Ops (module docstring). Measured here, not
    beside the other macro tests: under a full parallel run on a slower laptop the median reached 758 ms, with no
    change in the replay (250 ms on its own at 166752e)."""
    macro = await test_macros._settings_macro(twin_store, "settings tabs timed")
    base = twin.origin("app")
    assert (await replay(twin_store.conn, admin, macro, base_url=base, build="a")).ok  # warm
    timings = []
    for _ in range(5):
        t = time.perf_counter()
        r = await replay(twin_store.conn, admin, macro, base_url=base, build="a")
        timings.append((time.perf_counter() - t) * 1000)
        assert r.ok, r
    assert report("warm 3-step macro replay (median of 5)", statistics.median(timings), 600) < 600


def test_bug_search(conn: sqlite3.Connection, report: Report) -> None:
    """Spec budget: the three search tiers in 1.5 ms, in process, the best of 100 searches over 300 bugs. Measured
    here, not beside the store tests: under a full parallel run a slower laptop's best of 100 was 1.65-1.90 ms."""
    with db.write(conn):
        for i in range(300):
            o = test_store.OBS[i % 3]
            obs = BugObservation(
                route_pattern=f"/p{i}",
                title=f"{o.title} {i}",
                symptom=o.symptom,
                severity=o.severity,
                top_frame=f"at f{i} (/x.js:1:1)",
            )
            bugs.insert_bug(conn, obs)
    bugs.search(conn, "badge shows NaN")  # warm
    runs = []
    tracer = sys.gettrace()  # CI runs under --cov: its tracer, not the search, dominates a sub-millisecond call
    sys.settrace(None)
    try:
        for _ in range(100):
            t = time.perf_counter()
            bugs.search(conn, "the overdue badge displays NaN", fingerprint="0" * 64)
            runs.append(time.perf_counter() - t)
    finally:
        sys.settrace(tracer)
    assert report("bug search, three tiers (best of 100, in process)", min(runs) * 1000, 1.5) < 1.5
