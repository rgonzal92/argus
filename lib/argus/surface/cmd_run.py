"""The run ops without a browser (spec 12.3): env check, plan hydrate, run start / plan / claim-page / record-page /
close / status / report / compile-spec, inbox. Drift (6.7) is checked at a Run's first claim-page here, and at close."""

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

from argus.codemap.impact import MapFacts
from argus.core.config import ANON, host_allowed
from argus.core.enums import BudgetMode, ObligationStatus, RunMode, Severity
from argus.core.ids import TICKET_KEY_RE
from argus.core.models import Bug, BugObservation, JsonValue, RunRecord
from argus.engine import fsm, hydrator, leases, planner, spec_compiler, triage
from argus.integrations import jira
from argus.integrations.vault import VaultError
from argus.store import bugs, db, decisions, pages, run_pages, runs
from argus.store.db import now_ms
from argus.surface.context import EXIT_FAILED, Args, Ctx, Refused, Reply, Usage, ticket_key, write_file
from argus.surface.envcheck import env_report
from argus.views import inbox as inbox_view
from argus.views import run as view

_RUN_ID = re.compile(r"run_[0-9a-z]+")
REFUSED = (fsm.FsmError, hydrator.HydrateError, planner.PlanError, leases.StaleLease, jira.JiraError, LookupError)
_drift_checked: set[str] = set()  # Runs whose ticket this process re-read at claim-page
KEY_BATCH = 50  # FILED keys per `key in (...)` search: a key deleted in Jira fails only its own batch


@contextmanager
def _engine(ctx: Ctx, run_id: str | None = None) -> Iterator[sqlite3.Connection]:
    """The store; an engine refusal (or a bad number) becomes `argus: <reason>` and the Run's next step."""
    conn = ctx.db()
    try:
        yield conn
    except (*REFUSED, ValueError) as e:
        step = fsm.next_step(conn, run_id) if run_id and runs.get(conn, run_id) else ""
        raise Refused(str(e), next_step=step) from e


def _most(ctx: Ctx) -> int:
    """browser.max_explorers: whether a claim can succeed, so whether next_step offers one."""
    return ctx.config.browser.max_explorers


def env_check(ctx: Ctx, args: Args) -> Reply:
    """GET the version and health paths on app.base_url, a guard_policy.json staging host: the Build and health."""
    args.finish(0, 0)
    base = ctx.config.app.base_url
    if not base or not any(host_allowed(h, urlsplit(base).netloc) for h in ctx.policy.staging_hosts):
        raise Refused(f"app.base_url {base!r} is not in guard_policy.json staging_hosts", next_step="argus admin setup")
    report = env_report(base, ctx.config.env)
    return Reply(out=view.env(report), exit=0 if report.healthy else EXIT_FAILED)


def _ticket(ctx: Ctx, key: str) -> hydrator.Ticket:
    """The ticket read from Jira with the [jira.fields] the workspace maps."""
    mapped = ctx.config.jira.fields.mapped()
    return hydrator.ticket_from_json(jira.view(key, list(mapped.values())), mapped)


def _drift(ctx: Ctx, run: RunRecord) -> str:
    if run.ticket_key is None or run.ticket_hash is None:
        return ""
    try:
        ticket = _ticket(ctx, run.ticket_key)
    except (jira.JiraError, hydrator.HydrateError) as e:
        return f"drift not checked: {e}"
    return view.drift(run) if hydrator.check_drift(ctx.db(), run.run_id, ticket) else ""


def plan_hydrate(ctx: Ctx, args: Args) -> str:
    paste, (run_id,) = args.opt("--paste"), args.finish(1, 1)
    if paste not in (None, "-"):
        raise Usage("--paste takes '-': pipe the ticket text in")
    with _engine(ctx, run_id) as conn:
        run, ticket, names = view.run_of(conn, run_id), None, [p.name for p in ctx.config.auth.personas]
        if run.mode is RunMode.VERIFY:
            key = run.ticket_key or ""
            raw = args.stdin().decode(errors="replace") if paste else ""
            ticket = hydrator.ticket_from_paste(raw, key) if paste else _ticket(ctx, key)
        run = hydrator.hydrate(conn, ctx.cas, run_id, facts=MapFacts(conn), ticket=ticket, personas=names)
        return view.status(conn, run_id, head=hydrator.render(hydrator.load(ctx.cas, run)))


def run_start(ctx: Ctx, args: Args) -> str:
    explore, review, tg = args.flag("--explore"), args.flag("--review"), args.many("--target")
    p, budget, tn = args.opt("--persona"), args.opt("--budget", ctx.config.budget), args.opt("--tenant")
    keys, names = args.finish(int(not explore), int(not explore)), [n.name for n in ctx.config.auth.personas]
    keys = [ticket_key(k) for k in keys]
    p = p or next(iter(names), ANON)
    if p not in (*names, ANON) or budget not in tuple(BudgetMode):
        raise Usage(f"--persona {p} is not in auth.personas, or --budget {budget} is not lean, standard or deep")
    try:  # signed in: the vault holds the persona's browser state; anon has none
        if p != ANON and p not in ctx.vault.names():
            raise Refused(f"persona {p} is not signed in", next_step=f"argus auth login {p}")
    except VaultError as e:
        raise Refused(str(e)) from None
    with _engine(ctx) as conn:
        mode, b, key = RunMode.EXPLORE if explore else RunMode.VERIFY, BudgetMode(budget), next(iter(keys), None)
        run = fsm.start(
            conn, mode=mode, persona=p, signed_in=True, ticket_key=key, targets=tg, tenant=tn, budget=b, review=review
        )
        return view.status(conn, run.run_id, head=f"started {run.run_id}")


def _park(ctx: Ctx, args: Args, question: str) -> str:
    page, key, tenant, assumed = (args.opt(f"--{o}") for o in ("page", "ticket", "tenant", "assumption"))
    args.finish(0, 0)
    if not question or (key is not None and not TICKET_KEY_RE.fullmatch(key)):
        raise Usage("--ask takes a question; --ticket takes a ticket key")
    with _engine(ctx) as conn, db.write(conn):
        page_id = None if page is None else pages.page_id(conn, page)
        if page is not None and page_id is None:
            raise Refused(f"no page with route pattern {page!r} in the code map", next_step="argus map sync")
        asked = decisions.ask(conn, question, page_id=page_id, ticket_key=key, tenant=tenant, assumption=assumed)
    return view.ended(f"decision {asked} parked", f'argus run plan --answer {asked} "<answer>"')


def _answer(ctx: Ctx, decision: str, text: str) -> str:
    if not decision.isdecimal() or not text.strip():
        raise Usage("--answer takes a decision id and the answer's text")
    with _engine(ctx) as conn, db.write(conn):
        asked = decisions.get(conn, int(decision))
        if asked and (run_id := decisions.scoped_run(asked.question)):  # its effects come with the Run's form only
            step = f'argus run plan {run_id} --answer {decision} "<answer>"'
            raise Refused(f"decision {decision} is {run_id}'s own question: answer it through the Run", next_step=step)
        if not decisions.answer(conn, int(decision), text):
            raise Refused(f"no decision {decision}")
    return f"decision {decision} answered\n"


def run_plan(ctx: Ctx, args: Args) -> str:
    """Two forms, told apart by the first positional. A run id (`run_` and lowercase letters or numbers) names the
    Run whose plan Gate this is: `<run> [--page <route>...]` plans, or `--approve`, `--replan`, `--answer <id>
    <text>`. Anything else is standalone, with no Run: `--ask <question> [--page <route>] [--ticket <key>] [--tenant
    <t>] [--assumption <text>]` parks a question, and `--answer <id> <text>` answers any decision but a Run's own."""
    if (question := args.opt("--ask")) is not None:
        return _park(ctx, args, question.strip())
    approve, replan, extra = args.flag("--approve"), args.flag("--replan"), args.many("--page")
    answer, (run_id, *text) = args.opt("--answer"), args.finish(1)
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
            planner.replan(conn, ctx.cas, run_id, facts, ticket, personas=[p.name for p in ctx.config.auth.personas])
        else:
            planner.plan(conn, ctx.cas, run_id, facts, extra_routes=extra)
        return view.status(conn, run_id)


def run_claim_page(ctx: Ctx, args: Args) -> str:
    (run_id,) = args.finish(1, 1)
    with _engine(ctx, run_id) as conn:
        note = "" if run_id in _drift_checked else _drift(ctx, view.run_of(conn, run_id))
        _drift_checked.add(run_id)
        most, label = _most(ctx), ctx.config.grafana.service_label
        got = leases.claim(conn, run_id, max_explorers=most, service_label=label)
        return view.claimed(conn, run_id, got, note, most)


def run_record_page(ctx: Ctx, args: Args) -> Reply:
    """meta tells the daemon to store the lease's steps as the macros of the criteria it verified, then close its
    browser session."""
    lease, outcome = args.opt("--lease"), [f[2:] for f in ("--done", "--blocked", "--release") if args.flag(f)]
    verified, failed = args.many("--verified"), args.many("--failed")
    title, symptom, severity, expect = (args.opt(f"--{o}") for o in ("bug", "symptom", "severity", "expect-text"))
    rest = args.finish(0, 0 if lease else 1)  # always: an option nobody asked for is a usage error
    lease = lease or next(iter(rest), None)
    if not lease or len(outcome) != 1 or (severity or "LOW").upper() not in tuple(Severity):
        raise Usage("name the lease and one of --done, --blocked, --release; --severity is LOW to CRITICAL")
    if bool(failed or title or symptom) > bool(title and symptom):
        raise Usage("--failed needs --bug <title> and --symptom <what the page shows>")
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
            obs = BugObservation(route_pattern=page.route, title=title, symptom=symptom, severity=sev)
            own = triage.own_change(conn, page.run_id, page.page_id, obs, MapFacts(conn))  # read before the write
            finding = leases.Finding(obs, own, expect or "")
        res = {i: (s, None, None) for i, s in ids.items()}
        rec = leases.record_page(
            conn, lease, outcome="blocked" if outcome == ["blocked"] else "done", resolutions=res, finding=finding
        )
        meta["ac_macros"] = list(rec.ac_macros)
        own = finding.own_change if finding else None
        head = view.recorded(lease, rec.page, bugs.get(conn, rec.bug_id or ""), own)
        return Reply(out=view.status(conn, page.run_id, head=head, most=_most(ctx)), meta=meta)


def run_close(ctx: Ctx, args: Args) -> str:
    sweep, requeue, waive = args.flag("--sweep"), args.flag("--requeue"), args.opt("--waive")
    results, (run_id, *reason) = args.opt("--results"), args.finish(1)
    if results not in (None, "-") or (results and not sweep) or sweep + requeue + bool(waive) > 1:
        raise Usage("give one of --sweep [--results -], --requeue, or --waive <id> <reason>")
    if bool(reason) != bool(waive):
        raise Usage("--waive <id> needs a reason, and nothing else takes one")
    try:
        lines = view.sweep_results(args.stdin()) if results else None
    except ValueError as e:
        raise Usage(str(e)) from None
    with _engine(ctx, run_id) as conn:
        if sweep and results is None:
            return view.sweep(conn, run_id, ctx.config.grafana)
        note = _drift(ctx, view.run_of(conn, run_id))
        if sweep:
            findings = triage.sweep_findings(conn, run_id, lines, facts=MapFacts(conn))
            with db.write(conn):
                note += f"\nsweep {triage.record_sweep(conn, run_id, lines, findings=findings)}"
                fsm.advance(conn, run_id)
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
    (run_id,) = args.finish(1, 1)
    with _engine(ctx, run_id) as conn:
        run, draft = fsm.report(conn, run_id, fsm.HUMAN)
        path = write_file(ctx.views_dir / f"REPORT-{run_id}.md", view.report_md(conn, run, draft))
        return view.reported(path, draft, conn, run_id)


def run_compile_spec(ctx: Ctx, args: Args) -> str:
    macros, run_id = args.many("--macro"), next(iter(args.finish(0, 1)), None)
    if not run_id and not macros:
        raise Usage("name a run, or macros with --macro <name>")
    with _engine(ctx, run_id) as conn:
        b = spec_compiler.compile(conn, ctx.cas, base_url=ctx.config.app.base_url, run_id=run_id, macros=macros)
        name, out = run_id or "macros", ctx.views_dir / "specs"
        files = {".spec.ts": b.playwright, ".curl.sh": b.curl, ".har": json.dumps(b.har, indent=1), ".py": b.pytest}
        paths = [write_file(out / f"{'test_' * (k == '.py')}{name}{k}", t) for k, t in files.items() if t is not None]
        return view.written(paths, fsm.next_step(conn, run_id) if run_id else "argus run status")


def _fixed(conn: sqlite3.Connection, keys: list[str]) -> tuple[list[Bug], str, list[str]]:
    """The FILED bugs whose ticket is done, asked KEY_BATCH keys at a time, now FIXED; why any batch could not be
    read ('' when every one was); and the keys Jira does not have."""
    done, failed, missing = [], [], []
    for batch in (keys[i : i + KEY_BATCH] for i in range(0, len(keys), KEY_BATCH)):
        try:
            found, gone = jira.search_keys(batch)
        except jira.JiraError as e:
            failed.append(f"{len(batch)} key(s) from {batch[0]}: {e}")
            continue
        done += [t.key for t in inbox_view.tickets(found) if t.done]
        missing += gone
    with db.write(conn):
        fixed = triage.fixed_in_jira(conn, done)
    return fixed, f"FILED bugs not checked for FIXED: {'; '.join(failed)}" if failed else "", missing


def inbox(ctx: Ctx, args: Args) -> str:
    """INBOX.md; a FILED bug whose Jira ticket is in the Done status category becomes FIXED (v1's rule). When
    Jira cannot be read, the local work is listed all the same, under a warning, and no bug is marked FIXED; a
    batch of FILED keys that cannot be read leaves only its own. A FILED key Jira does not have is named."""
    args.finish(0, 0)
    with _engine(ctx) as conn:
        assigned: list[inbox_view.Ticket] | str
        try:
            assigned = inbox_view.tickets(jira.search(ctx.config.jira.inbox_jql))
        except jira.JiraError as e:
            assigned = str(e)
        fixed: list[Bug] | str = "Jira was not read" if isinstance(assigned, str) else []
        unchecked, missing = "", list[str]()
        if isinstance(fixed, list) and (keyed := triage.filed(conn)):
            fixed, unchecked, missing = _fixed(conn, sorted(keyed))
        text, summary = inbox_view.inbox(conn, assigned, fixed, unchecked, missing)
        path = write_file(ctx.views_dir / "INBOX.md", text)
        return f"{inbox_view.warning(assigned, fixed, unchecked, missing)}inbox: {path}\n{summary}\n"
