"""System browsers, also checked before installing the CLI."""

import os
import sys
from typing import Literal

Channel = Literal["chrome", "msedge"]
CHANNELS: tuple[Channel, ...] = ("chrome", "msedge")
CHANNEL_PATHS: dict[str, dict[Channel, str]] = {
    "linux": {"chrome": "/opt/google/chrome/chrome", "msedge": "/opt/microsoft/msedge/msedge"},
    "darwin": {
        "chrome": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "msedge": "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    },
}


def find_channel(preferred: Channel = "chrome") -> Channel | None:
    """The installed system channel, the preferred one first; None when neither is installed. Installed means
    what `admin doctor` checks (`channel_installed`), so the two never disagree."""
    return next((c for c in (preferred, *CHANNELS) if channel_installed(c)), None)


def channel_installed(channel: Channel) -> bool:
    """Whether `channel` is installed where Playwright launches it from: its fixed path, never a command on PATH."""
    path = CHANNEL_PATHS.get(sys.platform, {}).get(channel)
    return bool(path and os.access(path, os.X_OK))
