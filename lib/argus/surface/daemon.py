"""argusd (spec section 12.1): one asyncio Unix-socket server per workspace that runs the OPS handlers for the thin
client. Peers must be this user; a client on another code version makes it drain and exit; it stops when idle."""

import asyncio
import binascii
import fcntl
import inspect
import os
import signal
import socket
import sqlite3
import struct
import sys
import threading
import time
from collections.abc import Awaitable
from contextlib import suppress
from pathlib import Path
from typing import cast

import msgspec

from argus.core.enums import TokenKind
from argus.core.sanitize import est_tokens, mask
from argus.store import events, fixtures
from argus.store.db import now_ms
from argus.store.write_queue import awrite
from argus.surface import cli, context
from argus.surface.context import Args, Ctx, Reply

MAX_FRAME = 16 * 1024 * 1024
READ_S = 10.0  # a peer that sends no whole request in this long is dropped
LOCK_WAIT_S = 5.0  # a daemon started for a reload waits this long for the old one to drain


class Request(msgspec.Struct, frozen=True):
    v: str
    op: str
    argv: list[str]
    cwd: str
    stdin: str | None = None  # Base64-encoded bytes


def peer_uid(sock: socket.socket) -> int:
    """The uid of the process at the other end of a Unix socket (SO_PEERCRED: pid, uid, gid)."""
    return int(struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1])


def admin_daemon_stop(ctx: Ctx, args: Args) -> Reply:
    """`argus admin daemon-stop`: the daemon finishes the requests in flight, then exits."""
    args.finish(0, 0)
    return Reply(out="argus daemon stopping\n", meta={"stop": True})


def _refused(reason: str) -> Reply:
    return context.reply_for(context.Failure(reason))


async def _tend(chore: str, call: Awaitable[object]) -> None:
    """A browser-hub chore. Its failure goes, masked, to .argus/daemon.log, never into a reply or the daemon."""
    try:
        await call
    except Exception as e:
        print(mask(f"argusd: {chore}: {type(e).__name__}"), file=sys.stderr)


class Daemon:
    def __init__(self, ws: Path, *, expected_uid: int | None = None, version: str | None = None, idle_s: float = 900):
        self.ctx, self.path, self.idle_s = Ctx(ws), cli.socket_path(str(ws)), idle_s
        self.expected_uid = os.getuid() if expected_uid is None else expected_uid
        self.version = cli.version() if version is None else version
        self.busy, self.last = 0, time.monotonic()
        self._stopping = asyncio.Event()
        self._server: asyncio.Server | None = None
        self._down: context.Unavailable | None = None  # a store it cannot open: why, and the way out

    def stop(self) -> None:
        """Stop accepting at once (the socket goes too), then drain the requests in flight and exit."""
        if self._server is not None and self._server.is_serving():
            self._server.close()
            with suppress(FileNotFoundError):
                os.unlink(self.path)  # still ours: the lock is held until serve() returns
        self._stopping.set()

    async def serve(self) -> int:
        """Serve until stopped; 0 also when another daemon holds the workspace's lock. PermissionError when the
        socket's folder is not a private one of ours."""
        os.makedirs(folder := os.path.dirname(self.path), mode=0o700, exist_ok=True)
        if not cli.private(folder):
            raise PermissionError(f"{folder} must be a folder of yours with mode 0700")
        lock = await asyncio.to_thread(os.open, self.path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            for _ in range(int(LOCK_WAIT_S / 0.02)):
                with suppress(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                await asyncio.sleep(0.02)
            else:
                print("argusd: another daemon serves this workspace", file=sys.stderr)
                return 0
            with suppress(FileNotFoundError):
                os.unlink(self.path)  # stale: whoever made it no longer holds the lock
            try:
                await asyncio.to_thread(self.ctx.db)  # applies forward migrations before the first request
                async with awrite(conn := self.ctx.db()):
                    for run_id in fixtures.interrupted(conn):
                        warning = f"{run_id}: fixture creation interrupted. Check staging for an untracked record."
                        events.append(conn, run_id, "daemon", "fixture.orphaned", {"missed": [warning]})
                        self.ctx.upgrades.append(warning)
            except context.Unavailable as e:  # served all the same, so a client gets the way out at once
                self._down = e
                print("argusd: store unavailable" + " (older argus)" * ("older argus" in e.reason), file=sys.stderr)
            if threading.current_thread() is threading.main_thread():  # before listening: a client may signal at once
                for sig in (signal.SIGTERM, signal.SIGINT):
                    asyncio.get_running_loop().add_signal_handler(sig, self.stop)
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(self.path)
            os.chmod(self.path, 0o600)
            self._server = await asyncio.start_unix_server(self._handle, sock=sock)
            while not self._stopping.is_set():  # the watchdog
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stopping.wait(), min(30.0, self.idle_s / 4))
                if self._stopping.is_set():
                    break  # no reap or keep-warm round trip while a reload waits for the lock
                warm = False
                if (rt := self.ctx.browser) is not None:
                    await _tend("drop dead sessions", rt.drop_dead(now_ms()))
                    await _tend("keep session warm", rt.keep_warm(time.monotonic()))
                    warm = bool(rt.warm(time.monotonic()))  # a warm browser keeps the daemon up
                if not self.busy and not warm and time.monotonic() - self.last > self.idle_s:
                    self.stop()
            if (rt := self.ctx.browser) is not None:  # a browser command in flight may never end on its own
                await _tend("stop sessions", rt.stop_sessions())
            while self.busy:
                await asyncio.sleep(0.02)
            if (rt := self.ctx.browser) is not None:
                await _tend("shutdown", rt.close())  # sessions, then the pool
                self.ctx.browser = None
        finally:
            os.close(lock)
        return 0

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.busy += 1
        try:
            if peer_uid(writer.get_extra_info("socket")) == self.expected_uid:
                r = await self._answer(reader)
                body = msgspec.json.encode({"ok": r.exit == 0, "out": r.out, "err": r.err, "exit": r.exit})
                writer.write(struct.pack(">I", len(body)) + body)
                await writer.drain()
        except (OSError, asyncio.IncompleteReadError, TimeoutError):
            pass  # the peer went away or sent no whole request
        finally:
            writer.close()
            self.busy -= 1
            self.last = time.monotonic()

    async def _answer(self, reader: asyncio.StreamReader) -> Reply:
        async with asyncio.timeout(READ_S):
            (size,) = struct.unpack(">I", await reader.readexactly(4))
            if size > MAX_FRAME:
                return _refused(f"request of {size} bytes is over the 16 MiB limit")
            body = await reader.readexactly(size)
        try:
            req = msgspec.json.decode(body, type=Request)
            if req.v != self.version:
                self.stop()
                return Reply(
                    err="argus: the daemon runs another argus version; restarting it\n", exit=context.EXIT_RELOAD
                )
            stdin = None if req.stdin is None else binascii.a2b_base64(req.stdin, strict_mode=True)
        except (msgspec.DecodeError, ValueError) as e:
            return _refused(f"malformed request: {e}")
        if self._down is not None and req.op not in ("ping", "admin daemon-stop"):  # the way out starts with a stop
            return context.reply_for(self._down)
        try:
            fn = cli.resolve(req.op, daemon=True)
        except KeyError:
            return _refused(f"unknown command: {req.op}")
        except (ImportError, AttributeError, TypeError) as e:
            return _refused(f"cannot load {req.op}: {e}")
        cwd = Path(req.cwd)  # the client's folder: relative path arguments are read from it
        if inspect.iscoroutinefunction(fn):
            reply = await context.ainvoke(cast(context.AsyncHandler, fn), self.ctx, req.argv, stdin=stdin, cwd=cwd)
            if context.books_tokens(self.ctx, req.op, reply):  # book_cli_tokens, waiting for the lock off the loop
                with suppress(sqlite3.Error, context.Failure):
                    async with awrite(conn := self.ctx.db()):
                        events.record_tokens(conn, TokenKind.CLI_OUTPUT, est_tokens(reply.out))
        else:
            handler = cast(context.Handler, fn)

            def booked() -> context.Reply:  # in the worker thread: its own store connection books the tokens
                r = context.invoke(handler, self.ctx, req.argv, stdin=stdin, cwd=cwd)
                return context.book_cli_tokens(self.ctx, req.op, r)

            if req.op == "run record-page" and (rt := self.ctx.browser) is not None:
                try:
                    args = Args(req.argv)
                    lid = args.opt("--lease") or next(
                        (
                            v
                            for v in req.argv
                            if self.ctx.db().execute("SELECT 1 FROM run_pages WHERE lease_id=?", (v,)).fetchone()
                        ),
                        "",
                    )
                    async with rt.record_lock(lid):
                        if any(args.values(flag) for flag in ("--verified", "--failed", "--no-match")):
                            await rt.recheck(lid)
                        reply = await asyncio.to_thread(booked)
                except (ValueError, context.Failure) as e:
                    return _refused(str(e))
            else:
                reply = await asyncio.to_thread(booked)
        if reply.meta.get("stop"):
            self.stop()
        if isinstance(lease := reply.meta.get("lease"), str) and (rt := self.ctx.browser) is not None:
            names, run = reply.meta.get("ac_macros"), str(reply.meta.get("run"))
            done = rt.finish(lease, names if isinstance(names, dict) else {}, source_run=run)
            await _tend(f"finish lease {lease}", done)
        return reply


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        sys.exit("usage: python -m argus.surface.daemon <workspace>")
    if problem := cli.runtime_problem(argv[0]):
        print(problem, file=sys.stderr)
        return 3
    try:
        return asyncio.run(Daemon(Path(argv[0])).serve())
    except PermissionError:
        print("argusd: permission denied", file=sys.stderr)
        return 1


if __name__ == "__main__":
    with suppress(PermissionError):  # already a group leader when a shell started it
        os.setsid()  # leave the session, and the terminal, of the client that started it
    sys.exit(main(sys.argv[1:]))
