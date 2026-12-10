"""The run ops without a browser (spec 12.3): env check, plan hydrate, run start / plan / claim-page / record-page /
close / status / report / compile-spec, inbox. Drift (6.7) is checked at a Run's first claim-page here, and at close."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from argus.codemap.impact import MapFacts
from argus.core.config import ANON, host_allowed
from argus.core.enums import BudgetMode, BugStatus, ObligationKind, ObligationStatus, RunMode, Severity
from argus.core.models import BugObservation, JsonValue, RunRecord
from argus.core.sanitize import mask
from argus.engine import fsm, hydrator, leases, planner, spec_compiler, triage
from argus.engine.ports import BROWSER_STEP, ac_macro_name
from argus.integrations import jira
from argus.integrations.vault import VaultError
from argus.store import bugs, coverage, db, events, pages, run_pages, runs
from argus.store.db import now_ms
from argus.surface.context import EXIT_FAILED, Args, Ctx, Refused, Reply, Usage
from argus.surface.envcheck import env_report
from argus.views import inbox as inbox_view
from argus.views import run as view

EXPECT_OP = "expect"  # browser.EXPECT_OP (bug reverify waits for this text), not imported: browser loads playwright
REFUSED = (fsm.FsmError, hydrator.HydrateError, planner.PlanError, leases.StaleLease, jira.JiraError, LookupError)
_drift_checked: set[str] = set()  # Runs whose ticket this process re-read at claim-page


@contextmanager
def _engine(ctx: Ctx, run_id: str | None = None) -> Iterator[sqlite3.Connection]:
    """The store; an engine refusal (or a bad number) becomes `argus: <reason>` and the Run's next step."""
    conn = ctx.db()
    try:
        yield conn
    except (*REFUSED, ValueError) as e:
        step = fsm.next_step(conn, run_id) if run_id and runs.get(conn, run_id) else ""
        raise Refused(str(e), next_step=step) from e


def env_check(ctx: Ctx, args: Args) -> Reply:
    """GET the version and health paths on app.base_url, a guard_policy.json staging host: the Build and health."""
    args.finish(0, 0)
    base = ctx.config.app.base_url
    if not base or not any(host_allowed(h, urlsplit(base).netloc) for h in ctx.policy.staging_hosts):
        raise Refused(f"app.base_url {base!r} is not in guard_policy.json staging_hosts", next_step="argus admin setup")
    report = env_report(base, ctx.config.env)
    return Reply(out=view.env(report), exit=0 if report.healthy else EXIT_FAILED)


def _drift(ctx: Ctx, run: RunRecord) -> str:
    if run.ticket_key is None or run.ticket_hash is None:
        return ""
    try:
        ticket = hydrator.ticket_from_json(jira.view(run.ticket_key))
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
            ticket = hydrator.ticket_from_paste(raw, key) if paste else hydrator.ticket_from_json(jira.view(key))
        run = hydrator.hydrate(conn, ctx.cas, run_id, facts=MapFacts(conn), ticket=ticket, personas=names)
        return view.status(conn, run_id, head=hydrator.render(hydrator.load(ctx.cas, run)))


def run_start(ctx: Ctx, args: Args) -> str:
    explore, review, tg = args.flag("--explore"), args.flag("--review"), args.many("--target")
    p, budget, tn = args.opt("--persona"), args.opt("--budget", ctx.config.budget), args.opt("--tenant")
    keys, names = args.finish(int(not explore), int(not explore)), [n.name for n in ctx.config.auth.personas]
    p = p or next(iter(names), ANON)
    if p not in (*names, ANON) or budget not in tuple(BudgetMode):
        raise Usage(f"--persona {p} is not in auth.personas, or --budget {budget} is not lean, standard or deep")
    try:  # signed in: the vault holds the persona's browser state; anon has none
        if p != ANON and p not in ctx.vault.names():
            raise Refused(f"persona {p} is not signed in", next_step=f"argus auth login --persona {p}")
    except VaultError as e:
        raise Refused(str(e)) from None
    with _engine(ctx) as conn:
        mode, b, key = RunMode.EXPLORE if explore else RunMode.VERIFY, BudgetMode(budget), next(iter(keys), None)
        run = fsm.start(
            conn, mode=mode, persona=p, signed_in=True, ticket_key=key, targets=tg, tenant=tn, budget=b, review=review
        )
        return view.status(conn, run.run_id, head=f"started {run.run_id}")


def run_plan(ctx: Ctx, args: Args) -> str:
    approve, replan, extra = args.flag("--approve"), args.flag("--replan"), args.many("--page")
    answer, (run_id, *text) = args.opt("--answer"), args.finish(1)
    if bool(text) != (answer is not None) or approve + replan + (answer is not None) > 1:
        raise Usage("give one of --approve, --replan or --answer <id> <answer>; only --answer takes text")
    with _engine(ctx, run_id) as conn:
        facts, run = MapFacts(conn), view.run_of(conn, run_id)
        if answer is not None:
            fsm.answer(conn, run_id, int(answer), " ".join(text))
        elif approve:
            fsm.approve(conn, run_id, fsm.HUMAN)
        elif replan:
            ticket = hydrator.ticket_from_json(jira.view(run.ticket_key or ""))
            planner.replan(conn, ctx.cas, run_id, facts, ticket, personas=[p.name for p in ctx.config.auth.personas])
        else:
            planner.plan(conn, ctx.cas, run_id, facts, extra_routes=extra)
        return view.status(conn, run_id)


def run_claim_page(ctx: Ctx, args: Args) -> str:
    (run_id,) = args.finish(1, 1)
    with _engine(ctx, run_id) as conn:
        note = "" if run_id in _drift_checked else _drift(ctx, view.run_of(conn, run_id))
        _drift_checked.add(run_id)
        most, label = ctx.config.browser.max_explorers, ctx.config.grafana.service_label
        got = leases.claim(conn, run_id, max_explorers=most, service_label=label)
        return view.claimed(conn, run_id, got, note)


def run_record_page(ctx: Ctx, args: Args) -> Reply:
    """meta tells the daemon to store the lease's steps as the macros of the criteria it verified, then close its
    browser session."""
    lease, outcome = args.opt("--lease"), [f[2:] for f in ("--done", "--blocked", "--release") if args.flag(f)]
    verified, failed = args.many("--verified"), args.many("--failed")
    title, symptom, severity, expect = (args.opt(f"--{o}") for o in ("bug", "symptom", "severity", "expect-text"))
    lease = lease or next(iter(args.finish(0, 0 if lease else 1)), None)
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
            to = leases.release(conn, lease, reason="released")
            return Reply(out=view.status(conn, page.run_id, head=f"lease {lease}: released, page {to}"), meta=meta)
        mine = {o.obligation_id: o for o in coverage.for_run(conn, page.run_id) if o.page_id == page.page_id}
        if bad := set(ids) - set(mine):
            raise Refused(f"#{min(bad)} is not an obligation of lease {lease} (page {page.route})")
        bug_id, own, actor = None, None, f"{triage.EXPLORER_ACTOR}{lease}"
        if title and symptom:
            sev = Severity((severity or "MEDIUM").upper())
            obs = BugObservation(route_pattern=page.route, title=title, symptom=symptom, severity=sev)
            own = triage.own_change(conn, page.run_id, page.page_id, obs, MapFacts(conn))
            step: dict[str, JsonValue] = {"lease_id": lease, "op": EXPECT_OP, "target": "", "value": mask(expect or "")}
            with db.write(conn):  # leases.record_page opens its own write: the bug goes in just before it
                if expect:  # bug reverify replays the lease's steps; the last one waits for what the failure showed
                    events.append(conn, page.run_id, actor, BROWSER_STEP, step, page_id=page.page_id)
                bug_id = triage.observe(conn, page.run_id, obs, own_change=own, page_id=page.page_id, actor=actor)
        res = {i: (s, bug_id if s is ObligationStatus.FAILED else None, None) for i, s in ids.items()}
        done = leases.record_page(conn, lease, outcome="blocked" if outcome == ["blocked"] else "done", resolutions=res)
        key, ac = runs.get(conn, page.run_id), ObligationKind.ACCEPTANCE_CRITERION
        meta["ac_macros"] = [
            ac_macro_name(key.ticket_key, mine[i].ref)
            for i, s in ids.items()
            if key and key.ticket_key and s is ObligationStatus.VERIFIED and mine[i].kind is ac
        ]
        head = view.recorded(lease, done, bugs.get(conn, bug_id or ""), own)
        return Reply(out=view.status(conn, page.run_id, head=head), meta=meta)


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
        return view.status(conn, run_id, head=note.strip())


def run_status(ctx: Ctx, args: Args) -> str:
    with_events, ids = args.flag("--events"), args.finish(0, 1)
    with _engine(ctx) as conn:
        newest = [r.run_id for r in runs.open_runs(conn)][-1:]
        return view.status(conn, (ids or newest or ["(no open run)"])[0], with_events=with_events)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_report(ctx: Ctx, args: Args) -> str:
    (run_id,) = args.finish(1, 1)
    with _engine(ctx, run_id) as conn:
        run, draft = fsm.report(conn, run_id, fsm.HUMAN)
        path = _write(ctx.views_dir / f"REPORT-{run_id}.md", view.report_md(conn, run, draft))
        return view.reported(path, draft, conn, run_id)


def run_compile_spec(ctx: Ctx, args: Args) -> str:
    macros, run_id = args.many("--macro"), next(iter(args.finish(0, 1)), None)
    if not run_id and not macros:
        raise Usage("name a run, or macros with --macro <name>")
    with _engine(ctx, run_id) as conn:
        b = spec_compiler.compile(conn, ctx.cas, base_url=ctx.config.app.base_url, run_id=run_id, macros=macros)
        name, out = run_id or "macros", ctx.views_dir / "specs"
        files = {".spec.ts": b.playwright, ".curl.sh": b.curl, ".har": json.dumps(b.har, indent=1), ".py": b.pytest}
        paths = [_write(out / f"{'test_' * (k == '.py')}{name}{k}", t) for k, t in files.items() if t is not None]
        return view.written(paths, fsm.next_step(conn, run_id) if run_id else "argus run status")


def inbox(ctx: Ctx, args: Args) -> str:
    """INBOX.md; a FILED bug whose Jira ticket is in the Done status category becomes FIXED (v1's rule)."""
    args.finish(0, 0)
    with _engine(ctx) as conn:
        filed = bugs.for_pages(conn, [p[0] for p in pages.listing(conn)], statuses=[BugStatus.FILED])
        keyed = {b.jira_key: b for b in filed if b.jira_key}
        assigned = inbox_view.tickets(jira.search(ctx.config.jira.inbox_jql))
        done = inbox_view.tickets(jira.search(f"key in ({', '.join(keyed)})")) if keyed else []
        with db.write(conn):
            fixed = [keyed[t.key] for t in done if t.done and t.key in keyed]
            fixed = [b for b in fixed if bugs.set_status(conn, b.bug_id, BugStatus.FIXED, frm=[BugStatus.FILED])]
        text, summary = inbox_view.inbox(conn, assigned, fixed)
        return f"inbox: {_write(ctx.views_dir / 'INBOX.md', text)}\n{summary}\n"
