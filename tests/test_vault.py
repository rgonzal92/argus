"""The vault: ChaCha20-Poly1305 files under a Scrypt key held in a 0600 keyfile (spec section 8.1)."""

import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from argus.integrations.vault import Vault, VaultError
from test_fs import at_once


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    return Vault(tmp_path / "vault", tmp_path / "data")


def test_roundtrip_and_private_modes(vault: Vault, tmp_path: Path) -> None:
    vault.put("admin", b'{"cookies": []}')
    assert vault.get("admin") == b'{"cookies": []}'
    assert vault.get("admin") == b'{"cookies": []}'  # the derived key is reused, not rederived
    vault.put("admin", b"second")
    assert vault.get("admin") == b"second"
    assert stat.S_IMODE((tmp_path / "vault").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "vault" / "admin.bin").stat().st_mode) == 0o600
    keyfiles = [p for p in (tmp_path / "data").iterdir() if p.is_file()]
    assert len(keyfiles) == 1 and stat.S_IMODE(keyfiles[0].stat().st_mode) == 0o600


def test_a_second_instance_reads_what_the_first_wrote(vault: Vault, tmp_path: Path) -> None:
    vault.put("admin", b"state")
    assert Vault(tmp_path / "vault", tmp_path / "data").get("admin") == b"state"


def test_names_and_delete(vault: Vault) -> None:
    assert vault.names() == []
    vault.put("readonly", b"1")
    vault.put("admin", b"2")
    assert vault.names() == ["admin", "readonly"]
    vault.delete("admin")
    vault.delete("admin")  # deleting a missing entry is not an error
    assert vault.names() == ["readonly"]
    with pytest.raises(VaultError, match="no vault entry"):
        vault.get("admin")


def test_tampered_ciphertext_is_refused(vault: Vault, tmp_path: Path) -> None:
    vault.put("admin", b"secret state")
    path = tmp_path / "vault" / "admin.bin"
    raw = bytearray(path.read_bytes())
    raw[-1] ^= 1
    path.write_bytes(raw)
    with pytest.raises(VaultError, match="tampered"):
        vault.get("admin")
    path.write_bytes(b"short")
    with pytest.raises(VaultError):
        vault.get("admin")


def test_a_ciphertext_moved_to_another_name_is_refused(vault: Vault, tmp_path: Path) -> None:
    vault.put("admin", b"admin state")
    vault.put("readonly", b"readonly state")
    (tmp_path / "vault" / "readonly.bin").write_bytes((tmp_path / "vault" / "admin.bin").read_bytes())
    with pytest.raises(VaultError):
        vault.get("readonly")


def test_wide_keyfile_is_refused(vault: Vault, tmp_path: Path) -> None:
    vault.put("admin", b"x")
    (keyfile,) = (p for p in (tmp_path / "data").iterdir() if p.is_file())
    keyfile.chmod(0o644)
    with pytest.raises(VaultError, match="keyfile"):
        Vault(tmp_path / "vault", tmp_path / "data").get("admin")
    keyfile.chmod(0o640)
    with pytest.raises(VaultError, match="keyfile"):
        Vault(tmp_path / "vault", tmp_path / "data").put("admin", b"x")


def test_malformed_keyfile_is_refused(vault: Vault, tmp_path: Path) -> None:
    vault.put("admin", b"x")
    (keyfile,) = (p for p in (tmp_path / "data").iterdir() if p.is_file())
    keyfile.write_bytes(b"short")
    with pytest.raises(VaultError, match="keyfile"):
        Vault(tmp_path / "vault", tmp_path / "data").get("admin")


def test_wide_vault_directory_is_refused(tmp_path: Path) -> None:
    (tmp_path / "vault").mkdir(mode=0o755)
    (tmp_path / "vault").chmod(0o755)
    v = Vault(tmp_path / "vault", tmp_path / "data")
    with pytest.raises(VaultError, match="directory"):
        v.put("admin", b"x")
    with pytest.raises(VaultError, match="directory"):
        v.names()


@pytest.mark.parametrize("name", ["", "..", ".", ".hidden", "../x", "a/b", "a\\b", "a\x00b", "x" * 65, "a b", "ü"])
def test_unsafe_names_are_rejected(vault: Vault, tmp_path: Path, name: str) -> None:
    for call in (lambda: vault.put(name, b"x"), lambda: vault.get(name), lambda: vault.delete(name)):
        with pytest.raises(VaultError, match="invalid vault name"):
            call()
    assert not any(tmp_path.glob("**/x*.bin"))


_WORKER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from argus.integrations.vault import Vault

    root, name = Path(sys.argv[1]), sys.argv[2]
    while not (root / "go").exists():
        time.sleep(0.001)
    Vault(root / "vault", root / "data").put(name, name.encode())
    """
)


def test_processes_creating_the_keyfile_at_once_agree_on_the_key(tmp_path: Path) -> None:
    names = [f"worker{i}" for i in range(4)]
    procs = [subprocess.Popen([sys.executable, "-c", _WORKER, str(tmp_path), n], stderr=subprocess.PIPE) for n in names]
    (tmp_path / "go").touch()
    for p in procs:
        assert p.wait(timeout=60) == 0, p.stderr.read() if p.stderr else ""
    reader = Vault(tmp_path / "vault", tmp_path / "data")
    assert [reader.get(n) for n in names] == [n.encode() for n in names]  # one key decrypts all four
    assert [p.name for p in (tmp_path / "data").iterdir()] == ["vault.key"]  # no temp file left behind


def test_keyfile_is_never_world_readable_even_under_a_loose_umask(tmp_path: Path) -> None:
    old = os.umask(0)
    try:
        Vault(tmp_path / "vault", tmp_path / "data").put("admin", b"x")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "data" / "vault.key").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "vault").stat().st_mode) == 0o700


def test_a_symlinked_vault_directory_or_keyfile_folder_is_refused(tmp_path: Path) -> None:
    for name in ("vault-real", "data-real"):
        (tmp_path / name).mkdir(mode=0o700)
    (tmp_path / "vault").symlink_to(tmp_path / "vault-real")
    with pytest.raises(VaultError, match="vault directory"):
        Vault(tmp_path / "vault", tmp_path / "data").put("admin", b"x")
    (tmp_path / "data").symlink_to(tmp_path / "data-real")
    with pytest.raises(VaultError, match="keyfile"):
        Vault(tmp_path / "vault-real", tmp_path / "data").put("admin", b"x")
    assert not list((tmp_path / "vault-real").iterdir()) and not list((tmp_path / "data-real").iterdir())


def test_a_keyfile_folder_others_may_write_is_refused(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir(mode=0o700)
    (tmp_path / "data").chmod(0o757)
    with pytest.raises(VaultError, match="keyfile"):
        Vault(tmp_path / "vault", tmp_path / "data").put("admin", b"x")
    (tmp_path / "data").chmod(0o755)  # readable by others, as a browser folder made with the umask leaves it
    Vault(tmp_path / "vault", tmp_path / "data").put("admin", b"x")


def test_a_symlinked_entry_is_refused(vault: Vault, tmp_path: Path) -> None:
    vault.put("admin", b"state")
    entry = tmp_path / "vault" / "admin.bin"
    (tmp_path / "copy.bin").write_bytes(entry.read_bytes())
    entry.unlink()
    entry.symlink_to(tmp_path / "copy.bin")
    with pytest.raises(VaultError, match="admin"):
        vault.get("admin")


def test_a_fifo_for_an_entry_or_the_keyfile_fails_at_once(vault: Vault, tmp_path: Path) -> None:
    vault.put("admin", b"x")
    os.mkfifo(tmp_path / "vault" / "fifo.bin")
    with pytest.raises(VaultError, match="fifo"):
        at_once(lambda: vault.get("fifo"))
    (tmp_path / "data2").mkdir(mode=0o700)
    os.mkfifo(tmp_path / "data2" / "vault.key", 0o600)
    with pytest.raises(VaultError, match=r"vault\.key"):
        at_once(lambda: Vault(tmp_path / "vault", tmp_path / "data2").get("admin"))


def test_learned_sign_in_hosts_are_kept_capped_and_checked(vault: Vault, tmp_path: Path) -> None:
    assert vault.hosts() == []
    assert vault.learn_hosts(["sso.example.net", "mfa.example.net:8443", "evil.example.org/x"]) == [
        "sso.example.net",
        "mfa.example.net:8443",
    ]
    assert vault.learn_hosts(["sso.example.net"]) == ["sso.example.net", "mfa.example.net:8443"]  # no repeat
    assert len(vault.learn_hosts([f"h{i}.example.net" for i in range(40)])) == 16
    assert vault.names() == []  # not a persona
    (tmp_path / "vault" / "sign_in_hosts.json").write_text('{"not": "a list"}')
    assert vault.hosts() == []
