"""The run-page claim-lease queue (spec section 6.6). These functions have no
transaction of its own, so a caller can compose them inside one BEGIN IMMEDIATE: expire, count the live
leases, then claim_next. Attempts are only counted here; blocking a page claimed too often is the engine's
decision."""

import sqlite3
from collections.abc import Collection, Iterable, Mapping

import msgspec

from argus.core.enums import PageQueueStatus, PageReason, PrepassResult
from argus.core.ids import new_id
from argus.core.models import RunPage

LEASE_TTL_MS = 180_000
_SELECT = (
    "SELECT rp.run_id, rp.page_id, rp.step, p.route_pattern AS route, rp.reason, rp.priority, rp.status, rp.attempts,"
    " rp.abandonments, rp.prepass, rp.lease_id, rp.lease_expires_ms, rp.result_cas "
    "FROM run_pages rp JOIN pages p USING (page_id)"
)
_ORDER = " ORDER BY rp.priority DESC, rp.page_id, rp.step = '', rp.step"  # a criterion before its page
_CLEAR_LEASE = "lease_id = NULL, lease_expires_ms = NULL"
_ABANDON = "attempts = max(0, attempts - 1), abandonments = abandonments + 1"


def _page(row: sqlite3.Row) -> RunPage:
    return msgspec.convert(dict(row), RunPage, strict=False)


def _get(conn: sqlite3.Connection, run_id: str, page_id: int, step: str) -> RunPage:
    where = " WHERE rp.run_id = ? AND rp.page_id = ? AND rp.step = ?"
    return _page(conn.execute(_SELECT + where, (run_id, page_id, step)).fetchone())


def add(
    conn: sqlite3.Connection, run_id: str, page_id: int, reason: PageReason, priority: float, *, step: str = ""
) -> None:
    """Queue a page step (or, with `step`, a criterion's step that starts on the page), or raise its priority: a
    step already queued keeps the higher priority and that one's reason."""
    conn.execute(
        "INSERT INTO run_pages(run_id, page_id, step, reason, priority) VALUES (?,?,?,?,?)"
        " ON CONFLICT(run_id, page_id, step) DO UPDATE SET"
        "  reason = CASE WHEN excluded.priority > priority THEN excluded.reason ELSE reason END,"
        "  priority = max(priority, excluded.priority)",
        (run_id, page_id, step, reason.value, priority),
    )


def for_run(conn: sqlite3.Connection, run_id: str, *, status: PageQueueStatus | None = None) -> list[RunPage]:
    """The Run's pages, highest priority first (ties by page id), optionally of one status."""
    rows = conn.execute(
        f"{_SELECT} WHERE rp.run_id = :run AND (:status IS NULL OR rp.status = :status){_ORDER}",
        {"run": run_id, "status": status.value if status else None},
    )
    return [_page(r) for r in rows]


def set_prepass(conn: sqlite3.Connection, run_id: str, page_id: int, result: PrepassResult) -> bool:
    cur = conn.execute(
        "UPDATE run_pages SET prepass = ? WHERE run_id = ? AND page_id = ? AND step = ''",
        (result.value, run_id, page_id),
    )
    return cur.rowcount == 1


def reset_prepass(conn: sqlite3.Connection, run_id: str, page_ids: Collection[int] | None = None) -> int:
    """Discard every pre-pass result of the Run (a Build change, a re-plan), or only those of `page_ids`, and put
    the pages back in the queue: QUEUED, no lease, no attempts. Explorer results (result_cas) stay. Returns the
    number of pages."""
    cur = conn.execute(
        f"UPDATE run_pages SET prepass = NULL, status = 'QUEUED', attempts = 0, abandonments = 0, {_CLEAR_LEASE} "
        "WHERE run_id = ?"
        " AND (? OR page_id IN (SELECT value FROM json_each(?)))",
        (run_id, page_ids is None, msgspec.json.encode(sorted(page_ids or ())).decode()),
    )
    return cur.rowcount


def set_status_many(
    conn: sqlite3.Connection, run_id: str, statuses: Mapping[int, PageQueueStatus], *, step: str = ""
) -> int:
    """Set each page's status, as the dispatch policy decided ({page_id: QUEUED | CLEARED}): its page step, or
    its `step`. Returns rows changed."""
    cur = conn.executemany(
        "UPDATE run_pages SET status = ? WHERE run_id = ? AND page_id = ? AND step = ?",
        [(s.value, run_id, page_id, step) for page_id, s in statuses.items()],
    )
    return cur.rowcount


def expire(conn: sqlite3.Connection, now: int) -> list[tuple[str, RunPage]]:
    """Release expired claims in order, returning the lease ID and updated step for each."""
    if not conn.in_transaction:
        raise RuntimeError("expire reads and re-queues the expired leases inside one write transaction")
    rows = conn.execute(
        "SELECT lease_id FROM run_pages WHERE status = 'CLAIMED' AND lease_expires_ms <= ? ORDER BY lease_expires_ms",
        (now,),
    ).fetchall()
    return [(lid, page) for (lid,) in rows if (page := release(conn, lid)) is not None]


def live_leases(conn: sqlite3.Connection, now: int) -> list[RunPage]:
    """Claimed pages whose lease runs past `now`, in every Run (max_explorers is global)."""
    rows = conn.execute(
        f"{_SELECT} WHERE rp.status = 'CLAIMED' AND rp.lease_expires_ms > ? ORDER BY rp.lease_expires_ms", (now,)
    )
    return [_page(r) for r in rows]


def live_lease(conn: sqlite3.Connection, lease_id: str, now: int) -> RunPage | None:
    """The lease's page while the lease runs past `now` and its Run is neither REPORTED nor ABORTED."""
    row = conn.execute(
        f"{_SELECT} JOIN runs r ON r.run_id = rp.run_id"
        " WHERE rp.lease_id = ? AND rp.status = 'CLAIMED' AND rp.lease_expires_ms > ?"
        " AND r.status NOT IN ('REPORTED', 'ABORTED')",
        (lease_id, now),
    ).fetchone()
    return _page(row) if row else None


def claim_next(conn: sqlite3.Connection, run_id: str, *, now: int, ttl_ms: int) -> RunPage | None:
    """Claim the Run's highest-priority QUEUED page (ties by page id) with a new lease expiring at now + ttl_ms,
    counting the attempt. None when nothing is QUEUED. One UPDATE, so two claimers never take the same page."""
    row = conn.execute(
        "UPDATE run_pages SET status = 'CLAIMED', lease_id = ?, lease_expires_ms = ?, attempts = attempts + 1"
        " WHERE run_id = ? AND status = 'QUEUED' AND (page_id, step) = (SELECT page_id, step FROM run_pages"
        "  WHERE run_id = ? AND status = 'QUEUED' ORDER BY priority DESC, page_id, step = '', step LIMIT 1)"
        " RETURNING page_id, step",
        (new_id("lease", now), now + ttl_ms, run_id, run_id),
    ).fetchone()
    return _get(conn, run_id, row[0], row[1]) if row else None


def heartbeat(conn: sqlite3.Connection, lease_id: str, *, now: int, ttl_ms: int) -> bool:
    """Push the lease's expiry to now + ttl_ms. False when the lease is no longer held (expired and re-queued,
    finished or released)."""
    cur = conn.execute(
        "UPDATE run_pages SET lease_expires_ms = ? WHERE lease_id = ? AND status = 'CLAIMED'"
        " AND lease_expires_ms > ? AND run_id IN (SELECT run_id FROM runs WHERE status NOT IN ('REPORTED','ABORTED'))",
        (now + ttl_ms, lease_id, now),
    )
    return cur.rowcount == 1


def _end_lease(
    conn: sqlite3.Connection, lease_id: str, status: PageQueueStatus, result_cas: str | None, *, recorded: bool
) -> RunPage | None:
    accounting = "abandonments = 0" if recorded else _ABANDON
    row = conn.execute(
        f"UPDATE run_pages SET status = ?, result_cas = coalesce(?, result_cas), {accounting}, {_CLEAR_LEASE}"
        " WHERE lease_id = ? AND status = 'CLAIMED' RETURNING run_id, page_id, step",
        (status.value, result_cas, lease_id),
    ).fetchone()
    return _get(conn, *row) if row else None


def finish(
    conn: sqlite3.Connection, lease_id: str, status: PageQueueStatus, *, result_cas: str | None = None
) -> RunPage | None:
    """An explorer's result: the page becomes DONE or BLOCKED and the lease ends. None when the lease is not held."""
    if status not in (PageQueueStatus.DONE, PageQueueStatus.BLOCKED):
        raise ValueError("a finished page is DONE or BLOCKED")
    return _end_lease(conn, lease_id, status, result_cas, recorded=True)


def release(
    conn: sqlite3.Connection, lease_id: str, *, to: PageQueueStatus = PageQueueStatus.QUEUED, recorded: bool = False
) -> RunPage | None:
    """Return an attempt unless the Explorer explicitly recorded missing evidence for a retry."""
    if to not in (PageQueueStatus.QUEUED, PageQueueStatus.BLOCKED):
        raise ValueError("a released page is QUEUED or BLOCKED")
    return _end_lease(conn, lease_id, to, None, recorded=recorded)


def drop_steps(conn: sqlite3.Connection, run_id: str, *, keep: Collection[tuple[str, int]]) -> int:
    """Delete the Run's criterion steps not in `keep` ((AC id, page id): a re-plan's) that no explorer holds."""
    gone = [(p.page_id, p.step) for p in for_run(conn, run_id) if p.step and (p.step, p.page_id) not in set(keep)]
    cur = conn.executemany(
        "DELETE FROM run_pages WHERE run_id = ? AND page_id = ? AND step = ? AND status != 'CLAIMED'",
        [(run_id, p, s) for p, s in gone],
    )
    return cur.rowcount


def blocked_since(conn: sqlite3.Connection, since_ms: int) -> int:
    """BLOCKED pages of the Runs updated at or after `since_ms`."""
    row = conn.execute(
        "SELECT count(*) FROM run_pages rp JOIN runs r USING (run_id)"
        " WHERE rp.status = 'BLOCKED' AND r.updated_ms >= ?",
        (since_ms,),
    ).fetchone()
    return int(row[0])


def requeue(conn: sqlite3.Connection, run_id: str, steps: Iterable[tuple[int, str]]) -> int:
    """Put (page id, step) rows back in the queue with their attempts reset (the close Gate's re-queue, T12).
    Returns rows changed."""
    cur = conn.executemany(
        f"UPDATE run_pages SET status = 'QUEUED', attempts = 0, abandonments = 0, {_CLEAR_LEASE}"
        " WHERE run_id = ? AND page_id = ? AND step = ?",
        [(run_id, p, s) for p, s in steps],
    )
    return cur.rowcount


def limiting_lease(
    conn: sqlite3.Connection, run_id: str, now: int, limit: int, *, one_per_run: bool = False
) -> RunPage | None:
    """The live Lease to wait for when a claim would exceed either limit."""
    busy = live_leases(conn, now)
    own = next((p for p in busy if p.run_id == run_id), None)
    if len(busy) >= limit:
        return own or busy[0]
    return own if one_per_run else None
