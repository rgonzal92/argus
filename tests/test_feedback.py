"""engine/feedback.py: `feedback analyze` counts what the store says went wrong since a time and turns it into a
few tuning hints; `admin clean-diag` emits allowlisted integer counts only."""

import json
import sqlite3
from pathlib import Path

import pytest

from argus.core.allowlists import CLEAN_DIAG_KEYS
from argus.core.enums import PageReason, RunMode, TokenKind
from argus.core.models import JsonValue
from argus.engine import feedback
from argus.store import db, events, run_pages, runs
from argus.store.pages import ensure_page

SINCE = 1_000_000


def _seed(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        run = runs.create(conn, mode=RunMode.EXPLORE, persona="admin", ts_ms=SINCE + 1)
        old = runs.create(conn, mode=RunMode.EXPLORE, persona="admin", ts_ms=SINCE - 1)
        pid = ensure_page(conn, "/items/:id")
        for r in (run, old):
            run_pages.add(conn, r.run_id, pid, PageReason.TARGET, 1.0)
        conn.execute("UPDATE run_pages SET status = 'BLOCKED'")

        def ev(kind: str, payload: dict[str, JsonValue], ts: int = SINCE + 5) -> None:
            events.append(conn, run.run_id, "daemon", kind, payload, page_id=pid, ts_ms=ts)

        ev("locator.healed", {"intent": "save button", "a11y_regressed": True})
        ev("locator.healed", {"intent": "save button", "a11y_regressed": False})
        ev("locator.healed", {"intent": "title", "a11y_regressed": False})
        ev("locator.healed", {"intent": "old one", "a11y_regressed": True}, ts=SINCE - 5)  # before the window
        ev("macro.replayed", {"name": "open item", "ok": False})
        ev("macro.replayed", {"name": "open item", "ok": False})
        ev("macro.replayed", {"name": "open item", "ok": True})
        ev("lease.expired", {"lease_id": "l1"})
        ev("net.blocked", {"rule": "deny", "method": "POST", "url": "http://localhost:3000/api/pay"})
        ev("net.blocked", {"rule": "deny", "method": "POST", "url": "http://localhost:3000/api/pay"})
        for kind, n in ((TokenKind.BRIEF, 600), (TokenKind.BROWSER_OUTPUT, 1400), (TokenKind.PREPASS_SAVED, 3000)):
            events.record_tokens(conn, kind, n, run_id=run.run_id, ts_ms=SINCE + 5)
        events.record_tokens(conn, TokenKind.BRIEF, 99_999, run_id=old.run_id, ts_ms=SINCE - 5)


def test_analyze_counts_only_the_window(conn: sqlite3.Connection) -> None:
    _seed(conn)
    r = feedback.analyze(conn, SINCE)
    assert (r.heals, r.a11y_regressions, r.lease_expiries, r.blocked_pages) == (3, 1, 1, 1)
    assert r.heals_by_intent == {"save button": 2, "title": 1}
    assert r.macro_failures == {"open item": 2}
    assert r.net_blocked == {"deny": 2}
    assert r.tokens == {"brief": 600, "browser_output": 1400, "prepass_saved": 3000}


def test_render_is_a_few_short_hints(conn: sqlite3.Connection) -> None:
    _seed(conn)
    text = feedback.render(feedback.analyze(conn, SINCE))
    lines = text.splitlines()
    assert 1 < len(lines) <= 8 and all(len(line) <= 160 for line in lines)
    assert "3 locator heals" in text and "save button" in text and "1 lost role" in text
    assert "open item" in text and "failed 2" in text
    assert "1 lease expired" in text and "1 page BLOCKED" in text and "deny" in text
    assert "2,000 spent" in text and "3,000" in text and "60%" in text


def test_render_with_nothing_to_tune(conn: sqlite3.Connection) -> None:
    assert feedback.render(feedback.analyze(conn, 0)) == "Nothing to tune: no heals, failures, expiries or blocks."


# ---------------------------------------------------------------- clean-diag


def _repo(tmp_path: Path, name: str, deps: dict[str, dict[str, str]]) -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "package.json").write_text(json.dumps(deps))
    return root


def test_clean_diag_is_allowlisted_ints_only(conn: sqlite3.Connection, tmp_path: Path) -> None:
    web = _repo(
        tmp_path,
        "web-secret-name",
        {"dependencies": {"yup": "1", "react-hook-form": "7", "zustand": "^4", "@reduxjs/toolkit": "^2"}},
    )
    (web / "packages" / "api").mkdir(parents=True)
    (web / "packages" / "api" / "package.json").write_text(json.dumps({"devDependencies": {"openapi-fetch": "1"}}))
    (web / "node_modules" / "zod").mkdir(parents=True)  # an installed package is not a dependency
    (web / "node_modules" / "zod" / "package.json").write_text(json.dumps({"dependencies": {"zod": "3"}}))
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "package.json").write_text("{not json")
    counts = {"rule.route-jsx.matches": 5, "rule.import.missed": 2, "guard.denials": 1, "unlisted.key": 9}
    out = feedback.clean_diag(conn, counts, [web, tmp_path / "broken", tmp_path / "missing"])
    assert set(out) <= CLEAN_DIAG_KEYS and "unlisted.key" not in out
    assert all(type(v) is int for v in out.values())  # no strings, no bools
    assert (out["rule.route-jsx.matches"], out["rule.import.missed"], out["guard.denials"]) == (5, 2, 1)
    packages = {k: v for k, v in out.items() if k.startswith("package.")}
    assert packages == {
        "package.yup": 1,
        "package.react-hook-form": 1,
        "package.zustand": 1,
        "package.redux": 1,
        "package.zod": 0,
        "package.openapi": 1,
    }
    assert out["map.files"] == out["map.nodes"] == out["map.edges"] == out["map.unresolved_edges"] == 0
    dumped = json.dumps(out)
    assert "web-secret-name" not in dumped and str(tmp_path) not in dumped and "toolkit" not in dumped


@pytest.mark.parametrize("bad", ["5", 5.0, True, None])
def test_clean_diag_rejects_a_value_that_is_not_an_int(conn: sqlite3.Connection, bad: object) -> None:
    with pytest.raises(TypeError):
        feedback.clean_diag(conn, {"rule.route-jsx.matches": bad}, [])  # type: ignore[dict-item]


def test_clean_diag_drops_unknown_keys_whatever_their_value(conn: sqlite3.Connection) -> None:
    out = feedback.clean_diag(conn, {"note": "free text", "rule.nope.matches": 3}, [])  # type: ignore[dict-item]
    assert "note" not in out and "rule.nope.matches" not in out
    with pytest.raises(ValueError):
        feedback.clean_diag(conn, {"guard.denials": -1}, [])
