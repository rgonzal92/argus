"""The run ops without a browser (spec 12.3): env check, plan hydrate, run start / plan / claim-page / record-page /
close / status / report / compile-spec, inbox. Drift (6.7) is checked at a Run's first claim-page here, and at close."""

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress

import msgspec

from argus.codemap import research
from argus.codemap.impact import MapFacts
from argus.core.config import SESSION
from argus.core.enums import BudgetMode, ObligationKind, ObligationStatus, RunMode, RunStatus, Severity
from argus.core.fingerprint import normalize_endpoint
from argus.core.ids import TICKET_KEY_RE
from argus.core.models import Bug, BugObservation, JsonValue, TicketSummary
from argus.core.policy import FIELD_EXPORT
from argus.engine import (
    build_change,
    decisions,
    fsm,
    hydrator,
    leases,
    planner,
    spec_compiler,
    summary,
    sweeps,
    triage,
    unverified,
)
from argus.integrations import jira
from argus.integrations.envcheck import env_report
from argus.integrations.vault import VaultError
from argus.store import bugs, coverage, db, pages, runs
from argus.store import research as cached
from argus.surface.context import EXIT_FAILED, Args, Ctx, Refused, Reply, Usage, checked_base, ticket_key, write_file
from argus.views import inbox as inbox_view
from argus.views import run as view

_RUN_ID = re.compile(r"run_[0-9a-z]+")

REFUSED = (
    decisions.DecisionError,
    fsm.FsmError,
    hydrator.HydrateError,
    planner.PlanError,
    leases.StaleLease,
    jira.JiraError,
    LookupError,
)


@contextmanager
def _engine(ctx: Ctx, run_id: str | None = None) -> Iterator[sqlite3.Connection]:
    """The store; an engine refusal (or a bad number) becomes `argus: <reason>` and the Run's next step."""
    conn = ctx.db()
    try:
        yield conn
    except (*REFUSED, ValueError) as e:
        step = fsm.next_step(conn, run_id, max_explorers=_most(ctx)) if run_id and runs.get(conn, run_id) else ""
        raise Refused(str(e), next_step=step) from e


def _most(ctx: Ctx) -> int:
    """browser.max_explorers: whether a claim can succeed, so whether next_step offers one."""
    return ctx.config.browser.max_explorers


def env_check(ctx: Ctx, args: Args) -> Reply:
    """GET the version and health paths on app.base_url, a guard_policy.json staging host: the Build and health. This
    is the `--no-daemon` form, with no session; the daemon runs browser.env_check, through the saved session."""
    args.finish(0, 0)
    report = env_report(checked_base(ctx), ctx.config.env)
    return Reply(out=view.env(report), exit=0 if report.healthy else EXIT_FAILED)


_CRITERIA = re.compile(r"(?im)accept|^\s*(?:given|when|then)\b")


def _field_list(ctx: Ctx, key: str) -> None:
    """Once per workspace: save the field list this ticket shows as jira_fields.json (admin doctor checks
    [jira.fields] against it), and name the custom field that reads like acceptance criteria. It proposes; the
    human sets [jira.fields]. A failed discovery gives a notice and saves nothing."""
    path = ctx.argus_dir / FIELD_EXPORT
    try:
        found = [] if path.exists() else jira.field_list(key)
        if found:
            write_file(path, json.dumps([{"id": i, "name": n} for i, n, _ in found], indent=1) + "\n")
        texts = ((i, f"{n}\n{hydrator.field_text(v)}") for i, n, v in found if i.startswith("customfield_"))
        looks = next((i for i, text in texts if _CRITERIA.search(text)), None)
        if looks and not ctx.config.jira.fields.acceptance_criteria:
            ctx.notices.append(
                f'{looks} reads like acceptance criteria: set [jira.fields] acceptance_criteria = "{looks}"'
            )

    except jira.JiraError:
        ctx.notices.append("Jira field discovery failed. Check the field mapping.")


def request_research(ctx: Ctx, rid: str, ticket: hydrator.Ticket | None) -> bool:
    if not ctx.config.source_repos:
        return False
    conn = ctx.db()
    digest = hydrator.ticket_hash(ticket) if ticket else "explore"
    missing = [
        a.id
        for a in (ticket.acs if ticket else ())
        if not {"route"}
        <= (
            kinds := {
                k for k, _, _ in cached.facts(conn, cached.criterion(ticket.key if ticket else None, a.id, a.text))
            }
        )
        or not kinds.intersection({"rule", "independent"})
        or cached.facts(conn, cached.criterion(ticket.key if ticket else None, a.id, a.text), stale=True)
    ]
    if ctx.config.app.qa_tenant_id and not cached.agency(conn):
        missing.append("agency")
    if not missing:
        conn.execute("UPDATE investigation SET pending=NULL WHERE run_id=?", (rid,))
        return False
    conn.execute(
        """INSERT INTO investigation(run_id,pending) VALUES(?,?)
        ON CONFLICT(run_id) DO UPDATE SET pending=excluded.pending WHERE pending IS NOT ?""",
        (rid, digest, "done:" + digest),
    )
    return bool(conn.execute("SELECT pending FROM investigation WHERE run_id=?", (rid,)).fetchone()[0] == digest)


def plan_hydrate(ctx: Ctx, args: Args) -> str:
    paste = args.opt("--paste")
    (run_id,) = args.finish(1, 1)
    if paste not in (None, "-"):
        raise Usage("--paste takes the ticket text: inline, or '@<path>' to a file")
    with _engine(ctx, run_id) as conn:
        run = fsm.require(conn, run_id)
        ticket = None
        if run.mode is RunMode.VERIFY:
            key = run.ticket_key or ""
            raw = args.stdin().decode(errors="replace") if paste else ""
            ticket = hydrator.ticket_from_paste(raw, key) if paste else ctx.ticket(key)
            if not paste:
                _field_list(ctx, key)
        research.refresh(conn, ctx.config, ctx.workspace)
        run = hydrator.hydrate(
            conn, ctx.cas, run_id, facts=MapFacts(conn), ticket=ticket, base_url=ctx.config.app.base_url
        )
        request_research(ctx, run_id, ticket)
        return view.status(
            ctx.run_summary(run_id),
            head=(
                f"research mapper: {ctx.agent('mapper')}"
                + " (include tenant discovery)" * bool(ctx.config.app.qa_tenant_id)
                + "\n"
                if ctx.config.source_repos
                else ""
            )
            + hydrator.render(hydrator.load(ctx.cas, run)),
        )


def run_start(ctx: Ctx, args: Args) -> str:
    explore, review = args.flag("--explore"), args.flag("--review")
    targets = args.many("--target")
    budget = args.opt("--budget", ctx.config.budget)
    tenant = args.opt("--tenant")
    keys = args.finish(int(not explore), int(not explore))
    if keys and re.fullmatch(r"[0-9]+", keys[0]):
        if not (project := ctx.config.jira.project_key):
            raise Usage(
                "jira.project_key is not set",
                next_step="set project_key under [jira] in .argus/config.toml or supply a full key such as PROJ-123",
            )
        keys[0] = f"{project}-{keys[0]}"
    key = ticket_key(keys[0]) if keys else None
    if budget not in tuple(BudgetMode):
        raise Usage(f"--budget {budget} is not lean, standard or deep")
    try:
        if SESSION not in ctx.vault.names():
            raise Refused("not signed in", next_step="argus auth login")
    except VaultError as e:
        raise Refused(str(e)) from None
    ctx.agent("mapper")
    ctx.agent("explorer")  # repair a broken definition before opening a Run would block updates
    with _engine(ctx) as conn:
        run, resumed = fsm.start_or_resume(
            conn,
            mode=RunMode.EXPLORE if explore else RunMode.VERIFY,
            signed_in=True,
            ticket_key=key,
            targets=targets,
            tenant=tenant,
            budget=BudgetMode(budget),
            review=review,
            manual=ctx.manual_build(),
        )
        head = f"resumed {run.run_id}: an open Run for {key}" if resumed else f"started {run.run_id}"
        return view.status(ctx.run_summary(run.run_id), head=head)


def _park(ctx: Ctx, args: Args, question: str) -> str:
    page, key, tenant, assumed = (args.opt(f"--{o}") for o in ("page", "ticket", "tenant", "assumption"))
    args.finish(0, 0)
    if not question or (key is not None and not TICKET_KEY_RE.fullmatch(key)):
        raise Usage("--ask takes a question; --ticket takes a ticket key")
    with _engine(ctx) as conn:
        page_id = None if page is None else pages.page_id(conn, page)
        if page is not None and page_id is None:
            raise Refused(f"no page with route pattern {page!r} in the code map", next_step="argus map sync")
        asked = decisions.park(conn, question, page_id=page_id, ticket_key=key, tenant=tenant, assumption=assumed)
    return view.ended(f"decision {asked} parked", f'argus run plan --answer {asked} "<answer>"')


def _answer(ctx: Ctx, decision: str, text: str) -> str:
    if not decision.isdecimal() or not text.strip():
        raise Usage("--answer takes a decision id and the answer's text")
    with _engine(ctx) as conn:
        try:
            decisions.answer_standalone(conn, int(decision), text)
        except decisions.RunScopedDecision as e:
            step = f'argus run plan {e.run_id} --answer {e.decision_id} "<answer>"'
            raise Refused(str(e), next_step=step) from None
    return f"decision {decision} answered\n"


def run_plan(ctx: Ctx, args: Args) -> str:
    """Two forms, told apart by the first positional. A run id (`run_` and lowercase letters or numbers) names the
    Run whose plan Gate this is: `<run> [--page <route>...]` plans, or `--approve`, `--replan`, `--answer <id>
    <text>`. Anything else is standalone, with no Run: `--ask <question> [--page <route>] [--ticket <key>] [--tenant
    <t>] [--assumption <text>]` parks a question, and `--answer <id> <text>` answers any decision but a Run's own."""
    if (question := args.opt("--ask")) is not None:
        return _park(ctx, args, question.strip())
    approve, replan = args.flag("--approve"), args.flag("--replan")
    trace = args.opt("--research")
    extra = args.many("--page")
    answer = args.opt("--answer")
    run_id, *text = args.finish(1)
    if answer is not None and not _RUN_ID.fullmatch(run_id):
        if approve or replan or extra:
            raise Usage("a standalone --answer takes no --approve, --replan or --page")
        return _answer(ctx, answer, " ".join([run_id, *text]))
    if bool(text) != (answer is not None) or approve + replan + (answer is not None) > 1:
        raise Usage("give one of --approve, --replan or --answer <id> <answer>; only --answer takes text")
    with _engine(ctx, run_id) as conn:
        facts, run = MapFacts(conn), fsm.require(conn, run_id)
        if trace is not None:
            if (
                run.status not in ("HYDRATED", *planner.GATES, "PREPASS_RUNNING", "EXPLORING", "DISPATCHED")
                or approve
                or replan
                or answer
                or extra
            ):
                raise Usage("Submit research separately before planning")
            pending = conn.execute("SELECT pending FROM investigation WHERE run_id=?", (run_id,)).fetchone()
            planning = run.status == "HYDRATED" or (
                run.status in planner.GATES and pending and pending[0] and not pending[0].startswith("done:")
            )
            ticket = (
                ctx.ticket(run.ticket_key or "")
                if planning and run.status in planner.GATES
                else hydrator.load(ctx.cas, run).ticket
            )
            try:
                report = msgspec.json.decode(
                    args.stdin() if trace == "-" else trace, type=list[object] | research.MapperReport
                )
            except ValueError:
                raise Usage("Supply a JSON array of facts or a mapper report. See `argus run plan --help`.") from None
            items, denials = (report, ()) if isinstance(report, list) else (report.facts, report.tool_denials)
            warning = ""
            if denials:
                warning = "\nMapper access denied for " + ", ".join(sorted({d.tool for d in denials}))
                warning += ". Review tool access before retrying."
            if not planning and not (
                (items or denials) and all(isinstance(x, dict) and x.get("kind") == "tenant" for x in items)
            ):
                raise Usage(
                    "Only tenant recovery is allowed after planning. Submit other facts during a requested replan."
                )
            research.refresh(conn, ctx.config, ctx.workspace)
            try:
                errors = research.save(
                    conn, items, {a.id: a.text for a in ticket.acs} if ticket else {}, run.ticket_key or ""
                )
            except ValueError as e:
                raise ValueError(str(e) + warning) from e
            if planning and (errors or denials or not items):
                digest = hydrator.ticket_hash(ticket) if ticket else "explore"
                conn.execute(
                    """INSERT INTO investigation(run_id,pending) VALUES(?,?)
                    ON CONFLICT(run_id) DO UPDATE SET pending=excluded.pending""",
                    (run_id, digest if errors or denials else "done:" + digest),
                )
            elif planning:
                request_research(ctx, run_id, ticket)
            head = f"{len(items) - len(errors)} accepted, {len(errors)} rejected."
            if errors:
                head += " Resubmit only corrected entries. See `argus run plan --help`.\n" + "\n".join(errors)
            return view.status(ctx.run_summary(run_id), head=head + warning)
        if run.mode is RunMode.VERIFY and run.status is RunStatus.AWAITING_PLAN_APPROVAL and (approve or answer):
            research.refresh(conn, ctx.config, ctx.workspace)
            reconsider = any(
                not o.sweep_reason and o.status in (ObligationStatus.OPEN, ObligationStatus.NOT_APPLICABLE)
                for o in coverage.for_run(conn, run_id, kind=ObligationKind.BACKEND_SWEEP)
            )
            required = facts.sweep_required(run.ticket_key or "") if reconsider else None
            with db.write(conn):
                decisions.confirm_pages(conn, run_id)
                if reconsider:
                    decisions.confirm_sweep(conn, run_id, required)
        if answer is not None:
            fsm.answer(conn, run_id, int(answer), " ".join(text), manual=ctx.manual_build())
        elif (
            not replan
            and conn.execute(
                "SELECT 1 FROM investigation WHERE run_id=? AND pending NOT LIKE 'done:%'", (run_id,)
            ).fetchone()
        ):
            return view.status(ctx.run_summary(run_id))
        elif approve:
            fsm.approve(conn, run_id, fsm.HUMAN)
        elif replan:
            research.refresh(conn, ctx.config, ctx.workspace)
            ticket = ctx.ticket(run.ticket_key or "")
            if request_research(ctx, run_id, ticket):
                return view.status(
                    ctx.run_summary(run_id),
                    head="\n".join(f"{a.id} {a.text}" for a in ticket.acs),
                )
            planner.replan(
                conn,
                ctx.cas,
                run_id,
                facts,
                ticket,
                sweep=ctx.config.grafana.sweep,
                base_url=ctx.config.app.base_url,
            )
        else:
            if run.mode is RunMode.VERIFY:
                research.refresh(conn, ctx.config, ctx.workspace)
            planner.plan(
                conn,
                ctx.cas,
                run_id,
                facts,
                extra_routes=extra,
                sweep=ctx.config.grafana.sweep,
            )
        return view.status(ctx.run_summary(run_id))


def run_claim_page(ctx: Ctx, args: Args) -> str:
    (run_id,) = args.finish(1, 1)
    with _engine(ctx, run_id) as conn:
        run = fsm.require(conn, run_id)
        kind, error = hydrator.check_drift_for(conn, ctx.cas, run, ctx.ticket, once=True)
        note = error or view.drift(run, kind)
        most, g, known = _most(ctx), ctx.config.grafana, ctx.config.app.route_params
        agent = ctx.agent("explorer")
        got = leases.claim(
            conn,
            run_id,
            max_explorers=most,
            service_label=g.service_label,
            grafana=g,
            route_params=known,
            manual=ctx.manual_build(),
        )
        return view.claimed(got, note, ctx.run_summary(run_id), agent)


def run_brief(ctx: Ctx, args: Args) -> str:
    """`run brief <lease>` (or --lease): the live lease's brief again."""
    lease = args.opt("--lease")
    rest = args.finish(0 if lease else 1, 0 if lease else 1)
    g, known = ctx.config.grafana, ctx.config.app.route_params
    with _engine(ctx) as conn:
        text = leases.brief_again(conn, lease or rest[0], service_label=g.service_label, grafana=g, route_params=known)
    return text + "\n"


def run_record_page(ctx: Ctx, args: Args) -> Reply:
    """meta tells the daemon to store the lease's steps as the macros of the criteria it verified, then close its
    browser session. A failed call's status, endpoint, frame, error class and trace id go on the bug: they tell it
    apart from another failure on the page, and are what `bug reverify` and the pre-close sweep look for."""
    lease, outcome = args.opt("--lease"), [f[2:] for f in ("--done", "--blocked", "--release") if args.flag(f)]
    verified, failed = args.many("--verified"), args.many("--failed")
    title, symptom, severity, expect = (args.opt(f"--{o}") for o in ("bug", "symptom", "severity", "expect-text"))
    status, endpoint, frame, err = (args.opt(f"--{o}") for o in ("http-status", "endpoint", "top-frame", "error-class"))
    trace, reason, checked = (args.opt("--trace-id") or "").lower(), args.opt("--reason") or "", args.opt("--checked")
    rule, gap = args.opt("--rule"), args.opt("--missing")
    expected = args.opt("--expected")
    assertions: dict[str, str] = {}
    for pair in args.values("--assert-text"):
        ref, _, value = pair.partition("=")
        if not value.strip() or value == "idle" or ref in assertions or not (verified or failed):
            raise Usage("--assert-text needs one <AC>=<visible text> per verified or failed criterion")
        assertions[ref] = value
    pairs = [dict(v.partition("=")[::2] for v in args.values(f)) for f in ("--data", "--found-by")]
    no_match, bare = args.many("--no-match"), args.many("--no-preconditions")
    rest = args.finish(0, 0 if lease else 1)  # always: an option nobody asked for is a usage error
    lease = lease or next(iter(rest), None)
    if (
        pairs[0].keys() != pairs[1].keys() - set(no_match)
        or not all(v for p in pairs for v in p.values())
        or len(set(refs := [*pairs[0], *no_match, *bare])) < len(refs)  # each criterion takes one
    ):
        raise Usage(
            'each --data <AC>=<item id or path> needs its --found-by <AC>="<list or filter used>"; give each criterion'
            " one of --data, --no-preconditions or --no-match" + leases.corrected(lease or "<lease>", "<AC>", "<id>")
        )
    if not lease or len(outcome) != 1 or (severity or "LOW").upper() not in tuple(Severity):
        raise Usage("name the lease and one of --done, --blocked, --release; --severity is LOW to CRITICAL")
    if bool(failed or title or symptom or status or endpoint or frame or err or trace) > bool(title and symptom):
        raise Usage("--failed and a failed call's details need --bug <title> and --symptom <what the page shows>")
    if status is not None and not (status.isascii() and status.isdigit() and 100 <= int(status) <= 599):
        raise Usage(f"--http-status takes an HTTP status from 100 to 599, not {status!r}")
    if (no_match and any(not pairs[1].get(r, "").strip() for r in no_match)) or (
        no_match and (checked is not None or verified) and not pairs[0] and not bare
    ):
        raise Usage(
            f"no matching item: argus run record-page --lease {lease} --done --no-match {no_match[0]}"
            f' --found-by {no_match[0]}="</list/path | exact filter value>"\nOmit --verified and --checked'
        )
    if gap is not None and (not gap.strip() or outcome != ["done"] or verified or failed or no_match):
        raise Usage(f'argus run record-page --lease {lease} --done --missing "<exact piece>"')
    if (verified and not (checked and checked.strip())) or (checked and not (verified or failed)):
        raise Usage(
            f"--verified needs --checked. argus run record-page --lease {lease} --done --verified <ids> "
            '--checked "<what you asserted>" --expected "<exact text of the final scoped wait>"'
        )
    if reason and outcome != ["blocked"]:
        raise Usage("--reason says which step failed: it goes with --blocked only")
    if trace and not re.fullmatch(r"[0-9a-f]{32}", trace):
        raise Usage("--trace-id takes the call's 32 hex digit trace id")
    with _engine(ctx) as conn:
        ids = {int(i.lstrip("#")): ObligationStatus.VERIFIED for i in verified}
        ids |= {int(i.lstrip("#")): ObligationStatus.FAILED for i in failed}
        if outcome == ["release"]:
            page = leases.release(conn, lease, reason="released", manual=ctx.manual_build())
            if page is None:
                raise Refused(f"lease {lease} is not held")
            head = f"lease {lease}: released, page {page.status}"
            return Reply(
                out=view.status(ctx.run_summary(page.run_id), head=head),
                meta={"lease": lease, "run": page.run_id, "ac_macros": {}},
            )
        finding = None
        if title and symptom:
            sev = Severity((severity or "MEDIUM").upper())
            obs = BugObservation(
                title=title,
                symptom=symptom,
                severity=sev,
                http_status=int(status) if status else None,
                error_class=err,
                top_frame=frame,
                endpoint=normalize_endpoint(endpoint) if endpoint else None,  # as the monitors key the call
            )
            finding = leases.Finding(obs, expect_text=expect or "", trace_id=trace or None)
        res = {i: (s, None, None) for i, s in ids.items()}
        rec = leases.record_page(
            conn,
            lease,
            outcome="blocked" if outcome == ["blocked"] else "done",
            resolutions=res,
            finding=finding,
            facts=MapFacts(conn),
            reason=reason,
            checked=checked or "",
            rule=rule or "",
            expected=expected or "",
            gap=gap or "",
            reached=ctx.browser.reached(lease, require_complete=bool(verified or failed or no_match))
            if ctx.browser is not None
            else None,
            data={ref: (item, pairs[1][ref]) for ref, item in pairs[0].items()},
            no_match=no_match,
            searches={ref: pairs[1][ref] for ref in no_match},
            no_preconditions=bare,
            assertions=assertions,
            manual=ctx.manual_build(),
        )
        page = rec.page
        meta: dict[str, JsonValue] = {"lease": lease, "run": page.run_id, "ac_macros": rec.ac_macros}
        head = view.recorded(
            lease, rec.page, bugs.get(conn, rec.bug_id or ""), rec.own_change, rec.downgraded, rec.retried
        )
        return Reply(out=view.status(ctx.run_summary(page.run_id), head=head), meta=meta)


def run_close(ctx: Ctx, args: Args) -> str:
    sweep, requeue = args.flag("--sweep"), args.flag("--requeue")
    amend = args.opt("--amend-waiver")
    waive, results, listed = args.opt("--waive"), args.opt("--results"), args.opt("--grafana")
    plan_id = args.opt("--plan-id")
    if plan_id is not None and not results:
        raise Usage("--plan-id requires --results")
    run_id, *reason = args.finish(1)
    one_body = results in (None, "-") and listed in (None, "-") and not (results and listed)
    if not one_body or ((results or listed) and not sweep) or sweep + requeue + bool(waive) + bool(amend) > 1:
        raise Usage("give one of --sweep, --requeue, --waive or --amend-waiver <id> <reason>")
    if bool(reason) != bool(waive or amend):
        raise Usage("--waive <id> needs a reason, and nothing else takes one")
    try:
        lines = sweeps.parse_loki_results(args.stdin()) if results else None
        reply = json.loads(args.stdin()) if listed else None  # garbled: sent again, never "no source"
    except ValueError as e:
        raise Usage(f"--grafana: {e}" if listed else str(e)) from None
    with _engine(ctx, run_id) as conn:
        if amend:
            fsm.amend(conn, run_id, int(amend.lstrip("#")), " ".join(reason))
            return view.status(ctx.run_summary(run_id))
        g, facts = ctx.config.grafana, MapFacts(conn)
        run = fsm.require(conn, run_id)
        kind, error = hydrator.check_drift_for(conn, ctx.cas, run, ctx.ticket)
        note = error or view.drift(run, kind)
        manual = ctx.manual_build()
        if manual is None:
            with suppress(Refused):
                # No session here, so a version page behind sign-in cannot be checked at close.
                note += build_change.check_at_close(conn, run, lambda: env_report(checked_base(ctx), ctx.config.env))
        if sweep and results is None:
            plan, missing = sweeps.prepare_from_grafana(
                conn, run_id, g, facts, grafana_reply=[] if listed and reply is None else reply, manual=manual
            )
            if plan is None:
                if not missing:
                    return view.sweep_calls(run_id, None, [], g, plan_id="")
                return view.status(ctx.run_summary(run_id), head=unverified.NO_LOG_SOURCE)
            return view.sweep_calls(run_id, plan.commands, plan.left, g, plan_id=plan.id)
        if sweep:
            try:
                outcome, left_out = sweeps.record(
                    conn, run_id, lines, facts=facts, config=g, plan_id=plan_id, manual=manual
                )
            except ValueError as e:  # replies that do not match the printed calls: send them again
                raise Usage(f"--results: {e}") from None
            note += "\n" + (sweeps.outcome_note(conn, run_id)[0] or f"sweep {outcome}" + view.left_out(left_out))
        elif waive:
            fsm.waive(conn, run_id, int(waive.lstrip("#")), " ".join(reason), fsm.HUMAN, manual=manual)
        elif requeue:
            fsm.requeue(conn, run_id, manual=manual)
        else:
            fsm.close(conn, run_id, fsm.HUMAN, manual=manual)
        return view.status(ctx.run_summary(run_id), head=note.strip())


def run_status(ctx: Ctx, args: Args) -> str:
    with_events, ids = args.flag("--events"), args.finish(0, 1)
    with _engine(ctx) as conn:
        newest = [r.run_id for r in runs.open_runs(conn)][-1:]
        rid = (ids or newest or ["(no open run)"])[0]
        return view.status(ctx.run_summary(rid, with_events=with_events))


def run_report(ctx: Ctx, args: Args) -> str:
    restage, checked = args.flag("--restage-comment"), args.flag("--confirmed-absent")
    if checked and not restage:
        raise Usage("--confirmed-absent needs --restage-comment")
    (run_id,) = args.finish(1, 1)
    with _engine(ctx, run_id) as conn:
        _, draft = summary.report(conn, run_id, fsm.HUMAN, restage=restage, checked=checked)
        data = summary.report_data(conn, run_id, draft)
        path = write_file(ctx.views_dir / f"REPORT-{run_id}.md", view.report_md(data))
        return view.reported(path, draft, data.next_step)


def run_compile_spec(ctx: Ctx, args: Args) -> str:
    macros, run_id = args.many("--macro"), next(iter(args.finish(0, 1)), None)
    if not run_id and not macros:
        raise Usage("name a run, or macros with --macro <name>")
    with _engine(ctx, run_id) as conn:
        if run_id:
            fsm.require(conn, run_id)  # an unknown id names no file: refused before one is written
        b = spec_compiler.compile(conn, ctx.cas, base_url=ctx.config.app.base_url, run_id=run_id, macros=macros)
        name, out = run_id or "macros", ctx.views_dir / "specs"
        files = {".spec.ts": b.playwright, ".curl.sh": b.curl, ".har": json.dumps(b.har, indent=1), ".py": b.pytest}
        paths = [write_file(out / f"{'test_' * (k == '.py')}{name}{k}", t) for k, t in files.items() if t is not None]
        return view.written(
            paths, fsm.next_step(conn, run_id, max_explorers=_most(ctx)) if run_id else "argus run status"
        )


def _fixed(conn: sqlite3.Connection, keys: list[str]) -> tuple[list[Bug], str, list[str]]:
    """The FILED bugs whose ticket is done, now FIXED; why any batch could not be read; and keys Jira lacks."""
    found, missing, failed = jira.lookup_keys(keys)
    with db.write(conn):
        fixed = triage.fixed_in_jira(conn, [t.key for t in found if t.done])
    return fixed, f"FILED bugs not checked for FIXED: {'; '.join(failed)}" if failed else "", missing


def inbox(ctx: Ctx, args: Args) -> str:
    """INBOX.md; a FILED bug whose Jira ticket is in the Done status category becomes FIXED (v1's rule). When
    Jira cannot be read, the local work is listed all the same, under a warning, and no bug is marked FIXED; a
    batch of FILED keys that cannot be read leaves only its own. A FILED key Jira does not have is named."""
    args.finish(0, 0)
    with _engine(ctx) as conn:
        assigned: list[TicketSummary] | str
        try:
            assigned = jira.search_tickets(ctx.config.jira.inbox_jql)
        except jira.JiraError as e:
            assigned = str(e)
        fixed: list[Bug] | str = "Jira was not read" if isinstance(assigned, str) else []
        unchecked, missing = "", list[str]()
        if isinstance(fixed, list) and (keyed := triage.filed(conn)):
            fixed, unchecked, missing = _fixed(conn, sorted(keyed))
        text, summary = inbox_view.inbox(conn, assigned, fixed, unchecked, missing, most=_most(ctx))
        path = write_file(ctx.views_dir / "INBOX.md", text)
        return f"{inbox_view.warning(assigned, fixed, unchecked, missing)}inbox: {path}\n{summary}\n"
