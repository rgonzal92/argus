"""Phase 3 store additions: signals, API call shapes, visual baselines, Jira drafts, path-to-page matching."""

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from msgspec.structs import replace

from argus.core.enums import DraftAction, DraftStatus, Severity, SignalKind
from argus.core.models import ApiCall, BugObservation, JsonValue
from argus.store import approvals, bugs, db, drafts, signals
from argus.store.pages import ensure_page, mutation_names, page_for_path, resolve_page
from argus.store.write_queue import RETRY_S, WriteQueue, awrite

# ---------------------------------------------------------------- signals


def _run(conn: sqlite3.Connection, run_id: str, created_ms: int) -> None:
    conn.execute(
        "INSERT INTO runs(run_id, mode, ticket_key, persona, status, created_ms, updated_ms)"
        " VALUES (?, 'VERIFY', 'DEMO-1', 'admin', 'EXPLORING', ?, ?)",
        (run_id, created_ms, created_ms),
    )


def _signal(conn: sqlite3.Connection, sig_key: str) -> sqlite3.Row:
    row: sqlite3.Row = conn.execute("SELECT * FROM signals WHERE sig_key = ?", (sig_key,)).fetchone()
    return row


def test_a_signal_is_one_row_per_page_kind_and_key(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/dashboard")
    a = signals.record_signal(conn, pid, SignalKind.BAD_TEXT, "NaN|badge", sample="first", build="b1", ts_ms=10)
    b = signals.record_signal(conn, pid, SignalKind.BAD_TEXT, "NaN|badge", sample="second", build="b2", ts_ms=20)
    c = signals.record_signal(conn, pid, SignalKind.CONSOLE_ERROR, "NaN|badge", ts_ms=30)
    assert a == b != c
    row = _signal(conn, "NaN|badge")
    assert (row["sample"], row["first_build"], row["last_build"]) == ("first", "b1", "b2")
    assert (row["first_seen_ms"], row["last_seen_ms"], row["seen_runs"], row["status"]) == (10, 20, 1, "ACTIVE")
    signals.record_signal(conn, pid, SignalKind.BAD_TEXT, "NaN|badge", ts_ms=5)  # an older hit never rewinds
    assert _signal(conn, "NaN|badge")["last_seen_ms"] == 20


def test_seen_runs_counts_each_run_once(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/dashboard")
    _run(conn, "run_a", 100)
    _run(conn, "run_b", 1000)
    for ts in (150, 160):
        signals.record_signal(conn, pid, SignalKind.JS_ERROR, "TypeError|x", run_id="run_a", ts_ms=ts)
    assert _signal(conn, "TypeError|x")["seen_runs"] == 1
    for ts in (1100, 1200):
        signals.record_signal(conn, pid, SignalKind.JS_ERROR, "TypeError|x", run_id="run_b", ts_ms=ts)
    assert _signal(conn, "TypeError|x")["seen_runs"] == 2


def test_signal_samples_are_masked_and_capped(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/members")
    sample = "fetch failed Authorization: Bearer abcdefgh.ijklmnop " + "x" * 5000
    signals.record_signal(conn, pid, SignalKind.HTTP_ERROR, "401|/api/me", sample=sample, ts_ms=1)
    stored = _signal(conn, "401|/api/me")["sample"]
    assert "abcdefgh" not in stored and len(stored) <= signals.SAMPLE_CAP


def test_api_calls_upsert_and_sensitive_ones_are_listed(conn: sqlite3.Connection) -> None:
    members, items = ensure_page(conn, "/members"), ensure_page(conn, "/items/:itemId")
    delete = ApiCall(page_id=members, method="DELETE", path_pattern="/api/members/:id", is_write=True, sensitive=True)
    first = signals.upsert_api_call(conn, replace(delete, last_status=204, last_seen_ms=10))
    again = signals.upsert_api_call(conn, replace(delete, sensitive=False, request_cas="ab" * 32, last_seen_ms=20))
    assert first == again
    signals.upsert_api_call(conn, ApiCall(page_id=members, method="GET", path_pattern="/api/members", is_write=False))
    signals.upsert_api_call(
        conn,
        ApiCall(
            page_id=items,
            method="POST",
            path_pattern="/graphql",
            operation="UpdateLoanLimits",
            is_write=True,
            sensitive=True,
            last_status=200,
        ),
    )
    (only,) = signals.sensitive_calls(conn, members)
    assert only.call_id == first and only.sensitive  # once sensitive, a later classification never clears it
    assert (only.last_status, only.request_cas, only.last_seen_ms) == (204, "ab" * 32, 20)
    assert [c.operation for c in signals.sensitive_calls(conn)] == ["", "UpdateLoanLimits"]


@pytest.mark.asyncio
async def test_a_queued_write_that_fails_is_dropped_alone(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/reports")
    queue = WriteQueue(conn)

    def bad(c: sqlite3.Connection) -> None:
        raise ValueError("bad row")

    queue.put(lambda c: signals.record_signal(c, pid, SignalKind.JS_ERROR, "a"))  # one batch: the task has not run
    queue.put(bad)
    queue.put(lambda c: signals.record_signal(c, pid, SignalKind.JS_ERROR, "b"))
    await queue.flush()
    assert {r[0] for r in conn.execute("SELECT sig_key FROM signals")} == {"a", "b"}
    assert queue.error == "ValueError: bad row"


def _busy(code: int) -> sqlite3.OperationalError:
    e = sqlite3.OperationalError("database is locked")
    e.sqlite_errorcode = code
    return e


@pytest.mark.parametrize("code", [5, 6, 517, 262])  # BUSY, LOCKED, BUSY_SNAPSHOT, LOCKED_SHAREDCACHE
def test_an_extended_busy_code_is_retried_not_dropped(conn: sqlite3.Connection, code: int) -> None:
    def taken(c: sqlite3.Connection) -> None:
        raise _busy(code)

    queue = WriteQueue(conn)
    assert queue._apply([taken]) is None and queue.error == ""
    assert queue._apply([lambda c: (_ for _ in ()).throw(_busy(1))]) is False  # SQLITE_ERROR: dropped


@pytest.mark.asyncio
async def test_awrite_waits_for_the_lock_without_blocking_the_loop(conn: sqlite3.Connection, tmp_path: Path) -> None:
    other = db.connect(tmp_path / "argus.db")
    other.execute("BEGIN IMMEDIATE")  # another connection holds the write lock

    async def later() -> int:
        async with awrite(conn) as c:
            return ensure_page(c, "/later")

    task = asyncio.create_task(later())
    ticks = 0
    while ticks < 5:
        await asyncio.sleep(RETRY_S)  # the loop keeps running meanwhile
        ticks += 1
    assert not task.done()
    other.execute("COMMIT")
    assert await asyncio.wait_for(task, 2) == page_for_path(conn, "/later")
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError):
        async with awrite(conn, timeout_s=0.2) as c:
            ensure_page(c, "/never")
    other.execute("ROLLBACK")
    other.close()
    assert page_for_path(conn, "/never") is None and not conn.in_transaction
    with pytest.raises(ValueError, match="boom"):
        async with awrite(conn) as c:
            ensure_page(c, "/rolled-back")
            raise ValueError("boom")
    assert page_for_path(conn, "/rolled-back") is None and not conn.in_transaction


def test_visual_baselines(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/reports")
    assert signals.get_baseline(conn, pid, "390x844") is None
    assert signals.add_baseline(conn, pid, "390x844", "aa" * 32, build="b1") is None
    assert signals.add_baseline(conn, pid, "390x844", "bb" * 32, tenant="north", build="b1") is None
    assert signals.add_baseline(conn, pid, "390x844", "cc" * 32, build="b2") == "aa" * 32
    assert signals.get_baseline(conn, pid, "390x844") == "aa" * 32
    assert signals.get_baseline(conn, pid, "390x844", tenant="north") == "bb" * 32
    assert signals.get_baseline(conn, pid, "1440x900") is None


# ---------------------------------------------------------------- Jira drafts

PAYLOAD: dict[str, JsonValue] = {"summary": "Badge shows NaN", "fields": {"labels": ["argus"], "priority": 2}}


def test_payload_hash_is_sha256_of_sorted_compact_json() -> None:
    expected = hashlib.sha256(json.dumps(PAYLOAD, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    reordered: dict[str, JsonValue] = {"fields": {"priority": 2, "labels": ["argus"]}, "summary": "Badge shows NaN"}
    assert drafts.payload_sha256(PAYLOAD) == drafts.payload_sha256(reordered) == expected


def _bug(conn: sqlite3.Connection) -> str:
    obs = BugObservation(route_pattern="/dashboard", title="Badge shows NaN", symptom="NaN", severity=Severity.MEDIUM)
    return bugs.insert_bug(conn, obs)


def test_stage_and_get(conn: sqlite3.Connection) -> None:
    bug_id = _bug(conn)
    d = drafts.stage(conn, DraftAction.CREATE_BUG, "DEMO", PAYLOAD, bug_id=bug_id, run_id="run_1")
    got = drafts.get(conn, d.draft_id)
    assert got == d and got.status is DraftStatus.STAGED and got.payload == PAYLOAD
    assert got.payload_sha256 == drafts.payload_sha256(got.payload)  # recomputable from what was stored
    assert drafts.get(conn, "draft_missing") is None


def test_stage_refuses_a_bug_ticket_without_its_bug(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="bug_id"):
        drafts.stage(conn, DraftAction.CREATE_BUG, "DEMO", {"summary": "x"})


def test_the_staged_hash_is_what_an_approval_token_accepts(conn: sqlite3.Connection, tmp_path: Path) -> None:
    d = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"body": "Verified on b2"})
    token = approvals.mint(tmp_path, d.draft_id, d.action, d.target_key, d.payload_sha256)
    again = drafts.get(conn, d.draft_id)
    assert again is not None
    approvals.consume(
        tmp_path, token.token_id, d.draft_id, d.action, d.target_key, drafts.payload_sha256(again.payload)
    )


def test_publishing_a_bug_ticket_files_the_bug(conn: sqlite3.Connection) -> None:
    bug_id = _bug(conn)
    d = drafts.stage(conn, DraftAction.CREATE_BUG, "DEMO", PAYLOAD, bug_id=bug_id)
    with pytest.raises(RuntimeError, match="transaction"):
        drafts.mark_published(conn, d.draft_id, "DEMO-100")
    with db.write(conn):
        drafts.mark_published(conn, d.draft_id, "DEMO-100", ts_ms=42)
    got = drafts.get(conn, d.draft_id)
    assert got is not None and (got.status, got.result_key, got.published_ms) == (DraftStatus.PUBLISHED, "DEMO-100", 42)
    row = conn.execute("SELECT jira_key, status FROM bugs WHERE bug_id = ?", (bug_id,)).fetchone()
    assert tuple(row) == ("DEMO-100", "FILED")
    assert bugs.search(conn, "DEMO-100")[0].bug_id == bug_id
    with pytest.raises(ValueError, match="STAGED"), db.write(conn):
        drafts.mark_published(conn, d.draft_id, "DEMO-101")


def test_a_comment_publish_leaves_bugs_alone_and_failure_is_final(conn: sqlite3.Connection) -> None:
    bug_id = _bug(conn)
    c = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"body": "ok"}, bug_id=bug_id)
    with db.write(conn):
        drafts.mark_published(conn, c.draft_id, "10001")
    assert conn.execute("SELECT jira_key, status FROM bugs").fetchone()[1] == "SUSPECTED"
    f = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"body": "again"})
    drafts.mark_failed(conn, f.draft_id)
    got = drafts.get(conn, f.draft_id)
    assert got is not None and got.status is DraftStatus.FAILED and got.published_ms is None
    with pytest.raises(ValueError, match="STAGED"), db.write(conn):
        drafts.mark_published(conn, f.draft_id, "10002")
    with pytest.raises(ValueError, match="STAGED"):
        drafts.mark_failed(conn, f.draft_id)


def test_a_draft_is_claimed_once_and_a_claimed_draft_still_finishes(conn: sqlite3.Connection) -> None:
    def got(draft_id: str) -> tuple[DraftStatus, int | None]:
        d = drafts.get(conn, draft_id)
        assert d is not None
        return d.status, d.published_ms

    a = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"body": "a"})
    with db.write(conn):
        assert drafts.claim(conn, a.draft_id, ts_ms=5) and not drafts.claim(conn, a.draft_id)
    assert got(a.draft_id) == (DraftStatus.STAGED, 5)
    with db.write(conn):
        drafts.release(conn, a.draft_id)
        assert got(a.draft_id) == (DraftStatus.STAGED, None)
        assert drafts.claim(conn, a.draft_id)
        drafts.mark_failed(conn, a.draft_id)
        assert not drafts.claim(conn, a.draft_id)
    assert got(a.draft_id) == (DraftStatus.FAILED, None)
    b = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"body": "b"})
    with db.write(conn):
        assert drafts.claim(conn, b.draft_id, ts_ms=5)
        drafts.mark_published(conn, b.draft_id, "10003", ts_ms=9)
    assert got(b.draft_id) == (DraftStatus.PUBLISHED, 9)


def test_staged_lists_the_drafts_waiting_for_a_publish(conn: sqlite3.Connection) -> None:
    first = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"body": "a"}, ts_ms=1)
    gone = drafts.stage(conn, DraftAction.COMMENT, "DEMO-7", {"body": "b"}, ts_ms=2)
    later = drafts.stage(conn, DraftAction.COMMENT, "DEMO-8", {"body": "c"}, ts_ms=3)
    with db.write(conn):
        drafts.mark_failed(conn, gone.draft_id)
    assert drafts.staged(conn) == [first, later]


# ---------------------------------------------------------------- pages


@pytest.fixture
def routes(conn: sqlite3.Connection) -> dict[str, int]:
    names = ["/", "/items/:itemId", "/items/:itemId/settings", "/items/new", "/a/:x/c", "/a/b/:y", "/members"]
    names += ["/a/:x/c/d", "/a/b/:y/:z"]
    out = {r: ensure_page(conn, r) for r in names}
    out["section"] = ensure_page(conn, "/members#invite")
    return out


@pytest.mark.parametrize(
    ("path", "route"),
    [
        ("/items/42", "/items/:itemId"),
        ("/items/42/", "/items/:itemId"),
        ("/items/new", "/items/new"),  # a literal segment beats a parameter
        ("http://127.0.0.1:8123/items/42/settings?tab=loans#top", "/items/:itemId/settings"),
        ("/a/b/c", "/a/b/:y"),  # same count of literals: the earlier literal wins
        ("/a/b/c/d", "/a/:x/c/d"),  # more literals beat an earlier literal
        ("/", "/"),
        ("", "/"),
        ("/members#invite", "/members"),  # a URL fragment is not a Section's click path
        ("/members/9/extra", None),
        ("/nope", None),
    ],
)
def test_page_for_path(conn: sqlite3.Connection, routes: dict[str, int], path: str, route: str | None) -> None:
    assert page_for_path(conn, path) == (routes[route] if route else None)


def test_page_for_path_falls_back_to_the_normalized_route(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/legacy/:id#tab")  # imported from v1: only an exact normalized match finds it
    assert page_for_path(conn, "/legacy/42#tab") == pid


def test_resolve_page_finds_sections_by_pattern_and_instance_path(
    conn: sqlite3.Connection, routes: dict[str, int]
) -> None:
    fees = ensure_page(conn, "/items/:itemId#fees")
    assert resolve_page(conn, "/members#invite") == routes["section"]
    assert resolve_page(conn, "/items/42#fees") == fees
    assert resolve_page(conn, "/items/42#unknown") == routes["/items/:itemId"]


def test_mutation_names(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO repos(repo_id, root, role) VALUES ('web', '/src/web', 'frontend')")
    conn.execute(
        "INSERT INTO indexed_files(repo_id, rel_path, blake3_hash, lang, last_synced_ms)"
        " VALUES ('web','a.ts','h','ts',1)"
    )
    for name, attrs in [
        ("CreateItem", '{"op_type": "mutation"}'),
        ("UpdateLoanLimits", '{"op_type": "mutation", "root_fields": ["updateLoanLimits"]}'),
        ("GetItem", '{"op_type": "query"}'),
        ("OnChange", '{"op_type": "subscription"}'),
        ("Legacy", None),
    ]:
        conn.execute(
            "INSERT INTO code_nodes(repo_id, rel_path, kind, name, terms, attrs)"
            " VALUES ('web','a.ts','operation',?,?,?)",
            (name, name.lower(), attrs),
        )
    conn.execute(
        "INSERT INTO code_nodes(repo_id, rel_path, kind, name, terms, attrs)"
        " VALUES ('web','a.ts','handler','DeleteItem','delete item','{\"op_type\": \"mutation\"}')"
    )
    assert mutation_names(conn) == {"CreateItem", "UpdateLoanLimits"}
