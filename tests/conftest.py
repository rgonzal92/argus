import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from argus.store import db

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "store.db")
    yield c
    c.close()
