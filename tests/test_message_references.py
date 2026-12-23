"""``message_references`` finds a new mail's thread without scanning (#224).

An unregistered mail makes new mail land in the wrong thread without any error,
so most tests here put a mail into the database behind the table's back and
check that the next mail still finds it.
"""

from __future__ import annotations

import itertools
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailattic import message_references
from mailattic.mcp_readonly import ReadOnlyMailReader
from mailattic.outbound import draft_fingerprint, send_draft
from mailattic.query import SearchFilters
from mailattic.schema import SCHEMA_SQL
from mailattic.storage import connect_database, initialize_database, persist_message
from mailattic.thread_key import compute_thread_keys
from tests._query_plan import SCANS_MESSAGES, plan_of_executed_sql
from tests.test_cli_import_maildir import _build_maildir, _run_import
from tests.test_ingestion_thread_key import make_message
from tests.test_outbound_send import _patch_smtp, _smtp_config, _write_draft

# Never stored in any test: mails that share it are siblings of an absent ancestor.
GONE = "<gone@example.com>"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return initialize_database(tmp_path / "mail.db")


@pytest.fixture
def connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect_database(db_path, create=False)
    try:
        yield connection
    finally:
        connection.close()


def _add(
    connection: sqlite3.Connection,
    name: str,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> int:
    """Store ``<name@example.com>`` the way every import path does."""
    message = make_message(f"<{name}@example.com>", in_reply_to, references)
    return persist_message(connection, message).stored_message_id


def _add_as_older_program(
    connection: sqlite3.Connection,
    name: str,
    in_reply_to: str | None = None,
    *,
    db_id: int | None = None,
    verb: str = "INSERT",
) -> int:
    """Store a mail with the statements of a ``bes`` from before the table."""
    cursor = connection.execute(
        f"{verb} INTO messages (id, message_id, in_reply_to, dedup_key,"
        " pst_source, folder_path, logical_locator)"
        " VALUES (?, ?, ?, ?, 'older-program', '/Inbox', ?)",
        [db_id, f"<{name}@example.com>", in_reply_to, f"message-id:{name}", name],
    )
    assert cursor.lastrowid is not None
    connection.execute(
        "UPDATE messages SET thread_key = id WHERE id = ?", [cursor.lastrowid]
    )
    return cursor.lastrowid


def _remove_reference_table(connection: sqlite3.Connection) -> None:
    """Turn the database into one from before the table existed."""
    triggers = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger'"
    ).fetchall()
    for (name,) in triggers:
        connection.execute(f"DROP TRIGGER {name}")
    connection.execute("DROP TABLE message_references")
    connection.execute("DROP TABLE message_references_pending")
    connection.commit()
    assert _reference_objects(connection) == set()


def _reference_objects(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE '%message_references%'"
        )
    }


def _thread_keys(connection: sqlite3.Connection) -> dict[int, int | None]:
    return dict(
        tuple(row) for row in connection.execute("SELECT id, thread_key FROM messages")
    )


def _bulk_thread_keys(connection: sqlite3.Connection) -> dict[int, int]:
    return compute_thread_keys(
        [
            tuple(row)
            for row in connection.execute(
                "SELECT id, message_id, in_reply_to, references_header FROM messages"
            )
        ]
    )


# ---------------------------------------------------------------------------
# Same threads as the bulk computation, whatever the arrival order
# ---------------------------------------------------------------------------

_CHAIN = [f"<chain{i}@example.com>" for i in range(600)]

# name -> ((mail, In-Reply-To, References) ..., threads worked out by hand)
SCENARIOS = {
    "siblings_of_an_absent_ancestor": (
        [
            ("a", GONE, None),
            ("b", None, GONE),
            ("c", "<elsewhere@example.com>", None),
            ("d", None, None),
        ],
        {"a b", "c", "d"},
    ),
    "descendants_may_come_first": (
        [
            ("parent", None, None),
            ("child", "<parent@example.com>", None),
            ("grandchild", None, "<child@example.com>"),
            ("other", None, None),
        ],
        {"parent child grandchild", "other"},
    ),
    "one_mail_joins_two_threads": (
        [
            ("x", None, None),
            ("x-reply", "<x@example.com>", None),
            ("y", GONE, None),
            ("bridge", "<x-reply@example.com>", GONE),
        ],
        {"x x-reply y bridge"},
    ),
    "references_without_angle_brackets": (
        [
            ("p", None, None),
            ("q", None, "p@example.com gone@example.com"),
            ("r", "gone@example.com", None),
            ("s", None, "gone@example.com.example.net"),
        ],
        {"p q r", "s"},
    ),
    "repeated_and_self_references": (
        [
            ("a", GONE, f"{GONE} {GONE}"),
            ("b", None, f"{GONE}\r\n {GONE}"),
            ("c", "<a@example.com>", "<a@example.com> <a@example.com>"),
            ("d", "<d@example.com>", "<d@example.com>"),
        ],
        {"a b c", "d"},
    ),
    "long_reference_chain": (
        [
            ("a", GONE, None),
            ("b", None, " ".join([*_CHAIN, GONE])),
            ("c", _CHAIN[0], None),
            ("d", None, _CHAIN[-1]),
        ],
        {"a b c d"},
    ),
}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_thread_keys_equal_the_bulk_computation_in_every_order(scenario: str) -> None:
    mails, threads = SCENARIOS[scenario]
    for order in itertools.permutations(mails):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        try:
            connection.executescript(SCHEMA_SQL)
            names: dict[int, str] = {}
            for name, in_reply_to, references in order:
                names[_add(connection, name, in_reply_to, references)] = name
                assert _thread_keys(connection) == _bulk_thread_keys(connection), order

            grouped = defaultdict(set)
            for db_id, thread_key in _thread_keys(connection).items():
                grouped[thread_key].add(names[db_id])
            assert {frozenset(group) for group in grouped.values()} == {
                frozenset(thread.split()) for thread in threads
            }, order
        finally:
            connection.close()


# ---------------------------------------------------------------------------
# Mails the table does not know yet
# ---------------------------------------------------------------------------


def test_first_import_after_an_upgrade_registers_the_stored_mails(
    tmp_path: Path,
) -> None:
    def import_reply(name: str) -> None:
        eml = (
            f"Message-ID: <{name}@example.com>\n"
            f"In-Reply-To: {GONE}\n"
            "Date: Mon, 3 Mar 2025 09:15:00 +0800\n"
            "From: sender@example.com\n"
            "To: buyer@example.com\n"
            "Subject: Re: Quarterly pricing\n"
            "\n"
            f"Body of {name}.\n"
        )
        account_root = _build_maildir(tmp_path / name, {f"{name}.eml": eml})
        assert _run_import(account_root, db_path) == 0

    db_path = tmp_path / "mail.db"
    import_reply("stored")
    connection = connect_database(db_path, create=False)
    try:
        _remove_reference_table(connection)
    finally:
        connection.close()

    import_reply("late")

    connection = connect_database(db_path, create=False)
    try:
        assert _thread_keys(connection) == {1: 1, 2: 1}
    finally:
        connection.close()


def test_sending_a_mail_can_be_the_first_write_after_an_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send record does not go through ``initialize_database``."""
    db_path = initialize_database(tmp_path / "mail.db")
    draft = _write_draft(tmp_path, "draft-1", "<sent@example.com>")
    connection = connect_database(db_path, create=False)
    try:
        # The draft refers to this root, which is not stored.
        stored = _add(connection, "stored", "<root@mailattic.test>")
        _remove_reference_table(connection)
    finally:
        connection.close()
    _patch_smtp(monkeypatch)

    result = send_draft(
        "draft-1",
        db_path,
        _smtp_config(),
        {},
        fingerprint=draft_fingerprint(draft.read_bytes()),
    )

    assert "record_warning" not in result
    connection = connect_database(db_path, create=False)
    try:
        assert _thread_keys(connection) == {stored: stored, stored + 1: stored}
    finally:
        connection.close()


def test_mails_an_older_program_adds_later_are_registered(
    connection: sqlite3.Connection,
) -> None:
    _add(connection, "first")
    missed = _add_as_older_program(connection, "missed", GONE)
    child = _add_as_older_program(connection, "child", "<late-parent@example.com>")

    sibling = _add(connection, "sibling", GONE)
    parent = _add(connection, "late-parent")

    keys = _thread_keys(connection)
    assert keys[sibling] == missed
    assert keys[parent] == child


def test_control_an_unregistered_mail_is_missed_without_any_error(
    connection: sqlite3.Connection,
) -> None:
    """Why the list of unregistered mails exists; shows the tests above need it."""
    _add(connection, "first")
    missed = _add_as_older_program(connection, "missed", GONE)
    connection.execute("DELETE FROM message_references_pending")

    sibling = _add(connection, "sibling", GONE)

    assert _thread_keys(connection)[sibling] == sibling
    assert _bulk_thread_keys(connection)[sibling] == missed


def test_a_changed_header_is_registered_again(connection: sqlite3.Connection) -> None:
    changed = _add(connection, "changed", GONE)
    connection.execute(
        "UPDATE messages SET in_reply_to = NULL, references_header = ? WHERE id = ?",
        ["<new-target@example.com>", changed],
    )

    old_target = _add(connection, "old", GONE)
    new_target = _add(connection, "new", "<new-target@example.com>")

    keys = _thread_keys(connection)
    assert keys[old_target] == old_target
    assert keys[new_target] == changed


@pytest.mark.parametrize("caller_rolls_back", [True, False])
def test_a_failed_catch_up_is_completed_by_the_next_mail(
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caller_rolls_back: bool,
) -> None:
    """Import rolls the failed mail back; the archive scraper carries on without."""
    first = _add(connection, "first", GONE)
    second = _add(connection, "second", "<elsewhere@example.com>")
    _remove_reference_table(connection)
    parse = message_references.referenced_message_ids

    def fail_on_the_second_mail(
        in_reply_to: str | None, references_header: str | None
    ) -> list[str]:
        if in_reply_to == "<elsewhere@example.com>":
            raise RuntimeError("interrupted catch-up")
        return parse(in_reply_to, references_header)

    connection.execute("SAVEPOINT persist_message")
    with monkeypatch.context() as patch:
        patch.setattr(
            message_references, "referenced_message_ids", fail_on_the_second_mail
        )
        with pytest.raises(RuntimeError, match="interrupted catch-up"):
            _add(connection, "lost")
    if caller_rolls_back:
        connection.execute("ROLLBACK TO SAVEPOINT persist_message")
        assert _reference_objects(connection) == set()
    connection.execute("RELEASE SAVEPOINT persist_message")

    first_sibling = _add(connection, "first-sibling", GONE)
    second_sibling = _add(connection, "second-sibling", "<elsewhere@example.com>")

    keys = _thread_keys(connection)
    assert keys[first_sibling] == first
    assert keys[second_sibling] == second


def test_registered_mails_are_not_parsed_again(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a", "b", "c"):
        _add(connection, name, GONE)
    _remove_reference_table(connection)
    parse = message_references.referenced_message_ids
    parsed: list[str | None] = []

    def recording(in_reply_to: str | None, references_header: str | None) -> list[str]:
        parsed.append(in_reply_to)
        return parse(in_reply_to, references_header)

    monkeypatch.setattr(message_references, "referenced_message_ids", recording)

    _add(connection, "d", "<d-parent@example.com>")
    assert parsed == [GONE, GONE, GONE, "<d-parent@example.com>"]

    parsed.clear()
    _add(connection, "e", "<e-parent@example.com>")
    assert parsed == ["<e-parent@example.com>"]


# ---------------------------------------------------------------------------
# Mails that are gone
# ---------------------------------------------------------------------------


def test_deleting_a_mail_removes_its_references(connection: sqlite3.Connection) -> None:
    deleted = _add(connection, "deleted", GONE)
    connection.execute("DELETE FROM messages WHERE id = ?", [deleted])

    assert not connection.execute("SELECT * FROM message_references").fetchall()
    late = _add(connection, "late", GONE)
    assert _thread_keys(connection) == {late: late}


@pytest.mark.parametrize("how", ["deleted", "replaced", "replaced_under_a_new_id"])
def test_references_of_a_gone_mail_do_not_pass_to_another(
    connection: sqlite3.Connection, how: str
) -> None:
    """INSERT OR REPLACE removes the old row without firing the delete trigger."""
    gone = _add_as_older_program(connection, "gone-mail", GONE)
    _add(connection, "registers-it")
    if how == "deleted":
        connection.execute("DELETE FROM messages WHERE id = ?", [gone])
        stranger = _add_as_older_program(connection, "stranger", db_id=gone)
    elif how == "replaced":
        stranger = _add_as_older_program(
            connection, "stranger", db_id=gone, verb="INSERT OR REPLACE"
        )
    else:
        stranger = _add_as_older_program(
            connection, "gone-mail", verb="INSERT OR REPLACE"
        )
    assert (stranger == gone) == (how != "replaced_under_a_new_id")

    late = _add(connection, "late", GONE)

    assert _thread_keys(connection)[late] == late


# ---------------------------------------------------------------------------
# Cost, and readers
# ---------------------------------------------------------------------------


def test_adding_a_mail_does_not_scan_messages(db_path: Path) -> None:
    connection = connect_database(db_path, create=False)
    try:
        _add(connection, "stored", GONE, "<root@example.com>")
        connection.commit()
    finally:
        connection.close()

    plan = plan_of_executed_sql(
        db_path,
        lambda connection: _add(connection, "late", GONE, "<root@example.com>"),
    )

    assert any("idx_message_references_referenced_id" in step for step in plan), plan
    assert not any(SCANS_MESSAGES.search(step) for step in plan), plan
    # Nor any other table that grows with the archive: ``pending`` holds only
    # the mails that are still to be registered.
    scans = {step for step in plan if step.startswith("SCAN")}
    assert scans == {"SCAN pending", "SCAN sqlite_master"}


def test_readers_work_without_the_table_and_do_not_create_it(
    connection: sqlite3.Connection, db_path: Path
) -> None:
    stored = _add(connection, "stored", GONE)
    reply = _add(connection, "reply", "<stored@example.com>")
    _remove_reference_table(connection)

    reader = ReadOnlyMailReader(db_path)
    keyword = SearchFilters(keyword="body")
    assert len(reader.search(filters=keyword, limit=5, full_body=True)) == 2
    assert reader.resolve_thread_message_ids("<reply@example.com>") == [stored, reply]
    assert reader.get_message(stored)
    reader.contact_history(
        contact="sender@example.com",
        domain=None,
        date_from=None,
        date_to=None,
        attachments_limit=5,
    )
    reader.search_attachments(filters=SearchFilters(attachment_name="x"), dedupe=None)
    reader.sync_status()

    assert _reference_objects(connection) == set()
