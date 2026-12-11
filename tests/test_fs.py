"""Private filesystem primitives (`argus.store.fs`): descriptor-safe directories, bounded non-blocking reads,
atomic writes, exclusive creates, safe names, and non-mutating inspection."""

import os
import signal
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from argus.store import fs


def at_once[T](call: Callable[[], T]) -> T:
    """Run `call`, failing instead of hanging when it blocks (opening a FIFO for reading waits for a writer)."""

    def hung(*_: object) -> None:
        pytest.fail("the call blocked")

    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(5)
    try:
        return call()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_is_safe_name_accepts_single_segments_and_rejects_traversal() -> None:
    assert fs.is_safe_name("admin") and fs.is_safe_name("user_1.beta-2") and fs.is_safe_name("a" * 64)
    for bad in ("", ".", "..", ".hidden", "../x", "a/b", "a\\b", "a\x00b", "x" * 65, "a b", "ü"):
        assert not fs.is_safe_name(bad), bad


def test_ensure_private_dir_creates_rejects_symlinks_and_enforces_or_tightens_mode(tmp_path: Path) -> None:
    d = tmp_path / "nested" / "vault"
    old = os.umask(0)
    try:
        fs.ensure_private_dir(d, what="vault")
    finally:
        os.umask(old)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    d.chmod(0o755)
    with pytest.raises(fs.PathError, match="wider than 0700"):
        fs.ensure_private_dir(d, loose_mask=0o077, what="vault")
    fs.ensure_private_dir(d, loose_mask=0o022)  # readable by others, not writable
    fs.ensure_private_dir(d, tighten=True)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700

    real = tmp_path / "real"
    real.mkdir(mode=0o755)
    real.chmod(0o755)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(fs.PathError, match="symlink"):
        fs.ensure_private_dir(link, tighten=True, what="folder")
    assert stat.S_IMODE(real.stat().st_mode) == 0o755


def test_read_regular_enforces_mode_limit_and_refuses_symlinks_and_fifos(tmp_path: Path) -> None:
    p = tmp_path / "secret.bin"
    fs.atomic_write(p, b"0123456789")
    assert fs.read_regular(p, 4, exact_mode=0o600) == b"0123"
    assert fs.read_regular(p, 64, loose_mask=0o177) == b"0123456789"
    p.chmod(0o640)
    with pytest.raises(fs.PathError, match="0600"):
        fs.read_regular(p, 64, exact_mode=0o600)
    with pytest.raises(fs.PathError, match="wider than 0600"):
        fs.read_regular(p, 64, loose_mask=0o177)
    p.chmod(0o400)
    assert fs.read_regular(p, 64, loose_mask=0o177) == b"0123456789"
    with pytest.raises(fs.PathError, match="0600"):
        fs.read_regular(p, 64, exact_mode=0o600)

    link = tmp_path / "link.bin"
    link.symlink_to(p)
    with pytest.raises(fs.PathError):
        fs.read_regular(link, 64)

    fifo = tmp_path / "pipe"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(fs.PathError, match="not a regular file"):
        at_once(lambda: fs.read_regular(fifo, 64, exact_mode=0o600))

    with pytest.raises(FileNotFoundError):
        fs.read_regular(tmp_path / "absent", 64)


def test_atomic_write_and_exclusive_create_leave_0600_and_no_temp_files(tmp_path: Path) -> None:
    old = os.umask(0)
    try:
        dest = fs.atomic_write(tmp_path / "sub" / "file.bin", b"first")
        assert dest.read_bytes() == b"first" and stat.S_IMODE(dest.stat().st_mode) == 0o600
        fs.atomic_write(dest, b"second", create_parents=False)
        assert dest.read_bytes() == b"second" and stat.S_IMODE(dest.stat().st_mode) == 0o600

        key = tmp_path / "sub" / "vault.key"
        assert fs.exclusive_create(key, b"k1", prefix=".key-") is True
        assert fs.exclusive_create(key, b"k2", prefix=".key-") is False
        assert key.read_bytes() == b"k1" and stat.S_IMODE(key.stat().st_mode) == 0o600
    finally:
        os.umask(old)
    assert sorted(p.name for p in (tmp_path / "sub").iterdir()) == ["file.bin", "vault.key"]


def test_inspect_private_and_describe_path_never_mutate(tmp_path: Path) -> None:
    absent = tmp_path / "missing"
    assert fs.inspect_private(absent, is_dir=True, exact_mode=0o700)
    assert fs.describe_path(absent) == f"{absent}: absent"

    d = tmp_path / "dir"
    d.mkdir(mode=0o755)
    d.chmod(0o755)
    assert not fs.inspect_private(d, is_dir=True, loose_mask=0o077)
    assert fs.inspect_private(d, is_dir=True, loose_mask=0o022)
    assert not fs.inspect_private(d, is_dir=False, exact_mode=0o755)
    assert fs.describe_path(d) == f"{d}: folder, mode 0755, yours"

    f = tmp_path / "key"
    fs.atomic_write(f, b"x")
    assert fs.inspect_private(f, is_dir=False, exact_mode=0o600)
    assert not fs.inspect_private(f, is_dir=True, exact_mode=0o600)
    assert fs.describe_path(f) == f"{f}: regular file, mode 0600, yours"

    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "gone")
    assert not fs.inspect_private(dangling, is_dir=True, exact_mode=0o700)
    assert not fs.inspect_private(dangling, is_dir=False, exact_mode=0o600)
    assert fs.describe_path(dangling) == f"{dangling}: a symlink"
