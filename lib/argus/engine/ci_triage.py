"""`ci triage` (roadmap 3.F, protected): split a Playwright or pytest CI log, a JUnit XML report or an Xray JSON
execution into classified failures with masked, capped evidence. suggest_patch maps a failing getByTestId/getByRole
to the current locator_cache anchor (heal events, then intent words) as a unified diff of the spec file; it writes
nothing and reads nothing outside `tests_root`."""

import difflib
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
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
_PW_TEST = re.compile(r"^(?P<n>\d+\) )?(?:\[[^\]]+\] › )?(?P<file>.+?):(?P<line>\d+):\d+ › (?P<title>.+)$")
_PW_PAD = " \t─"  # a title's trailing padding and the reporter's box rule
_PW_SUMMARY = re.compile(r"^\s*\d+ (?P<what>failed|flaky|passed|skipped|did not run|interrupted)\b")
# pytest: '=== FAILURES ===', '___ test_x ___', 'FAILED tests/a.py::test_x - Err', 'RERUN tests/a.py::test_x'.
_PY_SECTION = re.compile(r"^=+ (?P<name>.+?) =+$")
_PY_BLOCK = re.compile(r"^_{2,} (?:ERROR at (?:setup|teardown) of )?(?P<title>\S.*?) _{2,}$")
_PY_RESULT = re.compile(r"^(?P<kind>FAILED|ERROR|RERUN) (?P<result>.+)$")
_PY_WHERE = re.compile(r"^(?P<file>[\w./\\-]+\.py):(?P<line>\d+): \w+")
_AT = re.compile(r"(?P<file>[\w./\\-]+\.(?:py|[cm]?[jt]sx?)):(?P<line>\d+)")  # a stack frame's file:line
_DTD = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.I)
_FAILED = ("failure", "error")
_RETRIED = ("rerunFailure", "rerunError", "flakyFailure", "flakyError")  # surefire-style retries in one <testcase>
# the line a test starts on: Playwright test()/it() and its modifiers, pytest def test_
_TEST_DECL = re.compile(
    r"^[ \t]*(?:(?:async[ \t]+)?def[ \t]+test_\w*|(?:test|it)(?:\.(?:only|skip|fixme|fail|slow))?[ \t]*\()", re.M
)


def triage(log: str, *, conn: sqlite3.Connection | None = None, tests_root: Path | None = None) -> list[CiFailure]:
    """The failures of a CI log, JUnit XML report or Xray JSON execution; with a store and a test root, a locator
    failure carries a suggested patch. ValueError for XML that is not a well-formed report or declares a DTD."""
    body = log.lstrip("\ufeff \t\r\n")
    if body.startswith("<"):
        found = _junit(body)
    elif not (body.startswith(("{", "[")) and (found := _xray(body)) is not None):  # type: ignore[assignment]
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
            if in_flaky and (m := _PW_TEST.match(line.lstrip())):
                flaky.add(f"{m['file']}:{m['line']} › {m['title'].rstrip(_PW_PAD)}")
        elif (h := _PW_TEST.match(line.lstrip())) and h["n"]:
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
            node, _, message = r["result"].partition(" - ")
            file_part, _, name = node.partition("::")
            if not file_part or not name:
                continue
            results.setdefault(node, set()).add(r["kind"])
            messages[node] = message or messages.get(node, "")
    failed = {i for i, kinds in results.items() if kinds & {"FAILED", "ERROR"}}
    by_title: dict[str, list[str]] = {}
    for node in sorted(failed):
        by_title.setdefault(node.split("::", 1)[1].replace("::", "."), []).append(node)
    out = []
    for title, body in blocks:
        where = [m for line in body if (m := _PY_WHERE.match(line))]
        matches = by_title.get(title, [])
        test = next(
            (i for m in reversed(where) for i in matches if i.split("::")[0] == m["file"]),
            matches[0] if len(matches) == 1 else None,
        )
        if test:
            failed.remove(test)
            matches.remove(test)
        file = test.split("::")[0] if test else (where[-1]["file"] if where else "")
        at = next((int(m["line"]) for m in reversed(where) if m["file"] == file), None)
        e_lines = [line[1:].strip() for line in body if line.startswith("E ")]
        error = "\n".join([*e_lines, *(m[0] for m in where[-1:])] if e_lines else body)
        out.append(_failure("pytest", test or title, file, at, error, False))
    rest = [(i, False) for i in sorted(failed - {o.test for o in out})]  # summarised without a traceback block
    rest += [(i, True) for i in sorted(i for i, kinds in results.items() if kinds == {"RERUN"})]
    return out + [_failure("pytest", i, i.split("::")[0], None, messages[i], flaky) for i, flaky in rest]


def _junit(raw: str) -> list[CiFailure]:
    """JUnit XML (Playwright's junit reporter, pytest --junitxml): a test's attempts are its <testcase> elements of one
    classname and name; a test that failed and then passed, or carries only flaky retries, is flaky.
    shortcut: built to the reporters' documented shapes, not a CI artifact; pin a redacted one when there is one."""
    bare = re.sub(r"<!--.*?-->|<\?.*?\?>", "", raw, flags=re.S)  # an element named in a prolog comment is no element
    first = re.search(r"<[A-Za-z]", bare)
    if _DTD.search(
        bare, 0, first.start() if first else len(bare)
    ):  # in the prolog only: a page dump may hold <!DOCTYPE
        raise ValueError("a JUnit report that declares a DTD is refused")
    try:
        root = ET.fromstring(raw)  # noqa: S314 - no DTD (refused above); expat refuses entity amplification
    except ET.ParseError as e:
        raise ValueError(f"not a well-formed JUnit XML report: {e}") from None
    tests: dict[tuple[str, str, str], list[tuple[ET.Element, ET.Element]]] = {}
    for suite in root.iter("testsuite"):
        for case in suite.findall("testcase"):
            # Playwright writes a suite per project (browser), told apart by hostname: one per attempt set
            key = (
                suite.get("hostname") or "",
                case.get("classname") or suite.get("name") or "",
                case.get("name") or "",
            )
            tests.setdefault(key, []).append((suite, case))
    out = []
    for (_, cls, name), cases in tests.items():
        failed = [(s, c) for s, c in cases if any(c.find(t) is not None for t in _FAILED)]
        passed = any(all(c.find(t) is None for t in (*_FAILED, "skipped")) for _, c in cases)
        retried = any(c.find(t) is not None for _, c in cases for t in _RETRIED)
        if not failed and not retried:
            continue
        suite, case = (failed or cases)[-1]
        el = next((x for t in (*_FAILED, *_RETRIED) if (x := case.find(t)) is not None), None)
        parts = [el.get("message"), el.text] if el is not None else []
        text = _ANSI.sub("", "\n".join(p for p in [*parts, case.findtext("system-err")] if p))
        at = _AT.search(text)
        file = case.get("file") or (cls if "/" in cls or _AT.match(cls + ":0") else "") or (at["file"] if at else "")
        file = file or (cls.replace(".", "/") + ".py" if cls else suite.get("name") or "")
        line = next(
            (int(m["line"]) for m in _AT.finditer(text) if file.endswith(m["file"]) or m["file"].endswith(file)), None
        )
        runner = "pytest" if file.endswith(".py") else "playwright"
        test = f"{file}::{name}" if runner == "pytest" else f"{file}:{line} › {name}" if line else f"{file} › {name}"
        out.append(_failure(runner, test, file, line, text, flaky=bool(failed) == passed or not failed))
    return out


def _xray(raw: str) -> list[CiFailure] | None:
    """The failed and flaky tests of an Xray JSON execution ({"tests": [...]} or the list itself); None when the
    JSON is not one. shortcut: playwright-xray's documented fields, not a CI artifact; pin a redacted one later."""
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    tests = doc.get("tests") if isinstance(doc, dict) else doc
    if not isinstance(tests, list) or not all(isinstance(t, dict) and "status" in t for t in tests):
        return None
    out = []
    for t in tests:
        if (status := str(t["status"]).upper()) not in ("FAIL", "FAILED", "FLAKY"):
            continue
        info = t.get("testInfo") if isinstance(t.get("testInfo"), dict) else {}
        title = " ".join(str(v) for v in (t.get("testKey"), info.get("summary") or t.get("name")) if v)
        text = _ANSI.sub("", str(t.get("comment") or ""))
        at = _AT.search(text)
        file, line = (at["file"], int(at["line"])) if at else ("", None)
        out.append(_failure("playwright", title, file, line, text, status == "FLAKY"))
    return out


def suggest_patch(conn: sqlite3.Connection, failure: CiFailure, tests_root: Path) -> str | None:
    """A unified diff (a/ b/ paths relative to `tests_root`) replacing the failing locator call in the spec file
    with the current cached anchor (only within the failing test when the file has the call more than once); None
    without a locator failure, a mapped anchor, or a change to make."""
    m = failure.locator and (re.search(_TEST_ID, failure.locator) or re.search(_ROLE, failure.locator))
    if failure.kind is not FailureKind.LOCATOR or not m:
        return None
    root = tests_root.resolve()
    path = (root / failure.file).resolve()
    if not (path.is_relative_to(root) and path.is_file() and (loc := _current(conn, g := m.groupdict()))):
        return None
    pattern = _VALUE.sub(lambda v: re.escape(g[v[1]]), _TEST_ID if "id" in g else _ROLE)  # this call, any quotes
    text = path.read_text(encoding="utf-8")
    lo, hi = 0, len(text)  # the call's one occurrence, or each one in the failing test when the file repeats it
    if len(re.findall(pattern, text)) > 1:
        if not failure.line or not 1 <= failure.line <= len(text.splitlines()):
            return None
        at = len("".join(text.splitlines(keepends=True)[: failure.line - 1]))
        decls = [d.start() for d in _TEST_DECL.finditer(text)]
        before = [d for d in decls if d <= at]
        if not before:
            return None
        lo, hi = before[-1], next((d for d in decls if d > before[-1]), hi)
    new = re.sub(pattern, lambda s: (_expression(s["f"], s["q"], loc) or s[0]) if lo <= s.start() < hi else s[0], text)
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
