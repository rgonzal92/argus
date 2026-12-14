"""Code map, bugs and Jira, CI, navigation, feedback and store admin (spec section 12.3), on the no-daemon path: no
asyncio, no playwright. bug_publish is the one caller of approvals.mint and jira.publish (test_jira_call_sites)."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress

import msgspec

from argus.codemap import explain, research, sync
from argus.codemap.impact import MapFacts
from argus.codemap.sync import ResolvePair, resolve_pairs, unresolved_by_repo_kind
from argus.core.enums import BugStatus, DraftStatus, TokenKind
from argus.core.ids import TICKET_KEY_RE
from argus.core.models import PartialHistory
from argus.core.sanitize import clean, est_tokens, fence, mask, mask_json
from argus.engine import ci_triage as ci
from argus.engine import feedback, hydrator, triage
from argus.integrations import jira
from argus.store import approvals, bugs, db, drafts, events, navigation, pages, runs, signals
from argus.surface.context import Args, Ctx, Failure, Refused, Usage, ticket_key, write_file
from argus.views import dossier, tables
from argus.views import explain as explain_view
from argus.views import inbox as inbox_view
from argus.views.setup import clean_diag_text

DAY_MS = 86_400_000


@contextmanager
def _refused(next_step: str = "") -> Iterator[None]:
    try:
        yield
    except (ValueError, approvals.ApprovalError, jira.JiraError, sqlite3.Error) as e:
        raise Refused(str(e), next_step=next_step) from None


def _page(conn: sqlite3.Connection, route: str) -> int:
    if (page_id := pages.resolve_page(conn, route)) is None:
        raise Refused(f"no page matches {route}", next_step="argus map sync")
    return page_id


def _status(value: str) -> BugStatus:
    if value.upper() not in BugStatus.__members__:
        raise Usage(f"{value!r} is not one of {', '.join(BugStatus)}")
    return BugStatus(value.upper())


def _view_file(ctx: Ctx, name: str, text: str, summary: str) -> str:
    return f"wrote {write_file(ctx.views_dir / name, text)}: {summary}"


def _row_id(args: Args, name: str) -> int | None:
    value = args.opt(name)
    if value is not None and not (value.isascii() and value.isdecimal()):
        raise Usage(f"{name} takes a row id, a whole number of 0 or more, not {value!r}")
    return None if value is None else int(value)


def map_sync(ctx: Ctx, args: Args) -> str:
    status, full = args.flag("--status"), args.flag("--full")
    drop, resolve = args.opt("--drop"), args.opt("--resolve")
    kind, repo = args.opt("--kind"), args.opt("--repo")
    after = _row_id(args, "--after")
    mark, reopen = _row_id(args, "--mark-unresolvable"), _row_id(args, "--reopen")
    reason, show = args.opt("--reason"), args.flag("--unresolvable")
    args.finish(0, 0)
    if (mark is not None or reopen is not None or reason is not None or show) and (
        not status
        or full
        or drop is not None
        or resolve is not None
        or kind is not None
        or repo is not None
        or (after is not None and not show)
        or sum((show, mark is not None, reopen is not None)) != 1
        or (mark is None) != (reason is None)
    ):
        raise Usage("Use --status with --mark-unresolvable ID --reason REASON, --reopen ID or --unresolvable")
    if not status and (kind, repo, after) != (None, None, None):
        raise Usage("--kind, --repo and --after narrow the batch of --status")
    conn = ctx.db()
    if status:
        cfg = ctx.config
        uid = mark if mark is not None else reopen
        if uid is not None:
            with _refused("argus map sync --status"), db.write(conn):
                sync.mark_row(conn, uid, reason)
            return f"marked {uid} unresolvable ({reason})" if reason else f"reopened {uid}"
        snap = sync.map_status(
            conn,
            cfg.source_repos,
            ctx.workspace,
            cfg.codemap.names,
            kind=kind,
            repo=repo,
            after=after,
            show_excluded=show,
        )
        return tables.map_status(snap, ctx.agent("mapper") if snap.rows and not show else "")
    if resolve is not None:
        with _refused('stdin: [{"id": ROW, "file": "REPO:PATH", "name": ""}]'), db.write(conn):
            return tables.resolved(*resolve_pairs(conn, msgspec.json.decode(args.stdin(), type=list[ResolvePair])))
    cfg = ctx.config
    repos = tuple(r for r in cfg.source_repos if r.id != drop)  # sync drops every repo it is not given
    with _refused():
        report = sync.sync(conn, repos, ctx.workspace, cfg.codemap.names, full=full)
    return tables.sync_report(report, unresolved_by_repo_kind(conn))


def map_impact(ctx: Ctx, args: Args) -> str:
    top = args.int_opt("--top", 0)
    keys = args.finish(0, 1)
    facts = MapFacts(ctx.db())
    if top > 0 or not keys:
        return tables.top_pages(pages.listing(facts.conn), top or 10)
    touched = facts.touched_files(ticket_key(keys[0]))
    if touched is None:
        raise Refused("Git history unavailable", next_step="check source repositories")
    if isinstance(touched, PartialHistory) and touched.failed:
        raise Refused(touched.warning(), next_step="check source repositories")
    files = sorted(touched)
    report = tables.impact_hits(keys[0], files, facts.impact_of_files(files))
    return report + "\n" + pages.map_coverage(facts.conn, touched)


def map_dossier(ctx: Ctx, args: Args) -> str:
    route, term = args.opt("--route"), args.opt("--find")
    rid = args.opt("--touched")
    args.finish(0, 0)
    if rid is not None:
        if route is not None or term is not None:
            raise Usage("Use --touched alone")
        run = runs.get(ctx.db(), rid)
        if not run or not run.dossier_cas or not run.ticket_key:
            raise Refused("Supply a hydrated VERIFY Run")
        d = hydrator.load(ctx.cas, run)
        note = d.history_note or ("Git history unavailable" if d.missing_history else "")
        return fence(mask("\n".join([note, f"Touched files ({len(d.touched_files)})", *d.touched_files])))
    if term:
        return research.find(ctx.db(), term)
    if route:
        return dossier.page_dossier(ctx.db(), _page(ctx.db(), route))
    return _view_file(ctx, "APP_DOSSIER.md", *dossier.app_dossier(ctx.db()))


def map_explain(ctx: Ctx, args: Args) -> str:
    """`map explain <target> [--jira] [--tenant <t>]`: one read of a ticket, a page or Section, or a code symbol
    (docs/EXPLAIN_SKILL_SPEC.md). Jira is read only; when it fails, a [WARN] line and the local packet. Its one
    write is the token_ledger row of its output: no Run, no browser."""
    in_jira, tenant = args.flag("--jira"), args.opt("--tenant")
    (target,) = args.finish(1, 1)
    conn = ctx.db()
    warnings, history = [], []
    ticket = None
    if TICKET_KEY_RE.fullmatch(target):
        try:
            t = hydrator.ticket_from_json(jira.view_for(target, ctx.config.jira))
            extra = [*(a.text for a in t.acs if not t.acs_inferred and a.text not in t.description)]
            extra += [v for _, v in t.details]
            ticket = (t.summary, "\n".join(p for p in [t.description, *extra] if p))
        except (jira.JiraError, hydrator.HydrateError) as e:
            gone = isinstance(e, jira.JiraError) and jira.not_found(e)
            warnings.append(f"not found in Jira: {target}" if gone else f"Jira ticket read skipped: {e}")
    if in_jira:
        try:
            history = [(t.key, t.summary, t.status) for t in jira.search_text(target, ctx.config.jira)][:5]
        except jira.JiraError as e:
            warnings.append(f"Jira history skipped: {e}")
    packet = explain.build(conn, target, tenant=tenant, ticket=ticket, history=history, warnings=warnings)
    out = explain_view.render(packet, ctx.workspace)
    with db.write(conn):
        events.record_tokens(conn, TokenKind.CLI_OUTPUT, est_tokens(out))
    return out


def _shown(conn: sqlite3.Connection, bug_id: str) -> str:
    if (bug := bugs.get(conn, bug_id)) is None:
        raise Refused(f"no bug {bug_id}", next_step='argus bug search "<words>"')
    return tables.bug_detail(conn, bug, bugs.sightings(conn, bug_id))


def bug_show(ctx: Ctx, args: Args) -> str:
    """`bug show <bug>`: the bug in full, with each time it was seen."""
    return _shown(ctx.db(), args.finish(1, 1)[0])


def bug_search(ctx: Ctx, args: Args) -> str:
    """Bugs by words (three tiers; a bug's id shows that bug), of one --run, by --status or active --signals;
    `--jira <words>`: a read-only Jira text search, or when every word is a ticket key, a lookup of those keys that
    names any Jira does not have."""
    status, route, run = args.opt("--status"), args.opt("--route"), args.opt("--run")
    sigs, in_jira = args.flag("--signals"), args.flag("--jira")
    words = " ".join(args.finish())
    modes = sum((bool(words and not in_jira), in_jira, sigs, status is not None, run is not None))
    if modes != 1 or (in_jira and (not words or route)) or (route and not (sigs or status)):
        raise Usage(
            "give search words or a bug id (Jira's with --jira), --run RUN, --status STATUS [--route R],"
            " or --signals [--route R]"
        )
    conn = ctx.db()
    if run:
        seen = dict.fromkeys(s.bug_id for s in bugs.run_sightings(conn, run))
        return tables.bug_list(conn, f"seen in {run}", [b for i in seen if (b := bugs.get(conn, i))])
    if in_jira:
        keys = list(dict.fromkeys(words.replace(",", " ").split()))
        with _refused():
            if all(TICKET_KEY_RE.fullmatch(k) for k in keys):
                issues, missing = jira.search_keys(keys)
                return inbox_view.not_found(missing) + tables.jira_hits(words, jira.decode_tickets(issues))
            return tables.jira_hits(words, jira.search_text(words, ctx.config.jira))
    if words:
        return _shown(conn, words) if bugs.get(conn, words) else tables.bug_hits(words, bugs.search(conn, words))
    if sigs:
        return tables.signal_rows(signals.active(conn, _page(conn, route) if route else None))
    pids = [_page(conn, route)] if route else [p[0] for p in pages.listing(conn)]
    return tables.bug_list(conn, (status or "").upper(), bugs.for_pages(conn, pids, statuses=[_status(status or "")]))


def bug_attach_logs(ctx: Ctx, args: Args) -> str:
    """`bug attach-logs BUG <logs> [--run RUN]`: masked logs (inline or '@<path>'), evidence of the Run (the last to see
    the bug)."""
    run_id = args.opt("--run")
    bug_id, dash = args.finish(2, 2)
    conn = ctx.db()
    if dash != "-":
        raise Usage("usage: bug attach-logs BUG <logs> [--run RUN]: the logs inline, or '@<path>' to a file")
    seen = triage.latest_sighting(conn, bug_id)
    run_id = run_id or (seen.run_id if seen is not None else None)
    if (bug := bugs.get(conn, bug_id)) is None or run_id is None or runs.get(conn, run_id) is None:
        raise Refused(
            f"no bug {bug_id}, or no Run for it", next_step=f"argus bug attach-logs {bug_id} --run <run> @<file>"
        )
    data = mask_json(clean(args.stdin().decode("utf-8", errors="replace"))).encode()
    h = ctx.cas.put(data)
    with db.write(conn):
        events.append(conn, run_id, "coordinator", "bug.logs", {"bug_id": bug.bug_id, "cas": [h]}, page_id=bug.page_id)
    return f"attached {len(data):,} bytes of logs to {bug.bug_id} (evidence {h[:12]})"


def bug_update(ctx: Ctx, args: Args) -> str:
    status = args.opt("--status")
    ignore = args.int_opt("--ignore", 0)
    stage = args.flag("--stage")
    checked = args.flag("--confirmed-absent")
    if checked and not stage:
        raise Usage("--confirmed-absent needs --stage")
    rest = args.finish(0, 0 if ignore else 1)
    alone = status is None and not stage  # --ignore goes alone
    one = bool(rest) and (status is not None) != stage  # a bug id with exactly one of --status and --stage
    if not (alone if ignore else one):
        raise Usage("give a bug id with --status STATUS or --stage, or --ignore SIGNAL")
    conn = ctx.db()
    if stage and not (key := ctx.config.jira.project_key):
        raise Refused("jira.project_key is not set", next_step="set [jira] project_key in .argus/config.toml")
    with _refused(), db.write(conn):
        if ignore and not signals.set_status(conn, ignore, "IGNORED"):
            raise Refused(f"no signal {ignore}")
        if status and not bugs.set_status(conn, rest[0], _status(status)):
            raise Refused(f"no bug {rest[0]}")
        if stage:
            draft_id = triage.stage(conn, rest[0], project_key=key, checked=checked)
            return f"staged {draft_id} for {rest[0]}\nnext: argus bug publish --preview {draft_id}"
    return f"signal {ignore} ignored" if ignore else f"{rest[0]} is now {status and status.upper()}"


def bug_reconcile(ctx: Ctx, args: Args) -> str:
    key, absent = args.opt("--published"), args.flag("--confirmed-absent")
    (draft_id,) = args.finish(1, 1)
    if (key is not None) == absent:
        raise Usage("after checking Jira, give exactly one of --published KEY or --confirmed-absent")
    with _refused():
        return jira.reconcile(ctx.db(), ctx.approvals_dir, draft_id, ticket_key(key) if key is not None else None)


def bug_publish(ctx: Ctx, args: Args) -> str:
    """Spec section 7: --preview, then --mint (the human's approval, a permission prompt), then the publish."""
    preview, mint = args.flag("--preview"), args.flag("--mint")
    token, sha = args.opt("--approve-token"), args.opt("--sha")
    (draft_id,) = args.finish(1, 1)
    conn = ctx.db()
    if preview + mint + (token is not None) != 1 or mint != (sha is not None):
        raise Usage("give exactly one of --preview, --mint --sha HASH (the previewed hash) or --approve-token TOKEN")
    if token is not None:
        with _refused(next_step=f"argus bug publish --preview {draft_id}"):
            return f"published {draft_id}: {jira.publish(conn, ctx.approvals_dir, draft_id, token)}"
    if (draft := drafts.get(conn, draft_id)) is None or (mint and draft.status is not DraftStatus.STAGED):
        raise Refused(f"no STAGED draft {draft_id}")
    if preview:
        return tables.preview(draft)
    if draft.published_ms is not None:
        raise Refused(f"claimed draft. Check Jira before argus bug reconcile {draft_id}")
    if sha != drafts.payload_sha256(draft.payload) or sha != draft.payload_sha256:  # recomputed: the store is no secret
        raise Refused(f"draft {draft_id} is not the payload with hash {sha}: preview it again and show the human")
    t = approvals.mint(ctx.approvals_dir, draft_id, draft.action, draft.target_key, sha)
    return tables.minted(draft_id, ctx.approvals_dir / f"{t.token_id}.json", t.token_id)


def ci_triage(ctx: Ctx, args: Args) -> str:
    root = args.opt("--tests-root")
    (source,) = args.finish(1, 1)
    if source == "-":
        raw = args.stdin()
    elif (path := args.path(source)).is_file():
        raw = path.read_bytes()
    else:
        raise Refused(f"no CI report at {path}")
    log = raw.decode("utf-8", errors="replace")
    tests_root = args.path(root) if root else None
    if tests_root is None:
        with suppress(Failure):
            tests_root = next((ctx.workspace / r.root for r in ctx.config.source_repos if r.role == "tests"), None)
    with _refused():
        return tables.ci_failures(ci.triage(log, conn=ctx.db(), tests_root=tests_root))


def nav_stats(ctx: Ctx, args: Args) -> str:
    args.finish(0, 0)
    conn = ctx.db()
    return tables.nav_stats(conn, [p[0] for p in pages.listing(conn) if navigation.has_navigation(conn, p[0])])


def feedback_analyze(ctx: Ctx, args: Args) -> str:
    days = args.int_opt("--days", 7)
    args.finish(0, 0)
    return feedback.render(feedback.analyze(ctx.db(), db.now_ms() - days * DAY_MS))


def admin_quota(ctx: Ctx, args: Args) -> str:
    days = args.int_opt("--days", 7)
    args.finish(0, 0)
    disk = sum(p.stat().st_size for p in ctx.argus_dir.rglob("*") if p.is_file())
    return tables.quota(days, events.token_totals(ctx.db(), db.now_ms() - days * DAY_MS), disk)


def admin_gc(ctx: Ctx, args: Args) -> str:
    args.finish(0, 0)
    approvals.sweep(ctx.approvals_dir)  # expired approval tokens: nothing else removes an unused one
    return tables.counts("gc", ctx.cas.gc(ctx.db(), ctx.config.retention_days))


def admin_clean_diag(ctx: Ctx, args: Args) -> str:
    """Integer counts only (core.allowlists.CLEAN_DIAG_KEYS): guard denials, and each code-map rule's matches and
    misses as the last `map sync` counted them."""
    args.finish(0, 0)
    log = ctx.argus_dir / "guard" / "denials.log"
    repos = ctx.config.source_repos
    conn = ctx.db()
    denials = len(log.read_text(encoding="utf-8").splitlines()) if log.is_file() else 0
    counts = {"guard.denials": denials} | sync.rule_counts(conn)
    found = feedback.clean_diag(conn, counts, [ctx.workspace / r.root for r in repos])
    return _view_file(ctx, "CLEAN_DIAG.json", clean_diag_text(found), f"{len(found)} counts")


def ping(ctx: Ctx, args: Args) -> str:
    args.finish(0, 0)
    return "pong"
