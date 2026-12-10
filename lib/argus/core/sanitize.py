"""Make outside text safe to show a model: strip control and invisible characters, mask credentials,
cap its size, and fence it as untrusted evidence so instructions inside it are read as data."""

import re
import secrets

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# Bidirectional overrides and zero-width characters can hide text from a human reviewer.
_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿]")
_FENCE_TAG = re.compile(r"<(/?)untrusted_evidence", re.I)
MASK = "[masked]"
_SECRETS = (
    re.compile(
        r"(?i)\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token)(\s*[:=]\s*)[^\r\n]+"
    ),
    re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"),  # JWT
    re.compile(
        r"(?i)([?&;\s\"']|^)(access_token|id_token|refresh_token|api_key|apikey|password|passwd|secret|client_secret)(\"?\s*[:=]\s*\"?)[^&\s\"',;}]+"
    ),
    re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,15}://)[^/\s:@]+:[^/\s@]+@"),  # user:password@host
)


def clean(text: str) -> str:
    return _INVISIBLE.sub("", _CONTROL.sub("", text))


def mask(text: str, extra: tuple[re.Pattern[str], ...] = ()) -> str:
    text = _SECRETS[0].sub(lambda m: m.group(1) + m.group(2) + MASK, text)
    text = _SECRETS[1].sub("Bearer " + MASK, text)
    text = _SECRETS[2].sub(MASK, text)
    text = _SECRETS[3].sub(lambda m: m.group(1) + m.group(2) + m.group(3) + MASK, text)
    text = _SECRETS[4].sub(lambda m: m.group(1) + MASK + "@", text)
    for p in extra:
        text = p.sub(MASK, text)
    return text


def est_tokens(text: str) -> int:
    return (len(text.encode()) + 3) // 4


def cap(text: str, max_tokens: int) -> str:
    """Keep whole lines up to the cap and say how many were left out."""
    if est_tokens(text) <= max_tokens:
        return text
    budget = max_tokens * 4 - 40  # room for the note
    kept: list[str] = []
    lines = text.splitlines()
    for line in lines:
        size = len(line.encode()) + 1
        if size > budget:
            break
        kept.append(line)
        budget -= size
    return "\n".join([*kept, f"[... {len(lines) - len(kept)} more lines left out]"])


def fence(text: str, nonce: str | None = None) -> str:
    """Wrap page or tool text so the model treats it as evidence. A fence tag inside the text is defused."""
    n = nonce or secrets.token_hex(6)
    body = _FENCE_TAG.sub(lambda m: "&lt;" + m.group(1) + "untrusted_evidence", text)
    return f'<untrusted_evidence nonce="{n}">\n{body}\n</untrusted_evidence nonce="{n}">'


def for_model(text: str, max_tokens: int, extra: tuple[re.Pattern[str], ...] = ()) -> str:
    return fence(cap(mask(clean(text), extra), max_tokens))
