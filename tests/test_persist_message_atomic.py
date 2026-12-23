"""``persist_message`` writes the whole mail or nothing (#234).

A caller that carries on after a failure used to commit the half-written mail
with its next one. That mail could not be found by keyword, and fetching it again
skipped it as a duplicate.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from mailattic.ingest import import_maildir_message
from mailattic.models import (
    IngestFailure,
    MaildirSource,
    NormalizedAttachment,
    NormalizedMessage,
)
from mailattic.storage import (
    connect_database,
    initialize_database,
    persist_message,
    record_ingest_failure,
)
from tests.test_ingestion_thread_key import make_message
from tests.test_message_references import _remove_reference_table

# Every write of a new mail that joins two threads, on a database where the
# reference table still has to be installed.
_INSERT_STEPS = [
    "INSERT INTO messages",
    "INSERT INTO message_recipients",
    "INSERT INTO message_attachments",
    "INSERT INTO message_fts",
    "CREATE TABLE message_references (",
    "INSERT INTO message_references_pending",
    "CREATE TRIGGER trg_message_references_delete",
    "INSERT INTO message_references (",
    "CREATE INDEX IF NOT EXISTS idx_message_references_referenced_id",
    "DELETE FROM message_references_pending",
    "UPDATE messages SET thread_key = ? WHERE thread_key = ?",
    "UPDATE messages SET thread_key = ? WHERE id = ?",
]
_BACKFILL_STEPS = ["UPDATE message_attachments", "UPDATE ingest_failures"]


class _FailingConnection(sqlite3.Connection):
    """Raises once, right after a statement starting with ``fail_after`` ran."""

    fail_after: str | None = None
    lose_transaction = False

    def _maybe_fail(self, sql: str) -> None:
        if self.fail_after and " ".join(sql.split()).startswith(self.fail_after):
            self.fail_after = None
            if self.lose_transaction:
                self.rollback()
            raise RuntimeError("injected failure")

    def execute(self, sql: str, parameters=(), /):  # type: ignore[override]
        cursor = super().execute(sql, parameters)
        self._maybe_fail(sql)
        return cursor

    def executemany(self, sql: str, parameters, /):  # type: ignore[override]
        cursor = super().executemany(sql, parameters)
        self._maybe_fail(sql)
        return cursor


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[_FailingConnection]:
    path = initialize_database(tmp_path / "mail.db")
    connection = sqlite3.connect(path, factory=_FailingConnection)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def _state(connection: sqlite3.Connection) -> dict[str, object]:
    state: dict[str, object] = {
        table: [
            tuple(row)
            for row in connection.execute(f"SELECT rowid, * FROM {table} ORDER BY 1")
        ]
        for table in (
            "messages",
            "message_recipients",
            "message_attachments",
            "message_fts",
            "ingest_failures",
        )
    }
    state["schema"] = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master")
    }
    return state


def _ledger_entry(locator: str = "<placeholder@example.com>") -> IngestFailure:
    return IngestFailure(
        pst_source="test",
        folder_path="/Inbox",
        logical_locator=locator,
        source_input_mode="test",
        source_requested_from="test",
        error_stage="attachment-store",
        error_type="OSError",
        error_message="synthetic",
        attachment_name="plan.pdf",
        attachment_size=7,
    )


def _two_threads_without_reference_table(connection: sqlite3.Connection) -> None:
    for name in ("a", "b"):
        persist_message(connection, make_message(f"<{name}@example.com>"))
    connection.commit()
    _remove_reference_table(connection)


def _bridging_mail() -> NormalizedMessage:
    mail = make_message(
        "<bridge@example.com>", "<a@example.com>", "<b@example.com>", "kingfisher"
    )
    return replace(
        mail, attachments=(NormalizedAttachment(attachment_name="plan.pdf"),)
    )


@pytest.mark.parametrize("caller_has_transaction", [False, True])
@pytest.mark.parametrize("step", _INSERT_STEPS)
def test_a_failed_insert_leaves_nothing_and_can_be_redone(
    connection: _FailingConnection, step: str, caller_has_transaction: bool
) -> None:
    _two_threads_without_reference_table(connection)
    if caller_has_transaction:
        record_ingest_failure(connection, _ledger_entry())
    before = _state(connection)

    connection.fail_after = step
    with pytest.raises(RuntimeError, match="injected failure"):
        persist_message(connection, _bridging_mail())

    # The caller's own earlier write is part of the state and must survive; with
    # no transaction of the caller's, none may stay open and keep the write lock.
    assert _state(connection) == before
    assert connection.in_transaction is caller_has_transaction

    assert persist_message(connection, _bridging_mail()).inserted
    connection.commit()
    found = connection.execute(
        "SELECT COUNT(*) FROM message_fts WHERE message_fts MATCH 'kingfisher'"
    ).fetchone()[0]
    threads = connection.execute(
        "SELECT COUNT(DISTINCT thread_key) FROM messages"
    ).fetchone()[0]
    assert found == 1
    assert threads == 1


@pytest.mark.parametrize("caller_has_transaction", [False, True])
@pytest.mark.parametrize("step", _BACKFILL_STEPS)
def test_a_failed_attachment_backfill_leaves_nothing_and_can_be_redone(
    connection: _FailingConnection, step: str, caller_has_transaction: bool
) -> None:
    placeholder = replace(
        make_message("<placeholder@example.com>"),
        attachments=(NormalizedAttachment(attachment_name="plan.pdf"),),
    )
    healthy = replace(
        placeholder,
        attachments=(
            NormalizedAttachment(
                attachment_name="plan.pdf",
                content_hash="0" * 64,
                size_bytes=7,
                mime_type="application/pdf",
                storage_path="attachments/00/plan.pdf",
            ),
        ),
    )
    persist_message(connection, placeholder)
    record_ingest_failure(connection, _ledger_entry())
    connection.commit()
    if caller_has_transaction:
        record_ingest_failure(connection, _ledger_entry("another mail"))
    before = _state(connection)

    connection.fail_after = step
    with pytest.raises(RuntimeError, match="injected failure"):
        persist_message(connection, healthy)

    assert _state(connection) == before
    assert connection.in_transaction is caller_has_transaction
    assert persist_message(connection, healthy).recovered_attachments == 1


def test_a_stored_mail_waits_for_the_callers_commit(
    connection: _FailingConnection,
) -> None:
    """Releasing an outermost savepoint commits, so there must not be one (#18)."""
    before = _state(connection)

    assert persist_message(connection, make_message("<a@example.com>")).inserted
    connection.rollback()

    assert _state(connection) == before


def test_the_error_survives_when_sqlite_already_dropped_the_transaction(
    connection: _FailingConnection,
) -> None:
    """A full disk, for one, makes SQLite roll everything back by itself."""
    record_ingest_failure(connection, _ledger_entry())
    connection.fail_after = "INSERT INTO message_recipients"
    connection.lose_transaction = True

    with pytest.raises(RuntimeError, match="injected failure"):
        persist_message(connection, make_message("<a@example.com>"))


@pytest.mark.parametrize("table", ["message_recipients", "inline_image_messages"])
def test_import_reports_the_error_that_ended_the_transaction(
    tmp_path: Path, table: str
) -> None:
    """The savepoint is gone by then; undoing it must not replace the error (#249)."""
    folder = tmp_path / "INBOX"
    (folder / "new").mkdir(parents=True)
    mail = folder / "new" / "uid-1.eml"
    mail.write_bytes(
        b"Message-ID: <a@example.com>\r\nFrom: sender@example.com\r\n"
        b"To: buyer@example.com\r\nSubject: Placeholder\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n<p>Hello</p>\r\n"
    )
    source = MaildirSource(
        path=folder,
        account_email="operator@example.com",
        account_name="account",
        folder_name="INBOX",
        requested_from=tmp_path,
    )
    connection = connect_database(initialize_database(tmp_path / "mail.db"))
    try:
        # RAISE(ROLLBACK) ends the whole transaction, as a full disk can.
        connection.execute(
            f"CREATE TRIGGER disk_full BEFORE INSERT ON {table}"
            " BEGIN SELECT RAISE(ROLLBACK, 'database or disk is full'); END"
        )
        connection.commit()

        with pytest.raises(sqlite3.Error, match="disk is full"):
            import_maildir_message(
                connection=connection, source=source, message_path=mail
            )

        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    finally:
        connection.close()
