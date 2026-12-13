"""Jira over `acli` (spec section 7), against the fake acli in tests/synthetic_twin/bin."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from argus.core.config import JiraConfig, JiraFields
from argus.core.enums import BugStatus, DraftAction, DraftStatus, Severity
from argus.core.models import BugObservation, Draft, JsonValue
from argus.engine import hydrator
from argus.integrations import jira
from argus.integrations.jira import JiraError
from argus.store import approvals, bugs, db, drafts
from conftest import ROOT

FAKE_BIN = ROOT / "tests" / "synthetic_twin" / "bin"
PAYLOAD: dict[str, JsonValue] = {"projectKey": "DEMO", "type": "Bug", "summary": "Badge shows NaN"}


@pytest.fixture
def fake_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "fake"
    (base / "issues").mkdir(parents=True)
    monkeypatch.setenv("ACLI_FAKE_DIR", str(base))
    monkeypatch.setenv("PATH", f"{FAKE_BIN}{os.pathsep}{os.environ['PATH']}")
    return base


def _writes(base: Path) -> list[dict[str, object]]:
    f = base / "writes.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []


def _argv(write: dict[str, object]) -> list[str]:
    argv = write["argv"]
    assert isinstance(argv, list)
    return [str(a) for a in argv]


def _stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, name: str = "stub") -> None:
    """A one-off `acli` that runs `script` as Python, placed first on PATH."""
    stub_dir = tmp_path / name
    stub_dir.mkdir()
    acli = stub_dir / "acli"
    acli.write_text(f"#!{sys.executable}\n{script}\n")
    acli.chmod(acli.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ['PATH']}")


def _staged(conn: sqlite3.Connection, tmp_path: Path, route: str = "/zone-reports") -> tuple[Draft, Path, str]:
    obs = BugObservation(route_pattern=route, title="Badge shows NaN", symptom="NaN", severity=Severity.MEDIUM)
    with db.write(conn):
        bug_id = bugs.insert_bug(conn, obs, status=BugStatus.CONFIRMED)
        draft = drafts.stage(conn, DraftAction.CREATE_BUG, "DEMO", PAYLOAD, bug_id=bug_id)
    directory = tmp_path / "approvals"
    token = approvals.mint(directory, draft.draft_id, draft.action, draft.target_key, draft.payload_sha256)
    return draft, directory, token.token_id


def _draft(conn: sqlite3.Connection, draft_id: str) -> Draft:
    got = drafts.get(conn, draft_id)
    assert got is not None
    return got


# ---------------------------------------------------------------- reads


def test_view_and_search_parse_json(fake_dir: Path) -> None:
    (fake_dir / "issues" / "DEMO-1.json").write_text(json.dumps({"key": "DEMO-1", "fields": {"summary": "s"}}))
    assert jira.view("DEMO-1") == {"key": "DEMO-1", "fields": {"summary": "s"}}
    assert jira.search("project = DEMO") == [{"key": "DEMO-1", "fields": {"summary": "s"}}]


def test_view_asks_for_the_fields_the_hydrator_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--fields` names what the hydrator reads (the comments too), then [jira.fields]."""
    _stub(tmp_path, monkeypatch, 'import json, sys; print(json.dumps({"argv": sys.argv[1:]}))')
    plain = ["jira", "workitem", "view", "DEMO-1", "--fields", "summary,description,comment", "--json"]
    assert jira.view("DEMO-1") == {"argv": plain}
    got = jira.view("DEMO-1", ["customfield_10001", "environment"])
    fields = "summary,description,comment,customfield_10001,environment"
    assert got == {"argv": ["jira", "workitem", "view", "DEMO-1", "--fields", fields, "--json"]}
    with pytest.raises(JiraError, match="field id"):
        jira.view("DEMO-1", ["customfield_1,summary"])


def test_the_fake_view_keeps_only_the_fields_asked_for(fake_dir: Path) -> None:
    issue = {"key": "DEMO-1", "fields": {"summary": "s", "description": "d", "customfield_10001": "AC1: x", "o": 1}}
    (fake_dir / "issues" / "DEMO-1.json").write_text(json.dumps(issue))
    want = {"key": "DEMO-1", "fields": {"summary": "s", "description": "d", "customfield_10001": "AC1: x"}}
    assert jira.view("DEMO-1", ["customfield_10001"]) == want


def test_search_pages_through_every_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(tmp_path, monkeypatch, "import json, sys; print(json.dumps(sys.argv[1:]))")
    argv = jira.search("project = DEMO")
    assert argv == ["jira", "workitem", "search", "--jql", "project = DEMO", "--paginate", "--json"]


def test_a_key_search_drops_a_missing_key_and_fails_on_a_missing_key_alone(fake_dir: Path) -> None:
    """The fake acli answers `key in (...)` as the real one does: a missing key among others is dropped silently
    (exit 0); a missing key alone fails the query (exit 1) with Jira's not-found message."""
    one, two, gone = (f"DEMO-{n}" for n in (1, 2, 404))
    for key in (one, two):
        (fake_dir / "issues" / f"{key}.json").write_text(json.dumps({"key": key}))
    assert jira.search(f"key in ({one}, {gone}, {two})") == [{"key": one}, {"key": two}]
    with pytest.raises(JiraError, match="failed to parse JQL query: issue does not exist") as raised:
        jira.search(f"key in ({gone})")
    assert jira.not_found(raised.value)


def test_search_keys_reports_the_keys_jira_did_not_return(fake_dir: Path) -> None:
    one, two, gone, lost = (f"DEMO-{n}" for n in (1, 2, 404, 405))
    for key in (one, two):
        (fake_dir / "issues" / f"{key}.json").write_text(json.dumps({"key": key}))
    assert jira.search_keys([one, gone, two]) == ([{"key": one}, {"key": two}], [gone])
    assert jira.search_keys([gone]) == ([], [gone])  # exit 1 for a missing key alone: not found, not an error
    assert jira.search_keys([gone, lost]) == ([], [gone, lost])  # a list of only missing keys fails as one does
    assert jira.search_keys([]) == ([], [])
    with pytest.raises(JiraError, match="ticket key"):
        jira.search_keys([one, "DEMO-1) OR (project = X"])


def test_search_keys_reads_an_issues_object_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(tmp_path, monkeypatch, 'import json; print(json.dumps({"issues": [{"key": "DEMO-1"}]}))')
    assert jira.search_keys(["DEMO-1", "DEMO-2"]) == ([{"key": "DEMO-1"}], ["DEMO-2"])


def test_search_keys_raises_any_other_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(tmp_path, monkeypatch, "import sys; print('✗ Error: unauthorized', file=sys.stderr); sys.exit(1)")
    with pytest.raises(JiraError, match="unauthorized") as raised:
        jira.search_keys(["DEMO-1"])
    assert not jira.not_found(raised.value)


def test_view_of_a_missing_key_says_it_was_not_found(fake_dir: Path) -> None:
    with pytest.raises(JiraError, match="DEMO-404 was not found in Jira") as raised:
        jira.view("DEMO-404")
    assert jira.not_found(raised.value)


def test_an_error_body_with_exit_zero_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Some acli versions print an error and exit 0; newer ones mark it with a cross."""
    for body in ("Error: work item DEMO-404 was not found", "✗ Error: something failed"):
        _stub(tmp_path, monkeypatch, f"print({body!r})", name=f"stub{len(body)}")
        with pytest.raises(JiraError, match="reported an error"):
            jira.view("DEMO-404")


def test_view_rejects_a_malformed_key(fake_dir: Path) -> None:
    for key in ("--help", "demo-1", "DEMO 1", "", "DEMO-1; rm"):
        with pytest.raises(JiraError, match="ticket key"):
            jira.view(key)
    assert not (fake_dir / "writes.jsonl").exists()


def test_non_json_output_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(tmp_path, monkeypatch, "print('this is not json')")
    with pytest.raises(JiraError, match="not JSON"):
        jira.view("DEMO-1")


def test_a_nonzero_exit_and_a_timeout_are_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(tmp_path, monkeypatch, "import sys; print('boom', file=sys.stderr); sys.exit(3)")
    with pytest.raises(JiraError, match="boom"):
        jira.search("project = DEMO")
    _stub(tmp_path, monkeypatch, "import time; time.sleep(30)", name="slow")
    with pytest.raises(JiraError, match="timed out"):
        jira.view("DEMO-1", timeout_s=0.3)


def test_a_missing_acli_binary_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(JiraError, match="acli"):
        jira.view("DEMO-1")


# ---------------------------------------------------------------- publish


def test_one_token_gives_exactly_one_write(conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path) -> None:
    draft, directory, token_id = _staged(conn, tmp_path)
    assert jira.publish(conn, directory, draft.draft_id, token_id) == "DEMO-100"
    (write,) = _writes(fake_dir)
    assert write["payload"] == PAYLOAD
    assert _argv(write)[:4] == ["jira", "workitem", "create", "--from-json"]
    got = _draft(conn, draft.draft_id)
    assert (got.status, got.result_key) == (DraftStatus.PUBLISHED, "DEMO-100")
    row = conn.execute("SELECT jira_key, status FROM bugs WHERE bug_id = ?", (draft.bug_id,)).fetchone()
    assert (row["jira_key"], row["status"]) == ("DEMO-100", "FILED")
    assert not (directory / f"{token_id}.json").exists()
    assert not Path(_argv(write)[4]).exists()  # the temp payload file is removed


def test_the_payload_file_is_private(conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "mode.txt"
    _stub(
        tmp_path,
        monkeypatch,
        "import os, sys, stat\n"
        "path = sys.argv[sys.argv.index('--from-json') + 1]\n"
        f"open({str(out)!r}, 'w').write(oct(stat.S_IMODE(os.stat(path).st_mode)))\n"
        "print('Work item DEMO-5 created')",
    )
    draft, directory, token_id = _staged(conn, tmp_path)
    assert jira.publish(conn, directory, draft.draft_id, token_id) == "DEMO-5"
    assert out.read_text() == "0o600"


def test_only_a_key_of_the_drafts_project_is_read_from_acli(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub(tmp_path, monkeypatch, "print('UTF-8 body, RFC-9110, SHA-256 ok; created DEMO-42')")
    draft, directory, token_id = _staged(conn, tmp_path)
    assert jira.publish(conn, directory, draft.draft_id, token_id) == "DEMO-42"
    _stub(tmp_path, monkeypatch, "import sys; print('RFC-9457 on UTF-8 (ISO-8601)', file=sys.stderr); sys.exit(1)", "b")
    draft, directory, token_id = _staged(conn, tmp_path, route="/settings")
    with pytest.raises(JiraError) as e:
        jira.publish(conn, directory, draft.draft_id, token_id)
    assert "check Jira" not in str(e.value) and "RFC-9457" in str(e.value)


def test_a_comment_is_published_to_its_ticket(conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path) -> None:
    with db.write(conn):
        draft = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"body": "Verified on b2"})
    directory = tmp_path / "approvals"
    token = approvals.mint(directory, draft.draft_id, draft.action, draft.target_key, draft.payload_sha256)
    assert jira.publish(conn, directory, draft.draft_id, token.token_id) == "DEMO-7"
    (write,) = _writes(fake_dir)
    assert write["body"] == "Verified on b2"  # --body-file takes the text itself, not the Draft's JSON
    argv = _argv(write)
    assert argv[:-1] == ["jira", "workitem", "comment", "create", "--key", "DEMO-7", "--body-file"]
    assert not Path(argv[-1]).exists()  # the temp body file is removed
    assert _draft(conn, draft.draft_id).status is DraftStatus.PUBLISHED


def test_the_fake_acli_refuses_the_old_comment_form(fake_dir: Path, tmp_path: Path) -> None:
    """acli's `comment` is a group whose only flag is -h, and `comment create` has no --from-json."""
    body = tmp_path / "body.json"
    body.write_text('{"body": "x"}')
    for argv in (
        ["comment", "--key", "DEMO-7", "--from-json", str(body)],
        ["comment", "create", "--key", "DEMO-7", "--from-json", str(body)],
        ["comment", "create", "--key", "DEMO-7", "--edit-last"],
    ):
        with pytest.raises(JiraError, match="unknown flag"):
            jira._run(["jira", "workitem", *argv], 10)
    assert _writes(fake_dir) == []


def test_a_comment_draft_without_a_text_body_fails(conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path) -> None:
    with db.write(conn):
        draft = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"text": "Verified on b2"})
    directory = tmp_path / "approvals"
    token = approvals.mint(directory, draft.draft_id, draft.action, draft.target_key, draft.payload_sha256)
    with pytest.raises(JiraError, match="body"):
        jira.publish(conn, directory, draft.draft_id, token.token_id)
    assert _writes(fake_dir) == [] and _draft(conn, draft.draft_id).status is DraftStatus.FAILED


def test_reusing_a_token_is_refused_and_runs_nothing(conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path) -> None:
    draft, directory, token_id = _staged(conn, tmp_path)
    jira.publish(conn, directory, draft.draft_id, token_id)
    with pytest.raises(approvals.ApprovalError):
        jira.publish(conn, directory, draft.draft_id, token_id)
    assert len(_writes(fake_dir)) == 1


def test_two_threads_racing_one_token_write_once(tmp_path: Path, fake_dir: Path) -> None:
    path = tmp_path / "race.db"
    setup = db.connect(path)
    draft, directory, token_id = _staged(setup, tmp_path)
    barrier = threading.Barrier(2)
    outcomes: list[object] = []

    def run() -> None:
        c = db.connect(path)
        try:
            barrier.wait()
            outcomes.append(jira.publish(c, directory, draft.draft_id, token_id))
        except (approvals.ApprovalError, JiraError) as e:
            outcomes.append(e)
        finally:
            c.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(_writes(fake_dir)) == 1
    winners = [o for o in outcomes if o == "DEMO-100"]
    losers = [o for o in outcomes if isinstance(o, (approvals.ApprovalError, JiraError))]
    assert len(winners) == 1 and len(losers) == 1
    assert _draft(setup, draft.draft_id).status is DraftStatus.PUBLISHED
    setup.close()


def test_two_tokens_for_one_draft_publish_it_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    creates = tmp_path / "creates.txt"
    _stub(
        tmp_path,
        monkeypatch,
        f"import time\nopen({str(creates)!r}, 'a').write('x')\ntime.sleep(1)\nprint('Work item DEMO-9 created')",
    )
    path = tmp_path / "race.db"
    setup = db.connect(path)
    draft, directory, first = _staged(setup, tmp_path)
    second = approvals.mint(directory, draft.draft_id, draft.action, draft.target_key, draft.payload_sha256).token_id
    barrier = threading.Barrier(2)
    outcomes: list[object] = []

    def run(token_id: str) -> None:
        c = db.connect(path)
        try:
            barrier.wait()
            outcomes.append(jira.publish(c, directory, draft.draft_id, token_id))
        except (approvals.ApprovalError, JiraError) as e:
            outcomes.append(e)
        finally:
            c.close()

    threads = [threading.Thread(target=run, args=(t,)) for t in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert creates.read_text() == "x", "acli created the ticket twice"
    assert outcomes.count("DEMO-9") == 1
    assert [type(o) for o in outcomes if o != "DEMO-9"] == [approvals.ApprovalError]
    assert len(list(directory.glob("*.json"))) == 1  # the losing token was not spent
    assert _draft(setup, draft.draft_id).status is DraftStatus.PUBLISHED
    setup.close()


def test_a_tampered_payload_is_refused_and_the_token_stays(
    conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path
) -> None:
    draft, directory, token_id = _staged(conn, tmp_path)
    with db.write(conn):
        conn.execute("UPDATE jira_drafts SET payload = ? WHERE draft_id = ?", ('{"summary":"edited"}', draft.draft_id))
    with pytest.raises(approvals.ApprovalError, match="changed"):
        jira.publish(conn, directory, draft.draft_id, token_id)
    assert (directory / f"{token_id}.json").exists()
    assert _writes(fake_dir) == []
    assert _draft(conn, draft.draft_id).status is DraftStatus.STAGED


def test_a_token_for_another_draft_is_refused(conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path) -> None:
    draft, directory, token_id = _staged(conn, tmp_path)
    _, _, other_token = _staged(conn, tmp_path, "/config-tool/transfer")
    with pytest.raises(approvals.ApprovalError):
        jira.publish(conn, directory, draft.draft_id, other_token)
    assert _writes(fake_dir) == []
    assert _draft(conn, draft.draft_id).published_ms is None  # a refused token leaves the draft publishable
    assert jira.publish(conn, directory, draft.draft_id, token_id) == "DEMO-100"


def test_only_a_staged_draft_is_published(conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path) -> None:
    draft, directory, token_id = _staged(conn, tmp_path)
    with db.write(conn):
        drafts.mark_failed(conn, draft.draft_id)
    with pytest.raises(approvals.ApprovalError, match="STAGED"):
        jira.publish(conn, directory, draft.draft_id, token_id)
    with pytest.raises(JiraError, match="no such draft"):
        jira.publish(conn, directory, "draft_missing", token_id)
    assert (directory / f"{token_id}.json").exists()
    assert _writes(fake_dir) == []


def test_an_acli_error_body_fails_the_draft_and_the_token_is_spent(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub(tmp_path, monkeypatch, "print('Error: field customfield_1 is required')")
    draft, directory, token_id = _staged(conn, tmp_path)
    with pytest.raises(JiraError, match="customfield_1"):
        jira.publish(conn, directory, draft.draft_id, token_id)
    assert _draft(conn, draft.draft_id).status is DraftStatus.FAILED
    assert not (directory / f"{token_id}.json").exists()
    assert conn.execute("SELECT status FROM bugs WHERE bug_id = ?", (draft.bug_id,)).fetchone()["status"] != "FILED"


def test_a_failure_after_a_create_names_the_created_key(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """acli made the ticket, then failed (here on a later step): the error names the key for a by-hand check."""
    script = "import sys; print('Work item DEMO-123 created'); print('upload failed: ' + 'x' * 400, file=sys.stderr)"
    _stub(tmp_path, monkeypatch, f"{script}; sys.exit(1)")
    draft, directory, token_id = _staged(conn, tmp_path)
    with pytest.raises(JiraError, match="DEMO-123") as raised:
        jira.publish(conn, directory, draft.draft_id, token_id)
    assert "check Jira" in str(raised.value) and _draft(conn, draft.draft_id).status is DraftStatus.FAILED


@pytest.mark.parametrize(
    "script",
    [
        "import sys; print('nope', file=sys.stderr); sys.exit(1)",
        "print('created, but no key in this text')",
        "import time; time.sleep(30)",
    ],
)
def test_other_acli_failures_also_fail_the_draft(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    _stub(tmp_path, monkeypatch, script)
    draft, directory, token_id = _staged(conn, tmp_path)
    with pytest.raises(JiraError):
        jira.publish(conn, directory, draft.draft_id, token_id, timeout_s=1)
    assert _draft(conn, draft.draft_id).status is DraftStatus.FAILED
    assert not (directory / f"{token_id}.json").exists()


# ---------------------------------------------------------------- hygiene


def test_jira_and_vault_import_neither_asyncio_nor_playwright() -> None:
    code = (
        "import argus.integrations.jira, argus.integrations.vault, sys; "
        "assert 'asyncio' not in sys.modules and 'playwright' not in sys.modules"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


# ---------------------------------------------------------------- argument safety


@pytest.mark.parametrize(("action", "target"), [(DraftAction.COMMENT, "--edit-last"), (DraftAction.CREATE_BUG, "-x")])
def test_a_draft_target_that_is_not_a_key_is_refused_before_its_token_is_spent(
    conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path, action: DraftAction, target: str
) -> None:
    obs = BugObservation(route_pattern="/x", title="t", symptom="s", severity=Severity.LOW)
    with db.write(conn):
        draft = drafts.stage(conn, action, target, {"body": "x"}, bug_id=bugs.insert_bug(conn, obs))
    directory = tmp_path / "approvals"
    token = approvals.mint(directory, draft.draft_id, draft.action, draft.target_key, draft.payload_sha256)
    with pytest.raises(JiraError, match="key"):
        jira.publish(conn, directory, draft.draft_id, token.token_id)
    assert (directory / f"{token.token_id}.json").exists() and _writes(fake_dir) == []
    assert _draft(conn, draft.draft_id).status is DraftStatus.STAGED


@pytest.mark.parametrize("jql", ["-flag", "  --help"])
def test_jql_that_reads_as_a_flag_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jql: str) -> None:
    _stub(tmp_path, monkeypatch, "import json, sys; print(json.dumps(sys.argv[1:]))")
    with pytest.raises(JiraError, match="'-'"):
        jira.search(jql)


def test_search_text_keeps_line_breaks_out_of_the_jql(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def search_tickets(jql: str, **_: object) -> list[object]:
        seen.append(jql)
        return []

    monkeypatch.setattr(jira, "search_tickets", search_tickets)
    jira.search_text("badge\r\nshows\nNaN", JiraConfig(project_key="DEMO"))
    assert seen == ['project = DEMO AND text ~ "badge shows NaN" ORDER BY updated DESC']


@pytest.mark.parametrize("size", [-1, -50])
def test_a_negative_batch_size_is_an_error(size: int) -> None:
    with pytest.raises(ValueError, match="batch"):
        jira.lookup_keys(["DEMO-1"], batch_size=size)


def test_crash_after_jira_write_keeps_claim(
    conn: sqlite3.Connection, tmp_path: Path, fake_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft, directory, token = _staged(conn, tmp_path)
    retry = approvals.mint(directory, draft.draft_id, draft.action, draft.target_key, draft.payload_sha256)

    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(drafts, "mark_published", fail)
        with pytest.raises(JiraError, match="DEMO-100 was written"):
            jira.publish(conn, directory, draft.draft_id, token)
    with pytest.raises(approvals.ApprovalError, match="cut short"):
        jira.publish(conn, directory, draft.draft_id, retry.token_id)
    jira.reconcile(conn, directory, draft.draft_id, "DEMO-100")
    assert _draft(conn, draft.draft_id).result_key == "DEMO-100"
    assert conn.execute("SELECT jira_key FROM bugs WHERE bug_id=?", (draft.bug_id,)).fetchone()[0] == "DEMO-100"
    assert len(_writes(fake_dir)) == 1


def test_error_on_stderr_with_zero_exit(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub(tmp_path, monkeypatch, "import sys; print('DEMO-123'); print('Error: incomplete',file=sys.stderr)")
    draft, directory, token = _staged(conn, tmp_path)
    with pytest.raises(JiraError, match="incomplete"):
        jira.publish(conn, directory, draft.draft_id, token)
    assert _draft(conn, draft.draft_id).status is DraftStatus.FAILED


def test_fictional_jira_replies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = json.loads((Path(__file__).parent / "fixtures" / "jira-reads.json").read_text())

    def reply(case: str) -> None:
        _stub(tmp_path, monkeypatch, f"print({json.dumps(cases[case])!r})", case)

    reply("all")
    assert ("customfield_101", "Acceptance criteria", "AC1: red") in jira.field_list("DEMO-1")
    reply("mapped")
    ticket = hydrator.ticket_from_json(
        jira.view_for("DEMO-1", JiraConfig(fields=JiraFields(acceptance_criteria="customfield_101")))
    )
    assert ticket.acs[0].text == "red" and ticket.comments == ("Look here",)
    reply("empty")
    assert not hydrator.ticket_from_json(jira.view_for("DEMO-1", JiraConfig())).comments
    reply("missing")
    with pytest.raises(JiraError, match="field list"):
        jira.field_list("DEMO-1")
    reply("page")
    with pytest.raises(JiraError, match="pagination"):
        jira.search_tickets("project = DEMO")
    reply("complete")
    assert [t.key for t in jira.search_tickets("project = DEMO")] == ["DEMO-1", "DEMO-2"]
