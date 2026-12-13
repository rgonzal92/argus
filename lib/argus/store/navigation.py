"""Locator cache and navigation macros."""

import sqlite3
from collections.abc import Collection

import msgspec

from argus.core.models import Locator, MacroStep, NavMacro, encode_json
from argus.store.db import now_ms
from argus.store.research import live

_decode_steps = msgspec.json.Decoder(tuple[MacroStep, ...]).decode
_ANCHORS = ("frame_chain", "test_id", "aria_role", "aria_name", "stable_selector", "component_ref")


SPEC_MACRO = "spec:"  # the name prefix of a navigation macro read from the tests repo (codemap.pwtest)


def save_locator(
    conn: sqlite3.Connection, loc: Locator, build: str | None, *, ts_ms: int | None = None, run_id: str | None = None
) -> None:
    """Insert, or replace the anchors of, a locator confirmed on this build."""
    conn.execute(
        f"INSERT INTO locator_cache(page_id, intent, {', '.join(_ANCHORS)}, confirmed_build, confirmed_ms,scope)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(page_id, intent) DO UPDATE SET "
        + ", ".join(f"{a} = excluded.{a}" for a in _ANCHORS)
        + ", confirmed_build = excluded.confirmed_build, confirmed_ms = excluded.confirmed_ms,scope=excluded.scope",
        (loc.page_id, loc.intent, *(getattr(loc, a) for a in _ANCHORS), build, ts_ms or now_ms(), live(conn, run_id)),
    )


def seed_locator(conn: sqlite3.Connection, loc: Locator) -> None:
    """A locator read from the tests repo, not yet confirmed on any build; a row already there is kept."""
    conn.execute(
        f"INSERT OR IGNORE INTO locator_cache(page_id, intent, {', '.join(_ANCHORS)}) VALUES (?,?,?,?,?,?,?,?)",
        (loc.page_id, loc.intent, *(getattr(loc, a) for a in _ANCHORS)),
    )


def get_locator(conn: sqlite3.Connection, page_id: int, intent: str, run_id: str | None = None) -> Locator | None:
    row = conn.execute(
        f"SELECT {', '.join(_ANCHORS)} FROM locator_cache WHERE page_id = ? AND intent = ? "
        "AND (? IS NULL OR scope=? OR confirmed_ms IS NULL)",
        (page_id, intent, run_id, live(conn, run_id)),
    ).fetchone()
    return Locator(page_id=page_id, intent=intent, **dict(row)) if row else None


def locators_for_page(conn: sqlite3.Connection, page_id: int, run_id: str | None = None) -> list[Locator]:
    """Every cached locator of the page, by intent."""
    rows = conn.execute(
        f"SELECT intent, {', '.join(_ANCHORS)} FROM locator_cache WHERE page_id = ? "
        "AND (? IS NULL OR scope=? OR confirmed_ms IS NULL) ORDER BY intent",
        (page_id, run_id, live(conn, run_id)),
    )
    return [Locator(page_id=page_id, **dict(r)) for r in rows]


def key_locators(conn: sqlite3.Connection, page_ids: Collection[int], *, limit: int = 50) -> list[tuple[Locator, bool]]:
    """The pages' confirmed locators with their a11y_regressed flag: the regressed ones first, then the most used.
    One only seeded from the tests repo is left out until argus has confirmed it."""
    rows = conn.execute(
        f"SELECT page_id, intent, {', '.join(_ANCHORS)}, a11y_regressed FROM locator_cache"
        " WHERE page_id IN (SELECT value FROM json_each(?)) AND confirmed_ms IS NOT NULL"
        " ORDER BY a11y_regressed DESC, hit_count DESC, intent, page_id LIMIT ?",
        (msgspec.json.encode(list(page_ids)).decode(), limit),
    )
    cols = ("page_id", "intent", *_ANCHORS)
    return [(Locator(**{c: r[c] for c in cols}), bool(r["a11y_regressed"])) for r in rows]


def has_navigation(conn: sqlite3.Connection, page_id: int) -> bool:
    """True when the page has a confirmed locator or a macro: something an explorer would not have to rediscover.
    A locator or a macro seeded from the tests repo does not count until argus has confirmed or replayed it."""
    row = conn.execute(
        "SELECT EXISTS(SELECT 1 FROM locator_cache WHERE page_id = :p AND confirmed_ms IS NOT NULL)"
        " OR EXISTS(SELECT 1 FROM nav_macros WHERE target_page_id = :p"
        " AND (substr(name, 1, length(:spec)) != :spec OR verified_build IS NOT NULL))",
        {"p": page_id, "spec": SPEC_MACRO},
    ).fetchone()
    return bool(row[0])


def record_usage(conn: sqlite3.Connection, run_id: str | None, page_id: int, *, healed: bool) -> None:
    if run_id:
        conn.execute(
            "INSERT INTO run_locator_counts VALUES(?,?,?,?) ON CONFLICT(run_id,page_id) "
            "DO UPDATE SET hits=hits+excluded.hits,heals=heals+excluded.heals",
            (run_id, page_id, int(not healed), int(healed)),
        )


def record_hit(conn: sqlite3.Connection, page_id: int, intent: str) -> None:
    conn.execute(
        "UPDATE locator_cache SET hit_count = hit_count + 1 WHERE page_id = ? AND intent = ?", (page_id, intent)
    )


def record_heal(
    conn: sqlite3.Connection, healed: Locator, build: str | None, *, a11y_regressed: bool, run_id: str | None = None
) -> None:
    """Store the anchors that matched after a miss; a lost role-and-name anchor marks an accessibility regression."""
    save_locator(conn, healed, build, run_id=run_id)
    conn.execute(
        "UPDATE locator_cache SET heal_count = heal_count + 1, a11y_regressed = max(a11y_regressed, ?)"
        " WHERE page_id = ? AND intent = ?",
        (int(a11y_regressed), healed.page_id, healed.intent),
    )


def save_macro(conn: sqlite3.Connection, macro: NavMacro, *, source_run: str | None = None) -> int:
    """A new macro starts unverified (no verified_build) until a pre-pass replays it cleanly."""
    cur = conn.execute(
        "INSERT INTO nav_macros(name, target_page_id, steps, writes, source_run,"
        " created_ms, assert_text,scope) VALUES (?,?,?,?,?,?,?,?)"
        " ON CONFLICT(name) DO UPDATE SET target_page_id = excluded.target_page_id, steps = excluded.steps,"
        " writes = excluded.writes, verified_build = NULL, source_run ="
        " excluded.source_run, scope=excluded.scope, assert_text=excluded.assert_text RETURNING macro_id",
        (
            macro.name,
            macro.target_page_id,
            encode_json(macro.steps).decode(),
            int(macro.writes),
            source_run,
            now_ms(),
            macro.assert_text,
            live(conn, source_run),
        ),
    )
    return int(cur.fetchone()[0])


def macro_for_page(
    conn: sqlite3.Connection,
    page_id: int,
    *,
    verified_only: bool = False,
    submission: bool = False,
    run_id: str | None = None,
) -> NavMacro | None:
    """The page's most reliable macro: verified first, then fewest failures, then most successes."""
    row = conn.execute(
        "SELECT name, steps, writes FROM nav_macros WHERE target_page_id = ?"
        " AND (? IS NULL OR scope=? OR name LIKE 'spec:%')"
        " AND (? = 0 OR verified_build IS NOT NULL)"
        " AND (? = 0 OR (writes=1 AND EXISTS (SELECT 1 FROM json_each(steps) WHERE value->>'$.op'='click')))"
        " ORDER BY verified_build IS NULL, fail_count, ok_count DESC LIMIT 1",
        (page_id, run_id, live(conn, run_id), int(verified_only), int(submission)),
    ).fetchone()
    if not row:
        return None
    return NavMacro(name=row[0], target_page_id=page_id, steps=_decode_steps(row[1]), writes=bool(row[2]))


def macro_by_name(conn: sqlite3.Connection, name: str, run_id: str | None = None) -> NavMacro | None:
    row = conn.execute(
        "SELECT target_page_id, steps, writes,assert_text FROM nav_macros WHERE name = ? "
        "AND (? IS NULL OR scope=? OR name LIKE 'spec:%')",
        (name, run_id, live(conn, run_id)),
    ).fetchone()
    if not row:
        return None
    return NavMacro(
        name=name, target_page_id=row[0], steps=_decode_steps(row[1]), writes=bool(row[2]), assert_text=row[3]
    )


def cached_page_ids(conn: sqlite3.Connection) -> list[int]:
    """Pages with at least one cached locator."""
    return [int(r[0]) for r in conn.execute("SELECT DISTINCT page_id FROM locator_cache ORDER BY page_id")]


def macro_names(conn: sqlite3.Connection, *, source_run: str, prefix: str | None = None) -> list[str]:
    """Names of the macros a Run recorded, and of those whose name starts with `prefix`, oldest first."""
    rows = conn.execute(
        "SELECT name FROM nav_macros WHERE source_run = ? OR substr(name, 1, length(?)) = ? ORDER BY macro_id",
        (source_run, prefix, prefix),
    )
    return [str(r[0]) for r in rows]


def record_replay(conn: sqlite3.Connection, name: str, ok: bool, build: str | None) -> None:
    if ok:
        conn.execute(
            "UPDATE nav_macros SET ok_count = ok_count + 1, verified_build = coalesce(?, verified_build)"
            " WHERE name = ?",
            (build, name),
        )
    else:
        conn.execute("UPDATE nav_macros SET fail_count = fail_count + 1, verified_build = NULL WHERE name = ?", (name,))
