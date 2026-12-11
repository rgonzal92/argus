"""The vault (spec section 8.1): small secrets, such as a persona's browser state, encrypted at rest.

Each entry is `<vault dir>/<name>.bin` holding a 12-byte nonce and a ChaCha20-Poly1305 ciphertext bound to
its name as associated data, so a file renamed to another entry fails to decrypt. The key is Scrypt of a
random secret and salt kept in a 0600 keyfile under the data directory. No OS keyring is ever consulted.
This module runs on the no-daemon path: it imports neither asyncio nor playwright.
"""

import contextlib
import os
import re
import stat
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

KEYFILE = "vault.key"
_SALT_LEN = 16
_SECRET_LEN = 32
_NONCE_LEN = 12
_TAG_LEN = 16
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class VaultError(Exception):
    pass


class Vault:
    def __init__(self, directory: Path, data_dir: Path) -> None:
        self._dir = directory
        self._keyfile = data_dir / KEYFILE
        self._key: bytes | None = None  # Scrypt is slow: derive once per instance

    # ------------------------------------------------------------------ public

    def put(self, name: str, data: bytes) -> None:
        _check_name(name)
        self._ensure_dir()
        nonce = os.urandom(_NONCE_LEN)
        blob = nonce + ChaCha20Poly1305(self._derived_key()).encrypt(nonce, data, name.encode())
        fd, tmp = tempfile.mkstemp(dir=self._dir, prefix=".tmp-")  # mkstemp is O_EXCL and 0600
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(blob)
            os.replace(tmp, self._dir / f"{name}.bin")
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, name: str) -> bytes:
        _check_name(name)
        self._ensure_dir()
        try:  # an entry is a browser state: one past 64 MiB is read cut short and fails as tampered
            blob = _read_regular(self._dir / f"{name}.bin", 64 << 20)[1]
        except FileNotFoundError:
            raise VaultError(f"no vault entry named {name!r}") from None
        if len(blob) < _NONCE_LEN + _TAG_LEN:
            raise VaultError(f"vault entry {name!r} is truncated")
        try:
            return ChaCha20Poly1305(self._derived_key()).decrypt(blob[:_NONCE_LEN], blob[_NONCE_LEN:], name.encode())
        except InvalidTag:
            raise VaultError(f"vault entry {name!r} was tampered with, or the key changed") from None

    def delete(self, name: str) -> None:
        _check_name(name)
        self._ensure_dir()
        (self._dir / f"{name}.bin").unlink(missing_ok=True)

    def names(self) -> list[str]:
        self._ensure_dir()
        return sorted(p.stem for p in self._dir.glob("*.bin") if _NAME_RE.fullmatch(p.stem))

    # ------------------------------------------------------------------ internals

    def _ensure_dir(self) -> None:
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_dir(self._dir, 0o077, "vault directory")

    def _derived_key(self) -> bytes:
        if self._key is None:
            raw = self._read_keyfile()
            kdf = Scrypt(salt=raw[:_SALT_LEN], length=32, n=2**15, r=8, p=1)
            self._key = kdf.derive(raw[_SALT_LEN:])
        return self._key

    def _read_keyfile(self) -> bytes:
        """Read the keyfile, creating it first when absent. Creation is a private temp file linked into place:
        of several creators exactly one link succeeds, the rest read the winner's, and no reader sees a partial file.
        Its folder may be readable by others (the data folder also holds the browser folder), never writable."""
        self._keyfile.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_dir(self._keyfile.parent, 0o022, "vault keyfile folder")
        for _ in range(2):
            try:
                return self._load_keyfile()
            except FileNotFoundError:
                self._create_keyfile()
        raise VaultError(f"vault keyfile {self._keyfile} keeps disappearing")

    def _create_keyfile(self) -> None:
        fd, tmp = tempfile.mkstemp(dir=self._keyfile.parent, prefix=".tmp-key-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(os.urandom(_SALT_LEN + _SECRET_LEN))
            with contextlib.suppress(FileExistsError):  # another process won: read its keyfile
                os.link(tmp, self._keyfile)
        finally:
            os.unlink(tmp)

    def _load_keyfile(self) -> bytes:
        st, raw = _read_regular(self._keyfile, _SALT_LEN + _SECRET_LEN + 1)
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o177:
            raise VaultError(f"vault keyfile {self._keyfile} must be a regular file owned by you with mode 0600")
        if len(raw) != _SALT_LEN + _SECRET_LEN:
            raise VaultError(f"vault keyfile {self._keyfile} is malformed")
        return raw


def _check_dir(path: Path, mask: int, what: str) -> None:
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & mask:
        raise VaultError(
            f"{what} {path} is a symlink, not a folder, not yours, or wider than {0o777 & ~mask:04o}; "
            "make it a folder of yours and run chmod 700 on it"
        )


def _read_regular(path: Path, limit: int) -> tuple[os.stat_result, bytes]:
    """At most `limit` bytes of a regular file, opened without following a symlink or waiting on a FIFO's writer.
    FileNotFoundError when it is missing; VaultError for a symlink, a FIFO or any other file that is not regular."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise VaultError(f"cannot open {path}: {e.strerror}") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise VaultError(f"{path} is not a regular file")
        return st, f.read(limit)


def _check_name(name: str) -> None:
    if not _NAME_RE.fullmatch(name):
        raise VaultError(
            f"invalid vault name {name!r}: use 1-64 letters, digits, '.', '_' or '-', starting with a letter or digit"
        )
