"""`ci triage` (roadmap 3.F, protected): split a Playwright or pytest CI log into classified failures with masked,
capped evidence. suggest_patch maps a failing getByTestId/getByRole to the current locator_cache anchor (heal events,
then intent words) as a unified diff of the spec file; it writes nothing and reads nothing outside `tests_root`."""

import difflib
import re
import sqlite3
from enum import StrEnum
from pathlib import Path

import msgspec

from argus.core.models import Locator, Struct
from argus.core.sanitize import cap, clean, mask
from argus.store import events
from argus.store.navigation import cached_page_ids, get_locator, locators_for_page

EVIDENCE_TOKENS = 200
MIN_OVERLAP = 0.5  # share of the failing locator's words a cached intent must hold


class FailureKind(StrEnum):
    LOCATOR = "locator"
    ASSERTION = "assertion"
    TIMEOUT = "timeout"
    NETWORK = "network"
    AUTH = "auth"
    ENVIRONMENT = "environment"
    FLAKY = "flaky"  # failed, then passed on retry
    UNKNOWN = "unknown"


class CiFailure(Struct, frozen=True):
    runner: str  # 'playwright' | 'pytest'
    test: str
    file: str  # as the log names it, relative to the test root
    kind: FailureKind
    evidence: str
    line: int | None = None
    locator: str | None = None  # the failing getByTestId/getByRole call, as the log wrote it
    patch: str | None = None


_RULES = (  # the first match wins: a cause before its symptom (a refused connection also times out)
    (
        FailureKind.ENVIRONMENT,
        r"ECONNREFUSED|ENOTFOUND|ERR_CONNECTION_REFUSED|ERR_NAME_NOT_RESOLVED|Executable doesn't exist|"
        r"ModuleNotFoundError|ImportError|fixture '[^']+' not found|No space left|command not found",
    ),
    (FailureKind.NETWORK, r"net::ERR_|ECONNRESET|socket hang up|ConnectionError|Connection reset|\b50[234]\b"),
    (FailureKind.AUTH, r"\b40[13]\b|unauthori[sz]ed|forbidden|access denied|session (?:has )?expired"),
    (FailureKind.LOCATOR, r"strict mode violation|element\(s\) not found|resolved to 0 elements|locator\.\w+: Timeout"),
    (FailureKind.ASSERTION, r"expect\(|AssertionError|^\s*Expected:"),
    (FailureKind.TIMEOUT, r"Timeout (?:of )?\d+ms exceeded|Timed out|TimeoutError"),
)
_CLASSIFY = [(kind, re.compile(p, re.I | re.M)) for kind, p in _RULES]
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CODE_FRAME = re.compile(r"^[ \t]*(?:>[ \t]*)?(?:\d+[ \t]*)?\|.*$", re.M)  # Playwright's source excerpt under an error
_TEST_ID = r"(?P<f>getByTestId|get_by_test_id)\(\s*(?P<q>['\"])(?P<id>.+?)(?P=q)\s*\)"
_VALUE = re.compile(r"\(\?P<(id|role|name)>\.\+\?\)")  # the value groups of _TEST_ID and _ROLE
_ROLE = (
    r"(?P<f>getByRole|get_by_role)\(\s*(?P<q>['\"])(?P<role>.+?)(?P=q)\s*,\s*(?:\{\s*name:\s*|name\s*=\s*)"
    r"(?P<q2>['\"])(?P<name>.+?)(?P=q2)[^)]*\)"
)
_WORD = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
# Playwright list reporter: '  1) [chromium] › tests/a.spec.ts:5:7 › suite › title ────', then '  1 flaky' lists.
_PW_TEST = re.compile(r"^\s*(?P<n>\d+\) )?(?:\[\S+\] › )?(?P<file>[^\s:]+):(?P<line>\d+):\d+ › (?P<title>.+)$")
_PW_PAD = " \t─"  # a title's trailing padding and the reporter's box rule
_PW_SUMMARY = re.compile(r"^\s*\d+ (?P<what>failed|flaky|passed|skipped|did not run|interrupted)\b")
# pytest: '=== FAILURES ===', '___ test_x ___', 'FAILED tests/a.py::test_x - Err', 'RERUN tests/a.py::test_x'.
_PY_SECTION = re.compile(r"^=+ (?P<name>.+?) =+$")
_PY_BLOCK = re.compile(r"^_{2,} (?:ERROR at (?:setup|teardown) of )?(?P<title>\S.*?) _{2,}$")
_PY_RESULT = re.compile(r"^(?P<kind>FAILED|ERROR|RERUN) (?P<id>\S+::\S+)(?: - (?P<msg>.*))?")
_PY_WHERE = re.compile(r"^(?P<file>[\w./\\-]+\.py):(?P<line>\d+): \w+")


def triage(log: str, *, conn: sqlite3.Connection | None = None, tests_root: Path | None = None) -> list[CiFailure]:
    """The failures of a CI log; with a store and a test root, a locator failure carries a suggested patch."""
    lines = _ANSI.sub("", log).splitlines()
    found = _playwright(lines) + _pytest(lines)
    if conn is None or tests_root is None:
        return found
    return [msgspec.structs.replace(f, patch=suggest_patch(conn, f, tests_root)) for f in found]


def _failure(runner: str, test: str, file: str, line: int | None, error: str, flaky: bool) -> CiFailure:
    m = re.search(_TEST_ID, error) or re.search(_ROLE, error)
    kind = FailureKind.FLAKY if flaky else next((k for k, p in _CLASSIFY if p.search(error)), FailureKind.UNKNOWN)
    ev, loc = cap(mask(clean(error.strip())), EVIDENCE_TOKENS), (m[0] if m else None)
    return CiFailure(runner=runner, test=test, file=file, line=line, kind=kind, evidence=ev, locator=loc)


def _playwright(lines: list[str]) -> list[CiFailure]:
    flaky: set[str] = set()
    blocks: list[tuple[re.Match[str], list[str]]] = []
    in_summary = in_flaky = False
    for line in lines:
        if s := _PW_SUMMARY.match(line):
            in_summary, in_flaky = True, s["what"] == "flaky"
        elif in_summary:
            if in_flaky and (m := _PW_TEST.match(line)):
                flaky.add(f"{m['file']}:{m['line']} › {m['title'].rstrip(_PW_PAD)}")
        elif (h := _PW_TEST.match(line)) and h["n"]:
            blocks.append((h, []))
        elif blocks:
            blocks[-1][1].append(line)
    out = []
    for h, body in blocks:
        test = f"{h['file']}:{h['line']} › {h['title'].rstrip(_PW_PAD)}"
        error = _CODE_FRAME.sub("", "\n".join(body))
        out.append(_failure("playwright", test, h["file"], int(h["line"]), error, test in flaky))
    return out


def _pytest(lines: list[str]) -> list[CiFailure]:
    results: dict[str, set[str]] = {}
    messages: dict[str, str] = {}
    blocks: list[tuple[str, list[str]]] = []
    section = ""
    for line in lines:
        if s := _PY_SECTION.match(line):
            section = s["name"]
        elif section in ("FAILURES", "ERRORS"):
            if b := _PY_BLOCK.match(line):
                blocks.append((b["title"], []))
            elif blocks:
                blocks[-1][1].append(line)
        elif r := _PY_RESULT.match(line):
            results.setdefault(r["id"], set()).add(r["kind"])
            messages[r["id"]] = r["msg"] or messages.get(r["id"], "")
    failed = {i for i, kinds in results.items() if kinds & {"FAILED", "ERROR"}}
    out = []
    for title, body in blocks:
        test = next((i for i in sorted(failed) if i.split("::", 1)[1].replace("::", ".") == title), None)
        where = [m for line in body if (m := _PY_WHERE.match(line))]
        file = test.split("::")[0] if test else (where[-1]["file"] if where else "")
        at = next((int(m["line"]) for m in reversed(where) if m["file"] == file), None)
        e_lines = [line[1:].strip() for line in body if line.startswith("E ")]
        error = "\n".join([*e_lines, *(m[0] for m in where[-1:])] if e_lines else body)
        out.append(_failure("pytest", test or title, file, at, error, False))
    rest = [(i, False) for i in sorted(failed - {o.test for o in out})]  # summarised without a traceback block
    rest += [(i, True) for i in sorted(i for i, kinds in results.items() if kinds == {"RERUN"})]
    return out + [_failure("pytest", i, i.split("::")[0], None, messages[i], flaky) for i, flaky in rest]


def suggest_patch(conn: sqlite3.Connection, failure: CiFailure, tests_root: Path) -> str | None:
    """A unified diff (a/ b/ paths relative to `tests_root`) replacing the failing locator call in the spec file
    with the current cached anchor; None without a locator failure, a mapped anchor, or a change to make."""
    m = failure.locator and (re.search(_TEST_ID, failure.locator) or re.search(_ROLE, failure.locator))
    if failure.kind is not FailureKind.LOCATOR or not m:
        return None
    root = tests_root.resolve()
    path = (root / failure.file).resolve()
    if not (path.is_relative_to(root) and path.is_file() and (loc := _current(conn, g := m.groupdict()))):
        return None
    pattern = _VALUE.sub(lambda v: re.escape(g[v[1]]), _TEST_ID if "id" in g else _ROLE)  # this call, any quotes
    text = path.read_text(encoding="utf-8")
    new = re.sub(pattern, lambda s: _expression(s["f"], s["q"], loc) or s[0], text)
    rel = path.relative_to(root).as_posix()
    return "".join(difflib.unified_diff(_lines(text), _lines(new), f"a/{rel}", f"b/{rel}")) or None


def _current(conn: sqlite3.Connection, g: dict[str, str]) -> Locator | None:
    """The cached locator a failing call names: the latest heal away from its test id, else the best intent."""
    if "id" in g:
        for e in reversed(events.of_type(conn, "locator.healed")):
            p = e.payload
            if p.get("old_test_id") == g["id"] and (loc := get_locator(conn, e.page_id or 0, str(p.get("intent")))):
                return loc  # its anchors now, healed again since or not
    want = _words(" ".join(g.get(k) or "" for k in ("id", "role", "name")))
    page_ids = cached_page_ids(conn)
    n = max(len(want), 1)
    scored = [(len(want & _words(loc.intent)) / n, loc) for p in page_ids for loc in locators_for_page(conn, p)]
    best = max(scored, key=lambda t: t[0], default=None)
    return best[1] if best and best[0] >= MIN_OVERLAP else None


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)}


def _expression(fn: str, q: str, loc: Locator) -> str | None:
    """The call for the locator's first anchor, in the source's API (camelCase TS or snake_case Python) and quotes."""

    def s(v: str) -> str:
        return q + v.replace("\\", "\\\\").replace(q, "\\" + q) + q

    python = "_" in fn
    if loc.test_id:
        return f"{'get_by_test_id' if python else 'getByTestId'}({s(loc.test_id)})"
    if loc.aria_role and loc.aria_name:
        role, name = s(loc.aria_role), s(loc.aria_name)
        return f"get_by_role({role}, name={name})" if python else f"getByRole({role}, {{ name: {name} }})"
    return f"locator({s(loc.stable_selector)})" if loc.stable_selector else None


def _lines(text: str) -> list[str]:
    """Lines for difflib that `git apply` accepts, a last line without a newline included."""
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    return [*lines, parts[-1] + "\n\\ No newline at end of file\n"] if parts[-1] else lines
