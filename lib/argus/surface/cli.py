"""`argus`, the thin client (spec section 12.2). It imports standard-library modules only (socket, struct, json, os,
sys, zlib, time, importlib; a test pins the list) and nothing else of argus, so a command the daemon serves starts
fast. Without a daemon it loads the op's handler named in OPS through importlib, the one place that is allowed."""

import binascii
import importlib
import json
import os
import pwd
import socket
import struct
import sys
import time
import zlib

# What the client and the daemon must know of a command, beside its handler: one row below holds all of it.
DAEMON_ONLY = 1  # needs the daemon's browser: refused, exit 3, when no daemon can serve it
READS_STDIN = 2  # takes a body (the `-` value of --results, --resolve, --paste, --grafana, or the body): see bodies
BODY_WORD = 4  # its body is a word of its own, not an option's value
UNBOOKED = 8  # its output gets no cli_output row: no store work, the browser's own booking, or a booking of its own
DAEMON_FORM = 16  # the daemon runs argus.surface.browser's function of that name: it has a browser to check through
_VERBS = "goto snapshot click fill select press wait eval screenshot batch"
_GROUPS = (  # (module, flags, ops): the op `a b-c` is handled by argus.surface.<module>:a_b_c
    ("cmd_run", DAEMON_FORM, "env check"),
    ("cmd_run", 0, "run start,run record-page,run status,run report,run compile-spec,inbox"),
    ("cmd_run", UNBOOKED, "run claim-page,run brief"),
    ("cmd_run", READS_STDIN, "plan hydrate,run close,run plan"),
    (
        "browser",
        DAEMON_ONLY,
        "seed setup,seed teardown,seed verify-restore,run prepass,run abort,bug reverify,auth login,auth status",
    ),
    ("browser", DAEMON_ONLY | UNBOOKED, "probe," + ",".join(f"browser {v}" for v in _VERBS.split()[:-1])),
    ("browser", DAEMON_ONLY | UNBOOKED | READS_STDIN | BODY_WORD, "browser batch"),
    (
        "cmd_misc",
        0,
        "map impact,map dossier,bug search,bug show,bug update,bug publish,bug reconcile,nav stats,feedback analyze",
    ),
    ("cmd_misc", UNBOOKED, "map explain,ping,admin quota,admin gc,admin clean-diag"),
    ("cmd_misc", READS_STDIN, "map sync,ci triage"),
    ("cmd_misc", READS_STDIN | BODY_WORD, "bug attach-logs"),
    ("admin", UNBOOKED, "admin doctor"),
    ("admin", UNBOOKED | READS_STDIN, "admin setup"),
    ("daemon", DAEMON_ONLY | UNBOOKED, "admin daemon-stop"),
)
# op -> ("module:function", flags). An op is one or two words of argv; `run close --abort` is the op `run abort`.
OPS: dict[str, tuple[str, int]] = {
    op: (f"argus.surface.{module}:{op.replace(' ', '_').replace('-', '_')}", flags)
    for module, flags, ops in _GROUPS
    for op in ops.split(",")
}
# `auth login` answers once its window is closed, so what to do in the window is printed before the request.
LOGIN_HINT = (
    "a browser window opens: sign in, wait for the app to load, then close the window\n"
    "this command waits up to 10 minutes for that: from Claude Code, run it in the background (a Bash call ends"
    " sooner), then check with `argus auth status`\n"
)
PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # lib/argus; the checkout is two folders up
USAGE = {  # op -> (synopsis, one-line summary), for `argus help` and `argus <op> --help`; a test parses each synopsis
    "env check": ("", "show the Build from [env.manual_builds] or [env] version_path and check staging health"),
    "run start": (
        "<ticket key or number> [--budget <mode>] [--tenant <t>] [--review] | --explore --target <route>",
        "start or resume one ticket (PROJ-123 or 123 using jira.project_key), or explore pages",
    ),
    "run plan": (
        "<run> [--research <json|@path|->] [--page <route>] [--approve | --replan | --answer <id> <text>] "
        "| --ask <question> | --answer <id> <text>",
        "plan a Run's pages or settle its plan Gate; or park or answer a question",
    ),
    "run claim-page": ("<run>", "claim the Run's next page for an explorer"),
    "run brief": ("<lease>", "a live lease's brief again, as the store stands now; the lease and its tries stay"),
    "run record-page": (
        "--lease <lease> [--verified <ids> --checked <what was asserted>] [--assert-text"
        " <AC>=<text>] [--data <AC>=<item> --found-by <AC>=<how>] "
        "[--no-preconditions <AC>] [--no-match <AC>] [--rule <evidence>] [--expected <result>] [--missing <piece>] "
        "[--failed <ids> --bug <title> --symptom <text> --severity <level>] "
        "[--expect-text <text>] [--http-status <code>] [--endpoint <call>] [--error-class <name>] "
        "[--top-frame <frame>] [--trace-id <id>] --done | --blocked [--reason <step that failed>] | --release",
        "record a page after a scoped browser wait matching --expected, or explain --missing evidence",
    ),
    "run status": ("[<run>] [--events]", "a Run's state and next step (the newest open Run by default)"),
    "run report": ("<run> [--restage-comment [--confirmed-absent]]", "a Run's report"),
    "run compile-spec": ("[<run>] [--macro <name>]", "a Playwright spec from a Run's or the named macros"),
    "inbox": ("", "your tickets, open Runs and staged drafts (INBOX.md)"),
    "plan hydrate": (
        "<run> [--paste <text|@path>]",
        "read the Run's ticket (or pasted text) and find the pages it reaches",
    ),
    "run close": (
        "<run> [--sweep [--plan-id <id> --results <body> | --results null | --grafana <body>]"
        " | --requeue | --waive <id> <reason> | --amend-waiver <id> <reason>]",
        "close a Run at its Gate; --results: null (the sweep was not run) or a JSON list, inline or in a file, one"
        " item per printed call in order, each the call's reply as returned (the JSON object, or that JSON as text);"
        " --grafana: the list_datasources reply, to store its one Loki datasource for the sweep",
    ),
    "seed setup": ("<run> <kind>", "create one test record by the kind's recipe"),
    "seed verify-restore": ("<run> <fixture-id>", "check a repaired record against its saved baseline"),
    "seed teardown": ("<run>", "remove the Run's test records"),
    "run prepass": ("<run> [--max-s <seconds>]", "the zero-token browser pre-pass over the Run's pages"),
    "run abort": ("<run> <reason>", "abort a Run and remove its test records (also: run close --abort)"),
    "probe": ("<name> --lease <lease> [--form <form>]", "run one named probe on the lease's page"),
    "bug reverify": ("<bug> [--run <run>]", "replay a bug's steps in a fresh browser"),
    "auth login": ("", "sign in, in a browser window; close it when the app has loaded"),
    "auth status": ("[--json]", "check the Workspace sign-in"),
    "browser goto": ("<route> --lease <lease> [--lookup]", "open a route"),
    "browser snapshot": ("--lease <lease> [--scope <ref>] [--depth <n>]", "the page's elements"),
    "browser click": ("<ref> --lease <lease>", "click an element"),
    "browser fill": ("<ref> <text> --lease <lease>", "fill a field"),
    "browser select": ("<ref> <option> --lease <lease>", "choose an option"),
    "browser press": ("<key> --lease <lease>", "press a key"),
    "browser wait": ("<text|idle> --lease <lease> [--scope <ref>]", "wait for text, or for the network to settle"),
    "browser eval": (
        "<expression> --lease <lease> [--scope <ref>]",
        "evaluate a JavaScript expression in the page, or in the frame a ref names (an iframe's ref: inside it)",
    ),
    "browser screenshot": ("--lease <lease> [--scope <ref>]", "a screenshot of the page or one element"),
    "browser batch": (
        "@<path> --lease <lease>",
        "up to 20 goto/click/fill/select/press/wait steps (a JSON list, inline or in a file), one output",
    ),
    "map impact": ("[<ticket>] [--top <n>]", "the pages a ticket's change reaches, or the riskiest pages"),
    "map dossier": (
        "[--route <route> | --find <term> | --touched <run>]",
        "show a page, indexed matches, a Run's touched files or the app dossier",
    ),
    "map explain": ("<target> [--jira] [--tenant <t>]", "explain a ticket, a page or a code symbol"),
    "bug search": (
        "[<words>|<bug>] [--run <run>] [--status <status>] [--route <route>] [--signals] [--jira]",
        "find bugs or signals: by words, by bug id (shows it), of one Run, or by status",
    ),
    "bug show": ("<bug>", "one bug in full: title, symptom, the failed call, and each time it was seen"),
    "bug update": (
        "<bug> --status <status> | <bug> --stage [--confirmed-absent] | --ignore <signal>",
        "set a bug's status, stage its Jira draft, or ignore a signal",
    ),
    "bug reconcile": (
        "<draft> --published <key> | <draft> --confirmed-absent",
        "record a human check after interrupted publication",
    ),
    "bug publish": (
        "--preview <draft> | --mint <draft> --sha <hash> | <draft> --approve-token <token>",
        "publish a staged draft to Jira: preview, the human's approval, then the publish",
    ),
    "nav stats": ("", "how well locators and navigation hold up, per page"),
    "feedback analyze": ("[--days <n>]", "what recent Runs' outcomes say"),
    "ping": ("", "check that argus answers"),
    "admin quota": ("[--days <n>]", "tokens used and disk taken"),
    "admin gc": ("", "remove stored data past its retention"),
    "admin clean-diag": ("", "counts-only diagnostics to share (CLEAN_DIAG.json)"),
    "map sync": (
        "[--full] [--drop <repo>] | --status [--kind <kind>] [--repo <repo>] [--after <id>] | --resolve <json|@path>"
        " | --status --mark-unresolvable <id> --reason <external_service|test_client>"
        " | --status --unresolvable [--after <id>] | --status --reopen <id>",
        "build or refresh the code map; --status: totals and the next batch of unresolved edges",
    ),
    "bug attach-logs": ("<bug> @<path> [--run <run>]", "attach masked logs (a file, or inline) to a bug"),
    "ci triage": ("<file|-> [--tests-root <dir>]", "triage a CI log, JUnit XML or Xray JSON, from a file or stdin"),
    "admin doctor": ("[--bench]", "check the install and the workspace; changes nothing"),
    "admin setup": (
        "--grafana <json|@path> [--uid <uid>] [--name <name>] | --discover | [--deny-reviewed]"
        " [--write-settings [--sandbox]]",
        "store the Grafana datasources; or learn repos, names, deny and seed candidates from the source; or write"
        " the guard policy, the permission rules and the Bash sandbox",
    ),
    "admin daemon-stop": ("", "stop the daemon once its requests in flight are done"),
}
EXAMPLES = {
    "run plan": """
--research takes a JSON array. Use the exact criterion id (ac) and a short non-sensitive note.
Each source is [repo id, relative file, one-based line]. Use current indexed code.
[
  {"kind":"route","ac":"AC1","note":"/orders","sources":[["web","routes.ts",12]]},
  {"kind":"rule","ac":"AC1","note":"Show the status","screen":"/orders",
   "field":"status","settings":["visible"],"sources":[["web","Orders.tsx",24]]}
]
Use route for a declared pattern (optional serving), rule for a rendered result,
data for candidate records or independent for a static literal. For tenant, omit ac
and supply agency with storage, key, path and field. Resubmit only corrected entries.
On a tool denial, send {"facts":[],"tool_denials":[{"tool":"Read"}]} with any valid facts.
Submit [] when no more evidence is available.
"""
}


def daemon_only(op: str) -> bool:
    return bool(OPS[op][1] & DAEMON_ONLY)


def reads_stdin(op: str) -> bool:
    return bool(OPS[op][1] & READS_STDIN)


_BODY_FLAGS = (
    "--results",
    "--resolve",
    "--paste",
    "--grafana",
    "--research",
)  # each takes '-': its body on standard input
FILE_CAP = 8 << 20


def _readable(path: str, ws: str) -> bytes:
    """A file named by '@<path>': a regular file of at most FILE_CAP bytes outside the workspace's .argus folder and
    argus's data folder (the vault, approval tokens, keyfile and guard policy live there). OSError says why not."""
    real = os.path.realpath(path)
    data, home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), pwd.getpwuid(os.getuid())
    if any(
        real == d or real.startswith(d + os.sep)
        for d in map(os.path.realpath, (f"{ws}/.argus", f"{data}/argus", f"{home.pw_dir}/.local/share/argus"))
    ):  # the real home's folder too: XDG_DATA_HOME is the caller's to move
        raise OSError("argus reads no file of its own folders")
    fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not (st.st_mode & 0o170000 == 0o100000 and st.st_size <= FILE_CAP):
            raise OSError(f"not a regular file of at most {FILE_CAP >> 20} MiB")
        return f.read(FILE_CAP + 1)[:FILE_CAP]


def bodies(op: str, rest: list[str], ws: str) -> tuple[list[str], bytes | None]:
    """Where '-' may stand (the value of --results, --resolve, --paste or --grafana; browser batch's and bug
    attach-logs' body), '@<path>' names a file and anything else but '-' is the body itself, inline; either becomes
    '-' with the bytes as standard input, so no call needs a pipe. A flag's value may follow `=` instead: it is read
    the same way, as two words. (rest, those bytes or None). ValueError says why."""
    if not reads_stdin(op):
        return rest, None
    rest = [  # `--paste=@file` is `--paste @file`; the word after a bare body flag is that flag's value, kept whole
        w
        for i, a in enumerate(rest)
        for w in (
            [a] if (i and rest[i - 1] in _BODY_FLAGS) or a.partition("=")[0] not in _BODY_FLAGS else a.split("=", 1)
        )
    ]
    out, body = list(rest), None
    for i, word in enumerate(rest):
        after = rest[i - 1] if i else ""
        flagged = after in _BODY_FLAGS
        positional = OPS[op][1] & BODY_WORD and not word.startswith("--") and not after.startswith("--")
        if word == "-" or not (flagged or (positional and word[:1] in ("@", "[", "{"))):
            continue
        if body is not None:
            raise ValueError("one body per call: give one '@<path>' or inline value")
        try:
            body = _readable(word[1:], ws) if word.startswith("@") else word.encode()
        except OSError as e:
            raise ValueError(f"{word}: {e.strerror or e}") from None
        out[i] = "-"
    return out, body


def split(argv: list[str]) -> tuple[str, list[str]]:
    """argv after the program name -> (op, the op's own arguments). ValueError for an unknown command. A two-word
    op is two words: one word holding both (`argus "bug publish"`) names none, since the guard reads a command by
    its words (spec 11.2) and would not see that one."""
    if argv and argv[0] in OPS and " " not in argv[0]:
        op, rest = argv[0], argv[1:]
    elif len(argv) > 1 and f"{argv[0]} {argv[1]}" in OPS:
        op, rest = f"{argv[0]} {argv[1]}", argv[2:]
    else:
        raise ValueError(f"unknown command: {' '.join(argv[:2]) or '(none)'}")
    if op == "run close" and "--abort" in (rest[: rest.index("--")] if "--" in rest else rest):
        rest.remove("--abort")
        op = "run abort"
    return op, rest


def resolve(op: str, *, daemon: bool = False) -> object:
    """The op's handler (the daemon's form, when the op has one and `daemon`), imported now.
    KeyError for an unknown op; callers narrow the result with callable()."""
    where, flags = OPS[op]
    if daemon and flags & DAEMON_FORM:
        where = "argus.surface.browser:" + where.partition(":")[2]
    module, _, name = where.partition(":")
    if not callable(fn := getattr(importlib.import_module(module), name)):
        raise TypeError(f"{where} is not callable")
    return fn


def socket_path(workspace: str) -> str:
    """One socket per workspace however it is reached: a symlinked path names the same daemon."""
    workspace = os.path.realpath(workspace)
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
    if runtime := _text(os.path.join(root, ".runtime-id")):
        return runtime
    git = os.path.join(root, ".git")
    git = os.path.join(root, _text(git).removeprefix("gitdir: ")) if os.path.isfile(git) else git
    common, ref = os.path.join(git, _text(os.path.join(git, "commondir"))), _text(os.path.join(git, "HEAD"))
    packed = [ln.split()[0] for ln in _text(os.path.join(common, "packed-refs")).splitlines() if ln.endswith(ref[4:])]
    return _text(os.path.join(common, ref[5:])) or "".join(packed[:1]) if ref.startswith("ref: ") else ref


def about() -> str:
    """`argus --version`: the package version in the checkout's pyproject.toml and its commit, both read as files."""
    root = os.path.dirname(os.path.dirname(PKG))
    found = [
        ln.split('"')[1]
        for ln in _text(os.path.join(root, "pyproject.toml")).splitlines()
        if ln.startswith("version = ")
    ]
    label = "runtime" if os.path.isfile(os.path.join(root, ".runtime-id")) else "commit"
    return f"argus {''.join(found[:1]) or 'unknown'} ({label} {head(root)[:12] or 'unknown'})"


def usage(op: str | None) -> str:
    """`argus <op> --help`: its usage line and summary; `argus <group> --help`: the same for each op of the group
    (`run`, `bug`, `browser`, ...); `argus help`: every op, one line each."""
    if op is not None:
        mine = [op] if op in OPS else [o for o in OPS if o.startswith(f"{op} ")]
        said = [(o, *USAGE.get(o, ("", ""))) for o in mine]  # an op with no entry: its name alone
        help_text = "".join(f"usage: argus {o} {synopsis}".rstrip() + f"\n{summary}\n" for o, synopsis, summary in said)
        return help_text + EXAMPLES.get(op, "")
    lines = [about(), "usage: argus <command> [options]; argus <command> --help shows its options", "commands:"]
    return "\n".join([*lines, *(f"  {op:<19}  {USAGE.get(op, ('', ''))[1]}" for op in OPS)]) + "\n"


def version() -> str:
    """The code version (spec 12.1): the commit id and schema.sql's size and mtime. A daemon on another one reloads."""
    st = os.stat(os.path.join(PKG, "store", "schema.sql"))
    return (
        f"{zlib.crc32(f'b64:{head(os.path.dirname(os.path.dirname(PKG)))}:{st.st_size}:{st.st_mtime_ns}'.encode()):08x}"
    )


SANDBOXED = "argus: Claude Code's Bash sandbox blocks the daemon's socket"  # main adds why, and the next step
_SETTINGS = (".claude/settings.local.json", ".claude/settings.json")  # Claude Code's, the higher rank first
_SHUT_IN = (
    ": no sandbox.excludedCommands entry lets argus out of it\n"
    "next: ask the human to type `! argus admin setup --write-settings` at the Claude Code prompt (or to turn the"
    " sandbox off with /sandbox), then run this command again\n"
)
_NOT_ALONE = (
    ": argus is in sandbox.excludedCommands, but this Bash call still ran sandboxed\n"
    "next: run argus alone in the Bash call (no pipe, cd, &&, redirect, heredoc, $(...) or VAR= prefix); give a body"
    " as '@<path>' to a file, or inline, where the command takes '-'\n"
)


def sandbox_state(ws: str) -> tuple[bool, bool]:
    """(Claude Code's Bash sandbox is on, a sandbox.excludedCommands entry lets argus out of it), from the
    workspace's local and shared settings and then the user's: `enabled` is that of the first file that sets it,
    the excluded commands are every file's together. A missing or malformed file counts as empty."""
    on, out = None, False
    for path in (*(os.path.join(ws, s) for s in _SETTINGS), os.path.expanduser(f"~/{_SETTINGS[1]}")):
        try:
            box = json.loads(_text(path) or "{}").get("sandbox", {})
            on = box.get("enabled") if on is None else on
            out = out or "argus *" in box.get("excludedCommands", [])
        except (ValueError, AttributeError, TypeError):
            continue
    return on is True, out


def ask(path: str, request: bytes, tries: int = 1) -> tuple[str, str, int] | None:
    """One request and its reply, connecting every 20 ms for up to `tries`; None when no daemon listens."""
    for i in range(tries):
        try:
            s = socket.socket(socket.AF_UNIX)
        except PermissionError:  # the sandbox's seccomp filter refuses socket(AF_UNIX) itself
            return "", SANDBOXED, 3
        with s:
            try:
                s.connect(path)
                s.sendall(struct.pack(">I", len(request)) + request)
                f = s.makefile("rb")
                r = json.loads(f.read(struct.unpack(">I", f.read(4))[0]))  # 4-byte big-endian length, then JSON
                return str(r["out"]), str(r["err"]), int(r["exit"])
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.02 if i + 1 < tries else 0)
            except PermissionError:
                return "", SANDBOXED, 3
            except (OSError, ValueError, KeyError, struct.error):
                return "", "argus: the daemon dropped the request\nnext: see .argus/daemon.log\n", 3
    return None


def runtime_problem(ws: str, *, stopping: bool = False) -> str:
    if not os.path.isfile(os.path.join(ws, ".argus", "setup.json")):
        return ""
    module = importlib.import_module("argus.surface.workspace")
    return str(module.mismatch(ws, head(os.path.dirname(os.path.dirname(PKG))), stopping=stopping))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    cut = args.index("--") if "--" in args else len(args)
    local = "--no-daemon" in args[:cut] or os.environ.get("ARGUS_NO_DAEMON") == "1"
    words = [a for i, a in enumerate(args) if i >= cut or a != "--no-daemon"]
    if words[:1] in (["--version"], ["help"], ["--help"], ["-h"]):  # answered here: no workspace, store or daemon
        sys.stdout.write(about() + "\n" if words[0] == "--version" else usage(None))
        return 0
    try:
        op, rest = split(words)
    except ValueError as e:
        group = words[0] if words and usage(words[0]) else ""  # `argus run`: a family of commands, none named
        if group and words[1:2] in (["--help"], ["-h"]):
            sys.stdout.write(usage(group))
            return 0
        sys.stderr.write(f"argus: {e}\nnext: argus {group} --help\n" if group else f"argus: {e}\nnext: argus help\n")
        return 2
    if {"--help", "-h"} & set(rest[: rest.index("--")] if "--" in rest else rest):
        sys.stdout.write(usage(op))
        return 0
    ws, reply = os.getcwd(), None
    while not os.path.isdir(os.path.join(ws, ".argus")) and ws != os.path.dirname(ws):
        ws = os.path.dirname(ws)
    if problem := runtime_problem(ws, stopping=op == "admin daemon-stop"):
        sys.stderr.write(f"argus: {problem}\n")
        return 3
    try:
        rest, stdin = bodies(op, rest, ws)
    except ValueError as e:
        sys.stderr.write(f"argus: {e}\nnext: argus {op} --help\n")
        return 2
    stdin = sys.stdin.buffer.read() if stdin is None and reads_stdin(op) and "-" in rest else stdin
    folder = os.path.dirname(path := socket_path(ws))
    if not local and os.path.isdir(os.path.join(ws, ".argus")) and (not os.path.lexists(folder) or private(folder)):
        text = None if stdin is None else binascii.b2a_base64(stdin, newline=False).decode("ascii")
        request = json.dumps({"v": version(), "op": op, "argv": rest, "cwd": os.getcwd(), "stdin": text}).encode()
        if op == "auth login":
            sys.stdout.write(LOGIN_HINT)
            sys.stdout.flush()
        reply = ask(path, request)
        if op == "admin daemon-stop" and (reply is None or reply[2] == 75):
            reply = ("no argus daemon is running\n" if reply is None else "argus daemon stopping\n"), "", 0
        elif reply is None or reply[2] == 75:  # none, or one on another version that now drains and exits
            if os.path.isfile(log := f"{ws}/.argus/daemon.log") and os.path.getsize(log) > 1 << 20:
                os.replace(log, log + ".1")  # over 1 MiB: the old lines go to .1, which keeps one generation
            out = (os.POSIX_SPAWN_OPEN, 1, log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            files = [(os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0), out, (os.POSIX_SPAWN_DUP2, 1, 2)]
            cmd = [sys.executable, "-I", "-m", "argus.surface.daemon", ws]  # -I: nothing importable from the cwd
            os.posix_spawn(cmd[0], cmd, os.environ, file_actions=files)
            reply = ask(path, request, tries=250)  # up to 5 s
    if reply is not None and reply[1] == SANDBOXED:  # the settings files tell a missing exclusion from a call shape
        reply = "", SANDBOXED + (_NOT_ALONE if sandbox_state(ws)[1] else _SHUT_IN), 3
    if reply is None and daemon_only(op):
        why = f"argus: {op} runs on the daemon only, and no daemon could serve it\n"
        reply = "", why + "next: drop --no-daemon, or see .argus/daemon.log\n", 3
    elif reply is None:  # in this process; the handler's module is imported only now
        context = importlib.import_module("argus.surface.context")
        try:
            ctx = context.Ctx.find(context.Path.cwd())
            r = context.book_cli_tokens(ctx, op, context.invoke(resolve(op), ctx, rest, stdin=stdin))
        except context.Failure as e:
            r = context.reply_for(e)
        reply = r.out, r.err, r.exit
    sys.stdout.write(reply[0])
    sys.stderr.write(reply[1])
    return reply[2]


if __name__ == "__main__":
    sys.exit(main())
