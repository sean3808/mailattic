"""The lookups by (pst_source, logical_locator) must not scan ``messages`` (#223).

Query plans instead of timings: a scan is a property of the statement and the
schema, so a small database shows it and a busy machine cannot blur it.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from mailattic.storage import (
    close_self_healed_failures,
    connect_database,
    initialize_database,
    stored_dedup_keys_at_locator,
)

INDEX = "idx_messages_source_locator"
SOURCE = "imap:user@example.com:INBOX"
LOCATOR = "INBOX/new/uid-1.eml"

# ``m`` is the alias close_self_healed_failures gives messages.
_SCANS_MESSAGES = re.compile(r"\bSCAN (TABLE )?(messages|m)\b")

LOOKUPS = [
    pytest.param(
        lambda connection: stored_dedup_keys_at_locator(connection, SOURCE, LOCATOR),
        id="stored_dedup_keys_at_locator",
    ),
    pytest.param(close_self_healed_failures, id="close_self_healed_failures"),
]


def _index_columns(db_path: Path) -> list[str]:
    connection = connect_database(db_path, create=False)
    try:
        rows = connection.execute(f"PRAGMA index_info({INDEX})").fetchall()
        return [row["name"] for row in rows]
    finally:
        connection.close()


def _drop_index(db_path: Path) -> None:
    """Turn *db_path* into a database from before the index existed."""
    connection = connect_database(db_path, create=False)
    try:
        connection.execute(f"DROP INDEX {INDEX}")
        connection.commit()
    finally:
        connection.close()
    assert _index_columns(db_path) == []


def _plan_of_executed_sql(
    db_path: Path, lookup: Callable[[sqlite3.Connection], object]
) -> list[str]:
    """Run *lookup*, then explain every statement SQLite reports it executed."""
    connection = connect_database(db_path, create=False)
    try:
        executed: list[str] = []
        connection.set_trace_callback(executed.append)
        try:
            lookup(connection)
        finally:
            connection.set_trace_callback(None)
        # The trace reports parameters expanded to literals, so each statement
        # can be explained as is; an unexpanded one would raise here.
        return [
            row["detail"]
            for sql in executed
            for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}")
        ]
    finally:
        connection.close()


@pytest.mark.parametrize("lookup", LOOKUPS)
def test_lookup_by_location_searches_the_index(
    tmp_path: Path, lookup: Callable[[sqlite3.Connection], object]
) -> None:
    db_path = initialize_database(tmp_path / "mail.db")

    plan = _plan_of_executed_sql(db_path, lookup)

    # Requiring the index by name also fails an empty capture and an automatic
    # index, which SQLite would build by scanning the table.
    assert any(INDEX in step for step in plan), plan
    assert not any(_SCANS_MESSAGES.search(step) for step in plan), plan


@pytest.mark.parametrize("lookup", LOOKUPS)
def test_plan_check_reports_the_scan_when_the_index_is_missing(
    tmp_path: Path, lookup: Callable[[sqlite3.Connection], object]
) -> None:
    """Control for the test above: its scan pattern recognises the real defect."""
    db_path = initialize_database(tmp_path / "mail.db")
    _drop_index(db_path)

    plan = _plan_of_executed_sql(db_path, lookup)

    assert any(_SCANS_MESSAGES.search(step) for step in plan), plan


def test_new_database_has_the_index_and_reinitialising_keeps_it(
    tmp_path: Path,
) -> None:
    db_path = initialize_database(tmp_path / "mail.db")
    assert _index_columns(db_path) == ["pst_source", "logical_locator"]

    initialize_database(db_path)

    assert _index_columns(db_path) == ["pst_source", "logical_locator"]


def test_existing_database_without_the_index_gains_it_on_initialisation(
    tmp_path: Path,
) -> None:
    db_path = initialize_database(tmp_path / "mail.db")
    _drop_index(db_path)
    connection = connect_database(db_path, create=False)
    try:
        # Two mails at one location (a legacy reused UID) must stay storable.
        connection.executemany(
            "INSERT INTO messages (pst_source, folder_path, logical_locator, dedup_key)"
            " VALUES (?, 'INBOX', ?, ?)",
            [(SOURCE, LOCATOR, "first"), (SOURCE, LOCATOR, "second")],
        )
        connection.commit()
    finally:
        connection.close()

    initialize_database(db_path)
    initialize_database(db_path)

    assert _index_columns(db_path) == ["pst_source", "logical_locator"]
    connection = connect_database(db_path, create=False)
    try:
        assert stored_dedup_keys_at_locator(connection, SOURCE, LOCATOR) == [
            "first",
            "second",
        ]
    finally:
        connection.close()
