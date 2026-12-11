"""Make outside text safe to show a model: strip control and invisible characters, mask credentials,
cap its size, and fence it as untrusted evidence so instructions inside it are read as data."""

import json
import re
import secrets

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# Bidirectional overrides, zero-width, filler and Unicode tag characters can hide text from a human reviewer.
_INVISIBLE = re.compile(
    r"[\u00ad\u034f\u115f\u1160\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\u3164\ufeff"
    r"\U000e0000-\U000e007f]"
)
_FENCE_TAG = re.compile(r"<(/?)untrusted_evidence", re.I)
MASK = "[masked]"
_QUOTED = r"""(?P<q>["'])(?:\\.|(?!(?P=q))[^\\\r\n])*(?P=q)?"""  # a quoted value, up to its closing quote
# A value starts on its label's line: a bare `Password:` ending a page never takes the next line (a fence's close tag).
_SECRETS = (
    re.compile(
        r"(?i)(?P<head>\b(?:authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token|x-csrf-token)"
        rf"[\"']?\s*[:=][ \t]*)(?:{_QUOTED}|[^\r\n]+)"
    ),
    re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"),  # JWT
    re.compile(
        r"(?i)(?P<head>(?:[?&;\s\"']|^)(?:\w*(?:token|api_?key|passw(?:or)?d|secret)|session_?id|csrf)"
        rf"[\"']?\s*[:=][ \t]*)(?:{_QUOTED}|[^&\s\"',;}}]+)"
    ),
    re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,15}://)[^/\s:@]+:[^/\s@]+@"),  # user:password@host
)


# A JSON key or form field whose value is a credential: these parts anywhere in its name, or these whole words.
_KEY_PARTS = ("pass", "secret", "token", "session", "auth", "cookie", "credential", "apikey", "api_key")
_KEY_WORDS = frozenset({"otp", "totp", "pin", "mfa"})
_WORD_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|[^A-Za-z0-9]+")
_FORM_PAIR = re.compile(r"(?P<head>(?:^|[?&;])(?P<key>[^=?&;\s]+)=)[^&;]*")


def _masked_value(m: re.Match[str]) -> str:
    q = m["q"] or ""
    return m["head"] + q + MASK + q


def clean(text: str) -> str:
    return _INVISIBLE.sub("", _CONTROL.sub("", text))


def mask(text: str, extra: tuple[re.Pattern[str], ...] = ()) -> str:
    text = _SECRETS[0].sub(_masked_value, text)
    text = _SECRETS[1].sub("Bearer " + MASK, text)
    text = _SECRETS[2].sub(MASK, text)
    text = _SECRETS[3].sub(_masked_value, text)
    text = _SECRETS[4].sub(lambda m: m.group(1) + MASK + "@", text)
    for p in extra:
        text = p.sub(MASK, text)
    return text


def sensitive_key(name: str) -> bool:
    low = name.lower()
    return any(p in low for p in _KEY_PARTS) or not _KEY_WORDS.isdisjoint(w.lower() for w in _WORD_BREAK.split(name))


def _mask_doc(doc: object) -> object:
    if isinstance(doc, dict):
        return {k: MASK if sensitive_key(str(k)) else _mask_doc(v) for k, v in doc.items()}
    if isinstance(doc, list):
        return [_mask_doc(v) for v in doc]
    return doc


def mask_json(text: str) -> str:
    """mask() for a request or response body. JSON is masked by structure first: the value of every sensitive key
    (`sensitive_key`), at any depth. Other text has the values of sensitive form fields ('a=1&newPassword=x')
    masked first."""
    try:
        doc = json.loads(text)
    except ValueError:
        return mask(_FORM_PAIR.sub(lambda m: m["head"] + MASK if sensitive_key(m["key"]) else m[0], text))
    return mask(json.dumps(_mask_doc(doc), ensure_ascii=False))


def est_tokens(text: str) -> int:
    return (len(text.encode()) + 3) // 4


def cap(text: str, max_tokens: int) -> str:
    """Keep whole lines up to the cap and say how many were left out. A first line over the cap is cut short."""
    if est_tokens(text) <= max_tokens:
        return text
    budget = max_tokens * 4 - 40  # room for the note
    kept: list[str] = []
    lines = text.splitlines()
    for line in lines:
        size = len(line.encode()) + 1
        if size > budget:
            if not kept and budget > 1:
                kept.append(line.encode()[: budget - 1].decode(errors="ignore"))
            break
        kept.append(line)
        budget -= size
    note = f"[... {left} more lines left out]" if (left := len(lines) - len(kept)) else "[... truncated]"
    return "\n".join([*kept, note])


def fence(text: str, nonce: str | None = None) -> str:
    """Wrap page or tool text so the model treats it as evidence. A fence tag inside the text is defused, after
    invisible characters are stripped: a tag they split would come back to life in a later clean()."""
    n = nonce or secrets.token_hex(6)
    body = _FENCE_TAG.sub(lambda m: "&lt;" + m.group(1) + "untrusted_evidence", clean(text))
    return f'<untrusted_evidence nonce="{n}">\n{body}\n</untrusted_evidence nonce="{n}">'


def for_model(text: str, max_tokens: int, extra: tuple[re.Pattern[str], ...] = ()) -> str:
    return fence(cap(mask(clean(text), extra), max_tokens))
