"""Coverage obligations: what a Run must show before it may close. One per (run, kind, ref); only an OPEN
obligation is resolved, and a VERIFIED one goes back to OPEN only when its text changes, the Build does, or the
pre-pass verified a page that then ended BLOCKED. Which event moves which obligation is engine/obligations.py's
to say: it is the only caller of the write functions here."""

import sqlite3
from collections.abc import Collection

import msgspec

from argus.core.enums import ObligationKind, ObligationStatus, ResolvedBy
from argus.core.models import Obligation
from argus.store.db import now_ms

_COLS = (
    "obligation_id, run_id, kind, ref, text, page_id, status, resolved_by, bug_id, evidence_cas, waiver_reason,"
    " updated_ms, hint, archived, sweep_reason"
)
# What a reopened obligation loses. Its hint stays: the ticket is as unsettled as it was.
_REOPEN = "status = 'OPEN', resolved_by = NULL, bug_id = NULL, evidence_cas = NULL, waiver_reason = NULL"
# An upsert with the same text keeps the row's state; a new text reopens it, without the old text's hint. SET reads
# the row as it was.
_SAME = "text = excluded.text AND archived=0 AND (excluded.page_id IS NULL OR excluded.page_id IS page_id)"
_RESET = ("resolved_by", "bug_id", "evidence_cas", "waiver_reason", "hint")
_UPSERT = ", ".join(
    [f"status = CASE WHEN {_SAME} THEN status ELSE 'OPEN' END"]
    + [f"{c} = CASE WHEN {_SAME} THEN {c} END" for c in _RESET]
    + [f"updated_ms = CASE WHEN {_SAME} THEN updated_ms ELSE excluded.updated_ms END"]
)


def _obligation(row: sqlite3.Row) -> Obligation:
    return msgspec.convert(dict(row), Obligation, strict=False)


def add(
    conn: sqlite3.Connection,
    run_id: str,
    kind: ObligationKind,
    ref: str,
    text: str,
    *,
    page_id: int | None = None,
    ts_ms: int | None = None,
) -> int:
    """Insert an OPEN obligation and return its id. If (run, kind, ref) exists it is kept, with a new page id if
    one is given; if its text changed it takes the new text and is OPEN again, whatever it was."""
    row = conn.execute(
        "INSERT INTO coverage_obligations(run_id, kind, ref, text, page_id, updated_ms) VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(run_id, kind, ref) DO UPDATE SET page_id = coalesce(excluded.page_id, page_id),"
        f" {_UPSERT}, text = excluded.text, archived=0 RETURNING obligation_id",
        (run_id, kind.value, ref, text, page_id, ts_ms or now_ms()),
    ).fetchone()
    return int(row[0])


def for_run(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    status: ObligationStatus | None = None,
    kind: ObligationKind | None = None,
    active: bool = False,
) -> list[Obligation]:
    """The Run's obligations in creation order, optionally of one status and one kind."""
    rows = conn.execute(
        f"SELECT {_COLS} FROM coverage_obligations WHERE run_id = :run"
        " AND (NOT :active OR archived=0) AND (:status IS NULL OR status = :status) AND"
        " (:kind IS NULL OR kind = :kind) ORDER BY obligation_id",
        {
            "run": run_id,
            "active": active,
            "status": status.value if status else None,
            "kind": kind.value if kind else None,
        },
    )
    return [_obligation(r) for r in rows]


def resolve(
    conn: sqlite3.Connection,
    obligation_id: int,
    status: ObligationStatus,
    resolved_by: ResolvedBy | None,
    *,
    bug_id: str | None = None,
    evidence_cas: str | None = None,
    waiver_reason: str | None = None,
    ts_ms: int | None = None,
) -> bool:
    """Resolve an OPEN obligation. Only the backend sweep can be N/A, with a recorded reason. An
    UNVERIFIED or WAIVED one takes its reason in `waiver_reason`: every report reads it there. `resolved_by` None is
    for one that is UNVERIFIED from the start (set from the ticket or the map): nobody resolved it. False when not
    OPEN."""
    if status is ObligationStatus.OPEN:
        raise ValueError("resolve moves an obligation out of OPEN; reopen with reopen_for_build or a new text")
    if status is ObligationStatus.NOT_APPLICABLE and (
        not (waiver_reason or "").strip()
        or resolved_by not in (ResolvedBy.HUMAN, ResolvedBy.COORDINATOR)
        or bug_id is not None
        or not conn.execute(
            "SELECT 1 FROM coverage_obligations WHERE obligation_id=? AND kind='backend_sweep'", (obligation_id,)
        ).fetchone()
    ):
        raise ValueError("N/A requires a backend sweep, a reason and a human or coordinator decision")
    if (status in (ObligationStatus.UNVERIFIED, ObligationStatus.WAIVED) and not waiver_reason) or (
        status is ObligationStatus.WAIVED and resolved_by is not ResolvedBy.HUMAN
    ):
        raise ValueError("an UNVERIFIED or WAIVED obligation takes its reason, and only a human waives one")
    if resolved_by is None and status is not ObligationStatus.UNVERIFIED:
        raise ValueError(f"a {status} obligation names who resolved it")
    by = resolved_by.value if resolved_by else None
    cur = conn.execute(
        "UPDATE coverage_obligations SET status = ?, resolved_by = ?, bug_id = ?, evidence_cas = ?,"
        " waiver_reason = ?, updated_ms = ? WHERE obligation_id = ? AND status = 'OPEN'",
        (status.value, by, bug_id, evidence_cas, waiver_reason, ts_ms or now_ms(), obligation_id),
    )
    return cur.rowcount == 1


def note(conn: sqlite3.Connection, obligation_id: int, hint: str) -> None:
    """Keep, on an OPEN obligation, its hint: why it cannot end VERIFIED (a criterion the ticket left unsettled,
    explored against this). It stays with the obligation whatever it ends as, until its text changes."""
    conn.execute(
        "UPDATE coverage_obligations SET hint = ? WHERE obligation_id = ? AND status = 'OPEN'", (hint, obligation_id)
    )


def require_sweep(conn: sqlite3.Connection, run_id: str, why: str | None) -> None:
    """Keep the reason so later plans cannot erase evidence of backend involvement."""
    conn.execute(
        f"UPDATE coverage_obligations SET {_REOPEN}, sweep_reason=?, updated_ms=? WHERE run_id=? "
        "AND kind='backend_sweep' AND status IN ('N/A','OPEN') AND sweep_reason IS NULL",
        (why, now_ms(), run_id),
    )


def reopen_clean_sweep(conn: sqlite3.Connection, run_id: str) -> None:
    conn.execute(
        f"UPDATE coverage_obligations SET {_REOPEN}, updated_ms=? WHERE run_id=? "
        "AND kind='backend_sweep' AND status='VERIFIED'",
        (now_ms(), run_id),
    )


def reopen_for_build(conn: sqlite3.Connection, run_id: str, *, ts_ms: int | None = None) -> int:
    """The Build changed: every obligation the old Build's app decided back to OPEN. That is VERIFIED and FAILED,
    and UNVERIFIED as somebody left it: the pre-pass, an explorer, the sweep, or the close Gate for want of an
    explorer. Kept: a WAIVED one (a human's choice), a drift one (it records a re-plan, which a new Build does not
    undo) and one UNVERIFIED from the start (set from the ticket or the map, so it names no resolver), which no
    Build settles. Returns how many."""
    cur = conn.execute(
        f"UPDATE coverage_obligations SET {_REOPEN}, updated_ms = ? WHERE run_id = ? AND archived=0 AND kind != 'drift'"
        " AND (status IN ('VERIFIED', 'FAILED') OR status = 'UNVERIFIED' AND resolved_by IS NOT NULL)",
        (ts_ms or now_ms(), run_id),
    )
    return cur.rowcount


def reopen_page_check(conn: sqlite3.Connection, run_id: str, page_id: int, *, ts_ms: int | None = None) -> int:
    """The page's impacted_page obligation back to OPEN when the pre-pass verified it and the page then ended
    BLOCKED: its explorer could not reach or test it, so the clean pre-pass load no longer stands for the page.
    One an explorer verified stays. Returns how many."""
    cur = conn.execute(
        f"UPDATE coverage_obligations SET {_REOPEN}, updated_ms = ? WHERE run_id = ? AND page_id = ?"
        " AND kind = 'impacted_page' AND status = 'VERIFIED' AND resolved_by = 'prepass'",
        (ts_ms or now_ms(), run_id, page_id),
    )
    return cur.rowcount


def delete_dropped(conn: sqlite3.Connection, run_id: str, kind: ObligationKind, *, keep: Collection[str]) -> list[str]:
    """Delete the Run's obligations of this kind whose ref is not in `keep` (an acceptance criterion that left the
    ticket), whatever they ended as but VERIFIED, which stays as history: a criterion no longer on the ticket must
    not fail or block the Run. Returns the deleted refs, for the ledger."""
    conn.execute(
        "UPDATE coverage_obligations SET archived=1 WHERE run_id=? AND kind=? AND status='VERIFIED' "
        "AND kind='acceptance_criterion' AND ref NOT IN (SELECT value FROM json_each(?))",
        (run_id, kind.value, msgspec.json.encode(sorted(keep)).decode()),
    )
    rows = conn.execute(
        "DELETE FROM coverage_obligations WHERE run_id = ? AND kind = ? AND status != 'VERIFIED'"
        " AND ref NOT IN (SELECT value FROM json_each(?)) RETURNING ref",
        (run_id, kind.value, msgspec.json.encode(sorted(keep)).decode()),
    )
    return sorted(r[0] for r in rows)
