"""Route values learned from the app (store/route_values): never invented, and [app.route_params] always wins."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from argus.core.models import sample_path
from argus.store import db, route_values
from argus.store.pages import ensure_page

APP = "https://app.staging.example.com"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "argus.db")
    with db.write(c):
        for route in ("/", "/members", "/members/:memberId", "/orgs/:org/items/:itemId", "/catalog"):
            ensure_page(c, route)
    yield c
    c.close()


def _learn(conn: sqlite3.Connection, urls: list[str], source: str = "visited") -> int:
    with db.write(conn):
        return route_values.learn(conn, urls, source, detail="seen by admin", now=1)


def test_a_visited_url_gives_its_route_values_from_one_real_url(conn: sqlite3.Connection) -> None:
    assert _learn(conn, [f"{APP}/orgs/acme/items/7?tab=1", f"{APP}/members"]) == 1
    known = route_values.known(conn, {})
    assert sample_path("/orgs/:org/items/:itemId", known) == ("/orgs/acme/items/7", ())
    assert sample_path("/members/:memberId", known) == ("/members/:memberId", ("memberId",))  # never invented


def test_a_module_url_under_a_prefix_gives_its_tail_and_its_list_is_no_value(conn: sqlite3.Connection) -> None:
    assert _learn(conn, ["https://members.staging.example.com/modules/members/members"], "link") == 0
    assert _learn(conn, ["https://members.staging.example.com/modules/members/members/3"], "link") == 1
    assert route_values.learned(conn)["/members/:memberId"][:2] == ("/members/3", "link")


def test_an_unfilled_pattern_is_no_value(conn: sqlite3.Connection) -> None:
    assert _learn(conn, [f"{APP}/members/:memberId"]) == 0


def test_a_configured_value_wins_then_visited_then_link_then_ticket(conn: sqlite3.Connection) -> None:
    _learn(conn, ["/members/3"], "ticket")
    _learn(conn, ["/members/2"], "link")
    assert route_values.learned(conn)["/members/:memberId"][:2] == ("/members/2", "link")
    _learn(conn, ["/members/1"], "visited")
    assert sample_path("/members/:memberId", route_values.known(conn, {}))[0] == "/members/1"
    assert sample_path("/members/:memberId", route_values.known(conn, {"memberId": "9"}))[0] == "/members/9"
    by_route = {"/members/:memberId": {"memberId": "8"}}
    assert sample_path("/members/:memberId", route_values.known(conn, by_route))[0] == "/members/8"
    with db.write(conn):
        route_values.forget(conn, "/members/:memberId")
    assert route_values.learned(conn) == {}


def test_a_ticket_gives_urls_on_the_app_and_paths_never_a_bare_number(conn: sqlite3.Connection) -> None:
    text = (
        f"Broken on {APP}/members/42. Also see https://prod.example.com/orgs/x/items/1 and /orgs/north/items/9)."
        " Member 77 and 3/4 of the rows."
    )
    with db.write(conn):
        assert route_values.learn_text(conn, text, APP, detail="named in PROJ-1") == 2
    got = route_values.learned(conn)
    assert got["/members/:memberId"] == ("/members/42", "ticket", "named in PROJ-1")
    assert got["/orgs/:org/items/:itemId"][0] == "/orgs/north/items/9"  # not production's


def test_the_page_above_a_route_is_the_nearest_without_a_name_part(conn: sqlite3.Connection) -> None:
    assert route_values.above(conn, "/members/:memberId") == "/members"
    assert route_values.above(conn, "/orgs/:org/items/:itemId") == "/"
    assert route_values.above(conn, "/catalog/archive") == "/catalog"


def test_a_spec_or_api_value_never_outranks_one_seen_working(conn: sqlite3.Connection) -> None:
    assert _learn(conn, ["/members/9"], "api") == 1 and _learn(conn, ["/members/8"], "spec") == 1
    assert route_values.learned(conn)["/members/:memberId"][:2] == ("/members/8", "spec")
    assert _learn(conn, ["/members/7"], "link") == 1
    assert route_values.learned(conn)["/members/:memberId"][:2] == ("/members/7", "link")


def test_unset_lists_only_name_routes_that_no_source_has_a_value_for(conn: sqlite3.Connection) -> None:
    assert route_values.unset(conn) == ["/members/:memberId", "/orgs/:org/items/:itemId"]
    assert _learn(conn, ["/members/7"], "api") == 1
    assert route_values.unset(conn) == ["/orgs/:org/items/:itemId"]


def test_many_links_keep_last_valid_value_with_one_write(conn: sqlite3.Connection) -> None:
    before = conn.total_changes
    assert _learn(conn, [f"/members/{i}" for i in range(500)] + ["/members/:memberId"]) == 500
    assert conn.total_changes == before + 1
    assert route_values.learned(conn)["/members/:memberId"][0] == "/members/499"


def test_failed_concrete_candidate_keeps_other_links(conn: sqlite3.Connection) -> None:
    from argus.store import pages

    route = "/members/:memberId"
    route_values.learn(conn, ["/members/7", "/members/8"], "link", run_id="run")
    route_values.forget(conn, route, "run", "/members/8")
    assert route_values.learned(conn, run_id="run")[route][0] == "/members/7"
    assert pages.resolve_page(conn, "/members/7#unknown") is None
    assert not route_values.on_screen(conn, route, "run", "ac", "/members/7", "frame")
