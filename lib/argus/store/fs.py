"""Private filesystem hardening primitives shared by Approvals, CAS, Vault, Warm profiles, and `admin doctor`.

Descriptor-safe directory creation/verification (`O_DIRECTORY | O_NOFOLLOW` + `fstat`/`fchmod`), non-blocking bounded
regular-file reads (`O_NOFOLLOW | O_NONBLOCK`), atomic replace, exclusive create-if-absent (`mkstemp` + `os.link`),
single-segment safe-name checks, and non-mutating path inspection."""

import contextlib
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class PathError(Exception):
    """A path failed private directory, regular-file, mode, ownership, or safe-name checks."""


def is_safe_name(name: str) -> bool:
    """Single path segment of 1-64 letters, digits, '.', '_' or '-', starting with a letter or digit."""
    return bool(SAFE_NAME.fullmatch(name))


def ensure_private_dir(path: Path, *, loose_mask: int = 0o077, tighten: bool = False, what: str = "") -> None:
    """Ensure `path` is a real directory (never a symlink) owned by this user with acceptable permissions.
    Creates `path` (and missing parents) at mode 0700 when absent. When `tighten=True`, applies `fchmod(0o700)`
    through the opened descriptor; otherwise rejects any bit in `loose_mask`."""
    label = f"{what} {path}" if what else str(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise PathError(f"{label} must be a folder, not a symlink") from None
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid():
            raise PathError(f"{label} belongs to another user")
        if tighten:
            os.fchmod(fd, 0o700)
        elif stat.S_IMODE(st.st_mode) & loose_mask:
            raise PathError(
                f"{label} is wider than {0o777 & ~loose_mask:04o}; make it a folder of yours and run chmod 700 on it"
            )
    finally:
        os.close(fd)


def read_regular(path: Path, limit: int, *, exact_mode: int | None = None, loose_mask: int | None = None) -> bytes:
    """Read at most `limit` bytes from a regular file without following symlinks or blocking on a FIFO.
    Propagates FileNotFoundError when absent; raises PathError for symlinks, FIFOs, wrong owner, or loose modes."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise PathError(f"cannot open {path}: {e.strerror}") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PathError(f"{path} is not a regular file")
        mode = stat.S_IMODE(st.st_mode)
        if (exact_mode is not None or loose_mask is not None) and st.st_uid != os.getuid():
            raise PathError(f"{path} is not owned by this user")
        if exact_mode is not None and mode != exact_mode:
            raise PathError(f"{path} must have mode {exact_mode:04o}")
        if loose_mask is not None and mode & loose_mask:
            raise PathError(f"{path} is wider than {0o777 & ~loose_mask:04o}")
        return f.read(limit)


def atomic_write(dest: Path, data: bytes, *, create_parents: bool = True) -> Path:
    """Write a file whole or not at all (a 0600 temp file renamed over it)."""
    if create_parents:
        dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return dest


def exclusive_create(dest: Path, data: bytes, *, prefix: str = ".tmp-") -> bool:
    """Create `dest` atomically from a 0600 temp file via `os.link`; returns False if `dest` already exists."""
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=prefix)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        try:
            os.link(tmp, dest)
            return True
        except FileExistsError:
            return False
    finally:
        os.unlink(tmp)


def inspect_private(path: Path, *, is_dir: bool, exact_mode: int | None = None, loose_mask: int | None = None) -> bool:
    """Non-mutating check for `admin doctor`: True if absent, or a real file/folder owned by this user meeting mode."""
    if not os.path.lexists(path):
        return True
    st = path.lstat()
    right_kind = stat.S_ISDIR(st.st_mode) if is_dir else stat.S_ISREG(st.st_mode)
    if not right_kind or st.st_uid != os.getuid():
        return False
    mode = stat.S_IMODE(st.st_mode)
    if exact_mode is not None:
        return mode == exact_mode
    return loose_mask is None or not (mode & loose_mask)


def describe_path(path: Path) -> str:
    """What `admin doctor` saw at `path`, so nobody needs to inspect it via a shell."""
    if not os.path.lexists(path):
        return f"{path}: absent"
    if path.is_symlink():
        return f"{path}: a symlink"
    st = path.lstat()
    kind = "folder" if stat.S_ISDIR(st.st_mode) else "regular file" if stat.S_ISREG(st.st_mode) else "special file"
    owner = "yours" if st.st_uid == os.getuid() else f"owned by uid {st.st_uid}"
    return f"{path}: {kind}, mode {stat.S_IMODE(st.st_mode):04o}, {owner}"


def git(root: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def regular(root: Path, rel: str) -> bool:
    """A regular file, or a link to one inside the repo. Dangling and escaping links are skipped."""
    real = os.path.realpath(root / rel)
    return real.startswith(os.path.realpath(root) + os.sep) and os.path.isfile(real)  # a root may be a link
