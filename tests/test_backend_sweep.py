"""A backend log check can be inapplicable until the Run shows otherwise."""

import sqlite3
from pathlib import Path

import pytest

import test_netlayer as network
import test_planner as plans
import twin_workspace as tw
from argus.codemap.impact import MapFacts
from argus.core.enums import ObligationKind as K
from argus.core.enums import ObligationStatus as O
from argus.core.enums import PrepassResult, QAStatus, ResolvedBy, RunMode, RunStatus
from argus.core.models import Fixture, Obligation, PageOutcome
from argus.engine import decisions, fsm, hydrator, obligations, planner, prepass, summary
from argus.integrations.monitors import Monitor
from argus.integrations.netlayer import Shape, classify
from argus.store import coverage, db, events, fixtures, runs
from argus.store.cas import CAS
from argus.store.fs import git
from argus.views import run as view


@pytest.fixture
def cas(tmp_path: Path) -> CAS:
    return CAS(tmp_path / "cas")


def _sweep(conn: sqlite3.Connection, rid: str) -> Obligation:
    (check,) = coverage.for_run(conn, rid, kind=K.BACKEND_SWEEP)
    return check


class Facts(plans.FakeFacts):
    required: bool | None = False

    def sweep_required(self, ticket_key: str) -> bool | None:
        return self.required


def _plan(
    conn: sqlite3.Connection, cas: CAS, required: bool | None = False, *, review: bool = False
) -> tuple[str, Facts]:
    page = plans._pages(conn, "/home")["/home"]
    tw.declare_routes(conn)
    facts = Facts([plans._hit(page, "/home", 1)])
    facts.required = required
    rid = plans._hydrated(conn, cas, facts, "Home page\nAC1: /home shows a title", review=review).run_id
    planner.plan(conn, cas, rid, facts)
    return rid, facts


def test_only_current_complete_stylesheet_history_exempts_the_sweep(conn: sqlite3.Connection, tmp_path: Path) -> None:
    tmp_path = tmp_path / "web"
    tmp_path.mkdir()
    tw.git(tmp_path, "init", "-q")
    style = tmp_path / "display.css"
    style.write_text(".title { color: navy }")
    tw.commit(tmp_path, tw.KEY)
    sha = (git(tmp_path, "rev-parse", "HEAD") or "").strip()
    conn.execute("INSERT INTO repos(repo_id,root,role,head_sha) VALUES('web',?,'frontend',?)", (str(tmp_path), sha))
    assert MapFacts(conn).sweep_required(tw.KEY) is False
    assert MapFacts(conn).sweep_required("DEMO-8") is None
    conn.execute("INSERT INTO repos(repo_id,root,role) VALUES('api',?,'backend')", (str(tmp_path.parent / "absent"),))
    assert MapFacts(conn).sweep_required(tw.KEY) is None
    conn.execute("DELETE FROM repos WHERE repo_id='api'")
    style.write_text("changed")
    assert MapFacts(conn).sweep_required(tw.KEY) is None
    tw.commit(tmp_path, "updated")
    assert MapFacts(conn).sweep_required(tw.KEY) is None
    (tmp_path / "unknown.tsx").write_text("export const value = 1")
    tw.commit(tmp_path, tw.KEY)
    assert MapFacts(conn).sweep_required(tw.KEY) is None
    (tmp_path / "unknown.tsx").rename(tmp_path / "renamed.css")
    tw.commit(tmp_path, "DEMO-8")
    conn.execute("UPDATE repos SET head_sha=?", ((git(tmp_path, "rev-parse", "HEAD") or "").strip(),))
    assert MapFacts(conn).sweep_required("DEMO-8") is None
    conn.execute("UPDATE repos SET role='backend'")
    assert MapFacts(conn).sweep_required(tw.KEY) is True


@pytest.mark.parametrize("answer,expected", [(" yes ", O.OPEN), ("NO", O.NOT_APPLICABLE)])
def test_uncertain_requires_a_run_answer(conn: sqlite3.Connection, cas: CAS, answer: str, expected: O) -> None:
    rid, facts = _plan(conn, cas, None)
    run = fsm.require(conn, rid)
    assert run.status is RunStatus.AWAITING_PLAN_APPROVAL
    (q,) = decisions.open_blocking(conn, run, run_only=True)
    assert q.run_id == rid and "backend" in q.question
    with pytest.raises(fsm.GuardRefused):
        fsm.approve(conn, rid, fsm.HUMAN)
    with pytest.raises(decisions.DecisionError, match="yes"):
        fsm.answer(conn, rid, q.decision_id, "approve")
    with pytest.raises(decisions.RunScopedDecision):
        decisions.answer_standalone(conn, q.decision_id, "no")
    assert fsm.answer(conn, rid, q.decision_id, answer).status is RunStatus.PREPASS_RUNNING
    assert _sweep(conn, rid).status is expected
    if expected is O.NOT_APPLICABLE:
        assert _sweep(conn, rid).resolved_by is ResolvedBy.HUMAN
    with pytest.raises(decisions.DecisionError, match="pending"):
        fsm.answer(conn, rid, q.decision_id, "no")
    other = plans._hydrated(conn, cas, facts, "Home page")
    assert planner.plan(conn, cas, other.run_id, facts).status is RunStatus.AWAITING_PLAN_APPROVAL


def test_replan_rechecks_and_retires_old_questions(conn: sqlite3.Connection, cas: CAS) -> None:
    rid, facts = _plan(conn, cas, review=True)
    ticket = hydrator.ticket_from_paste("Page theme", tw.KEY)
    assert _sweep(conn, rid).status is O.NOT_APPLICABLE
    planner.replan(conn, cas, rid, facts, ticket)
    assert _sweep(conn, rid).status is O.NOT_APPLICABLE
    facts.required = None
    run = planner.replan(conn, cas, rid, facts, ticket)
    (q,) = decisions.open_blocking(conn, run, run_only=True)
    assert _sweep(conn, rid).status is O.OPEN
    facts.required = True
    run = planner.replan(conn, cas, rid, facts, ticket)
    assert not decisions.open_blocking(conn, run, run_only=True)
    with pytest.raises(decisions.DecisionError, match="pending"):
        fsm.answer(conn, rid, q.decision_id, "no")
    facts.required = False
    planner.replan(conn, cas, rid, facts, ticket)
    assert _sweep(conn, rid).status is O.OPEN


def test_disabling_a_pending_sweep_retires_its_question(conn: sqlite3.Connection, cas: CAS) -> None:
    rid, facts = _plan(conn, cas, None)
    (q,) = decisions.open_blocking(conn, fsm.require(conn, rid), run_only=True)
    ticket = hydrator.ticket_from_paste("Home page\nAC1: /home shows a title", tw.KEY)
    replanned = planner.replan(conn, cas, rid, facts, ticket, sweep=False)
    assert replanned.status is RunStatus.PREPASS_RUNNING
    assert not coverage.for_run(conn, rid, kind=K.BACKEND_SWEEP)
    assert not decisions.open_blocking(conn, replanned, run_only=True)
    with pytest.raises(decisions.DecisionError, match="pending"):
        fsm.answer(conn, rid, q.decision_id, "no")
    assert "No backend log check ran" in summary.comment(conn, replanned)


def test_na_can_pass_is_explained_and_cannot_apply_to_pages(conn: sqlite3.Connection, cas: CAS) -> None:
    rid, _ = _plan(conn, cas)
    sweep = _sweep(conn, rid)
    assert sweep.status is O.NOT_APPLICABLE and sweep.resolved_by is ResolvedBy.COORDINATOR
    page = coverage.for_run(conn, rid, kind=K.IMPACTED_PAGE)[0]
    with pytest.raises(ValueError, match="N/A"):
        coverage.resolve(conn, page.obligation_id, O.NOT_APPLICABLE, ResolvedBy.HUMAN, waiver_reason="skip")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE coverage_obligations SET status='N/A' WHERE obligation_id=?", (page.obligation_id,))
    with db.write(conn):
        obligations.exploration_resumed(conn, rid)
        for o in coverage.for_run(conn, rid, status=O.OPEN):
            coverage.resolve(conn, o.obligation_id, O.VERIFIED, ResolvedBy.EXPLORER)
    run = fsm.require(conn, rid)
    assert fsm.qa_status(conn, run) is QAStatus.PASSED
    for text in (
        view.status(summary.status(conn, rid)),
        view.report_md(summary.report_data(conn, rid)),
        summary.comment(conn, run),
    ):
        assert "N/A backend_sweep" in text and "stylesheets" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["error", "graphql", "failed", "schema", "write", "record", "dependency", "prepass"])
async def test_reads_preserve_na_and_backend_evidence_reopens_it(
    conn: sqlite3.Connection, cas: CAS, cause: str
) -> None:
    rid, facts = _plan(conn, cas)
    monitor = Monitor(conn, cas, run_id=rid, contract=lambda method, *_: ["name"] if method == "GET" else [])
    url = "https://app.example.com/home"
    monitor.observe_http(url, method="GET", status=200, resource_type="fetch")
    monitor.observe_http(
        url,
        method="POST",
        status=200,
        request_body={"operationName": "Read"},
        resource_type="xhr",
        response_body=b'{"data":{"name":"ok"}}',
        content_type="application/json",
    )
    auth = Shape(
        method="POST", path_pattern="/login", operation="", auth=True, is_write=True, sensitive=False, first_party=True
    )
    monitor.observe_http(url, method="POST", status=200, shape=auth, resource_type="fetch")
    await monitor.settle()
    assert "N/A backend_sweep" in view.status(summary.status(conn, rid))
    if cause == "record":
        fixtures.register(conn, Fixture(run_id=rid, kind="item", remote_id="x", teardown_op="remove", teardown_args={}))
    elif cause == "dependency":
        conn.execute("""INSERT INTO code_nodes(node_id,repo_id,rel_path,kind,name,terms)
            VALUES(99,'web','routes.ts','api_client','GET /orders','orders')""")
        conn.execute("INSERT INTO code_edges(src,dst,kind) SELECT DISTINCT page_id,99,'calls_operation' FROM run_pages")
    elif cause == "failed":
        monitor.observe_failed_request(url, method="GET", error_text="failed", resource_type="fetch")
    elif cause == "graphql":
        monitor.observe_http(
            url,
            method="POST",
            status=200,
            request_body={"operationName": "Read"},
            resource_type="xhr",
            response_body=b'{"errors":[{"message":"failed"}]}',
            content_type="application/json",
        )
    elif cause == "schema":
        monitor.observe_http(
            url,
            method="GET",
            status=200,
            resource_type="fetch",
            response_body=b'{"other":1}',
            content_type="application/json",
        )
    elif cause == "prepass":
        task = prepass.pending(conn, rid)[0]
        prepass.record(
            conn,
            rid,
            task.page_id,
            PageOutcome(PrepassResult.ANOMALY, failed_calls=(("trace", "GET /home -> 500"),)),
            facts=facts,
        )
    else:
        monitor.observe_http(
            url,
            method="POST" if cause == "write" else "GET",
            status=500 if cause == "error" else 201,
            resource_type="fetch",
        )
    await monitor.settle()
    assert "OPEN backend_sweep" in view.status(summary.status(conn, rid))
    assert _sweep(conn, rid).sweep_reason
    assert len(events.of_type(conn, "sweep.reopened", run_id=rid)) == 1
    assert len(events.of_type(conn, "backend.observed", run_id=rid)) <= 1
    assert not obligations.plan_sweep(conn, rid, False)
    assert _sweep(conn, rid).status is O.OPEN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second,reply,reopens",
    [
        ("List", b'[{"data":{}},{"data":{}}]', False),
        ("Save", b'[{"data":{}},{"data":{}}]', True),
        ("List", b'[{"data":{}},{"errors":[{"message":"bad reply"}]}]', True),
    ],
)
async def test_graphql_batches_check_every_selected_operation(
    conn: sqlite3.Connection, cas: CAS, second: str, reply: bytes, reopens: bool
) -> None:
    rid, _ = _plan(conn, cas, None)
    (question,) = decisions.open_blocking(conn, fsm.require(conn, rid), run_only=True)
    fsm.answer(conn, rid, question.decision_id, "no")
    mon = Monitor(conn, cas, run_id=rid)
    url = network.APP + "/graphql"
    body = b"[" + network._gql("List", "query List { a } mutation Save { b }") + b"," + network._gql(second) + b"]"
    shape = classify(network.CFG, "POST", url, body)
    assert shape.is_write == (second == "Save")
    assert not shape.sensitive
    mon.observe_http(
        url,
        method="POST",
        status=200,
        resource_type="xhr",
        shape=shape,
        response_body=reply,
        content_type="application/json",
    )
    await mon.settle()
    with db.write(conn):
        fsm.advance(conn, rid)
    assert _sweep(conn, rid).status is (O.OPEN if reopens else O.NOT_APPLICABLE)


@pytest.mark.parametrize("second,write", [("List", False), ("Save", True)])
def test_token_refresh_alone_does_not_turn_a_batch_into_an_application_write(second: str, write: bool) -> None:
    body = b"[" + network._gql("RefreshToken", "mutation RefreshToken { refresh }") + b"," + network._gql(second) + b"]"
    shape = classify(network.CFG, "POST", network.APP + "/graphql", body)
    assert shape.auth and shape.is_write and not shape.sensitive
    assert shape.backend_write is write


@pytest.mark.parametrize("changed", [True, False])
def test_close_rechecks_api_source_and_preserves_history(
    conn: sqlite3.Connection, cas: CAS, tmp_path: Path, changed: bool
) -> None:
    page = plans._pages(conn, "/home")["/home"]
    tw.declare_routes(conn)
    source = tmp_path / "api.ts"
    source.write_text("export const orders = '/orders'")
    conn.execute("UPDATE repos SET root=?", (str(tmp_path),))
    conn.execute("""INSERT INTO indexed_files(repo_id,rel_path,blake3_hash,lang,last_synced_ms)
        VALUES('web','api.ts','digest','ts',1)""")
    conn.execute("""INSERT INTO code_nodes(node_id,repo_id,rel_path,kind,name,terms)
        VALUES(99,'web','api.ts','api_client','GET /orders','orders')""")
    conn.execute("INSERT INTO code_edges(src,dst,kind) VALUES(?,99,'calls_operation')", (page,))
    facts = Facts([plans._hit(page, "/home", 1)])
    rid = plans._hydrated(conn, cas, facts, "Home page\nAC1: /home shows a title").run_id
    planner.plan(conn, cas, rid, facts)
    with db.write(conn):
        conn.execute("UPDATE runs SET status='AWAITING_CLOSE_DECISION' WHERE run_id=?", (rid,))
        for o in coverage.for_run(conn, rid, status=O.OPEN):
            coverage.resolve(conn, o.obligation_id, O.VERIFIED, ResolvedBy.EXPLORER)
    assert _sweep(conn, rid).status is O.NOT_APPLICABLE
    if changed:
        source.write_text("export const orders = '/invoices'")
        with pytest.raises(fsm.GuardRefused):
            fsm.close(conn, rid, fsm.HUMAN)
        assert _sweep(conn, rid).status is O.OPEN
        assert "close --sweep" in fsm.next_step(conn, rid)
    else:
        (tmp_path / "unrelated.ts").write_text("export const label = 'Title'")
        assert fsm.close(conn, rid, fsm.HUMAN).qa_status is QAStatus.PASSED
        source.write_text("updated after close")
        assert "N/A backend_sweep" in view.status(summary.status(conn, rid))


def test_explore_keeps_its_sweep(conn: sqlite3.Connection, cas: CAS) -> None:
    page = plans._pages(conn, "/home")["/home"]
    facts = Facts([plans._hit(page, "/home", 1)])
    with db.write(conn):
        rid = runs.create(conn, mode=RunMode.EXPLORE).run_id
        events.append(conn, rid, "human", "run.started", {"targets": ["/home"]})
    hydrator.hydrate(conn, cas, rid, facts=facts, ticket=None)
    planner.plan(conn, cas, rid, facts, extra_routes=["/home"])
    assert _sweep(conn, rid).status is O.OPEN
