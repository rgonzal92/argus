"""The run ops without a browser (spec 12.3): env check, plan hydrate, run start / plan / claim-page / record-page /
close / status / report / compile-spec, inbox. Drift (6.7) is checked at a Run's first claim-page here, and at close."""

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from argus.codemap.impact import MapFacts
from argus.core.config import ANON
from argus.core.enums import BudgetMode, ObligationStatus, RunMode, RunStatus, Severity
from argus.core.fingerprint import normalize_endpoint
from argus.core.ids import TICKET_KEY_RE
from argus.core.models import Bug, BugObservation, JsonValue, RunRecord, TicketSummary
from argus.core.policy import FIELD_EXPORT
from argus.engine import build_change, fsm, hydrator, leases, planner, spec_compiler, sweeps, triage, unverified
from argus.integrations import jira
from argus.integrations.vault import VaultError
from argus.store import bugs, db, events, grafana, pages, route_values, run_pages, runs
from argus.store.db import now_ms
from argus.surface.admin import grafana_sources
from argus.surface.context import EXIT_FAILED, Args, Ctx, Refused, Reply, Usage, ticket_key, write_file
from argus.surface.envcheck import checked_base, env_report
from argus.views import inbox as inbox_view
from argus.views import run as view

_RUN_ID = re.compile(r"run_[0-9a-z]+")
REFUSED = (fsm.FsmError, hydrator.HydrateError, planner.PlanError, leases.StaleLease, jira.JiraError, LookupError)
DRIFT_CHECKED = "drift.checked"  # recorded on a Run's first claim-page so daemon and --no-daemon match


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
    is the `--no-daemon` form, with no session; the daemon runs browser.env_check, through a persona's session."""
    args.finish(0, 0)
    report = env_report(checked_base(ctx), ctx.config.env)
    return Reply(out=view.env(report), exit=0 if report.healthy else EXIT_FAILED)


def _ticket(ctx: Ctx, key: str) -> hydrator.Ticket:
    """The ticket read from Jira with the [jira.fields] the workspace maps."""
    reply = jira.view_for(key, ctx.config.jira)
    ticket = hydrator.ticket_from_json(reply)
    fields = reply.raw.get("fields") if isinstance(reply.raw, dict) else None
    if isinstance(fields, dict):
        if any(k not in fields for k in ("summary", "description", *reply.fields.values())):
            ctx.notices.append("Jira omitted requested ticket fields. Check the field mapping.")
        comment = fields.get("comment")
        rows = comment.get("comments") if isinstance(comment, dict) else None
        if (
            not isinstance(rows, list)
            or len(rows) != len(ticket.comments)
            or (isinstance(comment, dict) and isinstance(total := comment.get("total"), int) and total > len(rows))
        ):
            ctx.notices.append("Jira comments may be incomplete. Check the ticket before relying on hints.")
    return ticket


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


def _learn(ctx: Ctx, conn: sqlite3.Connection, ticket: hydrator.Ticket | None) -> None:
    """Route values from the URLs on base_url's origin and the paths the ticket names (store/route_values)."""
    if ticket is not None:
        text = "\n".join(
            [ticket.summary, ticket.description, *(a.text for a in ticket.acs), *(t for _, t in ticket.details)]
        )
        with db.write(conn):
            route_values.learn_text(conn, text, ctx.config.app.base_url, detail=f"named in {ticket.key}")


def drift_note(ctx: Ctx, run: RunRecord) -> str:
    """The drift line for a Run's ticket read afresh; when Jira cannot read it, why drift was not checked."""
    if (
        run.ticket_key is None
        or run.ticket_hash is None
        or run.status in (RunStatus.CLOSED, RunStatus.REPORTED, RunStatus.ABORTED)
    ):
        return ""
    try:
        ticket = _ticket(ctx, run.ticket_key)
    except (jira.JiraError, hydrator.HydrateError) as e:
        return f"drift not checked: {e}"
    return view.drift(run, hydrator.check_drift(ctx.db(), ctx.cas, run.run_id, ticket))


def plan_hydrate(ctx: Ctx, args: Args) -> str:
    paste = args.opt("--paste")
    (run_id,) = args.finish(1, 1)
    if paste not in (None, "-"):
        raise Usage("--paste takes the ticket text: inline, or '@<path>' to a file")
    with _engine(ctx, run_id) as conn:
        run = view.run_of(conn, run_id)
        ticket = None
        names = [p.name for p in ctx.config.auth.personas]
        if run.mode is RunMode.VERIFY:
            key = run.ticket_key or ""
            raw = args.stdin().decode(errors="replace") if paste else ""
            ticket = hydrator.ticket_from_paste(raw, key) if paste else _ticket(ctx, key)
            if not paste:
                _field_list(ctx, key)
        run = hydrator.hydrate(conn, ctx.cas, run_id, facts=MapFacts(conn), ticket=ticket, personas=names)
        _learn(ctx, conn, ticket)
        return view.status(conn, run_id, most=_most(ctx), head=hydrator.render(hydrator.load(ctx.cas, run)))


def run_start(ctx: Ctx, args: Args) -> str:
    explore, review = args.flag("--explore"), args.flag("--review")
    tg = args.many("--target")
    p = args.opt("--persona")
    budget = args.opt("--budget", ctx.config.budget)
    tn = args.opt("--tenant")
    keys = args.finish(int(not explore), int(not explore))
    names = [n.name for n in ctx.config.auth.personas]
    keys = [ticket_key(k) for k in keys]
    p = p or next(iter(names), ANON)
    if p not in (*names, ANON) or budget not in tuple(BudgetMode):
        raise Usage(f"--persona {p} is not in auth.personas, or --budget {budget} is not lean, standard or deep")
    try:  # signed in: the vault holds the persona's browser state; anon has none
        if p != ANON and p not in ctx.vault.names():
            raise Refused(f"persona {p} is not signed in", next_step=f"argus auth login {p}")
    except VaultError as e:
        raise Refused(str(e)) from None
    with _engine(ctx) as conn, db.write(conn):
        mode = RunMode.EXPLORE if explore else RunMode.VERIFY
        b = BudgetMode(budget)
        key = next(iter(keys), None)
        live = [r for r in runs.open_runs(conn) if (r.ticket_key, r.persona, r.tenant) == (key, p, tn)]
        if key and (old := next((r for r in reversed(live) if r.status in fsm.BEFORE_CLOSED), None)):
            return view.status(conn, old.run_id, most=_most(ctx), head=f"resumed {old.run_id}: an open Run for {key}")
        run = fsm.start(
            conn, mode=mode, persona=p, signed_in=True, ticket_key=key, targets=tg, tenant=tn, budget=b, review=review
        )
        return view.status(conn, run.run_id, head=f"started {run.run_id}")


def _park(ctx: Ctx, args: Args, question: str) -> str:
    page, key, tenant, assumed = (args.opt(f"--{o}") for o in ("page", "ticket", "tenant", "assumption"))
    args.finish(0, 0)
    if not question or (key is not None and not TICKET_KEY_RE.fullmatch(key)):
        raise Usage("--ask takes a question; --ticket takes a ticket key")
    with _engine(ctx) as conn:
        page_id = None if page is None else pages.page_id(conn, page)
        if page is not None and page_id is None:
            raise Refused(f"no page with route pattern {page!r} in the code map", next_step="argus map sync")
        asked = fsm.park(conn, question, page_id=page_id, ticket_key=key, tenant=tenant, assumption=assumed)
    return view.ended(f"decision {asked} parked", f'argus run plan --answer {asked} "<answer>"')


def _answer(ctx: Ctx, decision: str, text: str) -> str:
    if not decision.isdecimal() or not text.strip():
        raise Usage("--answer takes a decision id and the answer's text")
    with _engine(ctx) as conn:
        try:
            fsm.answer_standalone(conn, int(decision), text)
        except fsm.RunScopedDecision as e:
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
        facts, run = MapFacts(conn), view.run_of(conn, run_id)
        if answer is not None:
            fsm.answer(conn, run_id, int(answer), " ".join(text))
        elif approve:
            fsm.approve(conn, run_id, fsm.HUMAN)
        elif replan:
            ticket = _ticket(ctx, run.ticket_key or "")
            names = [p.name for p in ctx.config.auth.personas]
            planner.replan(
                conn,
                ctx.cas,
                run_id,
                facts,
                ticket,
                personas=names,
                sweep=ctx.config.grafana.sweep,
                hint=facts.criterion_hint,
            )
            _learn(ctx, conn, ticket)
        else:
            planner.plan(
                conn,
                ctx.cas,
                run_id,
                facts,
                extra_routes=extra,
                sweep=ctx.config.grafana.sweep,
                hint=facts.criterion_hint,
            )
        return view.status(conn, run_id, most=_most(ctx))


def run_claim_page(ctx: Ctx, args: Args) -> str:
    (run_id,) = args.finish(1, 1)
    with _engine(ctx, run_id) as conn:
        note = ""
        if not events.of_type(conn, DRIFT_CHECKED, run_id=run_id):
            note = drift_note(ctx, view.run_of(conn, run_id))
            with db.write(conn):
                events.append(conn, run_id, "coordinator", DRIFT_CHECKED, {})
        most, g, known = _most(ctx), ctx.config.grafana, ctx.config.app.route_params
        got = leases.claim(
            conn, run_id, max_explorers=most, service_label=g.service_label, grafana=g, route_params=known
        )
        return view.claimed(conn, run_id, got, note, most)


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
    assertions: dict[str, str] = {}
    for pair in args.values("--assert-text"):
        ref, _, value = pair.partition("=")
        if not value.strip() or value == "idle" or ref in assertions or not verified:
            raise Usage("--assert-text needs one <AC>=<visible text> per verified criterion")
        assertions[ref] = value
    pairs = [dict(v.partition("=")[::2] for v in args.values(f)) for f in ("--data", "--found-by")]
    no_match, bare = args.many("--no-match"), args.many("--no-preconditions")
    rest = args.finish(0, 0 if lease else 1)  # always: an option nobody asked for is a usage error
    lease = lease or next(iter(rest), None)
    if (
        pairs[0].keys() != pairs[1].keys()
        or not all(v for p in pairs for v in p.values())
        or len(set(refs := [*pairs[0], *no_match, *bare])) < len(refs)  # each criterion takes one
    ):
        raise Usage(
            'each --data <AC>=<item id or path> needs its --found-by <AC>="<list or filter used>"; give each criterion'
            " one of --data, --no-preconditions or --no-match"
        )
    if not lease or len(outcome) != 1 or (severity or "LOW").upper() not in tuple(Severity):
        raise Usage("name the lease and one of --done, --blocked, --release; --severity is LOW to CRITICAL")
    if bool(failed or title or symptom or status or endpoint or frame or err or trace) > bool(title and symptom):
        raise Usage("--failed and a failed call's details need --bug <title> and --symptom <what the page shows>")
    if status is not None and not (status.isascii() and status.isdigit() and 100 <= int(status) <= 599):
        raise Usage(f"--http-status takes an HTTP status from 100 to 599, not {status!r}")
    if bool(verified) != bool(checked and checked.strip()):
        raise Usage('--verified needs --checked "<what you asserted, naming the content or interaction>", and only it')
    if reason and outcome != ["blocked"]:
        raise Usage("--reason says which step failed: it goes with --blocked only")
    if trace and not re.fullmatch(r"[0-9a-f]{32}", trace):
        raise Usage("--trace-id takes the call's 32 hex digit trace id")
    with _engine(ctx) as conn:
        ids = {int(i.lstrip("#")): ObligationStatus.VERIFIED for i in verified}
        ids |= {int(i.lstrip("#")): ObligationStatus.FAILED for i in failed}
        held = run_pages.live_leases(conn, 0 if outcome == ["release"] else now_ms())
        if (page := next((p for p in held if p.lease_id == lease), None)) is None:
            raise Refused(f"lease {lease} is {'not held' if outcome == ['release'] else 'not live'}")
        meta: dict[str, JsonValue] = {"lease": lease, "run": page.run_id, "ac_macros": []}
        if outcome == ["release"]:
            head = f"lease {lease}: released, page {leases.release(conn, lease, reason='released')}"
            return Reply(out=view.status(conn, page.run_id, head=head, most=_most(ctx)), meta=meta)
        finding = None
        if title and symptom:
            sev = Severity((severity or "MEDIUM").upper())
            obs = BugObservation(
                route_pattern=page.route,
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
            reached=ctx.browser.reached(lease) if ctx.browser is not None else None,
            data={ref: (item, pairs[1][ref]) for ref, item in pairs[0].items()},
            no_match=no_match,
            no_preconditions=bare,
            assertions=assertions,
        )
        if assertions:
            meta["assertions"] = dict(assertions)
        meta["ac_macros"] = list(rec.ac_macros)
        head = view.recorded(
            lease, rec.page, bugs.get(conn, rec.bug_id or ""), rec.own_change, rec.downgraded, rec.retried
        )
        return Reply(out=view.status(conn, page.run_id, head=head, most=_most(ctx)), meta=meta)


def run_close(ctx: Ctx, args: Args) -> str:
    sweep, requeue = args.flag("--sweep"), args.flag("--requeue")
    waive, results, listed = args.opt("--waive"), args.opt("--results"), args.opt("--grafana")
    plan_id = args.opt("--plan-id")
    if plan_id is not None and not results:
        raise Usage("--plan-id requires --results")
    run_id, *reason = args.finish(1)
    one_body = results in (None, "-") and listed in (None, "-") and not (results and listed)
    if not one_body or ((results or listed) and not sweep) or sweep + requeue + bool(waive) > 1:
        raise Usage("give one of --sweep [--results - | --grafana -], --requeue, or --waive <id> <reason>")
    if bool(reason) != bool(waive):
        raise Usage("--waive <id> needs a reason, and nothing else takes one")
    try:
        lines = triage.parse_loki_results(args.stdin()) if results else None
        reply = json.loads(args.stdin()) if listed else None  # garbled: sent again, never "no source"
    except ValueError as e:
        raise Usage(f"--grafana: {e}" if listed else str(e)) from None
    with _engine(ctx, run_id) as conn:
        g, facts = ctx.config.grafana, MapFacts(conn)
        note = drift_note(ctx, run := view.run_of(conn, run_id))
        with suppress(Refused):  # a Build deployed while explorers worked; no staging base: no check
            if run.build and run.status is not RunStatus.PREPASS_RUNNING:
                report = env_report(checked_base(ctx), ctx.config.env)
                if served := report.build:
                    with db.write(conn):
                        build_change.seen(conn, run_id, served, now_ms())
                else:  # shortcut: no session here, so a version page behind a sign-in is never read at close
                    note += f"\nBuild not re-checked at close: {report.warning or report.detail}"
        if sweep and results is None:
            sweeps.open_run(conn, run_id)
        if listed:  # the Coordinator's list_datasources reply: store its one Loki source, or give the sweep up
            with suppress(ValueError), db.write(conn):  # none or two Loki sources: nothing stored
                grafana.put_sources(conn, [s for s, _ in grafana_sources(reply, g.service_label, kinds=("loki",))])
            if grafana.source(conn, "loki") is None:
                triage.record_sweep(conn, run_id, None, facts=facts, config=g, plan_id=None, no_source=True)
                return view.status(conn, run_id, most=_most(ctx), head=unverified.NO_LOG_SOURCE)
        if sweep and results is None:
            with db.write(conn):
                source = grafana.source(conn, "loki")
                if source is None:
                    return view.sweep_calls(run_id, None, [], g, plan_id="")
                plan = sweeps.pending(conn, run_id, g, facts)
            return view.sweep_calls(run_id, plan.commands, plan.left, g, plan_id=plan.id)
        if sweep:
            try:
                outcome, left_out = triage.record_sweep(conn, run_id, lines, facts=facts, config=g, plan_id=plan_id)
            except ValueError as e:  # replies that do not match the printed calls: send them again
                raise Usage(f"--results: {e}") from None
            note += "\n" + (view.partial(conn, run_id) or f"sweep {outcome}" + view.left_out(left_out))
        elif waive:
            fsm.waive(conn, run_id, int(waive.lstrip("#")), " ".join(reason), fsm.HUMAN)
        else:
            fsm.requeue(conn, run_id) if requeue else fsm.close(conn, run_id, fsm.HUMAN)
        return view.status(conn, run_id, head=note.strip(), most=_most(ctx))


def run_status(ctx: Ctx, args: Args) -> str:
    with_events, ids = args.flag("--events"), args.finish(0, 1)
    with _engine(ctx) as conn:
        newest = [r.run_id for r in runs.open_runs(conn)][-1:]
        return view.status(conn, (ids or newest or ["(no open run)"])[0], with_events=with_events, most=_most(ctx))


def run_report(ctx: Ctx, args: Args) -> str:
    restage, checked = args.flag("--restage-comment"), args.flag("--confirmed-absent")
    if checked and not restage:
        raise Usage("--confirmed-absent needs --restage-comment")
    (run_id,) = args.finish(1, 1)
    with _engine(ctx, run_id) as conn:
        run, draft = fsm.report(conn, run_id, fsm.HUMAN, restage=restage, checked=checked)
        path = write_file(ctx.views_dir / f"REPORT-{run_id}.md", view.report_md(conn, run, draft))
        return view.reported(path, draft, conn, run_id)


def run_compile_spec(ctx: Ctx, args: Args) -> str:
    macros, run_id = args.many("--macro"), next(iter(args.finish(0, 1)), None)
    if not run_id and not macros:
        raise Usage("name a run, or macros with --macro <name>")
    with _engine(ctx, run_id) as conn:
        if run_id:
            view.run_of(conn, run_id)  # an unknown id names no file: refused before one is written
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
