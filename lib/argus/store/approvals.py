"""Single-use approval tokens for Jira writes: .argus/approvals/<token_id>.json, mode 0600, five minutes. The
folder appears with the first token; a Run's plan approval is a `gate.approved` Run event, never a token.

mint() runs after the human's permission click. check() is what the guard does before the publish command
runs; it never removes the file. consume() verifies the payload hash and then unlinks: the unlink is the
one atomic step, so of two racing publishers exactly one proceeds.
"""

import os
import stat
import tempfile
from pathlib import Path

import msgspec

from argus.core.enums import DraftAction
from argus.core.ids import TOKEN_ID_RE, new_token_id
from argus.core.models import ApprovalToken
from argus.core.policy import APPROVAL_TTL_MS
from argus.store.db import now_ms

TTL_MS = APPROVAL_TTL_MS
_decode = msgspec.json.Decoder(ApprovalToken).decode


class ApprovalError(Exception):
    pass


def _path(directory: Path, token_id: str) -> Path:
    if not TOKEN_ID_RE.fullmatch(token_id):
        raise ApprovalError("malformed token id")
    return directory / f"{token_id}.json"


def _private_dir(directory: Path) -> None:
    """Make `directory` 0700 (mkdir leaves an existing one's mode as it was) through a handle that never follows a
    symlink; ApprovalError when it is a symlink, not a folder, or another user's."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise ApprovalError(f"{directory} must be a folder, not a symlink") from None
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise ApprovalError(f"{directory} belongs to another user")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _read(p: Path) -> bytes:
    """A token file's bytes, opened without following a symlink or waiting on a FIFO's writer. ApprovalError
    unless it is a regular file of this user's with mode 0600."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ApprovalError("no such token: it was never minted, already used, or swept") from None
    except OSError:
        raise ApprovalError("token file is not a private regular file owned by this user") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.getuid():
            raise ApprovalError("token file is not a private regular file owned by this user")
        return f.read(65536)


def mint(directory: Path, draft_id: str, action: DraftAction, target_key: str, payload_sha256: str) -> ApprovalToken:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_dir(directory)
    token = ApprovalToken(
        token_id=new_token_id(),
        draft_id=draft_id,
        action=action,
        target_key=target_key,
        payload_sha256=payload_sha256,
        expires_ms=now_ms() + TTL_MS,
    )
    # Write a private temp file, then link it into place: a sweep never sees a half-written token.
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(msgspec.json.encode(token))
        os.link(tmp, _path(directory, token.token_id))
    finally:
        os.unlink(tmp)
    return token


def check(directory: Path, token_id: str, draft_id: str, action: DraftAction, target_key: str) -> ApprovalToken:
    """Raises ApprovalError unless the token exists, is private, unexpired and names this draft, action and target."""
    data = _read(_path(directory, token_id))
    try:
        token = _decode(data)
    except msgspec.DecodeError:  # ValidationError included
        raise ApprovalError("token file is malformed") from None
    if token.token_id != token_id or token.expires_ms <= now_ms():
        raise ApprovalError("token expired")
    if token.draft_id != draft_id or token.action is not action or token.target_key != target_key:
        raise ApprovalError("token was minted for a different draft, action or target")
    return token


def consume(
    directory: Path, token_id: str, draft_id: str, action: DraftAction, target_key: str, payload_sha256: str
) -> ApprovalToken:
    """Validate, compare the payload hash, then unlink. Only the caller whose unlink succeeds may write."""
    token = check(directory, token_id, draft_id, action, target_key)
    if token.payload_sha256 != payload_sha256:
        raise ApprovalError("the draft changed after it was approved")
    try:
        _path(directory, token_id).unlink()
    except FileNotFoundError:
        raise ApprovalError("token already used") from None
    return token


def sweep(directory: Path, token_id: str | None = None) -> int:
    """Remove the named token if it is still there, and every expired one. Returns how many were removed."""
    removed = 0
    if directory.is_symlink() or not directory.is_dir():  # never sweep a folder a link leads to
        return removed
    if token_id and TOKEN_ID_RE.fullmatch(token_id):
        try:
            _path(directory, token_id).unlink()
            removed += 1
        except FileNotFoundError:
            pass
    t = now_ms()
    for p in directory.glob("*.json"):
        try:
            expired = _decode(_read(p)).expires_ms <= t
        except (msgspec.DecodeError, OSError, ApprovalError):
            expired = True  # unreadable, malformed, a link or not private: never valid
        if expired:
            p.unlink(missing_ok=True)
            removed += 1
    return removed
