"""Query plans of the SQL a call really executes.

Plans instead of timings: a scan is a property of the statement and the schema,
so a small database shows it and a busy machine cannot blur it.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from mailattic.storage import connect_database

# ``m`` is the alias close_self_healed_failures gives messages.
SCANS_MESSAGES = re.compile(r"\bSCAN (TABLE )?(messages|m)\b")


def plan_of_executed_sql(
    db_path: Path, lookup: Callable[[sqlite3.Connection], object]
) -> list[str]:
    """Run *lookup*, then explain every statement SQLite reports it executed.

    This helper does not commit; a *lookup* that commits keeps its own writes.
    """
    connection = connect_database(db_path, create=False)
    try:
        executed: list[str] = []
        connection.set_trace_callback(executed.append)
        try:
            lookup(connection)
        finally:
            connection.set_trace_callback(None)
        # The trace reports parameters expanded to literals, so each statement
        # can be explained as is; an unexpanded one would raise here. What FTS5
        # runs internally arrives as a comment and has no plan of its own.
        return [
            row["detail"]
            for sql in executed
            if not sql.startswith("--")
            for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}")
        ]
    finally:
        connection.close()
