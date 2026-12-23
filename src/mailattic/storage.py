from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .cjk_segmentation import segment_cjk
from .config import path_for
from .identity import register_sender_functions
from .models import IngestFailure, InlineImageRecord, NormalizedMessage
from .schema import SCHEMA_SQL

ENV_VAR_DB = "MAILATTIC_DB"

# Fixed key for the single-row sync_state table (design.md: "Persist one row
# of sync state, not a run history table" -- the row is keyed by a fixed
# constant rather than by account or folder).
SYNC_STATE_KEY = "native_sync"


def _recipient_domain_match(recipient_text: str | None, domain: str | None) -> int:
    """Boundary-aware recipient-domain match, registered as a SQL function.

    Anchors at the domain boundary ("not followed by another domain-label
    character") rather than an unanchored substring, so ``acme.com`` matches
    ``bob@acme.com`` (including embedded mid-blob in a legacy packed
    recipient field) but not ``alice@acme.com.evil`` or
    ``alice@acme.com海灣``. See design.md > "Register a boundary-aware
    recipient_domain_match SQL function in the connection factory".
    """
    if not recipient_text or not domain:
        return 0
    normalized_domain = domain.strip().lstrip("@").strip()
    if not normalized_domain:
        return 0
    pattern = "@" + re.escape(normalized_domain) + r"(?![\w.-])"
    return 1 if re.search(pattern, recipient_text, re.IGNORECASE) else 0


@dataclass(frozen=True, slots=True)
class PersistResult:
    inserted: bool
    stored_message_id: int
    recovered_attachments: int = 0


def resolve_database_default(explicit_path: str | Path | None = None) -> Path:
    """Return the canonical database path using explicit/env/default precedence."""
    if explicit_path is not None:
        return Path(explicit_path)
    env_val = os.environ.get(ENV_VAR_DB, "")
    if env_val.strip():
        return Path(env_val)
    return path_for("database")


def connect_database(
    database_path: str | Path,
    *,
    create: bool = True,
    read_only: bool = False,
) -> sqlite3.Connection:
    path = Path(database_path).expanduser().resolve()
    if not read_only and create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        raise FileNotFoundError(f"Database file was not found: {path}")
    if read_only:
        # Percent-encode the path so URI-special chars legal in filenames
        # (e.g. '#', '?', '%') cannot break the '?mode=ro' query segment and
        # silently drop the read-only guarantee. Keep '/' and ':' (drive letter).
        uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.execute("PRAGMA query_only = ON;")
    else:
        connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON;")
    # Every recipient-domain query path (query.py, contact_history.py) routes
    # through this single factory and relies on this function existing on
    # the connection. A caller opening a raw sqlite3.connect() bypassing
    # connect_database would fail loud with "no such function:
    # recipient_domain_match" rather than silently falling back to a wrong
    # match -- see design.md > "Failure modes".
    connection.create_function(
        "recipient_domain_match", 2, _recipient_domain_match, deterministic=True
    )
    # Same contract for the sender conditions of identity.py.
    register_sender_functions(connection)
    return connection


def initialize_database(database_path: str | Path) -> Path:
    path = Path(database_path).expanduser().resolve()
    connection = connect_database(path)
    try:
        # SQLite silently falls back to the existing journal mode if WAL is
        # refused (read-only FS, incompatible storage). Verify the returned
        # mode is `wal`; surface as RuntimeError per spec contract.
        result = connection.execute("PRAGMA journal_mode=WAL;").fetchone()
        actual_mode = result[0] if result else None
        if actual_mode is None or str(actual_mode).lower() != "wal":
            raise RuntimeError(
                f"SQLite refused journal_mode=WAL on {path}; "
                f"actual mode = {actual_mode!r}"
            )
        connection.executescript(SCHEMA_SQL)
        _ensure_message_schema(connection)
        connection.commit()
    finally:
        connection.close()
    return path


def find_existing_message_id(
    connection: sqlite3.Connection,
    message: NormalizedMessage,
) -> int | None:
    """Return the stored id matching *message* by message_id or dedup_key_candidates."""
    candidates = message.dedup_key_candidates
    placeholders = ", ".join("?" for _ in candidates)
    row = connection.execute(
        f"""
        SELECT id
        FROM messages
        WHERE (? IS NOT NULL AND message_id = ?)
           OR dedup_key IN ({placeholders})
        LIMIT 1
        """,
        [message.message_id, message.message_id, *candidates],
    ).fetchone()
    return int(row[0]) if row is not None else None


def persist_message(
    connection: sqlite3.Connection,
    message: NormalizedMessage,
) -> PersistResult:
    """Store *message* whole, or raise and leave no trace of it (#234).

    Never commits: the caller decides when, and may add writes that must land in
    the same commit. Needs a connection in Python's default transaction mode, as
    :func:`connect_database` returns it.
    """
    if not connection.in_transaction:
        # No savepoint here: releasing an outermost one commits, and a sent mail
        # must commit together with its attachment failures (#18). The first
        # write opens a transaction that holds nothing but this mail.
        try:
            return _write_message(connection, message)
        except BaseException:
            connection.rollback()
            raise

    connection.execute("SAVEPOINT write_message")
    try:
        result = _write_message(connection, message)
    except BaseException:
        # On a full disk, for one, SQLite has already rolled everything back; the
        # savepoint is gone, and naming it would hide the original error.
        if connection.in_transaction:
            connection.execute("ROLLBACK TO SAVEPOINT write_message")
            connection.execute("RELEASE SAVEPOINT write_message")
        raise
    connection.execute("RELEASE SAVEPOINT write_message")
    return result


def _write_message(
    connection: sqlite3.Connection,
    message: NormalizedMessage,
) -> PersistResult:
    """Every write of :func:`persist_message`, which undoes them on failure."""
    stored_id = find_existing_message_id(connection, message)
    if stored_id is not None:
        return PersistResult(
            inserted=False,
            stored_message_id=stored_id,
            recovered_attachments=_backfill_empty_attachments(
                connection, stored_id, message
            ),
        )

    cursor = connection.execute(
        """
        INSERT INTO messages (
            subject,
            sender_name,
            sender_email,
            sent_at,
            received_at,
            body_text,
            message_id,
            in_reply_to,
            references_header,
            pst_source,
            folder_path,
            logical_locator,
            source_input_mode,
            source_requested_from,
            dedup_key,
            dedup_basis,
            recipient_search_text,
            attachment_search_text,
            raw_headers
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            message.subject,
            message.sender.display_name,
            message.sender.email,
            message.sent_at.isoformat() if message.sent_at else None,
            message.received_at.isoformat() if message.received_at else None,
            message.body_text,
            message.message_id,
            message.in_reply_to,
            message.references,
            message.pst_source,
            message.folder_path,
            message.logical_locator,
            message.source_input_mode,
            message.source_requested_from,
            message.dedup_key,
            message.dedup_basis,
            message.recipient_search_text,
            message.attachment_search_text,
            message.raw_headers,  # None → NULL; never write empty string
        ],
    )
    if cursor.lastrowid is None:
        raise RuntimeError("SQLite did not return a message row id after insert.")
    stored_message_id = int(cursor.lastrowid)

    for recipient_type, recipients in (
        ("to", message.to_recipients),
        ("cc", message.cc_recipients),
        ("bcc", message.bcc_recipients),
    ):
        for recipient in recipients:
            connection.execute(
                """
                INSERT INTO message_recipients (
                    message_id,
                    recipient_type,
                    display_name,
                    email
                ) VALUES (?, ?, ?, ?)
                """,
                [
                    stored_message_id,
                    recipient_type,
                    recipient.display_name,
                    recipient.email,
                ],
            )

    for attachment in message.attachments:
        connection.execute(
            """
            INSERT INTO message_attachments (
                message_id,
                attachment_name,
                content_hash,
                size_bytes,
                mime_type,
                storage_path
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                stored_message_id,
                attachment.attachment_name,
                attachment.content_hash,
                attachment.size_bytes,
                attachment.mime_type,
                attachment.storage_path,
            ],
        )

    # Apply CJK segmentation to FTS fields so that CJK subword queries work
    # with unicode61 tokenizer (design.md: "保持 unicode61、只切分索引內容").
    # Only subject / recipients / body_text / attachment_names are segmented;
    # sender is intentionally NOT segmented (task 2.1 contract).
    # The messages table original text is NOT modified.
    connection.execute(
        """
        INSERT INTO message_fts (
            rowid,
            message_rowid,
            subject,
            sender,
            recipients,
            body_text,
            attachment_names
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            stored_message_id,
            stored_message_id,
            segment_cjk(message.subject),
            message.sender.search_text,
            segment_cjk(message.recipient_search_text),
            segment_cjk(message.body_text),
            segment_cjk(message.attachment_search_text),
        ],
    )

    # Assign thread_key for the new message (design.md Decision 4).
    # Late-bridging: if refs span >=2 existing components, rewrites smaller
    # component(s) to canonical (min db_id).
    _assign_thread_key_for_new_message(
        connection,
        new_db_id=stored_message_id,
        message_id=message.message_id,
        in_reply_to=message.in_reply_to,
        references_header=message.references,
        thread_bridge_target=None,
    )

    return PersistResult(inserted=True, stored_message_id=stored_message_id)


def persist_inline_images(
    connection: sqlite3.Connection,
    stored_message_id: int,
    record: InlineImageRecord,
) -> None:
    """Write the inline-image record of a newly inserted message (#187).

    The caller owns the SAVEPOINT: a failure must leave no partial record.
    """
    attachment_ids = [
        row[0]
        for row in connection.execute(
            "SELECT id FROM message_attachments WHERE message_id = ? ORDER BY id",
            [stored_message_id],
        )
    ]
    connection.execute(
        "INSERT INTO inline_image_messages (message_id, is_reply, boundary_found)"
        " VALUES (?, ?, ?)",
        [stored_message_id, record.is_reply, record.boundary_found],
    )
    for ref in record.refs:
        connection.execute(
            "INSERT INTO inline_image_refs (message_id, ref_order, attachment_id,"
            " cid, in_new, preceding_text, follows_ref_order, dot_collapsed)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                stored_message_id,
                ref.ref_order,
                None
                if ref.attachment_index is None
                else attachment_ids[ref.attachment_index],
                ref.cid,
                ref.in_new,
                ref.preceding_text,
                ref.follows_ref_order,
                ref.dot_collapsed,
            ],
        )


def record_ingest_failure(
    connection: sqlite3.Connection,
    failure: IngestFailure,
) -> None:
    connection.execute(
        """
        INSERT INTO ingest_failures (
            pst_source,
            folder_path,
            logical_locator,
            source_input_mode,
            source_requested_from,
            error_stage,
            error_type,
            error_message,
            attachment_name,
            attachment_size
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            failure.pst_source,
            failure.folder_path,
            failure.logical_locator,
            failure.source_input_mode,
            failure.source_requested_from,
            failure.error_stage,
            failure.error_type,
            failure.error_message,
            failure.attachment_name,
            failure.attachment_size,
        ],
    )


def stored_dedup_keys_at_locator(
    connection: sqlite3.Connection, pst_source: str, locator: str | None
) -> list[str]:
    """Dedup keys of the stored mails recorded at (pst_source, locator).

    More than one means a legacy reused UID: ledger rows keyed by that locator
    cannot be attributed to either mail (#17).
    """
    return [
        r["dedup_key"]
        for r in connection.execute(
            "SELECT dedup_key FROM messages"
            " WHERE pst_source = ? AND logical_locator IS ?",
            [pst_source, locator],
        )
    ]


def _backfill_empty_attachments(
    connection: sqlite3.Connection,
    stored_message_id: int,
    message: NormalizedMessage,
) -> int:
    """#255: fill an existing message's empty attachment rows from a fresh extraction.

    Same-name attachments are matched POSITIONALLY: the i-th fresh attachment
    named N belongs to the i-th existing row named N (by id); if the counts
    differ nothing is filled for N. Row i is filled only when ALL hold: it is
    empty (no hash, no path), fresh attachment i was stored, and an open
    ``attachment-*`` ledger entry of the message's own source records the same
    name AND size. Ledger entries (kept, ``resolved_at`` set) resolve per
    (name, size), only once every fresh attachment of that name+size sits in a
    complete row. Complete rows, legacy placeholders without a ledger entry and
    mismatches stay byte-for-byte unchanged (#22 first-arrival).
    """
    existing = connection.execute(
        "SELECT pst_source, logical_locator FROM messages WHERE id = ?",
        [stored_message_id],
    ).fetchone()
    # #17: ledger entries are keyed by locator; when another stored mail shares
    # it (legacy reused UID) they cannot be attributed to this one -- settle none.
    if (
        len(
            stored_dedup_keys_at_locator(
                connection, existing["pst_source"], existing["logical_locator"]
            )
        )
        > 1
    ):
        return 0
    fresh_by_name: dict[str, list] = {}
    for attachment in message.attachments:
        fresh_by_name.setdefault(attachment.attachment_name, []).append(attachment)
    filled = 0
    for name, fresh in fresh_by_name.items():
        rows = connection.execute(
            "SELECT id, content_hash, storage_path FROM message_attachments"
            " WHERE message_id = ? AND attachment_name = ? ORDER BY id",
            [stored_message_id, name],
        ).fetchall()
        if len(rows) != len(fresh):
            continue
        filled_sizes: set[int] = set()
        for attachment, row in zip(fresh, rows, strict=True):
            if (
                not attachment.content_hash
                or not attachment.storage_path
                or attachment.size_bytes is None
                or row["content_hash"] is not None
                or row["storage_path"] is not None
            ):
                continue
            has_open_entry = connection.execute(
                """
                SELECT 1 FROM ingest_failures
                WHERE resolved_at IS NULL
                  AND error_stage IN ('attachment-store', 'attachment-decode')
                  AND pst_source = ? AND logical_locator IS ?
                  AND attachment_name = ? AND attachment_size = ?
                LIMIT 1
                """,
                [
                    existing["pst_source"],
                    existing["logical_locator"],
                    name,
                    attachment.size_bytes,
                ],
            ).fetchone()
            if has_open_entry is None:
                continue
            connection.execute(
                """
                UPDATE message_attachments
                SET content_hash = ?, size_bytes = ?, mime_type = ?, storage_path = ?
                WHERE id = ?
                """,
                [
                    attachment.content_hash,
                    attachment.size_bytes,
                    attachment.mime_type,
                    attachment.storage_path,
                    row["id"],
                ],
            )
            filled += 1
            filled_sizes.add(attachment.size_bytes)
        if not filled_sizes:
            continue
        complete = {
            r["id"]
            for r in connection.execute(
                "SELECT id FROM message_attachments WHERE message_id = ?"
                " AND attachment_name = ? AND content_hash IS NOT NULL",
                [stored_message_id, name],
            )
        }
        for size in filled_sizes:
            if all(
                row["id"] in complete
                for attachment, row in zip(fresh, rows, strict=True)
                if attachment.size_bytes == size
            ):
                connection.execute(
                    """
                    UPDATE ingest_failures SET resolved_at = CURRENT_TIMESTAMP
                    WHERE resolved_at IS NULL
                      AND error_stage IN ('attachment-store', 'attachment-decode')
                      AND pst_source = ? AND logical_locator IS ?
                      AND attachment_name = ? AND attachment_size = ?
                    """,
                    [existing["pst_source"], existing["logical_locator"], name, size],
                )
    return filled


def close_self_healed_failures(connection: sqlite3.Connection) -> int:
    """Close open message-stage ingest failures whose retry has succeeded (#31).

    An open ingest_failures row closes as self-healed when ALL hold:
    1. It is a message-stage failure: error_stage does not start with 'attachment-'.
    2. resolved_at IS NULL (already backfilled or abandoned rows are not touched).
    3. A row in messages exists with the same pst_source and same logical_locator
       (and same folder_path when present on ingest_failures) -- strict: matching
       only by Message-ID or stored under another source/locator does not heal it.
    4. That message was stored after (or at the same second as) the failure was
       recorded (unixepoch(m.created_at) >= unixepoch(ingest_failures.created_at)).

    Closing sets resolved_at to CURRENT_TIMESTAMP and leaves abandon_reason NULL
    (self-heal is not abandonment). It is idempotent. Callers run it after
    ``initialize_database``, which guarantees the ``resolved_at`` column.
    """
    cursor = connection.execute(
        """
        UPDATE ingest_failures
        SET resolved_at = CURRENT_TIMESTAMP
        WHERE resolved_at IS NULL
          AND error_stage NOT LIKE 'attachment-%'
          AND EXISTS (
              SELECT 1 FROM messages AS m
              WHERE m.pst_source = ingest_failures.pst_source
                AND m.logical_locator = ingest_failures.logical_locator
                AND (
                    ingest_failures.folder_path IS NULL
                    OR m.folder_path = ingest_failures.folder_path
                )
                AND unixepoch(m.created_at) >= unixepoch(ingest_failures.created_at)
          )
        """
    )
    connection.commit()
    return cursor.rowcount


def record_sync_run_start(
    connection: sqlite3.Connection, *, started_at: datetime
) -> None:
    """Open (or replace) the single sync_state row with the running outcome.

    A second call overwrites the previous row rather than accumulating a
    history (design.md: "Persist one row of sync state, not a run history
    table"). ``ended_at`` is reset to NULL so a fresh run is never seen
    carrying a stale end timestamp from a prior run; what the earlier runs left
    in ``last_success_ended_at`` and ``last_failure`` stays (#241).
    """
    connection.execute(
        """
        INSERT INTO sync_state (sync_key, started_at, ended_at, outcome)
        VALUES (?, ?, NULL, 'running')
        ON CONFLICT(sync_key) DO UPDATE SET
            started_at = excluded.started_at,
            ended_at = NULL,
            outcome = 'running'
        """,
        [SYNC_STATE_KEY, started_at.isoformat()],
    )
    connection.commit()


def record_sync_run_end(
    connection: sqlite3.Connection,
    *,
    ended_at: datetime,
    outcome: str,
    failure_stage: str | None = None,
    failure_message: str | None = None,
) -> None:
    """Stamp the sync_state row's end timestamp and terminal outcome.

    ``outcome`` must be ``completed`` or ``failed`` -- the terminal values
    per the imap-sync spec; ``running`` is only ever written by
    ``record_sync_run_start``. A failed run leaves the last success alone.
    """
    if outcome not in ("completed", "failed"):
        raise ValueError(
            "record_sync_run_end outcome must be 'completed' or 'failed', "
            f"got {outcome!r}"
        )
    ended = ended_at.isoformat()
    if outcome == "completed":
        connection.execute(
            "UPDATE sync_state SET ended_at = ?, outcome = ?, "
            "last_success_ended_at = ?, last_failure = NULL WHERE sync_key = ?",
            [ended, outcome, ended, SYNC_STATE_KEY],
        )
    else:
        failure = {
            "ended_at": ended,
            "stage": failure_stage,
            "message": failure_message,
        }
        connection.execute(
            "UPDATE sync_state SET ended_at = ?, outcome = ?, last_failure = ? "
            "WHERE sync_key = ?",
            [ended, outcome, json.dumps(failure, ensure_ascii=False), SYNC_STATE_KEY],
        )
    connection.commit()


def get_imap_progress(
    connection: sqlite3.Connection,
    account_name: str,
    folder: str,
    delimiter: str,
    uidvalidity: int,
) -> int | None:
    row = connection.execute(
        "SELECT last_uid FROM imap_sync_progress "
        "WHERE account_name = ? AND folder = ? AND delimiter = ? AND uidvalidity = ?",
        [account_name, folder, delimiter, uidvalidity],
    ).fetchone()
    return None if row is None else int(row[0])


def set_imap_progress(
    connection: sqlite3.Connection,
    account_name: str,
    folder: str,
    delimiter: str,
    uidvalidity: int,
    last_uid: int,
) -> None:
    """Upsert progress; the caller's commit makes it durable with the message."""
    connection.execute(
        "INSERT OR REPLACE INTO imap_sync_progress "
        "(account_name, folder, delimiter, uidvalidity, last_uid) "
        "VALUES (?, ?, ?, ?, ?)",
        [account_name, folder, delimiter, uidvalidity, last_uid],
    )


_SCHEMA_MIGRATIONS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "messages",
        (
            ("dedup_basis", "TEXT NOT NULL DEFAULT ''"),
            ("source_input_mode", "TEXT NOT NULL DEFAULT ''"),
            ("source_requested_from", "TEXT NOT NULL DEFAULT ''"),
            ("thread_key", "INTEGER"),
            ("thread_bridge_target", "TEXT"),
            (
                "thread_bridge_source",
                "TEXT CHECK (thread_bridge_source IS NULL "
                "OR thread_bridge_source = 'subject_heuristic')",
            ),
            ("raw_headers", "TEXT"),
        ),
    ),
    (
        "ingest_failures",
        (
            ("source_input_mode", "TEXT NOT NULL DEFAULT ''"),
            ("source_requested_from", "TEXT NOT NULL DEFAULT ''"),
            # #255: attachment sub-failure ledger. resolved_at NULL = still open.
            ("attachment_name", "TEXT"),
            ("attachment_size", "INTEGER"),
            ("resolved_at", "TEXT"),
            # #256: set together with resolved_at when a human abandons the entry.
            ("abandon_reason", "TEXT"),
        ),
    ),
    (
        "message_attachments",
        (
            ("content_hash", "TEXT"),
            ("size_bytes", "INTEGER"),
            ("mime_type", "TEXT"),
            ("storage_path", "TEXT"),
        ),
    ),
    (
        "sync_state",
        (
            # #241: NULL on an existing row = no success on record, sync again.
            ("last_success_ended_at", "TEXT"),
            ("last_failure", "TEXT"),
        ),
    ),
)


def _ensure_message_schema(connection: sqlite3.Connection) -> None:
    for table, columns in _SCHEMA_MIGRATIONS:
        existing_columns = {
            row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
        }
        for column, ddl in columns:
            if column not in existing_columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_attachments_hash "
        "ON message_attachments(content_hash)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_thread_key ON messages(thread_key)"
    )


def _assign_thread_key_for_new_message(
    connection: sqlite3.Connection,
    new_db_id: int,
    message_id: str | None,
    in_reply_to: str | None,
    references_header: str | None,
    thread_bridge_target: str | None = None,
) -> int:
    """Assign thread_key to a newly inserted message inside the active transaction.

    Called by ``persist_message``, which undoes it when anything fails. The header
    arguments are the ones stored in the new row. Returns the thread_key
    assigned to the new message.

    Algorithm (design.md Decision 4):
    1. Bring ``message_references`` up to date, the new message included: an
       unregistered mail would be missed below without any error (#224).
    2. Collect the thread_keys of the existing rows that carry a Message-ID the
       new message refers to, refer to one of the same ids (siblings, also when
       that ancestor is absent from the DB), or refer to the new message's own
       id (descendants that arrived first). This mirrors compute_thread_keys(),
       which creates a union-find node for a referenced id even when no row for
       it exists, so grouping does not depend on insert order (#191). If a
       bridge target is already recorded, resolve it by message_id/dedup_key and
       include that target component.
    3. If no existing component: singleton, thread_key = new_db_id.
    4. If one existing component: join it, thread_key = that component's canonical key.
    5. If >=2 existing components (late-bridging): pick canonical = min db_id across
       all, rewrite non-canonical component rows to canonical, then set new row.
    """
    from .message_references import register_pending_references  # noqa: PLC0415
    from .query import normalize_message_id, select_rows_by_message_id  # noqa: PLC0415
    from .thread_key import referenced_message_ids  # noqa: PLC0415

    register_pending_references(connection)

    existing_keys: set[int] = set()

    def _add_existing_key(row: sqlite3.Row) -> None:
        thread_key = row["thread_key"]
        existing_keys.add(int(thread_key) if thread_key is not None else int(row["id"]))

    # Ancestors: one index seek per referenced id.
    for ref_id in referenced_message_ids(in_reply_to, references_header):
        rows = select_rows_by_message_id(
            connection, ref_id, "id, thread_key", exclude_id=new_db_id
        )
        for row in rows:
            _add_existing_key(row)

    if thread_bridge_target:
        target = thread_bridge_target.strip()
        stripped_target = normalize_message_id(target)
        bridge_rows = select_rows_by_message_id(
            connection, stripped_target, "id, thread_key", exclude_id=new_db_id
        )
        bridge_rows += connection.execute(
            "SELECT id, thread_key FROM messages WHERE id != ? AND dedup_key = ?",
            [new_db_id, target],
        ).fetchall()
        for row in bridge_rows:
            _add_existing_key(row)

    # Siblings. A self-join, so the length of a References header never meets
    # SQLite's variable limit; the subquery visits each mail of a long thread
    # once however many ids it shares with the new one.
    existing_keys.update(
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT COALESCE(thread_key, id) FROM messages WHERE id IN ("
            " SELECT theirs.message_id FROM message_references AS mine"
            " CROSS JOIN message_references AS theirs"
            " ON theirs.referenced_id = mine.referenced_id"
            " WHERE mine.message_id = ? AND theirs.message_id != mine.message_id)",
            [new_db_id],
        )
    )

    # Descendants. Unlike a sibling, one without a thread_key contributes none.
    existing_keys.update(
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT thread_key FROM messages WHERE id IN ("
            " SELECT message_id FROM message_references WHERE referenced_id = ?)"
            " AND id != ? AND thread_key IS NOT NULL",
            [normalize_message_id(message_id), new_db_id],
        )
    )

    if not existing_keys:
        # Singleton: no known refs in DB yet.
        thread_key = new_db_id
    else:
        thread_key = min(existing_keys)
        if len(existing_keys) > 1:
            # Late-bridging: refs span >=2 existing components.
            # Rewrite non-canonical component(s) to canonical (min db_id).
            for old_key in sorted(existing_keys - {thread_key}):
                connection.execute(
                    "UPDATE messages SET thread_key = ? WHERE thread_key = ?",
                    [thread_key, old_key],
                )

    connection.execute(
        "UPDATE messages SET thread_key = ? WHERE id = ?",
        [thread_key, new_db_id],
    )
    return thread_key
