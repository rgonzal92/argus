"""A Build change (GLOSSARY, spec 6.7) occurs when the current Build differs from the Run's.
`seen` compares the Build from the app or the Workspace with the Run's recorded Build.

During the pre-pass the Run starts over on the new Build: every pre-pass result is discarded and what the old
Build decided is owed again, in one write. Without --review the first change of a Run does so with nobody asked.
A second one, or any with --review, waits at the plan Gate on an Ambiguity of the Run that names both Builds.
Answering it is a human's call: a yes lets the Gate pass (fsm.answer advances), and the next `seen` with that
Build is what starts over. Anything else is a refusal, and the Run is aborted instead.

After the pre-pass the Run goes on and nobody is asked: the change is logged, and a drift obligation left
UNVERIFIED keeps the Run from ending PASSED on results from two Builds, until a pre-pass that starts over on one
Build takes it back."""

import sqlite3
from collections.abc import Callable

from argus.core.enums import RunMode, RunStatus
from argus.core.models import Decision, EnvReport, RunRecord
from argus.engine import decisions, fsm, obligations
from argus.engine.ports import BUILD_CHANGED as CHANGED
from argus.store import db, events, research, run_pages, runs

__all__ = ["CHANGED", "question", "recheck", "seen"]


def question(run_id: str, old: str, new: str) -> str:
    return (
        f"The Build changed from {old} to {new} since the Run was planned. Answer `yes` to re-check every page on"
        f" {new} and reopen what the old Build decided, or run `argus run close --abort {run_id} <reason>`."
    )


def _decision(conn: sqlite3.Connection, run: RunRecord, new: str, after: int) -> Decision | None:
    """The latest Decision on a change to `new` since the Run last switched Builds (the event `after`), if any."""
    for p in reversed(decisions.pauses(conn, run, after_seq=after)):
        if p["pause"] == "build" and p.get("build") == new:
            return decisions.pause_decision(conn, p)
    return None


def recheck(conn: sqlite3.Connection, run: RunRecord, manual: EnvReport | None) -> bool:
    """Compare the Workspace snapshot in the same write that would advance the Run.
    A changed Pre-pass must stop here even if seen() restarted it without a pause."""
    if manual is None and not (run.build or "").startswith("manual: "):
        return True
    build = manual.build if manual else None
    missing = manual.build_error if manual else "The [env.manual_builds] table is missing."
    if run.status is RunStatus.PREPASS_RUNNING:
        if not build:
            if run.mode is RunMode.EXPLORE:
                return True
            research.set_block(conn, run.run_id, build=missing)
            return False
        if build == run.build:
            return True
    seen(conn, run.run_id, build, db.now_ms(), missing=missing)
    return run.status is not RunStatus.PREPASS_RUNNING


def seen(conn: sqlite3.Connection, run_id: str, build: str | None, now: int, *, missing: str = "") -> bool:
    """Compare a Build in the caller's write. Only manual tracking supplies a reason for a missing Build. True
    when the caller may go on; False when the Run now waits at the plan Gate for a human. FsmError when a human
    refused this Build: only an abort is left."""
    run = fsm.require(conn, run_id)
    new = build if build and run.build and build != run.build else None
    if run.status is not RunStatus.PREPASS_RUNNING:
        if run.status in fsm.BEFORE_CLOSED and (build or missing) and run.build:
            changes = events.of_type(conn, CHANGED, run_id=run_id)
            last = changes[-1].payload["to"] if changes else run.build
            if build != last:
                events.append(conn, run_id, "env", CHANGED, {"from": last, "to": build, "continued": False}, ts_ms=now)
                if new or missing:
                    obligations.builds_mixed(conn, run_id, run.build, new, missing)
        return True
    if new:
        went_on = [e.seq for e in events.of_type(conn, CHANGED, run_id=run_id) if e.payload.get("continued")]
        # without --review the first Build change of a Run starts the pre-pass over by itself; a second one waits
        asked = _decision(conn, run, new, max(went_on, default=0)) if run.review or went_on else None
        if (run.review or went_on) and not (asked and asked.answer):
            fsm.pause(conn, run_id, "build", question(run_id, str(run.build), new), new, now)
            return False
        if asked and not decisions.affirmative(asked.answer or ""):
            raise fsm.FsmError(f"{run_id}: continuing on build {new} was refused; abort the Run instead")
        run_pages.reset_prepass(conn, run_id)
        obligations.build_changed(conn, run_id, now=now)
        events.append(conn, run_id, fsm.PREPASS, CHANGED, {"from": run.build, "to": new, "continued": True}, ts_ms=now)
    if build:
        runs.set_fields(conn, run_id, {"build": build}, ts_ms=now)
    return True


def check_at_close(
    conn: sqlite3.Connection, run: RunRecord, fetch_env: Callable[[], EnvReport | None], *, now: int | None = None
) -> str:
    if not run.build or run.build.startswith("manual: ") or run.status is RunStatus.PREPASS_RUNNING:
        return ""
    report = fetch_env()
    if report is None:
        return ""
    if not report.build:
        return f"\nBuild not re-checked at close: {report.warning or report.detail}"
    with db.write(conn):
        seen(conn, run.run_id, report.build, now if now is not None else db.now_ms())
    return ""
