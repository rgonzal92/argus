"""What every command handler gets: the workspace (Ctx), its arguments (Args), and the failures that become exit
codes. A handler is `fn(ctx, args) -> Reply | str`, or a coroutine function on the daemon; `invoke` runs it."""

import contextlib
import contextvars
import hashlib
import json
import os
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from functools import cached_property
from pathlib import Path
from threading import local
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

import msgspec

from argus.core.config import GuardPolicy, WorkspaceConfig, host_allowed, parse_config, parse_policy
from argus.core.enums import TokenKind
from argus.core.ids import TICKET_KEY_RE
from argus.core.models import EnvReport, JsonValue
from argus.core.sanitize import est_tokens, mask
from argus.engine import hydrator, summary
from argus.integrations import jira
from argus.integrations.envcheck import assess
from argus.integrations.vault import Vault
from argus.store import agents, db, events
from argus.store.cas import CAS
from argus.store.fs import atomic_write
from argus.store.preflight import Unfinished
from argus.surface import cli

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_UNAVAILABLE, EXIT_RELOAD = 0, 1, 2, 3, 75
STORE_FILE = "argus.db"
DISCOVERED = "discovered.json"  # what `admin setup --discover` found; config.toml wins, leaf key by leaf key


class Failure(Exception):
    """A command that cannot go on: `argus: <reason>` and `next: <next_step>` on stderr."""

    exit = EXIT_FAILED

    def __init__(self, reason: str, *, next_step: str = "") -> None:
        super().__init__(reason)
        self.reason, self.next_step = reason, next_step


class Refused(Failure):
    pass


class Usage(Failure):
    exit = EXIT_USAGE


class Unavailable(Failure):
    exit = EXIT_UNAVAILABLE


def ticket_key(value: str) -> str:
    """A command's ticket key argument, checked before anything is written; Usage when it is not one."""
    if not TICKET_KEY_RE.fullmatch(value):
        raise Usage(f"not a ticket key: {value!r} (expected PROJ-123)")
    return value


class Reply(msgspec.Struct, frozen=True, kw_only=True):
    """out and err pass through sanitize.mask in invoke. meta goes to the daemon only, never to the terminal."""

    out: str = ""
    err: str = ""
    exit: int = EXIT_OK
    meta: dict[str, JsonValue] = {}


class Args:
    """A command's arguments, options anywhere. A handler asks for its options first, then calls finish() for the
    positionals; an option it did not ask for is a usage error. `--` ends the options; `-` is a value. `cwd` is the
    caller's folder (the client's, on the daemon), which a relative path argument is read from: see path()."""

    def __init__(self, argv: Sequence[str], *, stdin: bytes | None = None, cwd: Path | None = None) -> None:
        cut = argv.index("--") if "--" in argv else len(argv)
        self._argv, self._tail, self._stdin = list(argv[:cut]), list(argv[cut + 1 :]), stdin
        self._cwd = cwd
        self._used: set[int] = set()

    def _find(self, name: str) -> list[int]:
        return [i for i, a in enumerate(self._argv) if a == name or a.startswith(name + "=")]

    def flag(self, name: str) -> bool:
        found = self._find(name)
        if any(self._argv[i] != name for i in found):
            raise Usage(f"{name} takes no value")
        self._used.update(found)
        return bool(found)

    def _values(self, name: str) -> list[str]:
        values = []
        for i in self._find(name):
            self._used.add(i)
            if self._argv[i] != name:
                values.append(self._argv[i].partition("=")[2])
                continue
            if i + 1 >= len(self._argv) or self._argv[i + 1].startswith("--"):
                raise Usage(f"{name} needs a value")
            self._used.add(i + 1)
            values.append(self._argv[i + 1])
        return values

    def many(self, name: str) -> list[str]:
        """Every value given for the option; a value may also list several, comma-separated."""
        return [v for value in self._values(name) for v in value.split(",") if v]

    def values(self, name: str) -> list[str]:
        """Every value given for the option, each whole (a text may hold commas)."""
        return self._values(name)

    def opt(self, name: str, default: str | None = None) -> str | None:
        values = self._values(name)
        if len(values) > 1:
            raise Usage(f"{name} may be given once")
        return values[0] if values else default

    def int_opt(self, name: str, default: int) -> int:
        value = self.opt(name)
        try:
            return default if value is None else int(value)
        except ValueError:
            raise Usage(f"{name} takes a whole number, not {value!r}") from None

    def finish(self, least: int = 0, most: int | None = None) -> list[str]:
        """The positionals. Usage error for an option nobody asked for, or too few or too many positionals."""
        rest = [a for i, a in enumerate(self._argv) if i not in self._used]
        if unknown := [a for a in rest if a.startswith("--")]:
            raise Usage(f"unknown option {unknown[0].partition('=')[0]}")
        rest += self._tail
        if len(rest) < least or (most is not None and len(rest) > most):
            want = f"at least {least}" if most is None else str(most) if most == least else f"{least} to {most}"
            raise Usage(f"expected {want} arguments, got {len(rest)}")
        return rest

    def path(self, value: str) -> Path:
        return (self._cwd or Path.cwd()) / value

    def stdin(self) -> bytes:
        if self._stdin is None:
            raise Usage("this command takes a body where it takes '-': inline, or '@<path>' to a file")
        return self._stdin


class BrowserLifecycle(Protocol):
    """The daemon's browser runtime, attached to Ctx on first browser op so daemon.py imports no playwright."""

    def warm(self, now: float | None = None) -> bool: ...
    async def keep_warm(self, now: float | None = None) -> None: ...
    def record_lock(self, lease_id: str) -> contextlib.AbstractAsyncContextManager[object]: ...
    async def recheck(self, lease_id: str) -> None: ...
    def reached(self, lease_id: str, *, require_complete: bool = False) -> tuple[int | None, str] | None: ...
    async def finish(self, lease_id: str, ac_macros: dict[str, str | None], *, source_run: str) -> None: ...
    async def drop_dead(self, now: int) -> list[str]: ...
    async def stop_sessions(self) -> None: ...
    async def close(self) -> None: ...


def _leaves(found: Any, doc: Any) -> Any:
    if not (isinstance(found, dict) and isinstance(doc, dict)):
        return doc
    return found | {k: _leaves(found[k], v) if k in found else v for k, v in doc.items()}


def over(found: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    """The config document: what was discovered, under what config.toml says (a key set there wins, leaf by leaf).
    Keep explicit Seed and Restore recipes ahead of Discovery."""
    out: dict[str, Any] = _leaves({**found}, doc)  # a discovery that is no JSON object raises
    seed = out.get("seed", {})
    mine = {r.get("kind") for k in ("recipes", "restores") for r in seed.get(k, [])}
    return out | {"seed": seed | {"found": [r for r in seed.get("found", []) if r.get("kind") not in mine]}}


class Ctx:
    """One workspace: the folder holding `.argus/`. Long-lived on the daemon, so files are re-read when they change
    and each thread gets its own store connection."""

    def __init__(self, workspace: Path, *, data_dir: Path | None = None) -> None:
        self.workspace = workspace
        self.argus_dir = workspace / ".argus"
        self.approvals_dir = self.argus_dir / "approvals"
        self.views_dir = self.argus_dir / "views"
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        self.data_dir = data_dir or Path(xdg) / "argus"
        key = hashlib.sha256(os.fsencode(workspace.resolve())).hexdigest()
        self.profile = self.data_dir / "workspace-profiles" / key
        self._local = local()
        self._notices: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("notices", default=None)
        self.upgrades: list[str] = []
        self._files: dict[str, tuple[object, object]] = {}
        self.discovered_error = ""  # why discovered.json was left out of the config, when it was
        self.browser: BrowserLifecycle | None = None

    @classmethod
    def find(cls, start: Path, *, data_dir: Path | None = None) -> "Ctx":
        for folder in (start, *start.parents):
            if (folder / ".argus").is_dir():
                return cls(folder, data_dir=data_dir)
        raise Unavailable(f"no .argus/ folder at or above {start}", next_step="create .argus/config.toml")

    def _read[T](self, name: str, parse: Callable[[str], T], hint: str) -> T:
        path = self.argus_dir / name
        try:
            key = [(st.st_mtime_ns, st.st_size) for st in (path.stat(), *self._discovered_stat())]
            if (cached := self._files.get(name)) is None or cached[0] != key:
                self._files[name] = (key, parse(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            raise Unavailable(f"{path} is missing", next_step=hint) from None
        except ValueError as e:
            raise Unavailable(str(e), next_step=f"fix {path}") from None
        return cast(T, self._files[name][1])

    def _discovered_stat(self) -> list[os.stat_result]:
        with contextlib.suppress(FileNotFoundError):
            return [(self.argus_dir / DISCOVERED).stat()]
        return []

    def _config(self, text: str) -> WorkspaceConfig:
        """config.toml over discovered.json. A discovered.json that is broken, or that makes the config invalid, is
        left out (admin doctor says so): it never blocks a command."""
        self.discovered_error = ""
        if not self._discovered_stat():
            return parse_config(text)
        try:
            found = json.loads((self.argus_dir / DISCOVERED).read_text(encoding="utf-8"))
            return parse_config(text, lambda doc: over(found, doc))
        except (ValueError, AttributeError, TypeError) as e:
            cfg = parse_config(text)
            self.discovered_error = f"{DISCOVERED} ignored: {e}"
            return cfg

    @property
    def config(self) -> WorkspaceConfig:
        return self._read("config.toml", self._config, "create .argus/config.toml")

    def manual_build(self) -> EnvReport | None:
        """Read the current manual entries before a write, without contacting the app."""
        env = self.config.env
        return assess(env, None, None, session=False) if env.manual_builds is not None else None

    @property
    def policy(self) -> GuardPolicy:
        return self._read("guard_policy.json", parse_policy, "argus admin setup")

    @property
    def notices(self) -> list[str]:
        notes = self._notices.get()
        if notes is None:
            notes = []
            self._notices.set(notes)
        return notes

    def agent(self, role: str) -> str:
        try:
            return agents.applied(self.workspace, role)
        except ValueError as exc:
            raise Refused(str(exc)) from None

    def ticket(self, key: str) -> hydrator.Ticket:
        try:
            ticket, notices = hydrator.ticket_with_notices(jira.view_for(key, self.config.jira))
        except jira.JiraError as e:
            raise hydrator.HydrateError(str(e)) from e
        self.notices.extend(notices)
        return ticket

    def run_summary(self, run_id: str, *, with_events: bool = False) -> summary.StatusSummary:
        cfg = self.config
        return summary.status(
            self.db(),
            run_id,
            with_events=with_events,
            max_explorers=cfg.browser.max_explorers,
            qa_tenant_id=cfg.app.qa_tenant_id,
        )

    def db(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            try:
                conn = self._local.conn = db.connect(self.argus_dir / STORE_FILE, notice=self.upgrades.append)
            except Unfinished as e:
                raise Unavailable(str(e), next_step="/argus:update") from None
            except db.SchemaError as e:
                raise Unavailable(
                    str(e),
                    next_step=f"argus admin daemon-stop, then move {STORE_FILE} and its -wal and -shm files out "
                    f"of {self.argus_dir} to keep them, then start a new store with argus map sync",
                ) from None
        return conn

    def close(self) -> None:
        """Close this thread's store connection."""
        if (conn := getattr(self._local, "conn", None)) is not None:
            conn.close()
            self._local.conn = None

    @cached_property
    def cas(self) -> CAS:
        return CAS(self.argus_dir / "cas")

    @cached_property
    def vault(self) -> Vault:
        return Vault(self.argus_dir / "vault", self.data_dir)


def write_file(path: Path, text: str) -> Path:
    """Write a file whole or not at all (a 0600 temp file renamed over it), making its folder; returns its path."""
    return atomic_write(path, text.encode("utf-8"))


Handler = Callable[[Ctx, Args], Reply | str]
AsyncHandler = Callable[[Ctx, Args], Awaitable[Reply | str]]


def reply_for(e: Failure) -> Reply:
    err = f"argus: {e.reason}\n" + (f"next: {e.next_step}\n" if e.next_step else "")
    return Reply(err=mask(err), exit=e.exit)


def books_tokens(ctx: Ctx, op: str, r: Reply) -> bool:
    """Whether the reply gets a cli_output token_ledger row: a successful output, from a booked op, in a workspace
    that has a store (a booking never creates one)."""
    return (
        r.exit == EXIT_OK
        and bool(r.out)
        and not cli.OPS[op][1] & cli.UNBOOKED
        and (ctx.argus_dir / STORE_FILE).exists()
    )


def book_cli_tokens(ctx: Ctx, op: str, r: Reply) -> Reply:
    """The cli_output row for what the reply shows the model. A failed booking never changes the reply."""
    if books_tokens(ctx, op, r):
        with contextlib.suppress(sqlite3.Error, Failure), db.write(conn := ctx.db()):
            events.record_tokens(conn, TokenKind.CLI_OUTPUT, est_tokens(r.out))
    return r


def _done(result: Reply | str) -> Reply:
    r = Reply(out=result) if isinstance(result, str) else result
    out = r.out if not r.out or r.out.endswith("\n") else r.out + "\n"  # the next shell prompt starts on its own line
    return msgspec.structs.replace(r, out=mask(out), err=mask(r.err))


def _failed(e: Exception) -> Reply:
    return reply_for(e if isinstance(e, Failure) else Failure(f"internal error: {type(e).__name__}: {e}"))


def _noted(ctx: Ctx, r: Reply) -> Reply:
    """The reply with what opening the store did (an upgrade) first on stderr."""
    notes = ctx.notices.copy()
    ctx.notices.clear()
    with contextlib.suppress(IndexError):  # pop until empty: another thread's reply may take a notice first
        while True:
            notes.append(ctx.upgrades.pop(0))
    return msgspec.structs.replace(r, err=mask("".join(f"{n}\n" for n in notes)) + r.err) if notes else r


def invoke(
    handler: Handler, ctx: Ctx, argv: Sequence[str], *, stdin: bytes | None = None, cwd: Path | None = None
) -> Reply:
    token = ctx._notices.set([])
    try:
        return _noted(ctx, _done(handler(ctx, Args(argv, stdin=stdin, cwd=cwd))))
    except Exception as e:
        return _noted(ctx, _failed(e))
    finally:
        ctx._notices.reset(token)


async def ainvoke(
    handler: AsyncHandler, ctx: Ctx, argv: Sequence[str], *, stdin: bytes | None = None, cwd: Path | None = None
) -> Reply:
    token = ctx._notices.set([])
    try:
        return _noted(ctx, _done(await handler(ctx, Args(argv, stdin=stdin, cwd=cwd))))
    except Exception as e:
        return _noted(ctx, _failed(e))
    finally:
        ctx._notices.reset(token)


def checked_base(ctx: Ctx) -> str:
    """app.base_url, refused unless a guard_policy.json staging host admits it."""
    base = ctx.config.app.base_url
    if not base or not any(host_allowed(h, urlsplit(base).netloc) for h in ctx.policy.staging_hosts):
        raise Refused(f"app.base_url {base!r} is not in guard_policy.json staging_hosts", next_step="argus admin setup")
    return base
