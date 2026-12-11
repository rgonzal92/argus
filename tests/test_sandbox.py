import shutil
import sys

import pytest

from argus.core import sandbox


def test_landlock_abi_is_a_version_or_minus_one() -> None:
    abi = sandbox.landlock_abi()
    assert abi == -1 or abi >= 1


def test_landlock_abi_is_minus_one_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert sandbox.landlock_abi() == -1


@pytest.mark.parametrize(("found", "ok"), [({"bwrap", "socat"}, True), ({"bwrap"}, False), (set(), False)])
def test_the_bash_sandbox_needs_bubblewrap_and_socat(
    monkeypatch: pytest.MonkeyPatch, found: set[str], ok: bool
) -> None:
    monkeypatch.setattr(shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool in found else None)
    assert sandbox.bwrap_available() is ok
