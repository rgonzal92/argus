"""Sandbox facts for `admin doctor` and `admin setup --sandbox`: the kernel's Landlock ABI, and whether the tools
Claude Code's Bash sandbox needs on Linux are installed. Detection only: nothing here confines a process."""

import ctypes
import shutil
import sys

_LANDLOCK_CREATE_RULESET = 444  # the syscall's number on every Linux architecture
_RULESET_VERSION = 1  # LANDLOCK_CREATE_RULESET_VERSION: return the ABI version, create nothing


def landlock_abi() -> int:
    """The kernel's Landlock ABI version (1 or more); -1 off Linux, or where Landlock is absent or switched off."""
    if not sys.platform.startswith("linux"):
        return -1
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return int(libc.syscall(_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), _RULESET_VERSION))
    except (OSError, AttributeError):
        return -1


def bwrap_available() -> bool:
    """Whether bubblewrap and socat, which Claude Code's Bash sandbox needs on Linux, are both on PATH."""
    return all(shutil.which(tool) for tool in ("bwrap", "socat"))
