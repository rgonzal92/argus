"""Approval tokens on a hostile filesystem: symlinks and FIFOs where the folder or a token should be."""

import os
import signal
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from argus.core.enums import DraftAction
from argus.store import approvals

SHA = "a" * 64


def _at_once(call: Callable[[], object]) -> object:
    """Run `call`, failing instead of hanging when it blocks (opening a FIFO for reading waits for a writer)."""

    def hung(*_: object) -> None:
        pytest.fail("the call blocked")  # not an OSError, which the code under test may catch

    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(5)
    try:
        return call()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_mint_refuses_a_symlinked_folder_and_leaves_its_target_alone(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    real.chmod(0o755)
    (tmp_path / "approvals").symlink_to(real)
    with pytest.raises(approvals.ApprovalError, match="symlink"):
        approvals.mint(tmp_path / "approvals", "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    assert stat.S_IMODE(real.stat().st_mode) == 0o755 and not list(real.iterdir())


def test_sweep_never_follows_a_symlinked_folder_or_token(tmp_path: Path) -> None:
    d, outside = tmp_path / "approvals", tmp_path / "outside"
    t = approvals.mint(outside, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)  # a valid, unexpired token
    (tmp_path / "linked").symlink_to(outside)
    assert approvals.sweep(tmp_path / "linked") == 0 and approvals.sweep(tmp_path / "linked", t.token_id) == 0
    assert (outside / f"{t.token_id}.json").is_file()  # a named token behind a linked folder stays too
    approvals.mint(d, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    (d / ("b" * 32 + ".json")).symlink_to(outside / f"{t.token_id}.json")
    assert approvals.sweep(d) == 1  # the link is never valid, so it goes; what it pointed at stays
    assert not (d / ("b" * 32 + ".json")).is_symlink() and (outside / f"{t.token_id}.json").is_file()


def test_a_fifo_for_a_token_fails_at_once_and_is_swept(tmp_path: Path) -> None:
    d = tmp_path / "approvals"
    approvals.mint(d, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    fifo_id = "c" * 32
    os.mkfifo(d / f"{fifo_id}.json", 0o600)
    with pytest.raises(approvals.ApprovalError, match="private regular file"):
        _at_once(lambda: approvals.check(d, fifo_id, "draft_1", DraftAction.COMMENT, "DEMO-7"))
    assert _at_once(lambda: approvals.sweep(d)) == 1 and not (d / f"{fifo_id}.json").exists()
