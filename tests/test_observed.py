"""store/observed.py: records and roles argus saw, kept for later Runs."""

import asyncio
import base64
import json
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from argus.core.config import Persona, WorkspaceSettings
from argus.integrations.auth import Auth
from argus.integrations.runtime import BrowserRuntime, PageIntel
from argus.store import db, observed


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "argus.db")
    yield c
    c.close()


def test_a_record_is_kept_once_with_its_newest_traits_and_dropped_when_long_unseen(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        observed.record(conn, [("units", "u1", '{"mode": "Auto"}'), ("units", "u2", "{}")])
        conn.execute("UPDATE observed_entities SET seen_ms = 1 WHERE remote_id = 'u2'")
        observed.record(conn, [("units", "u1", '{"mode": "Manual"}')])
    rows = conn.execute("SELECT kind, remote_id, fields FROM observed_entities").fetchall()
    assert [tuple(r) for r in rows] == [("units", "u1", '{"mode": "Manual"}')]


def test_observed_roles_only_ever_grow(conn: sqlite3.Connection) -> None:
    assert observed.roles(conn, "admin") == []
    with db.write(conn):
        observed.add_roles(conn, "admin", ["Operator", "Admin"])
        observed.add_roles(conn, "admin", ["Admin"])
    assert observed.roles(conn, "admin") == ["Admin", "Operator"] and observed.roles(conn, "readonly") == []


def test_a_lease_notes_the_roles_its_token_names_and_the_oracles_get_them_added(conn: sqlite3.Connection) -> None:
    claims = base64.urlsafe_b64encode(json.dumps({"roles": ["Operator"], "groups": ["staff"]}).encode()).decode()
    lease = SimpleNamespace(lease_id="l1", network=SimpleNamespace(bearer={"o": f"Bearer e30.{claims}.sig"}))
    asked: list[Sequence[Persona]] = []

    class Pool:
        async def lease(self, *_a: object, **_kw: object) -> object:
            return lease

        async def release(self, _lease_id: str) -> None:
            return None

    async def pool() -> Pool:
        return Pool()

    def oracles(_page_id: int, personas: Sequence[Persona]) -> dict[str, frozenset[str]]:
        asked.append(personas)
        return {}

    rt = object.__new__(BrowserRuntime)
    rt.conn, rt.pool = conn, pool  # type: ignore[method-assign, assignment]
    rt.auth = cast(Auth, SimpleNamespace(state=lambda _p: None))
    rt._intel = cast(PageIntel, SimpleNamespace(oracles=oracles))
    personas = (Persona(name="admin", roles=("Admin",)), Persona(name="readonly"))
    rt._settings = cast(
        WorkspaceSettings, SimpleNamespace(config=SimpleNamespace(auth=SimpleNamespace(personas=personas)))
    )

    async def use() -> None:
        for _ in range(2):  # the second lease finds nothing new to write
            async with rt.fresh("admin"):
                pass

    asyncio.run(use())
    assert observed.roles(conn, "admin") == ["Operator"]  # a directory group is no role
    rt._oracles(1)
    assert [(p.name, p.roles) for p in asked[0]] == [("admin", ("Admin", "Operator")), ("readonly", ())]


def test_candidates_are_the_seen_records_a_preconditions_words_point_at(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        observed.record(conn, [("units", "u1", '{"mode":"Auto"}'), ("units", "u2", '{"mode":"Manual"}')])
        observed.record(conn, [("adminAlertRules", "r1", '{"enabled":true}')])
    assert observed.candidates(conn, "a unit in Manual mode exists") == [
        'units u2 {"mode":"Manual"}',  # unit, manual, mode
        'units u1 {"mode":"Auto"}',  # unit, mode
    ]
    assert observed.candidates(conn, "two alert rules") == ['adminAlertRules r1 {"enabled":true}']
    assert observed.candidates(conn, "the page loads fast") == [] and observed.candidates(conn, "a b c") == []
