"""Jira Drafts: the staged payload of a Jira write and its hash (spec section 7). Only a STAGED Draft moves on,
to PUBLISHED or FAILED; a failed publish needs a new Draft and a new approval. A publish first claims the Draft
(`claim`), so it is published once however many approvals name it."""

import hashlib
import sqlite3

import msgspec

from argus.core.enums import DraftAction, DraftStatus
from argus.core.ids import new_id
from argus.core.models import Draft, JsonValue, decode_json_object
from argus.store.db import now_ms

_encode_sorted = msgspec.json.Encoder(order="sorted").encode
_COLS = (
    "draft_id, action, target_key, run_id, bug_id, payload, payload_sha256, status, result_key, created_ms,"
    " published_ms"
)


def payload_sha256(payload: dict[str, JsonValue]) -> str:
    """SHA-256 hex of the compact JSON with keys sorted at every level: the hash an approval token carries."""
    return hashlib.sha256(_encode_sorted(payload)).hexdigest()


def stage(
    conn: sqlite3.Connection,
    action: DraftAction,
    target_key: str,
    payload: dict[str, JsonValue],
    *,
    run_id: str | None = None,
    bug_id: str | None = None,
    ts_ms: int | None = None,
) -> Draft:
    """A new STAGED Draft. A create_bug Draft names its bug, which publishing files."""
    if not target_key:
        raise ValueError("a draft needs a target_key: the project key or ticket key")
    if action is DraftAction.CREATE_BUG and not bug_id:
        raise ValueError("a create_bug draft needs the bug_id it files")
    ts = ts_ms or now_ms()
    draft = Draft(
        draft_id=new_id("draft", ts),
        action=action,
        target_key=target_key,
        payload=payload,
        payload_sha256=payload_sha256(payload),
        created_ms=ts,
        run_id=run_id,
        bug_id=bug_id,
    )
    conn.execute(
        "INSERT INTO jira_drafts(draft_id, action, target_key, run_id, bug_id, payload, payload_sha256, created_ms)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (
            draft.draft_id,
            action.value,
            target_key,
            run_id,
            bug_id,
            _encode_sorted(payload).decode(),
            draft.payload_sha256,
            ts,
        ),
    )
    return draft


def get(conn: sqlite3.Connection, draft_id: str) -> Draft | None:
    r = conn.execute(f"SELECT {_COLS} FROM jira_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
    return _draft(r) if r else None


def for_bug(conn: sqlite3.Connection, bug_id: str, checked: bool) -> Draft | None:
    row = conn.execute(
        "SELECT draft_id,status,uncertain FROM jira_drafts WHERE bug_id=? AND action='create_bug'"
        " ORDER BY status='STAGED' DESC,created_ms DESC,draft_id DESC LIMIT 1",
        (bug_id,),
    ).fetchone()
    if row and row["status"] == "STAGED":
        return get(conn, row["draft_id"])
    if row and row["uncertain"] and not checked:
        raise ValueError("check Jira first, then use --confirmed-absent if the bug is missing")
    return None


def comment(conn: sqlite3.Connection, run_id: str, restage: bool, checked: bool) -> Draft | None:
    row = conn.execute(
        "SELECT draft_id,uncertain FROM jira_drafts WHERE run_id=? AND action='comment'"
        " ORDER BY created_ms DESC,draft_id DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if not row:
        if restage:
            raise ValueError("no comment to restage")
        return None
    old = get(conn, row["draft_id"])
    if not restage or not old:
        return old
    if old.status is not DraftStatus.FAILED:
        raise ValueError("only failed comments can be restaged")
    if row["uncertain"] and not checked:
        raise ValueError("check Jira first, then use --confirmed-absent if the comment is missing")
    return stage(conn, old.action, old.target_key, old.payload, run_id=run_id, ts_ms=max(now_ms(), old.created_ms + 1))


def staged(conn: sqlite3.Connection) -> list[Draft]:
    """Every STAGED Draft, oldest first: those waiting for a preview, an approval and a publish."""
    rows = conn.execute(f"SELECT {_COLS} FROM jira_drafts WHERE status = 'STAGED' ORDER BY created_ms, draft_id")
    return [_draft(r) for r in rows]


def _draft(r: sqlite3.Row) -> Draft:
    # columns in _COLS order
    draft_id, action, target_key, run_id, bug_id, payload, sha, status, result_key, created_ms, published_ms = r
    return Draft(
        draft_id=draft_id,
        action=DraftAction(action),
        target_key=target_key,
        run_id=run_id,
        bug_id=bug_id,
        payload=decode_json_object(payload),
        payload_sha256=sha,
        status=DraftStatus(status),
        result_key=result_key,
        created_ms=created_ms,
        published_ms=published_ms,
    )


def claim(conn: sqlite3.Connection, draft_id: str, *, ts_ms: int | None = None) -> bool:
    """Take a STAGED Draft for publishing: published_ms is set while the status stays STAGED, so a second publish
    of it (with another approval) stops before it writes. False when it is not STAGED or already claimed."""
    cur = conn.execute(
        "UPDATE jira_drafts SET published_ms = ? WHERE draft_id = ? AND status = 'STAGED' AND published_ms IS NULL",
        (ts_ms or now_ms(), draft_id),
    )
    return cur.rowcount == 1


def release(conn: sqlite3.Connection, draft_id: str) -> None:
    """Give back a claim whose approval was refused, so the Draft can be published with a good one."""
    conn.execute("UPDATE jira_drafts SET published_ms = NULL WHERE draft_id = ? AND status = 'STAGED'", (draft_id,))


def mark_published(conn: sqlite3.Connection, draft_id: str, result_key: str, *, ts_ms: int | None = None) -> None:
    """Record the key Jira returned. For create_bug the bug also takes the key and becomes FILED.
    Must run inside a write transaction, so the Draft and the bug change together."""
    if not conn.in_transaction:
        raise RuntimeError("mark_published changes the draft and its bug inside one write transaction")
    row = conn.execute(
        "UPDATE jira_drafts SET status = 'PUBLISHED', result_key = ?, published_ms = ?"
        " WHERE draft_id = ? AND status = 'STAGED' RETURNING action, bug_id",
        (result_key, ts_ms or now_ms(), draft_id),
    ).fetchone()
    if not row:
        raise ValueError(f"draft {draft_id} is not STAGED")
    if row["action"] == DraftAction.CREATE_BUG.value and row["bug_id"]:
        conn.execute("UPDATE bugs SET jira_key = ?, status = 'FILED' WHERE bug_id = ?", (result_key, row["bug_id"]))


def mark_failed(conn: sqlite3.Connection, draft_id: str, *, uncertain: bool = False) -> None:
    """A failed Draft (claimed or not) keeps no published_ms."""
    if not conn.execute(
        "UPDATE jira_drafts SET status = 'FAILED', published_ms = NULL, uncertain=? WHERE"
        " draft_id = ? AND status = 'STAGED'"
        " RETURNING draft_id",
        (int(uncertain), draft_id),
    ).fetchone():
        raise ValueError(f"draft {draft_id} is not STAGED")
