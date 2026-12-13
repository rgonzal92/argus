"""Checks safe to run before installing dependencies or changing an older store."""

import sqlite3


class Unfinished(RuntimeError):
    """Updating would strand work that still needs the previous runtime."""


def check_idle(conn: sqlite3.Connection) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    for table, condition, reason in (
        ("pending_seeds", "1", "an interrupted seed"),
        ("fixtures_ledger", "status='LIVE'", "a live fixture"),
        ("runs", "status NOT IN ('REPORTED','ABORTED')", "an open Run"),
    ):
        if table in tables and (
            row := conn.execute(f"SELECT run_id FROM {table} WHERE {condition} LIMIT 1").fetchone()
        ):
            raise Unfinished(
                f"{row[0]} has {reason}. Use the previous CLI to finish cleanup and report or abort before updating."
            )
