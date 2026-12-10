"""Typed ids. An id is a prefix, the creation time in base 36 and 8 random hex digits, so ids sort by age."""

import re
import secrets
from typing import NewType

TokenId = NewType("TokenId", str)

_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"
TOKEN_ID_RE = re.compile(r"[0-9a-f]{32}")
TICKET_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]+-[0-9]+")  # a Jira key, as fullmatch: 'PROJ-123'


def _base36(n: int) -> str:
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = _B36[r] + out
        if not n:
            return out


def new_id(prefix: str, ts_ms: int) -> str:
    return f"{prefix}_{_base36(ts_ms)}{secrets.token_hex(4)}"


def new_token_id() -> TokenId:
    return TokenId(secrets.token_hex(16))
