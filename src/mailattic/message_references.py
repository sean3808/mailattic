"""message_references -- which Message-IDs each stored mail refers to (#224).

Thread assignment asks "which mails refer to this id?" for every new mail. This
table answers it from an index instead of a scan over ``messages``.

The rows are derived from ``messages.in_reply_to`` / ``references_header``. A
mail missing from the table would land new mail in the wrong thread without any
error, so the database keeps its own list of mails still to be registered:

- Triggers put a mail on ``message_references_pending`` when it is inserted or
  its reference headers change. They are stored in the database file and use
  plain SQL only, so they also fire for a writer that knows nothing about this
  table, such as an older installed ``bes``.
- Installing the table puts every stored mail on the list.
- :func:`register_pending_references` empties the list. Thread assignment calls
  it before each lookup, for the new mail and any older one alike.

Not part of ``SCHEMA_SQL``: that runs through ``executescript``, which commits
statement by statement, while a sent mail can be the first write after an
upgrade and must commit together with its references.
"""

from __future__ import annotations

import sqlite3

from .thread_key import referenced_message_ids

# The triggers are created last, after the pending list is filled, so an
# installation that stopped half-way still lacks one and is redone from the start.
_TABLES = {
    "message_references": """
        CREATE TABLE message_references (
            message_id INTEGER NOT NULL,
            referenced_id TEXT NOT NULL,
            PRIMARY KEY (message_id, referenced_id)
        ) WITHOUT ROWID
    """,
    "message_references_pending": """
        CREATE TABLE message_references_pending (message_id INTEGER PRIMARY KEY)
    """,
}
_TRIGGERS = {
    "trg_message_references_insert": """
        CREATE TRIGGER trg_message_references_insert AFTER INSERT ON messages
        BEGIN
            INSERT OR IGNORE INTO message_references_pending VALUES (NEW.id);
        END
    """,
    "trg_message_references_update": """
        CREATE TRIGGER trg_message_references_update
        AFTER UPDATE OF in_reply_to, references_header ON messages
        BEGIN
            INSERT OR IGNORE INTO message_references_pending VALUES (NEW.id);
        END
    """,
    "trg_message_references_delete": """
        CREATE TRIGGER trg_message_references_delete AFTER DELETE ON messages
        BEGIN
            DELETE FROM message_references WHERE message_id = OLD.id;
            DELETE FROM message_references_pending WHERE message_id = OLD.id;
        END
    """,
}


def register_pending_references(connection: sqlite3.Connection) -> None:
    """Make ``message_references`` complete, inside the caller's transaction.

    Never commits. The pending list is emptied last, so a failure at any point
    leaves the unregistered mails on it even if the caller does not roll back.
    """
    if not _is_installed(connection):
        _install(connection)

    # A mail on the list may still have rows: its headers changed, or its id
    # belonged to another mail (INSERT OR REPLACE skips the delete trigger).
    connection.execute(
        "DELETE FROM message_references WHERE message_id IN"
        " (SELECT message_id FROM message_references_pending)"
    )
    # CROSS JOIN fixes the join order: from the short list into messages.
    pending = connection.execute(
        "SELECT messages.id, messages.in_reply_to, messages.references_header"
        " FROM message_references_pending AS pending"
        " CROSS JOIN messages ON messages.id = pending.message_id"
    )
    connection.executemany(
        "INSERT INTO message_references (message_id, referenced_id) VALUES (?, ?)",
        (
            (db_id, referenced_id)
            for db_id, in_reply_to, references_header in pending
            for referenced_id in referenced_message_ids(in_reply_to, references_header)
        ),
    )
    # After the rows, not with the table: on the first run one sorted build costs
    # about half of several hundred thousand scattered inserts.
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_message_references_referenced_id"
        " ON message_references(referenced_id)"
    )
    connection.execute("DELETE FROM message_references_pending")


def _is_installed(connection: sqlite3.Connection) -> bool:
    names = [*_TABLES, *_TRIGGERS]
    placeholders = ", ".join("?" for _ in names)
    found = connection.execute(
        f"SELECT COUNT(*) FROM sqlite_master WHERE name IN ({placeholders})", names
    ).fetchone()[0]
    return found == len(names)


def _install(connection: sqlite3.Connection) -> None:
    for name in _TRIGGERS:
        connection.execute(f"DROP TRIGGER IF EXISTS {name}")
    connection.execute("DROP TABLE IF EXISTS message_references")
    connection.execute("DROP TABLE IF EXISTS message_references_pending")
    for ddl in _TABLES.values():
        connection.execute(ddl)
    connection.execute("INSERT INTO message_references_pending SELECT id FROM messages")
    for ddl in _TRIGGERS.values():
        connection.execute(ddl)
