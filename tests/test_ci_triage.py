"""engine/ci_triage.py: Playwright and pytest CI logs split into failures, each classified, with masked and capped
evidence; a failing test id or role mapped to the current cached locator as a git-applicable patch."""

import json
import sqlite3
import subprocess
import time
from pathlib import Path

import msgspec
import pytest

from argus.core.models import JsonValue, Locator
from argus.core.sanitize import est_tokens
from argus.engine.ci_triage import EVIDENCE_TOKENS, FailureKind, suggest_patch, triage
from argus.store import db, events
from argus.store.navigation import save_locator
from argus.store.pages import ensure_page

K = FailureKind

PW_HEAD = "tests/app.spec.ts:5:7 › app › {title}"


def _playwright(title: str, body: str, *, flaky: bool = False) -> str:
    head = PW_HEAD.format(title=title)
    summary = (
        f"  1 flaky\n    [chromium] › {head}\n  1 passed (3.1s)" if flaky else f"  1 failed\n    [chromium] › {head}"
    )
    indented = "\n".join("    " + line if line else "" for line in body.splitlines())
    return (
        "Running 1 test using 1 worker\n\n"
        f"  \x1b[31m✘\x1b[39m  1 [chromium] › {head} (1.2s)\n\n"
        f"  1) [chromium] › {head} ────────────────────────\n\n"
        f"{indented}\n\n"
        "      5 |   test('t', async ({ page }) => {\n"
        "    > 6 |     await page.goto('/');\n"
        "        |                ^\n\n"
        f"{summary}\n"
    )


def _pytest(name: str, code: str, error: str, *, section: str = "FAILURES") -> str:
    e_lines = "\n".join(f"E       {line}" for line in error.splitlines())
    title = f"ERROR at setup of {name}" if section == "ERRORS" else name
    kind = "ERROR" if section == "ERRORS" else "FAILED"
    return (
        "============================= test session starts ==============================\n"
        "collected 1 item\n\n"
        "tests/test_app.py F                                                      [100%]\n\n"
        f"=================================== {section} ===================================\n"
        f"_________________________________ {title} _________________________________\n\n"
        f"    async def {name}(page):\n"
        f">       {code}\n"
        f"{e_lines}\n\n"
        "tests/test_app.py:9: Error\n"
        "=========================== short test summary info ============================\n"
        f"{kind} tests/test_app.py::{name} - {error.splitlines()[0]}\n"
        "============================== 1 failed in 1.00s ===============================\n"
    )


PLAYWRIGHT = {
    K.LOCATOR: "Error: locator.click: Timeout 5000ms exceeded.\nCall log:\n  - waiting for getByTestId('save-btn')",
    K.ASSERTION: "Error: expect(received).toBe(expected) // Object.is equality\n\nExpected: 3\nReceived: 2",
    K.TIMEOUT: "Test timeout of 30000ms exceeded.",
    K.NETWORK: "Error: page.goto: net::ERR_CONNECTION_RESET at http://localhost:3000/items",
    K.AUTH: "Error: GET http://localhost:3000/api/me returned 401 Unauthorized",
    K.ENVIRONMENT: "Error: browserType.launch: Executable doesn't exist at /ms-playwright/chromium/chrome",
    K.UNKNOWN: "TypeError: Cannot read properties of undefined (reading 'x')",
}
PYTEST = {
    K.LOCATOR: (
        'await page.get_by_test_id("save-btn").click()',
        "playwright._impl._errors.TimeoutError: Locator.click: Timeout 30000ms exceeded.\n"
        "Call log:\n"
        '  - waiting for get_by_test_id("save-btn")',
    ),
    K.ASSERTION: ("assert total == 3", "AssertionError: assert 2 == 3"),
    K.TIMEOUT: (
        "await page.goto(URL)",
        "playwright._impl._errors.TimeoutError: Page.goto: Timeout 30000ms exceeded.",
    ),
    K.NETWORK: ("r = get(URL)", "requests.exceptions.ConnectionError: ('Connection aborted.', 'Connection reset')"),
    K.AUTH: ("assert r.ok", "AssertionError: expected 200, got 403 Forbidden"),
    K.ENVIRONMENT: ("await page.goto(URL)", "ModuleNotFoundError: No module named 'app_client'"),
    K.UNKNOWN: ("items['x']", "KeyError: 'x'"),
}


@pytest.mark.parametrize("kind", list(PLAYWRIGHT))
def test_each_playwright_class(kind: FailureKind) -> None:
    [f] = triage(_playwright("does a thing", PLAYWRIGHT[kind]))
    assert (f.runner, f.kind, f.file, f.line) == ("playwright", kind, "tests/app.spec.ts", 5)
    assert f.test == "tests/app.spec.ts:5 › app › does a thing"
    assert "\x1b" not in f.evidence and "[31m" not in f.evidence


@pytest.mark.parametrize("kind", list(PYTEST))
def test_each_pytest_class(kind: FailureKind) -> None:
    [f] = triage(_pytest("test_case", *PYTEST[kind]))
    assert (f.runner, f.kind, f.file, f.test) == ("pytest", kind, "tests/test_app.py", "tests/test_app.py::test_case")


def test_a_pytest_setup_error_is_triaged() -> None:
    log = _pytest("test_case", "x", "fixture 'page' not found", section="ERRORS")
    [f] = triage(log)
    assert (f.kind, f.test) == (K.ENVIRONMENT, "tests/test_app.py::test_case")


def test_the_failing_locator_is_named() -> None:
    [pw] = triage(_playwright("t", PLAYWRIGHT[K.LOCATOR]))
    [py] = triage(_pytest("test_case", *PYTEST[K.LOCATOR]))
    assert (pw.locator, py.locator) == ("getByTestId('save-btn')", 'get_by_test_id("save-btn")')
    role = "Error: locator.click: Timeout 5000ms exceeded.\n  - waiting for getByRole('button', { name: 'Save' })"
    assert triage(_playwright("t", role))[0].locator == "getByRole('button', { name: 'Save' })"


def test_a_test_that_passed_on_retry_is_flaky() -> None:
    [f] = triage(_playwright("sometimes", PLAYWRIGHT[K.LOCATOR], flaky=True))
    assert f.kind is K.FLAKY and "getByTestId" in f.evidence
    log = (
        "=========================== short test summary info ============================\n"
        "RERUN tests/test_app.py::test_wobbly\n"
        "RERUN tests/test_app.py::test_broken\n"
        "FAILED tests/test_app.py::test_broken - KeyError: 'x'\n"
        "================= 1 failed, 1 passed, 2 rerun in 2.00s =================\n"
    )
    assert {(f.test, f.kind) for f in triage(log)} == {
        ("tests/test_app.py::test_wobbly", K.FLAKY),
        ("tests/test_app.py::test_broken", K.UNKNOWN),
    }


def test_evidence_is_masked_and_capped() -> None:
    body = "Error: expect(received).toBe(expected)\nAuthorization: Bearer abcdefghijklmnopqrstuvwxyz0123\n" + "\n".join(
        f"  line {i} of a long stack" for i in range(400)
    )
    [f] = triage(_playwright("t", body))
    assert "abcdefghijklmnop" not in f.evidence and "[masked]" in f.evidence
    assert est_tokens(f.evidence) <= EVIDENCE_TOKENS
    [g] = triage(_pytest("test_case", "x", "AssertionError: token=sekrit-value-123 Bearer abcdefghijklmnopqrstu"))
    assert "sekrit" not in g.evidence and "abcdefghijklmnop" not in g.evidence


def test_a_clean_log_has_no_failures() -> None:
    assert triage("Running 3 tests using 1 worker\n\n  3 passed (2.0s)\n") == []
    assert triage("") == []


# ---------------------------------------------------------------- suggest_patch

SPEC = """import { test } from '@playwright/test';

test('t', async ({ page }) => {
  await page.goto('/items/1');
  await page.getByTestId("save-btn").click();
  await page.getByRole('button', { name: 'Save' }).click();
  await page.getByTestId("cta-7").click();
});"""  # no newline at the end of the file
CTA = "Error: locator.click: Timeout 5000ms exceeded.\n  - waiting for getByTestId('cta-7')"


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "app.spec.ts").write_text(SPEC)
    (root / "tests" / "test_app.py").write_text(
        'async def test_case(page):\n    await page.get_by_test_id("save-btn").click()\n'
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def _store(conn: sqlite3.Connection, *, healed: bool) -> None:
    with db.write(conn):
        pid = ensure_page(conn, "/items/:id")
        save_locator(conn, Locator(page_id=pid, intent="save button", test_id="save-button"), "b")
        save_locator(conn, Locator(page_id=pid, intent="title heading", aria_role="heading", aria_name="Title"), "b")
        if healed:  # 'cta-7' shares no word with any intent: only the heal event maps it
            payload: dict[str, JsonValue] = {"intent": "save button", "old_test_id": "cta-7", "new_test_id": "save-x"}
            events.append(conn, "run-1", "daemon", "locator.healed", payload, page_id=pid)


def _apply_check(root: Path, patch: str) -> None:
    (root.parent / "fix.patch").write_text(patch)
    subprocess.run(["git", "apply", "--check", str(root.parent / "fix.patch")], cwd=root, check=True)


def test_a_healed_test_id_becomes_a_patch_git_accepts(conn: sqlite3.Connection, tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _store(conn, healed=True)
    [f] = triage(_playwright("t", CTA), conn=conn, tests_root=root)
    assert f.patch is not None
    assert '-  await page.getByTestId("cta-7").click();' in f.patch
    assert '+  await page.getByTestId("save-button").click();' in f.patch  # the anchor cached now
    assert f.patch.startswith("--- a/tests/app.spec.ts\n+++ b/tests/app.spec.ts\n")
    assert f.patch.count("\n-") == 1  # only the failing call changes
    _apply_check(root, f.patch)
    assert (root / "tests" / "app.spec.ts").read_text() == SPEC  # writes nothing


def test_without_the_heal_event_an_unrelated_test_id_maps_to_nothing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _store(conn, healed=False)
    assert triage(_playwright("t", CTA), conn=conn, tests_root=root)[0].patch is None


def test_a_role_maps_by_intent_words_and_pytest_keeps_its_syntax(conn: sqlite3.Connection, tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _store(conn, healed=False)
    role = "Error: locator.click: Timeout 5000ms exceeded.\n  - waiting for getByRole('button', { name: 'Save' })"
    [f] = triage(_playwright("t", role))
    patch = suggest_patch(conn, f, root)
    assert patch is not None and "+  await page.getByTestId('save-button').click();" in patch
    _apply_check(root, patch)
    [g] = triage(_pytest("test_case", *PYTEST[K.LOCATOR]))
    patch = suggest_patch(conn, g, root)
    assert patch is not None and '+    await page.get_by_test_id("save-button").click()' in patch
    _apply_check(root, patch)


def test_no_patch_without_a_match_or_outside_the_tests_root(conn: sqlite3.Connection, tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _store(conn, healed=False)
    (tmp_path / "outside.spec.ts").write_text("await page.getByTestId('save-btn').click();\n")
    [f] = triage(_playwright("t", PLAYWRIGHT[K.LOCATOR]))
    assert suggest_patch(conn, msgspec.structs.replace(f, file="../outside.spec.ts"), root) is None
    assert suggest_patch(conn, msgspec.structs.replace(f, file=str(tmp_path / "outside.spec.ts")), root) is None
    odd = "Error: locator.click: Timeout 5000ms exceeded.\n  - waiting for getByTestId('zzz-qqq')"
    assert suggest_patch(conn, triage(_playwright("t", odd))[0], root) is None
    assert suggest_patch(conn, triage(_playwright("t", PLAYWRIGHT[K.ASSERTION]))[0], root) is None


def test_playwright_title_padding_is_stripped_and_long_lines_parse_fast() -> None:
    log = _playwright("pads", "Error: boom") + " " * 20_000 + "x\n" + "  > " + " " * 20_000 + "x\n"
    start = time.perf_counter()
    [f] = triage(log.replace("› app › pads", "› app › pads \t"))
    assert time.perf_counter() - start < 1
    assert f.test == "tests/app.spec.ts:5 › app › pads"


# ---------------------------------------------------------------- JUnit XML and Xray JSON


def _case(name: str, body: str = "", file: str = "tests/app.spec.ts") -> str:
    return f'<testcase classname="{file}" name="{name}">{body}</testcase>'


def _junit(*cases: str, file: str = "tests/app.spec.ts") -> str:
    return f'<?xml version="1.0"?><testsuites><testsuite name="{file}">{"".join(cases)}</testsuite></testsuites>'


LOCATOR_FAIL = (
    '<failure message="Error: locator.click: Timeout 5000ms exceeded.">'
    "  - waiting for getByTestId('cta-7')\n    at tests/app.spec.ts:7:3</failure>"
)


def test_junit_retries_are_one_failure_and_a_pass_after_a_failure_is_flaky() -> None:
    found = triage(
        _junit(
            *[_case("fails every time", LOCATOR_FAIL)] * 4,  # retries: 3
            _case("passes on retry", '<failure message="expect(received).toBe(1)"/>'),
            _case("passes on retry"),
            _case("always passes"),
            _case("skipped", "<skipped/>"),
        )
    )
    assert [(f.test, f.kind, f.line, f.locator) for f in found] == [
        ("tests/app.spec.ts:7 › fails every time", K.LOCATOR, 7, "getByTestId('cta-7')"),
        ("tests/app.spec.ts › passes on retry", K.FLAKY, None, None),
    ]
    assert {f.runner for f in found} == {"playwright"} and {f.file for f in found} == {"tests/app.spec.ts"}


def test_each_browser_project_is_its_own_test() -> None:
    def suite(host: str, body: str) -> str:
        return f'<testsuite name="tests/app.spec.ts" hostname="{host}">{_case("saves", body)}</testsuite>'

    fail = '<failure message="expect(received).toBe(1)"/>'
    report = f"<testsuites>{suite('chromium', fail)}{suite('firefox', '')}</testsuites>"
    assert [f.kind for f in triage(report)] == [K.ASSERTION]  # failed in one browser: not flaky
    both = f"<testsuites>{suite('chromium', fail)}{suite('firefox', fail)}</testsuites>"
    assert [f.kind for f in triage(both)] == [K.ASSERTION, K.ASSERTION]


def test_surefire_style_retries_in_one_testcase() -> None:
    flaky = _case("t1", '<flakyFailure message="Timeout 5000ms exceeded"/>')
    still = _case("t2", '<failure message="AssertionError"/><rerunFailure message="AssertionError"/>')
    assert [(f.test.rsplit(" › ")[-1], f.kind) for f in triage(_junit(flaky, still))] == [
        ("t1", K.FLAKY),
        ("t2", K.ASSERTION),
    ]


def test_pytest_junitxml_names_its_file_and_line_and_masks_secrets() -> None:
    body = '<failure message="AssertionError: token=sekrit-value-123">tests/test_app.py:12: AssertionError</failure>'
    report = _junit(_case("test_login", body, file="tests.test_app"), file="pytest")
    [f] = triage(report)
    assert (f.runner, f.test, f.file, f.line, f.kind) == (
        "pytest",
        "tests/test_app.py::test_login",
        "tests/test_app.py",
        12,
        K.ASSERTION,
    )
    assert "sekrit" not in f.evidence


def test_a_dtd_or_a_broken_report_is_refused_but_a_page_dump_inside_one_is_not() -> None:
    bomb = '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><testsuites/>'
    hidden = '<!-- <a> --><!DOCTYPE r [<!ENTITY e "x">]><testsuites/>'  # an element named in a comment first
    for bad in (bomb, hidden, "<testsuites><testsuite>", "<!doctype x><testsuites/>"):
        with pytest.raises(ValueError):
            triage(bad)
    dump = '<failure message="expect(page).toHaveTitle"><![CDATA[<!DOCTYPE html><html></html>]]></failure>'
    assert [f.kind for f in triage("\ufeff" + _junit(_case("t", dump)))] == [K.ASSERTION]
    assert triage(_junit(_case("t"))) == []


def test_xray_json_failures_and_flaky_tests() -> None:
    xray = {
        "tests": [
            {"testKey": "DEMO-1", "status": "PASSED"},
            {
                "testKey": "DEMO-2",
                "status": "FAILED",
                "comment": "Error: expect(received).toBe(1)\n at tests/a.spec.ts:4:9",
            },
            {"testKey": "DEMO-3", "status": "FLAKY", "testInfo": {"summary": "saves"}, "comment": "Timeout"},
        ]
    }
    found = triage(json.dumps(xray))
    assert [(f.test, f.kind, f.file, f.line) for f in found] == [
        ("DEMO-2", K.ASSERTION, "tests/a.spec.ts", 4),
        ("DEMO-3 saves", K.FLAKY, "", None),
    ]
    assert triage('{"config": {}, "suites": []}') == []  # other JSON: read as a log, which names no failure


TWO_TESTS = """import { test } from '@playwright/test';

test('first', async ({ page }) => {
  await page.getByTestId("cta-7").click();
});

test.only('second', async ({ page }) => {
  await page.goto('/items/1');
  await page.getByTestId("cta-7").click();
});
"""


@pytest.mark.parametrize("line", [7, 9])  # Playwright's test() line, and a stack frame's statement line
def test_a_locator_the_file_repeats_is_patched_in_the_failing_test_only(
    conn: sqlite3.Connection, tmp_path: Path, line: int
) -> None:
    root = _repo(tmp_path)
    (root / "tests" / "app.spec.ts").write_text(TWO_TESTS)
    _store(conn, healed=True)
    [f] = triage(_playwright("second", CTA))
    assert suggest_patch(conn, msgspec.structs.replace(f, line=None), root) is None
    patch = suggest_patch(conn, msgspec.structs.replace(f, line=line), root)
    assert patch is not None and patch.count('\n-  await page.getByTestId("cta-7")') == 1
    assert "@@ -7," in patch or "@@ -6," in patch or "@@ -5," in patch  # the hunk sits in the second test
    _apply_check(root, patch)
    new = subprocess.run(["git", "apply", "--include=*", "-"], cwd=root, input=patch, text=True, check=True)
    assert new.returncode == 0
    text = (root / "tests" / "app.spec.ts").read_text()
    assert text.index('getByTestId("cta-7")') < text.index("test.only")  # the first test keeps its call
    assert text.count('getByTestId("save-button")') == 1


def test_ci_names() -> None:
    [pw] = triage("  1) [Mobile Chrome] › test file.ts:5:2 › abc")
    assert pw.file == "test file.ts"
    [py] = triage("FAILED a.py::test_x[one two] - Error")
    assert py.test.endswith("[one two]")
    log = "=== FAILURES ===\n" + "".join(f"___ test_a ___\n{x}.py:2: Error\n" for x in "ba")
    failed = triage(log + "=== short test summary info ===\nFAILED a.py::test_a\nFAILED b.py::test_a")
    assert [f.file for f in failed] == ["b.py", "a.py"]


def test_same_pytest_title_in_two_files() -> None:
    log = _pytest("test_case", "x", "AssertionError")
    assert [f.test for f in triage(log.replace("test_app.py", "test_other.py") + log)] == [
        "tests/test_other.py::test_case",
        "tests/test_app.py::test_case",
    ]
