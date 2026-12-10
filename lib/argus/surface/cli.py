"""`argus`, the thin client (spec section 12.2). It imports standard-library modules only (socket, struct, json, os,
sys, zlib, time, importlib; a test pins the list) and nothing else of argus, so a command the daemon serves starts
fast. Without a daemon it loads the op's handler named in OPS through importlib, the one place that is allowed."""

import importlib
import json
import os
import socket
import struct
import sys
import time
import zlib

DAEMON_ONLY = 1  # needs the daemon's browser: refused, exit 3, when no daemon can serve it
READS_STDIN = 2  # can read standard input (the `-` value of --results, --resolve, --paste, --grafana, or the body)
_VERBS = "goto snapshot click fill select press wait eval screenshot"
_GROUPS = (  # (module, flags, ops): the op `a b-c` is handled by argus.surface.<module>:a_b_c
    ("cmd_run", 0, "env check,run start,run plan,run claim-page,run record-page,run status,run report"),
    ("cmd_run", 0, "run compile-spec,inbox"),
    ("cmd_run", READS_STDIN, "plan hydrate,run close"),
    ("browser", DAEMON_ONLY, "seed setup,seed teardown,run prepass,run abort,probe,bug reverify"),
    ("browser", DAEMON_ONLY, "auth login,auth status," + ",".join(f"browser {v}" for v in _VERBS.split())),
    ("cmd_misc", 0, "map impact,map dossier,map explain,bug search,bug update,bug publish"),
    ("cmd_misc", 0, "nav stats,feedback analyze,ping"),
    ("cmd_misc", 0, "admin quota,admin gc,admin migrate-v1,admin clean-diag"),
    ("cmd_misc", READS_STDIN, "map sync,bug attach-logs,ci triage"),
    ("admin", 0, "admin doctor"),
    ("admin", READS_STDIN, "admin setup"),
    ("daemon", DAEMON_ONLY, "admin daemon-stop"),
)
# op -> ("module:function", flags). An op is one or two words of argv; `run close --abort` is the op `run abort`.
OPS: dict[str, tuple[str, int]] = {
    op: (f"argus.surface.{module}:{op.replace(' ', '_').replace('-', '_')}", flags)
    for module, flags, ops in _GROUPS
    for op in ops.split(",")
}
PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # lib/argus; the checkout is two folders up


def daemon_only(op: str) -> bool:
    return bool(OPS[op][1] & DAEMON_ONLY)


def reads_stdin(op: str) -> bool:
    return bool(OPS[op][1] & READS_STDIN)


def split(argv: list[str]) -> tuple[str, list[str]]:
    """argv after the program name -> (op, the op's own arguments). ValueError for an unknown command."""
    if argv and argv[0] in OPS:
        op, rest = argv[0], argv[1:]
    elif len(argv) > 1 and f"{argv[0]} {argv[1]}" in OPS:
        op, rest = f"{argv[0]} {argv[1]}", argv[2:]
    else:
        raise ValueError(f"unknown command: {' '.join(argv[:2]) or '(none)'}")
    if op == "run close" and "--abort" in (rest[: rest.index("--")] if "--" in rest else rest):
        rest.remove("--abort")
        op = "run abort"
    return op, rest


def resolve(op: str) -> object:
    """The op's handler, imported now. KeyError for an unknown op; callers narrow the result with callable()."""
    module, _, name = OPS[op][0].partition(":")
    if not callable(fn := getattr(importlib.import_module(module), name)):
        raise TypeError(f"{OPS[op][0]} is not callable")
    return fn


def socket_path(workspace: str) -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    folder = os.path.join(runtime, "argus") if runtime else f"/tmp/argus-{os.getuid()}"  # noqa: S108 (see private)
    return os.path.join(folder, f"argusd-{zlib.crc32(workspace.encode()):08x}.sock")


def private(folder: str) -> bool:
    """A real folder (no symlink), ours, mode 0700: nobody else can plant or reach a socket in it."""
    st = os.lstat(folder)
    return st.st_uid == os.getuid() and st.st_mode & 0o170777 == 0o040700


def _text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def head(root: str) -> str:
    """The checkout's commit id read from .git, no subprocess: a worktree's `.git` file names its git folder."""
    git = os.path.join(root, ".git")
    git = os.path.join(root, _text(git).removeprefix("gitdir: ")) if os.path.isfile(git) else git
    common, ref = os.path.join(git, _text(os.path.join(git, "commondir"))), _text(os.path.join(git, "HEAD"))
    packed = [ln.split()[0] for ln in _text(os.path.join(common, "packed-refs")).splitlines() if ln.endswith(ref[4:])]
    return _text(os.path.join(common, ref[5:])) or "".join(packed[:1]) if ref.startswith("ref: ") else ref


def version() -> str:
    """The code version (spec 12.1): the commit id and schema.sql's size and mtime. A daemon on another one reloads."""
    st = os.stat(os.path.join(PKG, "store", "schema.sql"))
    return f"{zlib.crc32(f'{head(os.path.dirname(os.path.dirname(PKG)))}:{st.st_size}:{st.st_mtime_ns}'.encode()):08x}"


def ask(path: str, request: bytes, tries: int = 1) -> tuple[str, str, int] | None:
    """One request and its reply, connecting every 20 ms for up to `tries`; None when no daemon listens."""
    for i in range(tries):
        with socket.socket(socket.AF_UNIX) as s:
            try:
                s.connect(path)
                s.sendall(struct.pack(">I", len(request)) + request)
                f = s.makefile("rb")
                r = json.loads(f.read(struct.unpack(">I", f.read(4))[0]))  # 4-byte big-endian length, then JSON
                return str(r["out"]), str(r["err"]), int(r["exit"])
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.02 if i + 1 < tries else 0)
            except (OSError, ValueError, KeyError, struct.error):
                return "", "argus: the daemon dropped the request\nnext: see .argus/daemon.log\n", 3
    return None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    cut = args.index("--") if "--" in args else len(args)
    local = "--no-daemon" in args[:cut] or os.environ.get("ARGUS_NO_DAEMON") == "1"
    try:
        op, rest = split([a for i, a in enumerate(args) if i >= cut or a != "--no-daemon"])
    except ValueError as e:
        sys.stderr.write(f"argus: {e}\n")
        return 2
    stdin = sys.stdin.buffer.read() if reads_stdin(op) and "-" in rest else None
    ws, reply = os.getcwd(), None
    while not os.path.isdir(os.path.join(ws, ".argus")) and ws != os.path.dirname(ws):
        ws = os.path.dirname(ws)
    folder = os.path.dirname(path := socket_path(ws))
    if not local and os.path.isdir(os.path.join(ws, ".argus")) and (not os.path.lexists(folder) or private(folder)):
        text = None if stdin is None else stdin.decode("latin-1")  # JSON has no bytes; latin-1 maps each byte
        request = json.dumps({"v": version(), "op": op, "argv": rest, "cwd": os.getcwd(), "stdin": text}).encode()
        if (reply := ask(path, request)) is None and op == "admin daemon-stop":
            reply = "no argus daemon is running\n", "", 0
        elif reply is None or reply[2] == 75:  # none, or one on another version that now drains and exits
            if os.path.isfile(log := f"{ws}/.argus/daemon.log") and os.path.getsize(log) > 1 << 20:
                os.replace(log, log + ".1")  # over 1 MiB: the old lines go to .1, which keeps one generation
            out = (os.POSIX_SPAWN_OPEN, 1, log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            files = [(os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0), out, (os.POSIX_SPAWN_DUP2, 1, 2)]
            cmd = [sys.executable, "-I", "-m", "argus.surface.daemon", ws]  # -I: nothing importable from the cwd
            os.posix_spawn(cmd[0], cmd, os.environ, file_actions=files)
            reply = ask(path, request, tries=250)  # up to 5 s
    if reply is None and daemon_only(op):
        why = f"argus: {op} runs on the daemon only, and no daemon could serve it\n"
        reply = "", why + "next: drop --no-daemon, or see .argus/daemon.log\n", 3
    elif reply is None:  # in this process; the handler's module is imported only now
        context = importlib.import_module("argus.surface.context")
        try:
            r = context.invoke(resolve(op), context.Ctx.find(context.Path.cwd()), rest, stdin=stdin)
        except context.Failure as e:
            r = context.reply_for(e)
        reply = r.out, r.err, r.exit
    sys.stdout.write(reply[0])
    sys.stderr.write(reply[1])
    return reply[2]


if __name__ == "__main__":
    sys.exit(main())
