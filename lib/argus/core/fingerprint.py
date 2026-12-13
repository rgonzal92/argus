"""BLAKE3 hashing and the tier-1 bug fingerprint."""

import re
from urllib.parse import urlsplit

import blake3

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_HEX_RUN = r"[0-9a-f]{16,}"
_ID_SEGMENT = re.compile(
    rf"^(?:\d+|{_UUID}|{_HEX_RUN}|(?=[^/]*\d)[A-Za-z0-9_-]{{24,}}"
    # a record id behind a word prefix: 'unit-02', 'TEST-UNIT-01', 'ord_2024_00017', 'sku-AB12CD'; the last part
    # needs a digit and 2+ characters, so 'step-2', 'v2', '2024-q3' and 'my-first-post-2' stay words
    r"|[a-z]{1,12}(?:[-_][a-z]{1,12}){0,2}[-_](?=[a-z]*\d)[a-z0-9]{2,}(?:[-_]\d+)*)$",
    re.I,
)
ID_IN_TEXT = re.compile(rf"\b(?:{_UUID}|{_HEX_RUN})\b", re.I)  # a UUID or a hex id inside free text
_LINE_COL = re.compile(r":\d+(?::\d+)?(?=\)?$)")
# A plain lowercase word such as 'settings' is part of the name; only hex or mixed-case/digit runs are hashes.
_BUNDLE_HASH = re.compile(r"(?<=[\w-])[-.](?![a-f]*[g-z][a-z]*\.m?js\b)[0-9a-zA-Z_]{6,}(\.m?js)\b")
_QUERY = re.compile(r"\?[^\s):]*")
_ORIGIN = re.compile(r"\bhttps?://[^/\s)]+")


def content_hash(data: bytes) -> str:
    return blake3.blake3(data).hexdigest()


def scope(text: str) -> str:
    return content_hash(("v2:" + text).encode())


def normalize_route(url_or_path: str) -> str:
    """'/items/42?tab=1' and 'https://app.example.com/items/42/' both become '/items/:id'.
    A Section's '#' part is kept."""
    parts = urlsplit(url_or_path)
    path = parts.path or "/"
    segs = [":id" if _ID_SEGMENT.match(s) else s for s in path.split("/") if s]
    route = "/" + "/".join(segs)
    return f"{route}#{parts.fragment}" if parts.fragment else route


def normalize_frame(frame: str) -> str:
    """A stack frame without origin, query string, bundle hash, line or column: stable across builds."""
    f = _ORIGIN.sub("", frame.strip())
    f = _QUERY.sub("", f)
    f = _BUNDLE_HASH.sub(r"\1", f)
    return _LINE_COL.sub("", f).strip()


def normalize_error_class(text: str) -> str:
    """'TypeError: x is undefined' -> 'TypeError'."""
    head = text.strip().split(":", 1)[0].strip()
    return head if re.fullmatch(r"[\w.$]+", head) else ""


def normalize_endpoint(endpoint: str) -> str:
    """'post /api/items/42 SaveItem' -> 'POST /api/items/:id SaveItem' (the monitors' call key); a bare path alone."""
    method, _, rest = endpoint.strip().partition(" ")
    path, _, operation = rest.strip().partition(" ")
    return f"{method.upper()} {normalize_route(path)} {operation.strip()}".strip() if rest else normalize_route(method)


def bug_fingerprint(
    route_pattern: str,
    http_status: int | None,
    top_frame: str | None,
    error_class: str | None,
    *,
    title: str | None = None,
    endpoint: str | None = None,
) -> str:
    """An endpoint, when given, tells two failures on one route apart; without one the hash is what it always was."""
    status = str(http_status or "")
    frame = normalize_frame(top_frame or "")
    err = normalize_error_class(error_class or "")
    parts: tuple[str, ...] = (normalize_route(route_pattern), status, frame, err)
    if not (status or frame or err) and title:
        parts = (*parts, " ".join(ID_IN_TEXT.sub(":id", title).lower().split()))
    if endpoint and endpoint.strip():
        parts = (*parts, normalize_endpoint(endpoint))
    return content_hash("|".join(parts).encode())
