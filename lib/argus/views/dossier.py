"""`map dossier`: one page's dossier (what an explorer should know before it looks), and the app dossier, the dark
features of every page as APP_DOSSIER.md. Read-only; the caller writes the file. Page-derived text is fenced."""

import sqlite3

from argus.codemap import impact
from argus.core.sanitize import for_model
from argus.store import bugs, decisions, navigation, pages, signals

DOSSIER_TOKENS = 2_000
MAX_DEPS = 40
MAX_LOCATORS = 20  # last and capped: a page with many cached locators must not push its bugs out of the cap


def _section(title: str, rows: list[str], cap: int = 200) -> list[str]:
    more = [f"... {len(rows) - cap} more"] if len(rows) > cap else []
    return [f"{title} ({len(rows)}):", *(f"  {r}" for r in rows[:cap] + more)]


def _anchors(*parts: tuple[str, str | None]) -> str:
    return " ".join(f"{k}={v!r}" for k, v in parts if v)


def page_dossier(conn: sqlite3.Connection, page_id: int) -> str:
    """Bugs, signals, decisions, constraints, dark features, dependencies and locators of one page."""
    risk = next((p[3] for p in pages.listing(conn) if p[0] == page_id), 0.0)
    locators = [
        f"{loc.intent}: "
        + _anchors(
            ("test_id", loc.test_id), ("role", loc.aria_role), ("name", loc.aria_name), ("css", loc.stable_selector)
        )
        for loc in navigation.locators_for_page(conn, page_id)
    ]
    found = [f"{b.bug_id} {b.status} {b.severity}: {b.title}" for b in bugs.for_pages(conn, [page_id])]
    sigs = [f"{s.kind} {s.sig_key} (seen in {s.seen_runs} runs)" for s in signals.active(conn, page_id)]
    ruled = [f"{d.question} -> {d.answer}" for d in decisions.answered_for(conn, page_id=page_id)]
    deps = [f"{kind} {name}  {repo}:{rel}" for _, repo, rel, kind, name in impact.dependencies(conn, page_id)]
    rules = [f"{c.node}.{c.field} {c.rule} {c.value}" for c in impact.constraints(conn, page_id)]
    dark = [f"{kind}: {', '.join(names)}" for kind, names in impact.dark_features(conn, page_id).items()]
    body = [
        *_section("bugs", found),
        *_section("signals", sigs),
        *_section("decisions", ruled),
        *_section("constraints", rules),
        *_section("front end and back end disagree", impact.drift(conn, page_id)),
        *_section("dark features", dark),
        *_section("depends on", deps, MAX_DEPS),
        *_section("locators", locators, MAX_LOCATORS),
    ]
    head = f"dossier of {pages.route(conn, page_id)} (page {page_id}, risk {risk:.3f})"
    return head + "\n" + for_model("\n".join(body), DOSSIER_TOKENS)


def app_dossier(conn: sqlite3.Connection) -> tuple[str, str]:
    """(APP_DOSSIER.md text, one-line summary): the dark features of every page, riskiest first."""
    listing = sorted(pages.listing(conn), key=lambda p: (-p[3], p[1]))
    lines = ["# App dossier", ""]
    dark_pages = 0
    for page_id, route, title, risk in listing:
        dark = impact.dark_features(conn, page_id)
        if not dark:
            continue
        dark_pages += 1
        lines += [f"## {route}" + (f" ({title})" if title else ""), "", f"risk {risk:.3f}", ""]
        lines += [f"- {kind}: {', '.join(names)}" for kind, names in dark.items()] + [""]
    summary = f"{len(listing)} pages, {dark_pages} with dark features"
    lines[2:2] = [summary, ""]
    return "\n".join(lines), summary
