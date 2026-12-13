"""The vault (spec section 8.1): small secrets, such as an account's browser state, encrypted at rest.

Each entry is `<vault dir>/<name>.enc` holding a 12-byte nonce and a ChaCha20-Poly1305 ciphertext bound to
its name as associated data, so a file renamed to another entry fails to decrypt. The key is Scrypt of a
random secret and salt kept in a 0600 keyfile under the data directory. No OS keyring is ever consulted.
This module runs on the no-daemon path: it imports neither asyncio nor playwright.
"""

import os
from pathlib import Path

import msgspec
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from argus.core.config import host_allowed
from argus.store import fs

KEYFILE = "vault.key"
HOSTS = "sign_in_hosts.json"  # plain JSON beside the entries: the folder's fences keep the agent from changing it
MAX_HOSTS = 16
_SALT_LEN = 16
_SECRET_LEN = 32
_NONCE_LEN = 12
_TAG_LEN = 16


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
        fs.atomic_write(self._dir / f"{name}.enc", blob, create_parents=False)

    def get(self, name: str) -> bytes:
        _check_name(name)
        self._ensure_dir()
        try:  # an entry is a browser state: one past 64 MiB is read cut short and fails as tampered
            blob = fs.read_regular(self._dir / f"{name}.enc", 64 << 20)
        except FileNotFoundError:
            raise VaultError(f"no vault entry named {name!r}") from None
        except fs.PathError as e:
            raise VaultError(str(e)) from None
        if len(blob) < _NONCE_LEN + _TAG_LEN:
            raise VaultError(f"vault entry {name!r} is truncated")
        try:
            return ChaCha20Poly1305(self._derived_key()).decrypt(blob[:_NONCE_LEN], blob[_NONCE_LEN:], name.encode())
        except InvalidTag:
            raise VaultError(f"vault entry {name!r} was tampered with, or the key changed") from None

    def delete(self, name: str) -> None:
        _check_name(name)
        self._ensure_dir()
        (self._dir / f"{name}.enc").unlink(missing_ok=True)

    def hosts(self) -> list[str]:
        """The sign-in hosts `auth login` learned, oldest first; none when the file is missing or not a host list."""
        try:
            self._ensure_dir()
            doc = msgspec.json.decode(fs.read_regular(self._dir / HOSTS, 1 << 16))
        except (FileNotFoundError, fs.PathError, msgspec.DecodeError, VaultError):
            return []
        return [h for h in doc if isinstance(h, str) and host_allowed(h, h)] if isinstance(doc, list) else []

    def learn_hosts(self, hosts: list[str]) -> list[str]:
        """Add sign-in hosts (at most MAX_HOSTS in all, the first kept); returns those now known."""
        known = self.hosts()
        now = list(dict.fromkeys([*known, *(h for h in hosts if host_allowed(h, h))]))[:MAX_HOSTS]
        if now != known:
            fs.atomic_write(self._dir / HOSTS, msgspec.json.encode(now), create_parents=False)
        return now

    def names(self) -> list[str]:
        self._ensure_dir()
        return sorted(p.stem for p in self._dir.glob("*.enc") if fs.is_safe_name(p.stem))

    # ------------------------------------------------------------------ internals

    def _ensure_dir(self) -> None:
        try:
            fs.ensure_private_dir(self._dir, loose_mask=0o077, what="vault directory")
        except fs.PathError as e:
            raise VaultError(str(e)) from None

    def _derived_key(self) -> bytes:
        if self._key is None:
            raw = self._read_keyfile()
            kdf = Scrypt(salt=raw[:_SALT_LEN], length=32, n=2**15, r=8, p=1)
            self._key = kdf.derive(raw[_SALT_LEN:])
        return self._key

    def _read_keyfile(self) -> bytes:
        """Read the keyfile, creating it first when absent; its folder may be readable by others, never writable."""
        try:
            fs.ensure_private_dir(self._keyfile.parent, loose_mask=0o022, what="vault keyfile folder")
        except fs.PathError as e:
            raise VaultError(str(e)) from None
        for _ in range(2):
            try:
                return self._load_keyfile()
            except FileNotFoundError:
                fs.exclusive_create(self._keyfile, os.urandom(_SALT_LEN + _SECRET_LEN), prefix=".tmp-key-")
        raise VaultError(f"vault keyfile {self._keyfile} keeps disappearing")

    def _load_keyfile(self) -> bytes:
        try:
            raw = fs.read_regular(self._keyfile, _SALT_LEN + _SECRET_LEN + 1, loose_mask=0o177)
        except fs.PathError as e:
            raise VaultError(
                f"vault keyfile {self._keyfile} must be a regular file owned by you with mode 0600 ({e})"
            ) from None
        if len(raw) != _SALT_LEN + _SECRET_LEN:
            raise VaultError(f"vault keyfile {self._keyfile} is malformed")
        return raw


def _check_name(name: str) -> None:
    if not fs.is_safe_name(name):
        raise VaultError(
            f"invalid vault name {name!r}: use 1-64 letters, digits, '.', '_' or '-', starting with a letter or digit"
        )
