"""Jira through the `acli` binary (spec section 7): synchronous subprocess calls, no shell, no stored credential.

Reads are automatic. A write happens only in `publish`, after an approval token for exactly this Draft's payload
is consumed. This module runs on the no-daemon path: it imports neither asyncio nor playwright.
"""

import fcntl
import os
import re
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import msgspec

from argus.core.config import FIELD_ID, JiraConfig
from argus.core.enums import DraftAction, DraftStatus
from argus.core.ids import TICKET_KEY_RE
from argus.core.models import JsonValue, RawTicket, TicketSummary
from argus.store import approvals, db, drafts, fs

TIMEOUT_S = 60.0
KEY_BATCH = 50  # FILED keys per `key in (...)` search: one failing batch spares the rest
VIEW_FIELDS = ("summary", "description", "comment")  # what the hydrator reads besides the mapped fields
_NOT_FOUND = "issue does not exist or you do not have permission to see it"  # Jira's words, lower-cased


class JiraError(Exception):
    def __init__(self, message: str, *, output: str = "") -> None:
        super().__init__(message)
        self.output = output  # all acli printed, when it ran and failed


# ---------------------------------------------------------------- argv templates: the only place acli flags live


def _view_argv(key: str, fields: Sequence[str] = ()) -> list[str]:
    # `--fields <a,b>` returns those fields (view's help: "any work item field", with `--fields summary,comment`
    # as its own example; its default set holds no custom one). Always passed, so the ticket's comments come with
    # the one read. UNVERIFIED on a real site: the reply's shape for custom field ids and for `comment`.
    return ["jira", "workitem", "view", key, "--fields", ",".join(dict.fromkeys([*VIEW_FIELDS, *fields])), "--json"]


def _search_argv(jql: str) -> list[str]:
    return ["jira", "workitem", "search", "--jql", jql, "--paginate", "--json"]  # every result, not the first page


def _create_argv(payload_file: Path) -> list[str]:
    return ["jira", "workitem", "create", "--from-json", str(payload_file)]


def _comment_argv(key: str, body_file: Path) -> list[str]:
    # `comment` is a group; `comment create` reads the body (plain text or ADF) from --body-file. Never --edit-last
    # (it rewrites an older comment) or --editor (it waits on a terminal). tests/test_acli_contract.py pins these.
    return ["jira", "workitem", "comment", "create", "--key", key, "--body-file", str(body_file)]


# ---------------------------------------------------------------- reads


def not_found(err: JiraError) -> bool:
    """Did acli fail because the issue does not exist (or this user may not see it)? Jira does not tell the two
    apart. A `key in (...)` search fails so only when none of its keys exists; a view, for its one key."""
    return _NOT_FOUND in f"{err}\n{err.output}".lower()


def view(key: str, fields: Sequence[str] = (), *, timeout_s: float = TIMEOUT_S) -> JsonValue:
    """The issue's JSON, with these field ids too ([jira.fields]). JiraError for any failure; not_found(e) holds
    when Jira has no such issue."""
    _check_keys([key])
    if bad := [f for f in fields if not FIELD_ID.fullmatch(f)]:
        raise JiraError(f"not a field id: {bad[0]!r}")
    try:
        return _parse_json(_run(_view_argv(key, fields), timeout_s))
    except JiraError as e:
        if not not_found(e):
            raise
        raise JiraError(f"{key} was not found in Jira (or you may not see it)", output=e.output) from None


def _all_argv(key: str) -> list[str]:
    # `--fields '*all'` is in view's help. UNVERIFIED: what the reply holds on a real site (a `names` map or not).
    return ["jira", "workitem", "view", key, "--fields", "*all", "--json"]


def field_list(key: str, *, timeout_s: float = TIMEOUT_S) -> list[tuple[str, str, JsonValue]]:
    """(id, name, value) of every field one ticket shows: Jira's field list as far as acli gives it (it has no
    field-list command). The name is the id when the reply names no fields; an unknown reply shape raises JiraError."""
    _check_keys([key])
    raw = _obj(_parse_json(_run(_all_argv(key), timeout_s)))
    if not isinstance(raw.get("fields"), dict):
        raise JiraError("Unexpected Jira field list. Field discovery was incomplete.")
    names = _obj(raw.get("names"))
    return [(k, str(names.get(k) or k), v) for k, v in sorted(_obj(raw.get("fields")).items())]


def search(jql: str, *, timeout_s: float = TIMEOUT_S) -> JsonValue:
    if jql.lstrip().startswith("-"):  # no JQL starts so; acli could read it as a flag
        raise JiraError(f"JQL may not start with '-': {_clip(jql)!r}")
    return _parse_json(_run(_search_argv(jql), timeout_s))


def _issues(found: JsonValue) -> list[JsonValue]:
    items = found.get("issues") if isinstance(found, dict) else found
    if not isinstance(items, list) or any(not isinstance(i, dict) or not isinstance(i.get("key"), str) for i in items):
        raise JiraError("Unexpected Jira search reply. Results may be incomplete.")
    if isinstance(found, dict) and (
        found.get("isLast") is False
        or found.get("nextPageToken")
        or (isinstance(total := found.get("total"), int) and total > len(items))
    ):
        raise JiraError("Incomplete Jira search page. Check pagination.")
    return items


def search_keys(keys: Sequence[str], *, timeout_s: float = TIMEOUT_S) -> tuple[list[JsonValue], list[str]]:
    """One `key in (...)` search: (the issues Jira returned, the keys asked for that it did not return, in order).
    acli drops a missing key from a list silently (exit 0), so a not-found failure means none of them exists.
    Any other failure raises JiraError."""
    _check_keys(keys)
    if not keys:
        return [], []
    try:
        found = search(f"key in ({', '.join(keys)})", timeout_s=timeout_s)
    except JiraError as e:
        if not not_found(e):
            raise
        return [], list(keys)
    issues = _issues(found)
    got = {i.get("key") for i in issues if isinstance(i, dict)}
    return issues, [k for k in keys if k not in got]


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def decode_tickets(found: JsonValue) -> list[TicketSummary]:
    """The tickets `acli jira workitem search --json` printed: a list, or an object holding one under 'issues'."""
    out: list[TicketSummary] = []
    for item in _issues(found):
        fields, key = _obj(_obj(item).get("fields")), _obj(item).get("key")
        state = _obj(fields.get("status"))
        if isinstance(key, str):
            done = _obj(state.get("statusCategory")).get("key") == "done"
            summary, status = str(fields.get("summary") or ""), str(state.get("name") or "-")
            out.append(TicketSummary(key=key, summary=summary, status=status, done=done))
    return out


def view_for(key: str, cfg: JiraConfig, *, timeout_s: float | None = None) -> RawTicket:
    """Read one ticket with the workspace's mapped [jira.fields] always paired onto the reply."""
    mapped = cfg.fields.mapped()
    ids = list(mapped.values())
    raw = view(key, ids) if timeout_s is None else view(key, ids, timeout_s=timeout_s)
    return RawTicket(raw=raw, fields=mapped)


def search_tickets(jql: str, *, timeout_s: float | None = None) -> list[TicketSummary]:
    return decode_tickets(search(jql) if timeout_s is None else search(jql, timeout_s=timeout_s))


def search_text(words: str, cfg: JiraConfig, *, timeout_s: float | None = None) -> list[TicketSummary]:
    """A read-only JQL text search of the configured project, newest first; the words are one quoted string, its
    line breaks and runs of white space made single spaces."""
    text, key = " ".join(words.split()).replace("\\", "\\\\").replace('"', '\\"'), cfg.project_key
    jql = f'{f"project = {key} AND " if key else ""}text ~ "{text}" ORDER BY updated DESC'
    return search_tickets(jql, timeout_s=timeout_s)


def lookup_keys(
    keys: Sequence[str], *, batch_size: int | None = None, timeout_s: float | None = None
) -> tuple[list[TicketSummary], list[str], list[str]]:
    """Chunked `key in (...)` lookup: (decoded tickets, keys Jira does not have, per-chunk failure messages)."""
    if (step := batch_size or KEY_BATCH) < 0:
        raise ValueError(f"batch_size must be positive, not {step}")
    found_all: list[TicketSummary] = []
    missing: list[str] = []
    failed: list[str] = []
    for chunk in (keys[i : i + step] for i in range(0, len(keys), step)):
        try:
            issues, gone = search_keys(chunk) if timeout_s is None else search_keys(chunk, timeout_s=timeout_s)
        except JiraError as e:
            failed.append(f"{len(chunk)} key(s) from {chunk[0]}: {e}")
            continue
        found_all += decode_tickets(issues)
        missing += gone
    return found_all, missing, failed


# ---------------------------------------------------------------- the one write path


@contextmanager
def _publication_lock(directory: Path, *, recover: bool = False) -> Iterator[None]:
    """Publishers share the workspace lock. Recovery must exclude even a standalone publisher."""
    try:
        fs.ensure_private_dir(directory, tighten=True)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (fs.PathError, OSError) as exc:
        raise approvals.ApprovalError(str(exc)) from exc
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if recover else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except OSError as exc:
            raise JiraError(f"cannot lock approvals while publishing or reconciling: {exc}") from exc
        yield
    finally:
        os.close(fd)


def reconcile(conn: sqlite3.Connection, directory: Path, draft_id: str, published: str | None) -> str:
    """Record a human's confirmation after an interrupted publish. No Jira call."""
    with _publication_lock(directory, recover=True), db.write(conn):
        draft = drafts.get(conn, draft_id)
        if not draft or draft.status is not DraftStatus.STAGED or draft.published_ms is None:
            raise JiraError("only a claimed STAGED draft can be reconciled")
        create = draft.action is DraftAction.CREATE_BUG
        if published is not None:
            _check_keys([published])
            if (published.split("-")[0] if create else published) != draft.target_key:
                raise JiraError("ticket does not match the draft target")
            drafts.mark_published(conn, draft_id, published)
            return f"recorded {draft_id} as published on {published}"
        drafts.mark_failed(conn, draft_id, uncertain=True)
        retry = f"bug update {draft.bug_id} --stage" if create else f"run report {draft.run_id} --restage-comment"
        return f"marked {draft_id} FAILED. A retry needs fresh approval.\nnext: argus {retry} --confirmed-absent"


def publish(
    conn: sqlite3.Connection, approvals_dir: Path, draft_id: str, token_id: str, *, timeout_s: float = TIMEOUT_S
) -> str:
    """Spec section 7, step 5. Returns the Jira key (the created key, or the commented ticket's key).

    Raises ApprovalError, with the token untouched, when the token is unusable or the Draft's payload no longer
    matches it, and JiraError, the token untouched too, when the Draft's target is not a key of its kind. Once the
    token is consumed, any acli failure marks the Draft FAILED and raises JiraError.
    """
    with _publication_lock(approvals_dir):
        return _publish(conn, approvals_dir, draft_id, token_id, timeout_s)


def _publish(conn: sqlite3.Connection, approvals_dir: Path, draft_id: str, token_id: str, timeout_s: float) -> str:
    draft = drafts.get(conn, draft_id)
    if draft is None:
        raise JiraError(f"no such draft: {draft_id}")
    if draft.status is not DraftStatus.STAGED:
        raise approvals.ApprovalError(
            f"draft {draft_id} is {draft.status}, not STAGED: it was already published or failed"
        )
    create = draft.action is DraftAction.CREATE_BUG
    # never an acli flag; a project key is a ticket key without its '-<n>'
    if not TICKET_KEY_RE.fullmatch(f"{draft.target_key}-1" if create else draft.target_key):
        raise JiraError(f"draft {draft_id} targets {draft.target_key!r}, not a {'project' if create else 'ticket'} key")
    with db.write(conn):  # one claim per draft: a second approval for it cannot run acli again
        if (
            create
            and not conn.execute(
                "SELECT 1 FROM bugs WHERE bug_id=? AND status IN ('CONFIRMED','REGRESSED') "
                "AND NOT EXISTS(SELECT 1 FROM jira_drafts WHERE bug_id=? AND action='create_bug' AND status='STAGED' "
                "AND published_ms IS NOT NULL AND draft_id<>?)",
                (draft.bug_id, draft.bug_id, draft_id),
            ).fetchone()
        ):
            raise approvals.ApprovalError("bug is no longer eligible or already being filed")
        claimed = drafts.claim(conn, draft_id)
    if not claimed:
        raise approvals.ApprovalError(
            f"draft {draft_id} is being published, or a publish of it was cut short. "
            f"Check Jira before argus bug reconcile {draft_id}"
        )
    # a key of the draft's project only: never UTF-8, RFC-9110 or SHA-256 from acli's output
    key_re = re.compile(rf"\b{re.escape(draft.target_key.split('-')[0])}-[1-9][0-9]*\b")
    payload_file = None
    try:
        fd, name = tempfile.mkstemp(prefix="argus-jira-", suffix=".json" if create else ".txt")
        payload_file = Path(name)
        with os.fdopen(fd, "wb") as f:
            f.write(msgspec.json.encode(draft.payload) if create else _body(draft.payload).encode())
        approvals.consume(
            approvals_dir, token_id, draft_id, draft.action, draft.target_key, drafts.payload_sha256(draft.payload)
        )
    except BaseException as exc:
        with db.write(conn):
            if isinstance(exc, JiraError):
                drafts.mark_failed(conn, draft_id)
            else:
                drafts.release(conn, draft_id)
        if payload_file:
            payload_file.unlink(missing_ok=True)
        if isinstance(exc, OSError):
            raise JiraError(str(exc)) from exc
        raise
    try:
        if create:
            out = _run(_create_argv(payload_file), timeout_s)
            found = key_re.search(out)
            if not found:
                raise JiraError(f"acli printed no ticket key: {_clip(out)}")
            key = found.group()
        else:
            _run(_comment_argv(draft.target_key, payload_file), timeout_s)
            key = draft.target_key
    except (JiraError, OSError, UnicodeError) as exc:
        e = exc if isinstance(exc, JiraError) else JiraError(str(exc))
        uncertain = (
            "timed out" in str(e)
            or bool(key_re.search(e.output))
            or "no ticket key" in str(e)
            or not isinstance(exc, JiraError)
        )
        with db.write(conn):
            drafts.mark_failed(conn, draft_id, uncertain=uncertain)
        named = sorted(set(key_re.findall(e.output)) - {draft.target_key})  # e.g. created before a later error
        seen = f"; acli printed {', '.join(named)}: check Jira for it by hand" if named else ""
        retry = (
            f"argus bug update {draft.bug_id} --stage"
            if create
            else f"argus run report {draft.run_id} --restage-comment"
        )
        if uncertain:
            retry = f"check Jira first. Only if absent, use {retry} --confirmed-absent"
        raise JiraError(f"{e}{seen}; the approval is spent, so stage a new draft to try again. {retry}") from exc
    finally:
        payload_file.unlink(missing_ok=True)
    try:
        with db.write(conn):
            drafts.mark_published(conn, draft_id, key)
    except (sqlite3.Error, ValueError) as e:
        raise JiraError(
            f"{key} was written in Jira but draft {draft_id} could not be marked PUBLISHED: {e}. "
            f"Check Jira before argus bug reconcile {draft_id} --published {key}"
        ) from e
    return key


# ---------------------------------------------------------------- internals


def _check_keys(keys: Sequence[str]) -> None:
    if bad := [k for k in keys if not TICKET_KEY_RE.fullmatch(k)]:
        raise JiraError(f"not a ticket key: {bad[0]!r}")


def _body(payload: JsonValue) -> str:
    body = payload.get("body") if isinstance(payload, dict) else None
    if not isinstance(body, str) or not body.strip():
        raise JiraError("the comment draft has no text body")
    return body


def _run(argv: list[str], timeout_s: float) -> str:
    """Run acli and return stdout. acli can print an error body and still exit 0, so that counts as failure too."""
    try:
        done = subprocess.run(
            ["acli", *argv], capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL, check=False
        )
    except FileNotFoundError:
        raise JiraError("the acli binary was not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise JiraError(f"acli timed out after {timeout_s:g}s") from None
    out, printed = done.stdout.strip(), f"{done.stdout}\n{done.stderr}"
    if done.returncode != 0:
        raise JiraError(f"acli exited {done.returncode}: {_clip(done.stderr.strip() or out)}", output=printed)
    for message in (out, done.stderr.strip()):
        if message.removeprefix("✗").lstrip().startswith("Error"):
            raise JiraError(f"acli reported an error: {_clip(message)}", output=printed)
    return out


def _parse_json(out: str) -> JsonValue:
    try:
        parsed: JsonValue = msgspec.json.decode(out)
    except msgspec.DecodeError:
        raise JiraError("acli output is not JSON") from None
    return parsed


def _clip(text: str, limit: int = 300) -> str:
    return text if len(text) <= limit else text[:limit] + "..."
