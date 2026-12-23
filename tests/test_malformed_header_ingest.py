"""A header the stdlib parser raises on degrades that field only (issue #209).

Drives `sync_native` with a fake IMAP connection: one malformed mail ahead of a
normal one in the same folder.
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pytest

from mailattic.imap_native import NativeImapClient, sync_native
from mailattic.imap_state import ImapSyncState
from mailattic.original_export import export_from_imap
from mailattic.storage import initialize_database
from tests.test_imap_native import _TEST_ENV, _make_eml, _MockImapConn

_BASE_HEADERS = {
    "From": b"Sender <sender@example.com>",
    "To": b"rcpt@example.com",
    "Cc": b"copy@example.com",
    "Subject": b"Malformed header case",
    "Date": b"Mon, 15 Jun 2026 09:00:00 +0800",
    "Message-ID": b"<malformed-case@example.com>",
    "Content-Type": b"text/plain; charset=utf-8",
}

_DEEP = b"(" * 5000
# Balanced, so `getaddresses` recurses into it instead of rejecting it up front.
_NESTED = b"(" * 5000 + b")" * 5000 + b" nested@example.com"

# id -> (header name, value the stdlib header parser raises on)
_MALFORMED = {
    "message-id-unbound-local": ("Message-ID", b"<a@[ >"),
    "in-reply-to-unbound-local": ("In-Reply-To", b"<a@[ >"),
    "references-unbound-local": ("References", b"<a@[ >"),
    "from-index-error": ("From", b"(0):x"),
    "to-index-error": ("To", b"(0):x"),
    "cc-index-error": ("Cc", b"(0):x"),
    "reply-to-index-error": ("Reply-To", b"(0):x"),
    "sender-index-error": ("Sender", b"(0):x"),
    "content-type-index-error": ("Content-Type", b"text/plain; charset*"),
    "from-recursion-error": ("From", _DEEP),
    "to-recursion-error": ("To", _DEEP),
    "message-id-recursion-error": ("Message-ID", _DEEP),
    # The same with raw non-ASCII bytes in the value.
    "message-id-non-ascii": ("Message-ID", b"<a@[ \xe4\xb8\xad>"),
    "from-non-ascii": ("From", b"(0):\xe4\xb8\xad"),
    "content-type-non-ascii": ("Content-Type", b"text/plain; \xe4\xb8\xad*"),
    "to-recursion-non-ascii": ("To", b"\xe4\xb8\xad " + _DEEP),
    "content-disposition-index-error": (
        "Content-Disposition",
        b"attachment; filename*",
    ),
    # These raise from `getaddresses`, which ingest calls on the degraded string.
    "from-nested-comment": ("From", _NESTED),
    "to-nested-comment": ("To", _NESTED),
    # Already degraded on UnicodeError, to an object without `str` methods.
    "received-non-ascii": ("Received", b"=?utf-7?q?+2AA-?= \xe4\xb8\xad"),
}


def _malformed_eml(name: str, value: bytes) -> bytes:
    headers = {**_BASE_HEADERS, name: value}
    block = b"".join(
        key.encode() + b": " + text + b"\r\n" for key, text in headers.items()
    )
    return block + b"\r\nBody of the malformed mail\r\n"


def _sync(tmp_path: Path, fetch_map: dict[int, bytes]) -> None:
    connection = _MockImapConn(
        list_data=[b'(\\HasNoChildren) "/" INBOX'],
        status_map={"INBOX": 1},
        search_map={"INBOX": sorted(fetch_map)},
        fetch_map=fetch_map,
    )
    result = sync_native(
        env=_TEST_ENV,
        database_path=tmp_path / "test.db",
        maildir_root=tmp_path / "maildir",
        state_path=tmp_path / ".imap_watermarks.json",
        log_dir=tmp_path / "logs",
        client_factory=lambda env: NativeImapClient(env, _connection=connection),
    )
    assert result.exit_code == 0


def _rows(tmp_path: Path, sql: str) -> list[sqlite3.Row]:
    with contextlib.closing(sqlite3.connect(tmp_path / "test.db")) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(sql).fetchall()


@pytest.mark.parametrize("case", list(_MALFORMED))
def test_malformed_header_does_not_stop_the_folder(tmp_path: Path, case: str) -> None:
    name, value = _MALFORMED[case]
    initialize_database(tmp_path / "test.db")
    eml = _malformed_eml(name, value)

    _sync(tmp_path, {1: eml, 2: _make_eml(2)})

    messages = _rows(tmp_path, "SELECT * FROM messages ORDER BY id")
    assert [row["subject"] for row in messages] == [
        "Malformed header case",
        "Test Message 2",
    ]
    state = ImapSyncState(tmp_path / ".imap_watermarks.json")
    assert state.get_watermark("INBOX", "/", 1) == 2
    assert _rows(tmp_path, "SELECT * FROM ingest_failures") == []

    stored = messages[0]
    # An unreadable disposition leaves the part's text outside the body.
    if name != "Content-Disposition":
        assert stored["body_text"] == "Body of the malformed mail"
    assert stored["raw_headers"].encode("latin-1") + b"\r\n\r\n" in eml
    assert name + ": " in stored["raw_headers"]
    if name != "Date":
        assert stored["sent_at"] == "2026-06-15T09:00:00+08:00"
    if name != "From":
        assert stored["sender_email"] == "sender@example.com"
    recipients = {
        row["email"]
        for row in _rows(
            tmp_path,
            f"SELECT email FROM message_recipients WHERE message_id = {stored['id']}",
        )
    }
    for header, address in (("To", "rcpt@example.com"), ("Cc", "copy@example.com")):
        if name != header:
            assert address in recipients


def test_refetching_a_malformed_message_id_adds_no_row(tmp_path: Path) -> None:
    initialize_database(tmp_path / "test.db")
    fetch_map = {1: _malformed_eml("Message-ID", b"<a@[ >"), 2: _make_eml(2)}

    _sync(tmp_path, fetch_map)
    (tmp_path / ".imap_watermarks.json").unlink()
    _sync(tmp_path, fetch_map)

    rows = _rows(tmp_path, "SELECT message_id FROM messages ORDER BY id")
    assert [row["message_id"] for row in rows] == [
        "<a@[ >",
        "<test-2@example.com>",
    ]


@pytest.mark.parametrize(
    ("header", "column"),
    [
        ("Message-ID", "message_id"),
        ("In-Reply-To", "in_reply_to"),
        ("References", "references_header"),
    ],
)
def test_non_ascii_bytes_keep_malformed_ids_distinct(
    tmp_path: Path, header: str, column: str
) -> None:
    initialize_database(tmp_path / "test.db")
    first = _malformed_eml(header, "<a@[ 中>".encode())
    second = _malformed_eml(header, "<a@[ 文>".encode())
    if header != "Message-ID":
        second = second.replace(b"<malformed-case@", b"<second-case@")

    _sync(tmp_path, {1: first, 2: second})

    rows = _rows(tmp_path, f"SELECT {column} FROM messages ORDER BY id")
    assert [row[column] for row in rows] == ["<a@[ 中>", "<a@[ 文>"]


def test_export_rejects_a_candidate_with_another_non_ascii_message_id(
    tmp_path: Path,
) -> None:
    initialize_database(tmp_path / "test.db")
    _sync(tmp_path, {1: _malformed_eml("Message-ID", "<a@[ 中>".encode())})
    (stored,) = _rows(tmp_path, "SELECT * FROM messages")
    other = _malformed_eml("Message-ID", "<a@[ 文>".encode())
    connection = _MockImapConn(
        list_data=[b'(\\HasNoChildren) "/" INBOX'], fetch_map={1: other}
    )

    result = export_from_imap(
        dict(stored),
        tmp_path / "original.eml",
        imap_client=NativeImapClient(_TEST_ENV, _connection=connection),
    )

    assert result.status == "not_found"
    assert not (tmp_path / "original.eml").exists()


def test_a_degraded_to_header_still_gets_semicolon_recovery(tmp_path: Path) -> None:
    initialize_database(tmp_path / "test.db")
    eml = _malformed_eml("To", b"(0):x, a@example.com; b@example.com")

    _sync(tmp_path, {1: eml})

    rows = _rows(
        tmp_path,
        "SELECT email FROM message_recipients WHERE recipient_type = 'to'",
    )
    assert {"a@example.com", "b@example.com"} <= {row["email"] for row in rows}


def test_a_second_to_header_keeps_its_address(tmp_path: Path) -> None:
    initialize_database(tmp_path / "test.db")
    eml = b"To: other@example.com\r\n" + _malformed_eml("To", _NESTED)

    _sync(tmp_path, {1: eml})

    rows = _rows(
        tmp_path,
        "SELECT email FROM message_recipients WHERE recipient_type = 'to'",
    )
    assert [row["email"] for row in rows] == ["other@example.com"]
