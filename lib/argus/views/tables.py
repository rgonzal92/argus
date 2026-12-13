"""Short tables for the code-map, bug, CI, navigation and store commands. The first line is the result; text that
came from a page, a log or Jira is fenced (sanitize.for_model). Read-only: the store is only read."""

import sqlite3
from collections.abc import Sequence
from itertools import groupby
from pathlib import Path

import msgspec

from argus.codemap.impact import ImpactHit
from argus.codemap.sync import MAPPER_BATCH, MapperRow, MapStatus, SyncReport
from argus.core.models import Bug, BugHit, Draft, JsonValue, Sighting, TicketSummary, TokenTotals, encode_json
from argus.core.sanitize import clean, fence, for_model, mask
from argus.engine import triage
from argus.engine.ci_triage import CiFailure
from argus.store import drafts, events, navigation, pages
from argus.store.approvals import TTL_MS
from argus.store.signals import Signal

BODY_TOKENS = 1_500
MAPPER_TOKENS = 8_000  # 100 rows of up to 320 bytes: id, source, kind, target text of MAPPER_TEXT, reason
MAPPER_TEXT = 120  # characters of a row's target text the mapper is shown
HEALTHY_SHARE = 0.05  # spec 9.4: at most this share of all edges unresolved; above it a rule is likely missing
TABLE_ROWS = 10  # repo x kind rows shown, the most first


def _n(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _fenced(head: str, rows: Sequence[str]) -> str:
    return "\n".join([head, for_model("\n".join(rows), BODY_TOKENS)] if rows else [head])


def counts(head: str, result: msgspec.Struct) -> str:
    """'gc: 3 kept, 1 removed, 512 bytes freed' from a result struct of integer fields."""
    return f"{head}: " + ", ".join(f"{getattr(result, f)} {f.replace('_', ' ')}" for f in result.__struct_fields__)


def unresolved(edges: int, missing: int, by: Sequence[tuple[str, str, int]]) -> list[str]:
    """The unresolved share of all edges (resolved and not) against the healthy one, then the repo x kind table."""
    share = missing / max(edges + missing, 1)
    verdict = (
        "within it" if share <= HEALTHY_SHARE else "above it, a rule is likely missing: see `argus admin clean-diag`"
    )
    lines = [f"unresolved: {missing} of {edges + missing} edges ({share:.1%}); healthy is 5% or less: {verdict}"]
    shown = "all" if len(by) <= TABLE_ROWS else f"top {TABLE_ROWS} of {len(by)}"
    lines += [f"unresolved by repo and kind ({shown}):"] if by else []
    return lines + [f"  {repo:<14} {kind:<16} {n:>6}" for repo, kind, n in by[:TABLE_ROWS]]


def sync_report(r: SyncReport, by: Sequence[tuple[str, str, int]] = ()) -> str:
    head = f"map synced: {_n(r.parsed, 'file')} parsed, {r.removed} removed"
    head = f"{head}; {r.nodes} nodes, {r.edges} edges, {r.unresolved} unresolved ({r.elapsed_ms:.0f} ms)"
    if r.excluded:
        head += f", {r.excluded} unresolvable excluded"
    return "\n".join([head, *unresolved(r.edges, r.unresolved, by)])


def _reason_lines(reasons: Sequence[tuple[str, str, str, int]]) -> list[str]:
    """'web imports: 336 (missing_file 200, unknown_alias 130, dynamic_import 6)' for each repo and kind."""
    lines = []
    for (repo, kind), group in groupby(reasons, key=lambda r: r[:2]):
        parts = [(why, n) for _, _, why, n in group]
        lines.append(f"{repo} {kind}: {sum(n for _, n in parts)} ({', '.join(f'{why} {n}' for why, n in parts)})")
    return lines


def _mapper_rows(rows: Sequence[MapperRow]) -> list[str]:
    """The rows whole, in order, up to the cap: a row is cleaned, masked and its target text trimmed, never cut."""
    kept, room = [], MAPPER_TOKENS * 4
    for i, src, kind, text, why in rows:
        text = text if len(text) <= MAPPER_TEXT else text[: MAPPER_TEXT - 1] + "\N{HORIZONTAL ELLIPSIS}"
        row = mask(clean(f"{i} {src} {kind} {text!r} {why}"))
        room -= len(row.encode()) + 1
        if room < 0:
            break
        kept.append(row)
    return kept


def map_status(s: MapStatus, agent: str = "argus:argus-mapper") -> str:
    """Totals, the unresolved share and table, imports of git-ignored files, then the mapper's batch: id, source,
    kind, text, reason. The header counts the rows printed. The mapper may run on a batch whatever the share
    (spec 9.4)."""
    head = f"map: {', '.join(f'{v} {k}' for k, v in s.totals.items())}"
    by = unresolved(s.totals["edges"], s.totals["unresolved_edges"], s.by_repo_kind)
    lines = [head, *by, *_reason_lines(s.reasons)]
    lines.extend(mask(clean(note)) for note in s.notes)
    if s.excluded is not None:
        shown = _mapper_rows(s.excluded[:MAPPER_BATCH])
        lines.append(f"unresolvable: {len(shown)} of {len(s.excluded)} rows. Use --status --reopen ID to undo")
        if shown:
            lines.append(fence("\n".join(shown)))
        return "\n".join(lines)
    why = "generated code not generated yet: run the app's code generation, then argus map sync"
    lines += [f"{repo} imports: {_n(n, 'import')} of git-ignored files, {why}" for repo, n in s.generated]
    if not s.rows:
        return "\n".join([*lines, f"no unresolved rows match {s.scope}"] if s.scope else lines)
    found = _mapper_rows(s.rows)
    order = f"in id order, {s.scope}" if s.scope else "highest-value kinds first (page to backend, then renders)"
    cut = len(s.rows) - len(found)
    head = f"mapper batch: {len(found)} of {s.total} rows, {order}"
    head += f" (the token cap left out {cut} more of the batch)" if cut else ""
    tail = 'next: argus map sync --resolve \'[{"id": ROW, "file": "REPO:PATH", "name": ""}]\''
    return "\n".join([*lines, f"subagent: {agent}", head, fence("\n".join(found)), tail])


def resolved(added: int, refused: Sequence[tuple[int, str]]) -> str:
    return "\n".join(
        [f"resolved: {_n(added, 'edge')} added", *(f"refused {uid} {mask(clean(reason))}" for uid, reason in refused)]
    )


def impact_hits(key: str, files: Sequence[str], hits: Sequence[ImpactHit]) -> str:
    rows = [f"  {h.route}  score {h.score:.3f}  depth {h.depth}" for h in hits]
    return "\n".join([f"impact of {key}: {_n(len(files), 'file')} touched, {_n(len(hits), 'page')} reached", *rows])


def top_pages(listing: Sequence[tuple[int, str, str, float]], n: int) -> str:
    best = sorted(listing, key=lambda p: (-p[3], p[1]))[:n]
    return "\n".join([f"top {len(best)} pages by risk", *(f"  {route}  risk {risk:.3f}" for _, route, _, risk in best)])


def bug_hits(text: str, hits: Sequence[BugHit]) -> str:
    rows = [f"{h.bug_id} {h.status} score {h.score:.2f} tier {h.tier}: {h.title}" for h in hits]
    return _fenced(f"{_n(len(hits), 'bug')} match {text!r}", rows)


def jira_hits(text: str, found: Sequence[TicketSummary]) -> str:
    rows = [f"{t.key} {t.status}: {t.summary}" for t in found]
    return _fenced(f"{_n(len(found), 'Jira ticket')} for {text!r} (a read-only search)", rows)


def bug_list(conn: sqlite3.Connection, status: str, found: Sequence[Bug]) -> str:
    rows = [f"{b.bug_id} {b.severity} {pages.route(conn, b.page_id)}: {b.title}" for b in found]
    return _fenced(f"{_n(len(found), 'bug')} {status}", rows)


def bug_detail(conn: sqlite3.Connection, b: Bug, seen: Sequence[Sighting]) -> str:
    """One bug in full: what `run record-page --bug` stored, and each time it was seen."""
    notes = {rid: triage.placed(conn, rid) for rid in dict.fromkeys(s.run_id for s in seen)}
    call = (("HTTP status", b.http_status), ("endpoint", b.endpoint), ("frame", b.top_frame), ("error", b.error_class))
    rows = [
        f"title: {b.title}",
        f"symptom: {b.symptom}",
        *(f"{name}: {value}" for name, value in call if value),
        f"builds: first {b.first_build or '-'}, last {b.last_build or '-'}, fixed {b.fixed_build or '-'};"
        f" regressed {b.regressed_count} times",
        *(
            f"seen in {s.run_id} (strike {s.strike}{', own change' if s.own_change else ''}): build {s.build or '-'},"
            f" trace {s.trace_id or '-'}, evidence {s.evidence_cas or '-'}"
            f"{notes[s.run_id].get(b.bug_id, '')}"
            for s in seen
        ),
    ]
    head = f"{b.bug_id} {b.status} {b.severity} on {pages.route(conn, b.page_id)}, Jira {b.jira_key or '-'}"
    return _fenced(head, rows)


def signal_rows(found: Sequence[Signal]) -> str:
    rows = [f"{s.signal_id} {s.kind} {s.route} seen in {s.seen_runs} runs: {s.sig_key} {s.sample or ''}" for s in found]
    return _fenced(f"{_n(len(found), 'active signal')}", rows)


def _masked(doc: JsonValue) -> JsonValue:
    """mask() on every string of a payload: JSON's own escapes (a \\n before a label) would hide a value from it."""
    if isinstance(doc, dict):
        return {k: _masked(v) for k, v in doc.items()}
    if isinstance(doc, list):
        return [_masked(v) for v in doc]
    return mask(doc) if isinstance(doc, str) else doc


def preview(draft: Draft) -> str:
    """The payload a publish sends and its hash: what the human approves. Shown masked: a credential in it is not
    for the model to read back."""
    body = msgspec.json.format(encode_json(_masked(draft.payload)), indent=2).decode()
    head = f"draft {draft.draft_id}: {draft.action} on {draft.target_key} ({draft.status})"
    sha = drafts.payload_sha256(draft.payload)  # of what is shown, never the stored column: the store is no secret
    nxt = f"next: show this to the human; only on their go: argus bug publish --mint {draft.draft_id} --sha {sha}"
    if draft.status == "STAGED" and draft.published_ms is not None:
        nxt = f"next: check Jira before argus bug reconcile {draft.draft_id} --published <key> | --confirmed-absent"
    return "\n".join([head, f"payload sha256 {sha}", fence(body), nxt])


def minted(draft_id: str, path: Path, token_id: str) -> str:
    head = f"approval minted for {draft_id}: single use, valid {TTL_MS // 1000} s, file {path}"
    return f"{head}\nnext: argus bug publish {draft_id} --approve-token {token_id}"


def ci_failures(found: Sequence[CiFailure]) -> str:
    rows = [line for f in found for line in (f"{f.kind} {f.test} ({f.file}:{f.line or '?'})", f.evidence, f.patch)]
    return _fenced(_n(len(found), "failure"), [r for r in rows if r])


def nav_stats(conn: sqlite3.Connection, page_ids: Sequence[int]) -> str:
    rows, total = [], 0
    for p in page_ids:
        n, macro = len(navigation.locators_for_page(conn, p)), navigation.macro_for_page(conn, p)
        heals = len(events.of_type(conn, "locator.healed", page_id=p))
        total += n
        rows.append(
            f"  {pages.route(conn, p)}  {_n(n, 'locator')}, {heals} heals, macro {macro.name if macro else '-'}"
        )
    return "\n".join([f"{_n(total, 'locator')} cached on {_n(len(page_ids), 'page')}", *rows])


def quota(days: int, totals: Sequence[TokenTotals], disk_bytes: int) -> str:
    rows = [f"  {t.kind}  {t.est_tokens:,} tokens in {t.entries} entries" for t in totals]
    head = f"tokens in the last {days} days: {sum(t.est_tokens for t in totals):,} (estimated)"
    return "\n".join([head, *rows, f"store on disk (.argus): {disk_bytes / 1_048_576:.1f} MiB"])
