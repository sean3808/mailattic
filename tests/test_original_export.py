"""Tests for issue #53: Original export (匯出原信).

Retrieves one stored message's original from its source:
- PST source via Outlook COM -> `.msg`
- IMAP source via IMAP server -> `.eml`
- Neither found -> result carries subject, sender, sent_at without error
- Ambiguous/failed location never exports a different message
- Read/write failures are reported as failures, not success.
"""

from __future__ import annotations

import imaplib
import json
import ssl
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from mailattic import original_export
from mailattic.imap_native import ImapFolder
from mailattic.models import (
    MailboxParticipant,
    MaildirSource,
    NormalizedMessage,
    PstSource,
    build_normalized_message,
)
from mailattic.mutf7 import encode_mutf7
from mailattic.original_export import (
    export_from_imap,
    export_original_message,
    imap_original_fetcher,
)
from mailattic.outbound import SENT_FOLDER_DISPLAY_NAME
from mailattic.outlook_pst import PR_INTERNET_MESSAGE_ID
from mailattic.storage import (
    connect_database,
    initialize_database,
    persist_message,
)


class FakeCollection:
    def __init__(self, *values: object) -> None:
        self._values = list(values)
        self.Count = len(values)

    def Item(self, index: int) -> object:
        return self._values[index - 1]

    def __iter__(self):
        return iter(self._values)


class FakeAccessor:
    def __init__(self, values: dict[str, object] | None = None) -> None:
        self._values = values or {}

    def GetProperty(self, name: str) -> object:
        if name not in self._values:
            if name == PR_INTERNET_MESSAGE_ID:
                # Real Outlook returns "" for an item without a Message-ID
                # rather than raising (measured on 3 PSTs, #71).
                return ""
            raise KeyError(name)
        value = self._values[name]
        if isinstance(value, Exception):
            raise value
        return value


_UNSET: Any = object()


class _NoIdAccessor:
    """An opened item whose Message-ID cannot be read in the given way."""

    def __init__(self, outcome: object) -> None:
        self._outcome = outcome

    def GetProperty(self, name: str) -> object:  # noqa: N802
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class FakeOutlookItem:
    """A fake Outlook mail item.

    The table-facing knobs are constructor parameters: `table_message_id` /
    `table_entry_id` are what the folder table reports for this row instead of
    the real values (left unset: the real ones), and `omit_from_table` makes
    the table silently never return the row. `accessor` replaces the
    PropertyAccessor (None models an item without one).
    """

    def __init__(
        self,
        entry_id: str,
        subject: str,
        message_id: str | None = None,
        body: str = "Body text",
        sender_email: str = "sender@example.com",
        sent_on: datetime | None = None,
        *,
        table_message_id: object = _UNSET,
        table_entry_id: object = _UNSET,
        omit_from_table: bool = False,
        accessor: object = _UNSET,
    ) -> None:
        self.table_message_id = table_message_id
        self.table_entry_id = table_entry_id
        self.omit_from_table = omit_from_table
        self.Class = 43
        self.EntryID = entry_id
        self.Subject = subject
        self.Body = body
        self.SenderEmailAddress = sender_email
        self.SenderEmailType = "SMTP"
        self.SentOn = sent_on
        self.ReceivedTime = None
        props: dict[str, object] = {}
        if message_id:
            props[PR_INTERNET_MESSAGE_ID] = message_id
        self.PropertyAccessor = FakeAccessor(props) if accessor is _UNSET else accessor
        self.saved_calls: list[tuple[str, int]] = []

    def SaveAs(self, path: str, save_type: int = 3) -> None:
        self.saved_calls.append((path, save_type))
        Path(path).write_bytes(f"MSG-BYTES:{self.Subject}:{self.EntryID}".encode())


class FakeOutlookFolder:
    """A fake Outlook folder.

    Unreadable shapes are constructor parameters: `items_missing` /
    `folders_missing` make that collection None, `table_error` makes GetTable
    raise, and `get_array(table, count)` replaces the table's GetArray (the
    real one stays reachable as `table.read_rows(count)`).
    """

    def __init__(
        self,
        name: str,
        items: list[FakeOutlookItem] | None = None,
        *,
        folders: list[FakeOutlookFolder] | None = None,
        items_missing: bool = False,
        folders_missing: bool = False,
        table_error: Exception | None = None,
        get_array: Callable[[FakeTable, int], object] | None = None,
    ) -> None:
        self.Name = name
        self._items = items or []
        self._items_missing = items_missing
        self.Folders = None if folders_missing else FakeCollection(*(folders or []))
        self._table_error = table_error
        self._get_array = get_array

    @property
    def Items(self):  # noqa: N802 - Outlook COM name
        # Live view, so tests that add items later keep Items.Count in step.
        return None if self._items_missing else FakeCollection(*self._items)

    @Items.setter
    def Items(self, value) -> None:  # noqa: N802
        self._items_missing = value is None

    def GetTable(self):
        if self._table_error is not None:
            raise self._table_error
        if self.Items is None:
            raise RuntimeError("unreadable folder")
        self.table = FakeTable(self._items, self.registry)
        if self._get_array is not None:
            self.table.GetArray = partial(self._get_array, self.table)
        return self.table


class FakeTable:
    def __init__(self, items, registry):
        self.items = items
        self.registry = registry
        self.Columns = self
        self.EndOfTable = not items
        self.columns = []
        self.position = 0
        self.calls = 0

    def RemoveAll(self):
        self.columns.clear()

    def Add(self, name):
        self.columns.append(name)

    def GetArray(self, count):
        return self.read_rows(count)

    def read_rows(self, count):
        self.calls += 1
        rows = []
        batch = self.items[self.position : self.position + count]
        for item in batch:
            self.registry[item.EntryID] = item
            if item.omit_from_table:
                continue  # a row the table silently never returns
            try:
                value = item.PropertyAccessor.GetProperty(PR_INTERNET_MESSAGE_ID)
            except Exception:
                value = None
            if value == "":
                value = None  # real tables show a missing Message-ID as None
            if item.table_message_id is not _UNSET:
                value = item.table_message_id
            entry = (
                item.EntryID if item.table_entry_id is _UNSET else item.table_entry_id
            )
            values = {PR_INTERNET_MESSAGE_ID: value, "EntryID": entry}
            rows.append(tuple(values[name] for name in self.columns))
        self.position += len(batch)
        self.EndOfTable = self.position >= len(self.items)
        return rows


class FakeOutlookStore:
    def __init__(self, file_path: str, root_folder: FakeOutlookFolder) -> None:
        self.FilePath = file_path
        self.StoreID = f"store-id-{file_path}"
        self._root_folder = root_folder

    def GetRootFolder(self) -> FakeOutlookFolder:
        return self._root_folder


class FakeOutlookNamespace:
    def __init__(
        self,
        stores: list[FakeOutlookStore],
        items_by_id: dict[str, FakeOutlookItem] | None = None,
    ) -> None:
        self.Stores = FakeCollection(*stores)
        self._items_by_id = items_by_id or {}
        self._emitted = {}

        def attach(folder):
            folder.registry = self._emitted
            if folder.Folders:
                for child in folder.Folders:
                    attach(child)

        for store in stores:
            with suppress(Exception):
                attach(store.GetRootFolder())

    def GetItemFromID(
        self, entry_id: str, store_id: str | None = None
    ) -> FakeOutlookItem | None:
        if entry_id in self._items_by_id:
            return self._items_by_id[entry_id]

        if entry_id in self._emitted:
            return self._emitted[entry_id]
        raise RuntimeError(f"Item not found: {entry_id}")


class FakeOutlookReader:
    def __init__(self, namespace: FakeOutlookNamespace) -> None:
        self.namespace = namespace


class FakeImapConnection:
    def __init__(
        self,
        rfc822_by_uid: dict[int, bytes],
        uids_by_header: dict[str, list[int]] | None = None,
        *,
        folders: list[ImapFolder] | None = None,
        folder_rfc822_by_uid: dict[str, dict[int, bytes]] | None = None,
        folder_uids_by_header: dict[str, dict[str, list[int]]] | None = None,
        select_errors: dict[str, Exception] | None = None,
        skipped_listings: list[str] | None = None,
    ) -> None:
        self.rfc822_by_uid = rfc822_by_uid
        self.uids_by_header = uids_by_header or {}
        self.folders = list(folders or [])
        self.folder_rfc822_by_uid = folder_rfc822_by_uid or {}
        self.folder_uids_by_header = folder_uids_by_header or {}
        self.select_errors = select_errors or {}
        self.skipped_listings = list(skipped_listings or [])
        self.selected_folder: str | None = None

    def select(self, folder: str, readonly: bool = True) -> tuple[str, list[object]]:
        if folder in self.select_errors:
            raise self.select_errors[folder]
        self.selected_folder = folder
        return "OK", [b"1"]

    def uid(self, command: str, *args: str) -> tuple[str, list[object]]:
        rfc822_map = self.folder_rfc822_by_uid.get(
            self.selected_folder or "", self.rfc822_by_uid
        )
        header_map = self.folder_uids_by_header.get(
            self.selected_folder or "", self.uids_by_header
        )
        if command.upper() == "FETCH":
            uid = int(args[0])
            if uid in rfc822_map:
                body = rfc822_map[uid]
                return "OK", [(b"1 (BODY[]", body)]
            return "NO", [b"UID not found"]
        if command.upper() == "SEARCH":
            # e.g. SEARCH HEADER Message-ID <foo@bar>
            search_str = " ".join(args)
            for key, uids in header_map.items():
                if key in search_str:
                    uid_str = " ".join(str(u) for u in uids).encode("ascii")
                    return "OK", [uid_str]
            return "OK", [b""]
        return "NO", [b"Unknown command"]


class FakeImapClient:
    def __init__(self, connection: FakeImapConnection) -> None:
        self._conn = connection
        self.close_calls = 0
        self.skipped_listings: list[str] = list(connection.skipped_listings)

    def close(self) -> None:
        self.close_calls += 1

    def select_folder(self, folder_name: str) -> None:
        self._conn.select(folder_name, readonly=True)

    def search_uids_by_message_id(self, term: str) -> list[int]:
        typ, data = self._conn.uid("SEARCH", "HEADER", "Message-ID", f'"{term}"')
        if typ != "OK":
            raise RuntimeError(f"UID SEARCH failed with status {typ!r}: {data}")
        raw = data[0] if data and data[0] else b""
        assert isinstance(raw, bytes)
        return sorted(int(u) for u in raw.decode("ascii").split() if u.isdigit())

    def fetch_rfc822(self, uid: int) -> bytes:
        typ, data = self._conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if typ != "OK" or not data:
            raise RuntimeError(f"UID FETCH failed for UID {uid}")
        for item in data:
            if isinstance(item, tuple) and len(item) == 2:
                body = item[1]
                if isinstance(body, bytes):
                    return body
        raise RuntimeError(f"Could not extract RFC822 for UID {uid}")

    def list_folders(self) -> list[Any]:
        return list(self._conn.folders)


def _seed_pst_message(
    tmp_path: Path,
    *,
    pst_path: str = "C:/mail/archive_2024.pst",
    folder_path: str = "Inbox",
    entry_id: str = "entry-101",
    message_id: str = "<msg101@example.com>",
    subject: str = "PST Message Subject",
    sender_email: str = "alice@example.com",
    sent_at: str = "2026-05-10T14:30:00+08:00",
) -> tuple[Path, int]:
    db_path = initialize_database(tmp_path / "mail.db")
    source = PstSource(
        path=Path(pst_path),
        input_mode="file",
        requested_from=Path(pst_path),
    )
    msg = build_normalized_message(
        {
            "subject": subject,
            "sender": {"email": sender_email, "name": "Alice"},
            "to": [{"email": "bob@example.com"}],
            "sent_at": sent_at,
            "body_text": "Sample PST body",
            "message_id": message_id,
        },
        source=source,
        folder_path=folder_path,
        logical_locator=entry_id,
    )
    conn = connect_database(db_path)
    try:
        persist_result = persist_message(conn, msg)
        conn.commit()
        db_id = persist_result.stored_message_id
    finally:
        conn.close()
    return db_path, db_id


def _seed_imap_message(
    tmp_path: Path,
    *,
    account_email: str = "sean3808@mailattic.test",
    folder_name: str = "INBOX",
    uid: int = 42,
    message_id: str = "<imap42@mailattic.test>",
    subject: str = "IMAP Message Subject",
    sender_email: str = "charlie@example.com",
    sent_at: str = "2026-06-15T09:00:00+08:00",
) -> tuple[Path, int]:
    db_path = initialize_database(tmp_path / "mail.db")
    source = MaildirSource(
        path=tmp_path / "maildir",
        account_email=account_email,
        account_name="sean3808",
        folder_name=folder_name,
        requested_from=tmp_path / "maildir",
    )
    msg = build_normalized_message(
        {
            "subject": subject,
            "sender": {"email": sender_email, "name": "Charlie"},
            "to": [{"email": "sean3808@mailattic.test"}],
            "sent_at": sent_at,
            "body_text": "Sample IMAP body",
            "message_id": message_id,
        },
        source=source,
        folder_path=folder_name,
        logical_locator=f"{folder_name}/cur/uid-{uid}.eml",
    )
    conn = connect_database(db_path)
    try:
        persist_result = persist_message(conn, msg)
        conn.commit()
        db_id = persist_result.stored_message_id
    finally:
        conn.close()
    return db_path, db_id


def test_export_pst_message_success_saves_msg(tmp_path: Path) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-101",
        message_id="<msg101@example.com>",
        subject="Order Table Details",
    )

    fake_item = FakeOutlookItem(
        entry_id="entry-101",
        subject="Order Table Details",
        message_id="<msg101@example.com>",
    )
    inbox = FakeOutlookFolder("Inbox", [fake_item])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={"entry-101": fake_item})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )

    assert result.status == "exported"
    assert result.format == "msg"
    assert result.source_type == "pst"
    assert result.dest_path is not None
    assert result.dest_path.exists()
    assert result.dest_path.suffix.lower() == ".msg"
    assert "2026-05-10" in result.dest_path.name
    assert f"msg{db_id}" in result.dest_path.name
    assert result.dest_path.read_bytes().startswith(b"MSG-BYTES:Order Table Details")


def test_export_imap_message_success_saves_eml(tmp_path: Path) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        uid=42,
        message_id="<imap42@mailattic.test>",
        subject="Invoice #1234",
    )

    raw_rfc822 = (
        b"From: Charlie <charlie@example.com>\r\n"
        b"To: sean3808@mailattic.test\r\n"
        b"Subject: Invoice #1234\r\n"
        b"Message-ID: <imap42@mailattic.test>\r\n"
        b"Date: Mon, 15 Jun 2026 09:00:00 +0800\r\n"
        b"\r\n"
        b"Original raw email body with tables"
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={42: raw_rfc822},
        uids_by_header={"imap42@mailattic.test": [42]},
    )
    imap_client = FakeImapClient(fake_conn)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=imap_client,
    )

    assert result.status == "exported"
    assert result.format == "eml"
    assert result.source_type == "imap"
    assert result.dest_path is not None
    assert result.dest_path.exists()
    assert result.dest_path.suffix.lower() == ".eml"
    assert result.dest_path.read_bytes() == raw_rfc822


def test_neither_found_returns_subject_sender_date_without_error(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "missing_archive.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        subject="Old Deleted Memo",
        sender_email="old@example.com",
        sent_at="2024-01-15T10:00:00+08:00",
    )

    # The PST is mounted and searched completely; the message is not in it.
    # (A PST that is not mounted is "failed", #53 ruling 6.)
    namespace = FakeOutlookNamespace(
        [FakeOutlookStore(pst_file, FakeOutlookFolder("Root"))], items_by_id={}
    )
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )

    assert result.status == "not_found"
    assert result.dest_path is None
    assert result.subject == "Old Deleted Memo"
    assert "old@example.com" in result.sender
    assert result.sent_at == "2024-01-15T10:00:00+08:00"


def test_location_mismatch_never_exports_different_message(tmp_path: Path) -> None:
    """When stored logical_locator points to an item with different Message-ID,
    and no candidate matches target Message-ID, never export the wrong message.
    """
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-stale",
        message_id="<target@example.com>",
        subject="Target Subject",
    )

    # Stale entry points to a different message
    wrong_item = FakeOutlookItem(
        entry_id="entry-stale",
        subject="Different Wrong Mail",
        message_id="<different@example.com>",
    )
    inbox = FakeOutlookFolder("Inbox", [wrong_item])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={"entry-stale": wrong_item})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )

    # Must NOT export wrong_item
    assert result.status == "not_found"
    assert result.dest_path is None
    assert not any(dest_dir.glob("*.msg"))


def test_location_mismatch_falls_back_to_message_id_match(tmp_path: Path) -> None:
    """When locator is stale, but Message-ID matches another item, export that item."""
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-stale",
        message_id="<target@example.com>",
        subject="Target Subject",
    )

    stale_item = FakeOutlookItem(
        entry_id="entry-stale",
        subject="Moved Mail",
        message_id="<different@example.com>",
    )
    correct_item = FakeOutlookItem(
        entry_id="entry-new",
        subject="Target Subject",
        message_id="<target@example.com>",
    )
    inbox = FakeOutlookFolder("Inbox", [stale_item, correct_item])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={"entry-stale": stale_item})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )

    assert result.status == "exported"
    assert result.dest_path is not None
    assert result.dest_path.read_bytes().startswith(
        b"MSG-BYTES:Target Subject:entry-new"
    )


def test_ambiguous_message_id_with_differing_bodies_fails(tmp_path: Path) -> None:
    """When multiple items share Message-ID with differing bodies, report failure."""
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-unknown",
        message_id="<duplicate@example.com>",
    )

    candidate1 = FakeOutlookItem(
        entry_id="c1",
        subject="Subject A",
        message_id="<duplicate@example.com>",
        body="Body 1",
    )
    candidate2 = FakeOutlookItem(
        entry_id="c2",
        subject="Subject B",
        message_id="<duplicate@example.com>",
        body="Body 2",
    )
    inbox = FakeOutlookFolder("Inbox", [candidate1, candidate2])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )

    assert result.status == "failed"
    assert "ambiguous" in str(result.detail).lower()
    assert not any(dest_dir.glob("*.msg"))


def test_skip_existing_leaves_destination_untouched(tmp_path: Path) -> None:
    pst_file = str(tmp_path / "archive.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-1",
        subject="Subject Once",
    )
    fake_item = FakeOutlookItem(
        entry_id="entry-1", subject="Subject Once", message_id="<msg101@example.com>"
    )
    inbox = FakeOutlookFolder("Inbox", [fake_item])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={"entry-1": fake_item})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    dest_dir.mkdir(parents=True)
    # Pre-create destination file with pre-existing content
    # First get the filename that would be used
    first_run = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )
    assert first_run.status == "exported"
    assert first_run.dest_path is not None
    first_run.dest_path.write_bytes(b"EXISTING_USER_CONTENT")

    # Second run with skip_existing=True
    second_run = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        skip_existing=True,
        outlook_reader=reader,
    )
    assert second_run.status == "skipped-existing"
    assert second_run.dest_path == first_run.dest_path
    assert second_run.dest_path.read_bytes() == b"EXISTING_USER_CONTENT"


def test_destination_exists_without_overwrite_or_skip_fails(tmp_path: Path) -> None:
    pst_file = str(tmp_path / "archive.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-1",
        subject="Subject Once",
    )
    fake_item = FakeOutlookItem(
        entry_id="entry-1", subject="Subject Once", message_id="<msg101@example.com>"
    )
    inbox = FakeOutlookFolder("Inbox", [fake_item])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={"entry-1": fake_item})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    first_run = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )
    assert first_run.status == "exported"

    # Second run without overwrite or skip_existing
    second_run = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        overwrite=False,
        skip_existing=False,
        outlook_reader=reader,
    )
    assert second_run.status == "failed"
    assert "exists" in str(second_run.detail).lower()


def test_cli_export_original_conflicting_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mailattic.cli import main

    db_path = initialize_database(tmp_path / "cli.db")
    exit_code = main(
        [
            "export-original",
            "1",
            "--database",
            str(db_path),
            "--overwrite",
            "--skip-existing",
        ]
    )
    assert exit_code == 2
    captured = capsys.readouterr()
    assert "cannot use both --overwrite and --skip-existing" in captured.err


def test_cli_export_original_neither_found(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mailattic import original_export
    from mailattic.cli import main

    db_path, db_id = _seed_pst_message(
        tmp_path,
        subject="Missing Quotation",
        sender_email="vendor@example.com",
        sent_at="2026-04-01T10:00:00+08:00",
    )
    # Mounted and searched completely, message absent (#53 ruling 6: an
    # unmounted PST is failed, not not_found).
    namespace = FakeOutlookNamespace(
        [FakeOutlookStore("C:/mail/archive_2024.pst", FakeOutlookFolder("Root"))],
        items_by_id={},
    )
    reader = FakeOutlookReader(namespace)
    monkeypatch.setattr(original_export, "_load_default_outlook_reader", lambda: reader)

    dest_dir = tmp_path / "cli_exports"
    exit_code = main(
        [
            "export-original",
            str(db_id),
            "--database",
            str(db_path),
            "--copy-to",
            str(dest_dir),
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Original message not found in source." in captured.out
    assert "Missing Quotation" in captured.out
    assert "vendor@example.com" in captured.out
    assert "2026-04-01T10:00:00+08:00" in captured.out


def test_cli_export_original_json_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from mailattic import original_export
    from mailattic.cli import main

    db_path, db_id = _seed_imap_message(
        tmp_path,
        uid=88,
        message_id="<json88@example.com>",
        subject="JSON Export Test",
    )
    raw_rfc822 = (
        b"From: Charlie <charlie@example.com>\r\n"
        b"To: sean3808@mailattic.test\r\n"
        b"Subject: JSON Export Test\r\n"
        b"Message-ID: <json88@example.com>\r\n"
        b"\r\n"
        b"Body"
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={88: raw_rfc822},
        uids_by_header={"json88@example.com": [88]},
    )
    imap_client = FakeImapClient(fake_conn)
    monkeypatch.setattr(
        original_export,
        "_load_default_imap_client",
        lambda *args, **kwargs: imap_client,
    )

    dest_dir = tmp_path / "cli_exports"
    exit_code = main(
        [
            "export-original",
            str(db_id),
            "--database",
            str(db_path),
            "--copy-to",
            str(dest_dir),
            "--json",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["status"] == "exported"
    assert data["format"] == "eml"
    assert data["source_type"] == "imap"
    assert Path(data["dest_path"]).exists()


def test_outlook_unavailable_returns_failed_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        subject="Unavailable Outlook",
    )
    from mailattic import original_export

    monkeypatch.setattr(original_export, "_load_default_outlook_reader", lambda: None)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=None,
    )
    assert result.status == "failed"
    assert result.detail is not None
    assert "Outlook is not running or unavailable" in result.detail


def test_imap_unavailable_returns_failed_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        uid=99,
        message_id="<unavail@example.com>",
        subject="Unavailable IMAP",
    )
    from mailattic import original_export

    monkeypatch.setattr(
        original_export,
        "_load_default_imap_client",
        lambda *args, **kwargs: None,
    )

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=None,
    )
    assert result.status == "failed"
    assert result.detail is not None
    assert "IMAP server connection could not be established" in result.detail


def test_pst_location_prioritizes_folder_path(tmp_path: Path) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        folder_path="Reports/Monthly",
        message_id="<multi@example.com>",
        subject="Monthly Report",
    )

    item_inbox = FakeOutlookItem(
        entry_id="inbox-item",
        subject="Monthly Report",
        message_id="<multi@example.com>",
    )
    item_reports = FakeOutlookItem(
        entry_id="reports-item",
        subject="Monthly Report",
        message_id="<multi@example.com>",
    )

    inbox = FakeOutlookFolder("Inbox", [item_inbox])
    monthly = FakeOutlookFolder("Monthly", [item_reports])
    reports = FakeOutlookFolder("Reports", [])
    reports.Folders = FakeCollection(monthly)

    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox, reports)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )

    assert result.status == "exported"
    assert result.dest_path is not None
    assert result.dest_path.read_bytes().startswith(
        b"MSG-BYTES:Monthly Report:reports-item"
    )


def _seed_outbound_message(
    tmp_path: Path,
    *,
    message_id: str = "<outbound1@example.com>",
    subject: str = "Outbound Email",
    sender_name: str = "Sean",
    sender_email: str = "sean@mailattic.test",
    sent_at: str = "2026-05-01T10:00:00+08:00",
) -> tuple[Path, int]:
    # Same shape as outbound._normalized_from_draft writes after a send: the
    # locator is `outbound:<uuid>` (never an IMAP UID) and folder_path is the
    # literal label "Sent", not a server folder name.
    msg = NormalizedMessage(
        subject=subject,
        sender=MailboxParticipant(display_name=sender_name, email=sender_email),
        to_recipients=(
            MailboxParticipant(display_name=None, email="client@example.com"),
        ),
        cc_recipients=(),
        bcc_recipients=(),
        sent_at=datetime.fromisoformat(sent_at),
        received_at=datetime.fromisoformat(sent_at),
        body_text="Outbound body",
        attachments=(),
        message_id=message_id,
        in_reply_to=None,
        references=None,
        pst_source="outbound-bes",
        folder_path="Sent",
        logical_locator="outbound:3f2b8c1e-9d4a-4e7b-8a6f-1c2d3e4f5a6b",
        source_input_mode="outbound",
        source_requested_from="bes:send-draft",
    )
    db_path = initialize_database(tmp_path / "test.db")
    conn = connect_database(db_path)
    try:
        db_id = persist_message(conn, msg).stored_message_id
        conn.commit()
    finally:
        conn.close()
    return db_path, db_id


def _sent_folder_client(
    rfc822_by_uid: dict[int, bytes],
    uids_by_header: dict[str, list[int]],
    *,
    extra_folders: tuple[str, ...] = (),
) -> FakeImapClient:
    sent_wire = encode_mutf7(SENT_FOLDER_DISPLAY_NAME)
    folders = [ImapFolder(sent_wire, SENT_FOLDER_DISPLAY_NAME, "/")]
    folders += [ImapFolder(name, name, "/") for name in extra_folders]
    return FakeImapClient(
        FakeImapConnection(
            rfc822_by_uid={},
            folders=folders,
            folder_rfc822_by_uid={
                sent_wire: rfc822_by_uid,
                **{name: {} for name in extra_folders},
            },
            folder_uids_by_header={
                sent_wire: uids_by_header,
                **{name: {} for name in extra_folders},
            },
        )
    )


def test_outbound_source_missing_from_imap_returns_not_found(tmp_path: Path) -> None:
    db_path, db_id = _seed_outbound_message(tmp_path)
    imap_client = _sent_folder_client({}, {}, extra_folders=("INBOX",))

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=imap_client,
    )

    assert result.status == "not_found"
    assert result.format == "eml"
    assert result.source_type == "imap"
    assert result.dest_path is None
    assert result.subject == "Outbound Email"
    assert result.sender == "Sean <sean@mailattic.test>"
    assert result.sent_at == "2026-05-01T10:00:00+08:00"


def test_outbound_source_exports_from_sent_folder(tmp_path: Path) -> None:
    msg_id = "<outbound-sent-1@example.com>"
    db_path, db_id = _seed_outbound_message(
        tmp_path,
        message_id=msg_id,
        subject="Outbound Sent Report",
    )
    expected_eml = (
        f"Message-ID: {msg_id}\r\n"
        "From: Sean <sean@mailattic.test>\r\n"
        "Subject: Outbound Sent Report\r\n"
        "\r\n"
        "Exact outbound body payload.\r\n"
    ).encode()
    other_eml = (
        b"Message-ID: <other-sent@example.com>\r\n"
        b"From: Sean <sean@mailattic.test>\r\n"
        b"Subject: Other Sent\r\n"
        b"\r\n"
        b"Different message.\r\n"
    )

    imap_client = _sent_folder_client(
        {101: expected_eml, 102: other_eml},
        {"outbound-sent-1@example.com": [101]},
    )

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=imap_client,
    )

    assert result.status == "exported"
    assert result.format == "eml"
    assert result.source_type == "imap"
    assert result.dest_path is not None
    assert result.dest_path.suffix == ".eml"
    assert result.dest_path.read_bytes() == expected_eml


def test_outbound_source_server_or_folder_failure_returns_failed(
    tmp_path: Path,
) -> None:
    db_path, db_id = _seed_outbound_message(tmp_path)
    sent_wire = encode_mutf7(SENT_FOLDER_DISPLAY_NAME)
    fake_conn = FakeImapConnection(
        rfc822_by_uid={},
        select_errors={sent_wire: RuntimeError("Sent folder unavailable")},
    )
    imap_client = FakeImapClient(fake_conn)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=imap_client,
    )

    assert result.status == "failed"
    assert result.dest_path is None
    assert result.subject == "Outbound Email"
    assert result.sender == "Sean <sean@mailattic.test>"
    assert result.sent_at == "2026-05-01T10:00:00+08:00"
    assert "Sent folder unavailable" in (result.detail or "")


def test_outbound_source_ambiguous_match_returns_failed(tmp_path: Path) -> None:
    msg_id = "<outbound-dup@example.com>"
    db_path, db_id = _seed_outbound_message(tmp_path, message_id=msg_id)
    dup_eml_1 = (
        f"Message-ID: {msg_id}\r\n"
        "From: Sean <sean@mailattic.test>\r\n"
        "Subject: Outbound Email\r\n"
        "\r\n"
        "Copy 1.\r\n"
    ).encode()
    dup_eml_2 = (
        f"Message-ID: {msg_id}\r\n"
        "From: Sean <sean@mailattic.test>\r\n"
        "Subject: Outbound Email\r\n"
        "\r\n"
        "Copy 2.\r\n"
    ).encode()

    imap_client = _sent_folder_client(
        {201: dup_eml_1, 202: dup_eml_2},
        {"outbound-dup@example.com": [201, 202]},
    )

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=imap_client,
    )

    assert result.status == "failed"
    assert result.dest_path is None
    assert "Ambiguous" in (result.detail or "")


def test_imap_search_raising_imap_error_fails(tmp_path: Path) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        uid=99999,
        message_id="<search_err@example.com>",
        subject="Search Err",
    )
    fake_conn = FakeImapConnection(rfc822_by_uid={})

    def raise_search(*args: str) -> tuple[str, list[object]]:
        if args and args[0].upper() == "SEARCH":
            raise imaplib.IMAP4.error("SEARCH protocol failure")
        return "OK", [b""]

    fake_conn.uid = raise_search  # type: ignore[assignment]
    imap_client = FakeImapClient(fake_conn)
    imap_client.fetch_rfc822 = lambda uid: None  # type: ignore[assignment]

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=imap_client,
    )
    assert result.status == "failed"
    assert "SEARCH protocol failure" in (result.detail or "")


def test_imap_fetch_raising_imap_abort_fails(tmp_path: Path) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        uid=42,
        message_id="<abort@example.com>",
        subject="Fetch Abort",
    )
    fake_conn = FakeImapConnection(rfc822_by_uid={})
    imap_client = FakeImapClient(fake_conn)

    def raise_fetch(uid: int) -> bytes:
        raise imaplib.IMAP4.abort("socket connection broken")

    imap_client.fetch_rfc822 = raise_fetch  # type: ignore[assignment]

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=imap_client,
    )
    assert result.status == "failed"
    assert "socket connection broken" in (result.detail or "")


def test_imap_select_folder_failing_fails_without_inbox_fallback(
    tmp_path: Path,
) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="Archive",
        message_id="<select_fail@example.com>",
        subject="Select Fail",
    )
    fake_conn = FakeImapConnection(rfc822_by_uid={})
    imap_client = FakeImapClient(fake_conn)

    def raise_select(folder_name: str) -> None:
        raise imaplib.IMAP4.error(f"NO folder {folder_name} does not exist")

    imap_client.select_folder = raise_select  # type: ignore[assignment]

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        imap_client=imap_client,
    )
    assert result.status == "failed"
    assert "Archive" in (result.detail or "")
    assert fake_conn.selected_folder != "INBOX"


def test_pst_root_folder_access_raising_fails(tmp_path: Path) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        subject="Root Folder Err",
    )

    class FailingStore(FakeOutlookStore):
        def GetRootFolder(self) -> FakeOutlookFolder:
            raise RuntimeError("Root folder COM access error")

    root = FakeOutlookFolder("Root", [])
    store = FailingStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )
    assert result.status == "failed"
    assert "Root folder COM access error" in (result.detail or "")


def test_pst_item_raising_during_scan_succeeds_if_target_found_elsewhere(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        folder_path="Inbox",
        entry_id="none",
        message_id="<find_me@example.com>",
        subject="Find Me",
    )

    corrupt_item = FakeOutlookItem("c1", "Corrupt")

    def raise_corrupt(*args: object) -> object:
        raise RuntimeError("Corrupt MAPI properties")

    corrupt_item.PropertyAccessor.GetProperty = raise_corrupt  # type: ignore[assignment]

    good_item = FakeOutlookItem(
        "g1",
        "Find Me",
        message_id="<find_me@example.com>",
    )

    inbox = FakeOutlookFolder("Inbox", [corrupt_item, good_item])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )
    assert result.status == "exported"
    assert result.dest_path is not None


def test_pst_item_raising_during_scan_fails_if_target_not_found(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        folder_path="Inbox",
        entry_id="none",
        message_id="<target@example.com>",
        subject="Target",
    )

    corrupt_item = FakeOutlookItem("c1", "Corrupt")

    def raise_corrupt(*args: object) -> object:
        raise RuntimeError("Corrupt MAPI properties")

    corrupt_item.PropertyAccessor.GetProperty = raise_corrupt  # type: ignore[assignment]

    inbox = FakeOutlookFolder("Inbox", [corrupt_item])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    store = FakeOutlookStore(pst_file, root)
    namespace = FakeOutlookNamespace([store], items_by_id={})
    reader = FakeOutlookReader(namespace)

    dest_dir = tmp_path / "exports"
    result = export_original_message(
        db_path,
        db_id,
        destination_dir=dest_dir,
        outlook_reader=reader,
    )
    assert result.status == "failed"
    assert "could not be read" in (result.detail or "").lower()


_DEFAULT_CLIENT_RFC822 = (
    b"From: Charlie <charlie@example.com>\r\n"
    b"To: sean3808@mailattic.test\r\n"
    b"Subject: Closing Client\r\n"
    b"Message-ID: <closing1@example.com>\r\n"
    b"\r\n"
    b"Body"
)


def _seed_closing_client_message(tmp_path: Path) -> tuple[Path, int]:
    return _seed_imap_message(
        tmp_path,
        uid=5,
        message_id="<closing1@example.com>",
        subject="Closing Client",
    )


def test_default_created_imap_client_is_closed_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailattic import original_export

    db_path, db_id = _seed_closing_client_message(tmp_path)
    client = FakeImapClient(
        FakeImapConnection(
            rfc822_by_uid={5: _DEFAULT_CLIENT_RFC822},
            uids_by_header={"closing1@example.com": [5]},
        )
    )
    monkeypatch.setattr(
        original_export, "_load_default_imap_client", lambda *a, **k: client
    )

    result = export_original_message(
        db_path, db_id, destination_dir=tmp_path / "exports"
    )

    assert result.status == "exported"
    assert client.close_calls == 1


def test_default_created_imap_client_is_closed_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailattic import original_export

    db_path, db_id = _seed_closing_client_message(tmp_path)
    connection = FakeImapConnection(rfc822_by_uid={})

    def raise_search(*args: str) -> tuple[str, list[object]]:
        raise imaplib.IMAP4.error("SEARCH protocol failure")

    connection.uid = raise_search  # type: ignore[assignment]
    client = FakeImapClient(connection)
    monkeypatch.setattr(
        original_export, "_load_default_imap_client", lambda *a, **k: client
    )

    result = export_original_message(
        db_path, db_id, destination_dir=tmp_path / "exports"
    )

    assert result.status == "failed"
    assert client.close_calls == 1


def test_injected_imap_client_is_never_closed(tmp_path: Path) -> None:
    db_path, db_id = _seed_closing_client_message(tmp_path)
    client = FakeImapClient(
        FakeImapConnection(
            rfc822_by_uid={5: _DEFAULT_CLIENT_RFC822},
            uids_by_header={"closing1@example.com": [5]},
        )
    )

    result = export_original_message(
        db_path, db_id, destination_dir=tmp_path / "exports", imap_client=client
    )

    assert result.status == "exported"
    assert client.close_calls == 0


def test_message_id_identifier_matching_two_stored_rows_is_refused(
    tmp_path: Path,
) -> None:
    # Two stored rows whose Message-IDs differ only in angle brackets are one
    # identity; the lookup must refuse rather than export an arbitrary one.
    _seed_imap_message(
        tmp_path, uid=1, message_id="<dup@example.com>", subject="First copy"
    )
    db_path, _ = _seed_imap_message(
        tmp_path, uid=2, message_id="dup@example.com", subject="Second copy"
    )
    client = FakeImapClient(FakeImapConnection(rfc822_by_uid={}))

    result = export_original_message(
        db_path,
        "dup@example.com",
        destination_dir=tmp_path / "exports",
        imap_client=client,
    )

    assert result.status == "failed"
    assert "Ambiguous Message-ID" in (result.detail or "")
    assert not (tmp_path / "exports").exists()


def test_message_id_identifier_resolves_single_stored_row(tmp_path: Path) -> None:
    db_path, _ = _seed_closing_client_message(tmp_path)
    client = FakeImapClient(
        FakeImapConnection(
            rfc822_by_uid={5: _DEFAULT_CLIENT_RFC822},
            uids_by_header={"closing1@example.com": [5]},
        )
    )

    result = export_original_message(
        db_path,
        "closing1@example.com",
        destination_dir=tmp_path / "exports",
        imap_client=client,
    )

    assert result.status == "exported"


# --- No Message-ID: subject alone must never identify a message -------------

_NO_ID_SENT_AT = "2026-05-10T14:30:00+08:00"
_NO_ID_SENT_WALL_CLOCK = datetime(2026, 5, 10, 14, 30, 0)


def _export_pst_without_message_id(
    tmp_path: Path,
    *,
    sender_email: str,
    sent_on: datetime | None,
) -> Any:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-reused",
        message_id="",
        subject="Shared Subject",
        sender_email="alice@example.com",
        sent_at=_NO_ID_SENT_AT,
    )
    item = FakeOutlookItem(
        "entry-reused",
        "Shared Subject",
        sender_email=sender_email,
        sent_on=sent_on,
    )
    inbox = FakeOutlookFolder("Inbox", [item])
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    namespace = FakeOutlookNamespace(
        [FakeOutlookStore(pst_file, root)], items_by_id={"entry-reused": item}
    )
    return export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )


def test_pst_without_message_id_different_sender_is_not_exported(
    tmp_path: Path,
) -> None:
    result = _export_pst_without_message_id(
        tmp_path,
        sender_email="mallory@example.com",
        sent_on=_NO_ID_SENT_WALL_CLOCK,
    )
    assert result.status == "failed"  # #53 ruling 4: never not_found
    assert not any((tmp_path / "exports").glob("*.msg"))


def test_pst_without_message_id_different_sent_time_is_not_exported(
    tmp_path: Path,
) -> None:
    result = _export_pst_without_message_id(
        tmp_path,
        sender_email="Alice@Example.com",
        sent_on=datetime(2026, 5, 10, 16, 30, 0),
    )
    assert result.status == "failed"  # #53 ruling 4: never not_found
    assert not any((tmp_path / "exports").glob("*.msg"))


def test_pst_without_message_id_missing_sent_time_is_not_exported(
    tmp_path: Path,
) -> None:
    result = _export_pst_without_message_id(
        tmp_path, sender_email="alice@example.com", sent_on=None
    )
    assert result.status == "failed"  # #53 ruling 4: never not_found


def test_pst_without_message_id_subject_sender_and_time_match_exports(
    tmp_path: Path,
) -> None:
    result = _export_pst_without_message_id(
        tmp_path,
        sender_email="Alice@Example.com",
        sent_on=datetime(2026, 5, 10, 14, 30, 30),
    )
    assert result.status == "exported"
    assert result.dest_path is not None


def _export_imap_without_message_id(
    tmp_path: Path, *, from_header: str, date_header: str
) -> Any:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        uid=42,
        message_id="",
        subject="Shared Subject",
        sender_email="charlie@example.com",
        sent_at="2026-06-15T09:00:00+08:00",
    )
    raw = (
        f"From: {from_header}\r\n"
        "To: sean3808@mailattic.test\r\n"
        "Subject: Shared Subject\r\n"
        f"Date: {date_header}\r\n"
        "\r\nBody"
    ).encode()
    client = FakeImapClient(FakeImapConnection(rfc822_by_uid={42: raw}))
    return export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=client,
    )


def test_imap_without_message_id_different_sender_is_not_exported(
    tmp_path: Path,
) -> None:
    result = _export_imap_without_message_id(
        tmp_path,
        from_header="Mallory <mallory@example.com>",
        date_header="Mon, 15 Jun 2026 09:00:00 +0800",
    )
    assert result.status == "failed"  # #53 ruling 4: never not_found
    assert not any((tmp_path / "exports").glob("*.eml"))


def test_imap_without_message_id_different_sent_time_is_not_exported(
    tmp_path: Path,
) -> None:
    result = _export_imap_without_message_id(
        tmp_path,
        from_header="Charlie <charlie@example.com>",
        date_header="Mon, 15 Jun 2026 11:00:00 +0800",
    )
    assert result.status == "failed"  # #53 ruling 4: never not_found
    assert not any((tmp_path / "exports").glob("*.eml"))


def test_imap_without_message_id_unparsable_date_is_not_exported(
    tmp_path: Path,
) -> None:
    result = _export_imap_without_message_id(
        tmp_path,
        from_header="Charlie <charlie@example.com>",
        date_header="not a date",
    )
    assert result.status == "failed"  # #53 ruling 4: never not_found


def test_imap_without_message_id_subject_sender_and_time_match_exports(
    tmp_path: Path,
) -> None:
    result = _export_imap_without_message_id(
        tmp_path,
        from_header="Charlie <CHARLIE@example.com>",
        date_header="Mon, 15 Jun 2026 01:00:00 +0000",
    )
    assert result.status == "exported"


# --- Folder disambiguation is exact, not substring --------------------------


def test_folder_disambiguation_does_not_match_prefix_sibling(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        folder_path="Inbox/A",
        entry_id="entry-gone",
        message_id="<target@example.com>",
        subject="Target",
    )
    old_copy = FakeOutlookItem(
        "e-old", "Target", message_id="<target@example.com>", body="one"
    )
    other_copy = FakeOutlookItem(
        "e-b", "Target", message_id="<target@example.com>", body="two"
    )
    inbox = FakeOutlookFolder("Inbox", [])
    inbox.Folders = FakeCollection(
        FakeOutlookFolder("A-old", [old_copy]),
        FakeOutlookFolder("B", [other_copy]),
    )
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(inbox)
    namespace = FakeOutlookNamespace([FakeOutlookStore(pst_file, root)])

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "failed"
    assert "Ambiguous" in (result.detail or "")
    assert not any((tmp_path / "exports").glob("*.msg"))


# --- A store that cannot be read is not "not mounted" -----------------------


class _UnreadableStore:
    @property
    def FilePath(self) -> str:  # noqa: N802
        raise RuntimeError("store offline")


def test_unreadable_store_with_no_match_fails_instead_of_not_found(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(tmp_path, pst_path=pst_file)
    namespace = FakeOutlookNamespace([_UnreadableStore()])  # type: ignore[list-item]

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "failed"
    assert "1 store" in (result.detail or "")


class _UnreadableStores:
    @property
    def Count(self) -> int:  # noqa: N802
        raise RuntimeError("stores offline")


def test_unreadable_store_list_fails_instead_of_raising(tmp_path: Path) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(tmp_path, pst_path=pst_file)
    namespace = FakeOutlookNamespace([])
    namespace.Stores = _UnreadableStores()  # type: ignore[assignment]

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


def test_unreadable_store_with_matching_other_store_still_exports(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-ok",
        message_id="<msg101@example.com>",
        subject="PST Message Subject",
    )
    item = FakeOutlookItem(
        "entry-ok", "PST Message Subject", message_id="<msg101@example.com>"
    )
    root = FakeOutlookFolder("Root", [item])
    namespace = FakeOutlookNamespace(
        [_UnreadableStore(), FakeOutlookStore(pst_file, root)],  # type: ignore[list-item]
        items_by_id={"entry-ok": item},
    )

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "exported"


# --- Codex round 2: same body is not "same message"; same-name stores; -------
# --- unreadable folder on the folder_path walk -------------------------------


class _FakeAttachment:
    def __init__(self, file_name: str, size: int) -> None:
        self.FileName = file_name
        self.Size = size


def _export_two_pst_copies(
    tmp_path: Path, first: FakeOutlookItem, second: FakeOutlookItem
) -> Any:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-gone",
        message_id="<copy@example.com>",
        subject="Copy",
    )
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(
        # Neither copy sits in the recorded folder ("Inbox"), so the
        # store-wide Message-ID scan has to choose between them.
        FakeOutlookFolder("Old", [first]),
        FakeOutlookFolder("Archive", [second]),
    )
    namespace = FakeOutlookNamespace([FakeOutlookStore(pst_file, root)])
    return export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )


def test_same_body_but_different_attachments_is_ambiguous(tmp_path: Path) -> None:
    first = FakeOutlookItem("e-1", "Copy", message_id="<copy@example.com>")
    second = FakeOutlookItem("e-2", "Copy", message_id="<copy@example.com>")
    first.Attachments = FakeCollection(_FakeAttachment("quote.pdf", 1000))
    second.Attachments = FakeCollection(_FakeAttachment("other.pdf", 2000))

    result = _export_two_pst_copies(tmp_path, first, second)

    assert result.status == "failed"
    assert "Ambiguous" in (result.detail or "")
    assert not any((tmp_path / "exports").glob("*.msg"))


def test_fully_identical_copies_are_still_ambiguous(tmp_path: Path) -> None:
    # #53 ruling 5: the tool never guesses which copy is the original.
    first = FakeOutlookItem("e-1", "Copy", message_id="<copy@example.com>")
    second = FakeOutlookItem("e-2", "Copy", message_id="<copy@example.com>")
    first.Attachments = FakeCollection(_FakeAttachment("quote.pdf", 1000))
    second.Attachments = FakeCollection(_FakeAttachment("quote.pdf", 1000))

    result = _export_two_pst_copies(tmp_path, first, second)

    assert result.status == "failed"
    assert "Ambiguous" in (result.detail or "")
    assert not any((tmp_path / "exports").glob("*.msg"))


def test_two_mounted_stores_with_the_recorded_filename_fail(tmp_path: Path) -> None:
    recorded = str(tmp_path / "old" / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path, pst_path=recorded, entry_id="entry-gone"
    )
    item = FakeOutlookItem(
        "e-x", "PST Message Subject", message_id="<msg101@example.com>"
    )
    namespace = FakeOutlookNamespace(
        [
            FakeOutlookStore(
                str(tmp_path / "a" / "archive_2024.pst"), FakeOutlookFolder("Root")
            ),
            FakeOutlookStore(
                str(tmp_path / "b" / "archive_2024.pst"),
                FakeOutlookFolder("Root", [item]),
            ),
        ]
    )

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "failed"
    assert "2" in (result.detail or "")
    assert not any((tmp_path / "exports").glob("*.msg"))


class _UnreadableFolders:
    Count = 1

    def Item(self, index: int) -> object:  # noqa: N802
        raise RuntimeError("folder offline")


def test_unreadable_folder_on_recorded_path_fails_instead_of_not_found(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path, pst_path=pst_file, entry_id="entry-gone"
    )
    root = FakeOutlookFolder("Root", [])
    root.Folders = _UnreadableFolders()  # type: ignore[assignment]
    namespace = FakeOutlookNamespace([FakeOutlookStore(pst_file, root)])

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


# --- Route after the review cap (#53 rulings 4-5) -----------------------------


def test_pst_without_message_id_is_not_searched_beyond_its_entry_id(
    tmp_path: Path,
) -> None:
    # The stored EntryID is stale; a matching item sits in the recorded folder.
    # Ruling 4: no search by subject/sender/time, report failed (never
    # not_found), keep subject/sender/date for a manual search.
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-stale",
        message_id="",
        subject="Shared Subject",
        sent_at=_NO_ID_SENT_AT,
    )
    look_alike = FakeOutlookItem(
        "entry-other", "Shared Subject", sent_on=_NO_ID_SENT_WALL_CLOCK
    )
    root = FakeOutlookFolder("Root", [])
    root.Folders = FakeCollection(FakeOutlookFolder("Inbox", [look_alike]))
    namespace = FakeOutlookNamespace([FakeOutlookStore(pst_file, root)])

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "failed"
    assert "by hand" in (result.detail or "")
    assert result.subject == "Shared Subject"
    assert not any((tmp_path / "exports").glob("*.msg"))


def test_pst_root_folder_message_is_found_after_entry_id_goes_stale(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path, pst_path=pst_file, folder_path="/", entry_id="entry-stale"
    )
    item = FakeOutlookItem(
        "entry-new", "PST Message Subject", message_id="<msg101@example.com>"
    )
    # A same-id item in a subfolder would make the store-wide scan ambiguous;
    # the root pass must win first.
    other = FakeOutlookItem(
        "entry-sub", "PST Message Subject", message_id="<msg101@example.com>"
    )
    root = FakeOutlookFolder("Root", [item])
    root.Folders = FakeCollection(FakeOutlookFolder("Sub", [other]))
    namespace = FakeOutlookNamespace([FakeOutlookStore(pst_file, root)])

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "exported"
    assert item.saved_calls


def test_pst_without_message_id_exchange_sender_matches_by_smtp_property(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-ex",
        message_id="",
        subject="Shared Subject",
        sender_email="alice@example.com",
        sent_at=_NO_ID_SENT_AT,
    )
    item = FakeOutlookItem("entry-ex", "Shared Subject", sent_on=_NO_ID_SENT_WALL_CLOCK)
    item.SenderEmailType = "EX"
    item.SenderEmailAddress = "/o=ExchangeLabs/ou=Exchange/cn=Recipients/cn=alice"
    item.PropertyAccessor = FakeAccessor(
        {"http://schemas.microsoft.com/mapi/proptag/0x5D01001E": "alice@example.com"}
    )
    root = FakeOutlookFolder("Root", [item])
    namespace = FakeOutlookNamespace(
        [FakeOutlookStore(pst_file, root)], items_by_id={"entry-ex": item}
    )

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "exported"


def test_imap_without_message_id_encoded_subject_matches(tmp_path: Path) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        uid=42,
        message_id="",
        subject="報價單 Quote",
        sender_email="charlie@example.com",
        sent_at="2026-06-15T09:00:00+08:00",
    )
    raw = (
        b"From: Charlie <charlie@example.com>\r\n"
        b"Subject: =?utf-8?b?5aCx5YO55Zau?= Quote\r\n"
        b"Date: Mon, 15 Jun 2026 09:00:00 +0800\r\n"
        b"\r\nBody"
    )
    client = FakeImapClient(FakeImapConnection(rfc822_by_uid={42: raw}))

    result = export_original_message(
        db_path, db_id, destination_dir=tmp_path / "exports", imap_client=client
    )

    assert result.status == "exported"


def test_imap_message_found_twice_is_ambiguous(tmp_path: Path) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path, uid=999, message_id="<dup@example.com>"
    )
    raw = b"Message-ID: <dup@example.com>\r\nSubject: x\r\n\r\nBody"
    client = FakeImapClient(
        FakeImapConnection(
            rfc822_by_uid={7: raw, 8: raw},
            uids_by_header={"dup@example.com": [7, 8]},
        )
    )

    result = export_original_message(
        db_path, db_id, destination_dir=tmp_path / "exports", imap_client=client
    )

    assert result.status == "failed"
    assert "Ambiguous" in (result.detail or "")


class _RaisingReader:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    @property
    def namespace(self) -> object:
        raise self._exc


def test_outlook_not_running_is_reported_as_unavailable(tmp_path: Path) -> None:
    db_path, db_id = _seed_pst_message(tmp_path)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=_RaisingReader(RuntimeError("Outlook is not running.")),
    )

    assert result.status == "failed"
    assert "Outlook is not running" in (result.detail or "")


def test_outlook_adapter_defect_is_not_relabelled_unavailable(
    tmp_path: Path,
) -> None:
    db_path, db_id = _seed_pst_message(tmp_path)

    with pytest.raises(AttributeError):
        export_original_message(
            db_path,
            db_id,
            destination_dir=tmp_path / "exports",
            outlook_reader=_RaisingReader(AttributeError("adapter bug")),
        )


# --- Review after route change -----------------------------------------------


def test_cli_export_original_failed_prints_subject_sender_and_date(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mailattic import original_export
    from mailattic.cli import main

    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst_file,
        entry_id="entry-stale",
        message_id="",
        subject="Missing Quotation",
        sender_email="vendor@example.com",
        sent_at="2026-04-01T10:00:00+08:00",
    )
    reader = FakeOutlookReader(
        FakeOutlookNamespace([FakeOutlookStore(pst_file, FakeOutlookFolder("Root"))])
    )
    monkeypatch.setattr(original_export, "_load_default_outlook_reader", lambda: reader)

    exit_code = main(
        [
            "export-original",
            str(db_id),
            "--database",
            str(db_path),
            "--copy-to",
            str(tmp_path / "cli_exports"),
        ]
    )

    assert exit_code == 1
    err = capsys.readouterr().err
    assert "Export failed" in err
    assert "Missing Quotation" in err
    assert "vendor@example.com" in err
    assert "2026-04-01T10:00:00+08:00" in err


class _BrokenIdentityAccessor:
    def GetProperty(self, name: str) -> object:  # noqa: N802
        raise RuntimeError("property store offline")


def test_direct_hit_whose_identity_cannot_be_read_is_not_not_found(
    tmp_path: Path,
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path, pst_path=pst_file, entry_id="entry-unreadable"
    )
    item = FakeOutlookItem("entry-unreadable", "PST Message Subject")
    item.PropertyAccessor = _BrokenIdentityAccessor()  # type: ignore[assignment]
    # The item is not in any folder the scan reaches, so only the direct hit
    # saw it; its read error must still keep the result away from not_found.
    namespace = FakeOutlookNamespace(
        [FakeOutlookStore(pst_file, FakeOutlookFolder("Root"))],
        items_by_id={"entry-unreadable": item},
    )

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


# --- #53 ruling 6: not_found only when the message is really not there --------


def test_pst_not_open_in_outlook_fails_with_instruction(tmp_path: Path) -> None:
    pst_file = str(tmp_path / "missing_archive.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path, pst_path=pst_file, subject="Old Deleted Memo"
    )

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(FakeOutlookNamespace([], items_by_id={})),
    )

    assert result.status == "failed"
    assert "missing_archive.pst" in (result.detail or "")
    assert "Open" in (result.detail or "")
    assert result.subject == "Old Deleted Memo"


def test_web_archive_message_fails_with_reason(tmp_path: Path) -> None:
    db_path = initialize_database(tmp_path / "mail.db")
    conn = connect_database(db_path)
    try:
        conn.execute(
            "INSERT INTO messages (subject, sender_name, sender_email, sent_at, "
            "body_text, message_id, pst_source, folder_path, logical_locator, "
            "source_input_mode, source_requested_from, dedup_key, dedup_basis) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "Scraped Notice",
                "Vendor",
                "vendor@example.com",
                "2019-03-01T10:00:00+08:00",
                "body",
                "<scraped@example.com>",
                "archive:webmail",
                "Inbox",
                "archive-1",
                "archive",
                "archive:webmail",
                "message-id:<scraped@example.com>",
                "message-id",
            ),
        )
        conn.commit()
        db_id = conn.execute("SELECT id FROM messages").fetchone()[0]
    finally:
        conn.close()

    result = export_original_message(
        db_path, db_id, destination_dir=tmp_path / "exports"
    )

    assert result.status == "failed"
    assert "archive" in (result.detail or "").lower()
    assert result.subject == "Scraped Notice"


@pytest.mark.parametrize("missing", ["Items", "Folders"])
def test_folder_without_items_or_subfolders_is_unreadable_not_empty(
    tmp_path: Path, missing: str
) -> None:
    pst_file = str(tmp_path / "archive_2024.pst")
    db_path, db_id = _seed_pst_message(
        tmp_path, pst_path=pst_file, entry_id="entry-stale"
    )
    odd = FakeOutlookFolder(
        "Odd",
        [],
        items_missing=missing == "Items",
        folders_missing=missing == "Folders",
    )
    root = FakeOutlookFolder("Root", [], folders=[odd])
    namespace = FakeOutlookNamespace([FakeOutlookStore(pst_file, root)])

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )

    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


def _pst_bulk_lookup(
    tmp_path: Path,
    *,
    recorded_path: str = "Inbox",
    recorded_items: list[FakeOutlookItem],
    other_items: list[FakeOutlookItem],
    third_items: list[FakeOutlookItem] | None = None,
    same_name_parent: bool = False,
    other_table_error: Exception | None = None,
    items_by_id: dict[str, FakeOutlookItem] | None = None,
):
    """Export a PST message whose recorded entry id is stale, over a store of
    the recorded folder ("Inbox"), "Other", and optionally "Third"."""
    pst = str(tmp_path / "archive.pst")
    db, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst,
        folder_path=recorded_path,
        entry_id="stale",
        message_id="<target@example.com>",
    )
    recorded = FakeOutlookFolder("Inbox", recorded_items)
    other = FakeOutlookFolder("Other", other_items, table_error=other_table_error)
    children = [recorded, other]
    if same_name_parent:
        children = [FakeOutlookFolder("Root", folders=[recorded]), other]
    if third_items is not None:
        children.append(FakeOutlookFolder("Third", third_items))
    root = FakeOutlookFolder("Root", folders=children)
    namespace = FakeOutlookNamespace(
        [FakeOutlookStore(pst, root)], items_by_id=items_by_id
    )
    return export_original_message(
        db,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )


def _assert_exported_item(result, selected: str) -> None:
    assert result.status == "exported"
    assert result.dest_path is not None
    assert result.dest_path.read_bytes().endswith(selected.encode())


@pytest.mark.parametrize(
    "same_name_parent", [False, True], ids=["root_prefix", "same_name_child"]
)
def test_pst_bulk_lookup_root_prefixed_folder_path_exports_recorded_copy(
    tmp_path: Path, same_name_parent: bool
) -> None:
    result = _pst_bulk_lookup(
        tmp_path,
        recorded_path="Root/Inbox",
        same_name_parent=same_name_parent,
        recorded_items=[FakeOutlookItem("recorded", "Target", "<target@example.com>")],
        other_items=[FakeOutlookItem("other", "Target", "<target@example.com>")],
    )
    _assert_exported_item(result, "recorded")


def test_pst_bulk_lookup_moved_message_exports_the_other_folder_copy(
    tmp_path: Path,
) -> None:
    result = _pst_bulk_lookup(
        tmp_path,
        recorded_items=[],
        other_items=[FakeOutlookItem("other", "Target", "<target@example.com>")],
    )
    _assert_exported_item(result, "other")


def test_pst_bulk_lookup_normalized_message_id_exports_recorded_copy(
    tmp_path: Path,
) -> None:
    # The store holds the id without angle brackets; it still matches.
    result = _pst_bulk_lookup(
        tmp_path,
        recorded_items=[FakeOutlookItem("recorded", "Target", "target@example.com")],
        other_items=[],
    )
    _assert_exported_item(result, "recorded")


def test_pst_bulk_lookup_ambiguous_store_is_refused(tmp_path: Path) -> None:
    result = _pst_bulk_lookup(
        tmp_path,
        recorded_items=[],
        other_items=[FakeOutlookItem("other", "Target", "<target@example.com>")],
        third_items=[FakeOutlookItem("third", "Target", "<target@example.com>")],
    )
    assert result.status == "failed"
    assert result.dest_path is None
    assert "Ambiguous" in (result.detail or "")


def test_pst_bulk_lookup_ambiguous_recorded_folder_is_refused(
    tmp_path: Path,
) -> None:
    result = _pst_bulk_lookup(
        tmp_path,
        recorded_items=[
            FakeOutlookItem("recorded", "Target", "<target@example.com>"),
            FakeOutlookItem("other", "Target", "<target@example.com>"),
        ],
        other_items=[],
    )
    assert result.status == "failed"
    assert result.dest_path is None
    assert "Ambiguous" in (result.detail or "")


def test_pst_bulk_lookup_unreadable_other_folder_is_refused(tmp_path: Path) -> None:
    result = _pst_bulk_lookup(
        tmp_path,
        recorded_items=[],
        other_items=[],
        other_table_error=RuntimeError("unreadable"),
    )
    assert result.status == "failed"
    assert result.dest_path is None


def test_pst_bulk_lookup_wrong_item_on_verification_is_refused(
    tmp_path: Path,
) -> None:
    result = _pst_bulk_lookup(
        tmp_path,
        recorded_items=[FakeOutlookItem("recorded", "Target", "<target@example.com>")],
        other_items=[],
        items_by_id={
            "recorded": FakeOutlookItem("wrong", "Wrong", "<wrong@example.com>")
        },
    )
    assert result.status == "failed"
    assert result.dest_path is None


def _table_case(
    tmp_path: Path,
    items: list[FakeOutlookItem],
    message_id: str = "<target@example.com>",
    *,
    get_array: Callable[[FakeTable, int], object] | None = None,
    items_by_id: dict[str, FakeOutlookItem | None] | None = None,
):
    pst = str(tmp_path / "archive.pst")
    db, db_id = _seed_pst_message(
        tmp_path, pst_path=pst, entry_id="stale", message_id=message_id
    )
    folder = FakeOutlookFolder("Inbox", items, get_array=get_array)
    root = FakeOutlookFolder("Root", folders=[folder])
    namespace = FakeOutlookNamespace(
        [FakeOutlookStore(pst, root)], items_by_id=items_by_id
    )

    def run():
        return export_original_message(
            db,
            db_id,
            destination_dir=tmp_path / "exports",
            outlook_reader=FakeOutlookReader(namespace),
        )

    return folder, namespace, run


def test_table_columns_and_multiple_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(original_export, "_TABLE_BATCH_ROWS", 1)
    folder, _, run = _table_case(
        tmp_path,
        [
            FakeOutlookItem("a", "Other", "<other@example.com>"),
            FakeOutlookItem("b", "Target", "<target@example.com>"),
        ],
    )
    result = run()
    assert result.status == "exported"
    assert folder.table.columns == [PR_INTERNET_MESSAGE_ID, "EntryID"]
    assert folder.table.position == 2
    assert folder.table.calls == 2


def _empty_batches(table: FakeTable, count: int) -> object:
    return []


def _one_row_then_table_failure(table: FakeTable, count: int) -> object:
    if table.calls > 0:
        raise RuntimeError("table failure")
    return table.read_rows(1)


@pytest.mark.parametrize(
    "get_array",
    [_empty_batches, _one_row_then_table_failure],
    ids=["empty", "partial"],
)
def test_recorded_table_incomplete_fails(
    tmp_path: Path, get_array: Callable[[FakeTable, int], object]
) -> None:
    _, _, run = _table_case(
        tmp_path,
        [
            FakeOutlookItem("a", "Target", "<target@example.com>"),
            FakeOutlookItem("b", "Target", "<target@example.com>"),
        ],
        get_array=get_array,
    )
    result = run()
    assert result.status == "failed"
    assert result.dest_path is None


@pytest.mark.parametrize(
    ("message_id", "accessor", "expected"),
    [
        ("<target@example.com>", _UNSET, "exported"),
        (None, _NoIdAccessor(RuntimeError("unreadable property")), "failed"),
        (None, _UNSET, "not_found"),
    ],
    ids=["hidden", "error", "missing"],
)
def test_none_table_row_fallback(
    tmp_path: Path, message_id: str | None, accessor: object, expected: str
) -> None:
    item = FakeOutlookItem(
        "a", "Target", message_id, table_message_id=None, accessor=accessor
    )
    _, _, run = _table_case(tmp_path, [item])
    result = run()
    assert result.status == expected


@pytest.mark.parametrize("match", [True, False])
def test_truncated_table_id_requires_full_verification(
    tmp_path: Path, match: bool
) -> None:
    full = "<" + "a" * 260 + "@example.com>"
    item = FakeOutlookItem(
        "a",
        "Target",
        full if match else "<wrong@example.com>",
        table_message_id=full[:255],
    )
    _, _, run = _table_case(tmp_path, [item], full)
    result = run()
    # A prefix-only row whose full Message-ID differs is not the message, and
    # the rest of the store holds nothing else: not_found, as a full read says.
    assert result.status == ("exported" if match else "not_found")
    if not match:
        assert result.dest_path is None


def test_fake_namespace_only_opens_emitted_rows(tmp_path: Path) -> None:
    item = FakeOutlookItem("a", "Target", "<target@example.com>")
    folder, namespace, _ = _table_case(tmp_path, [item])
    with pytest.raises(RuntimeError):
        namespace.GetItemFromID("a")
    table = folder.GetTable()
    table.Columns.RemoveAll()
    table.Columns.Add(PR_INTERNET_MESSAGE_ID)
    table.Columns.Add("EntryID")
    table.GetArray(1)
    assert namespace.GetItemFromID("a") is item


def _single_final_batch(batch: object) -> Callable[[FakeTable, int], object]:
    """A GetArray that ends the table and hands back `batch` as given."""

    def get_array(table: FakeTable, count: int) -> object:
        table.EndOfTable = True
        return batch

    return get_array


class _RaisingRow:
    """A table row whose values cannot be read (iteration raises)."""

    def __iter__(self):
        raise RuntimeError("COM row read failed")


@pytest.mark.parametrize(
    "batch",
    [
        [("bad",)],
        [("a", "b", "c")],
        [None],
        [42],
        None,
        42,
        [_RaisingRow()],
        [{"<other@example.com>": None, "a": None}],
        [["<other@example.com>", "a"]],
    ],
    ids=[
        "one_column",
        "three_columns",
        "none_row",
        "int_row",
        "none_batch",
        "int_batch",
        "row_read_raises",
        "dict_row",
        "list_row",
    ],
)
def test_malformed_table_batch_is_unreadable_not_raised(
    tmp_path: Path, batch: object
) -> None:
    # Like every other COM read problem: a reported failure with its reason
    # (ruling 3), not an exception escaping the export.
    _, _, run = _table_case(
        tmp_path,
        [FakeOutlookItem("a", "Target", "<target@example.com>")],
        get_array=_single_final_batch(batch),
    )
    result = run()
    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


def _two_folder_case(
    tmp_path: Path,
    recorded_items: list[FakeOutlookItem],
    other_items: list[FakeOutlookItem],
    message_id: str = "<target@example.com>",
):
    pst = str(tmp_path / "archive.pst")
    db, db_id = _seed_pst_message(
        tmp_path,
        pst_path=pst,
        folder_path="Inbox",
        entry_id="stale",
        message_id=message_id,
    )
    root = FakeOutlookFolder(
        "Root",
        folders=[
            FakeOutlookFolder("Inbox", recorded_items),
            FakeOutlookFolder("Other", other_items),
        ],
    )
    namespace = FakeOutlookNamespace([FakeOutlookStore(pst, root)])
    return export_original_message(
        db,
        db_id,
        destination_dir=tmp_path / "exports",
        outlook_reader=FakeOutlookReader(namespace),
    )


def _hidden_copy(entry_id: str, message_id: str = "<target@example.com>"):
    """A real copy whose Message-ID the table cannot give (shows as None)."""
    return FakeOutlookItem(entry_id, "Target", message_id, table_message_id=None)


@pytest.mark.parametrize("hidden_in", ["recorded", "other"])
def test_copy_hidden_from_table_still_counts_toward_ambiguity(
    tmp_path: Path, hidden_in: str
) -> None:
    visible = FakeOutlookItem("visible", "Target", "<target@example.com>")
    copy = _hidden_copy("hidden")
    if hidden_in == "recorded":
        # Ruling 5: two matches inside the recorded folder are ambiguous.
        result = _two_folder_case(tmp_path, [visible, copy], [])
    else:
        # Moved message: one table hit plus one hidden copy elsewhere.
        result = _two_folder_case(tmp_path, [], [visible, copy])
    assert result.status == "failed"
    assert result.dest_path is None
    assert "Ambiguous" in (result.detail or "")


def test_hidden_copy_in_recorded_folder_wins_over_copy_elsewhere(
    tmp_path: Path,
) -> None:
    # Ruling 5's exception: exactly one match in the recorded folder is
    # exported even though another copy exists elsewhere in the PST.
    result = _two_folder_case(
        tmp_path,
        [_hidden_copy("recorded")],
        [FakeOutlookItem("other", "Target", "<target@example.com>")],
    )
    assert result.status == "exported"
    assert result.dest_path is not None
    assert result.dest_path.read_bytes().endswith(b"recorded")


def test_truncated_rows_sharing_a_prefix_export_the_full_match(
    tmp_path: Path,
) -> None:
    full = "<" + "a" * 260 + "@example.com>"
    right = FakeOutlookItem("right", "Target", full, table_message_id=full[:255])
    wrong = FakeOutlookItem(
        "wrong", "Target", full[:255] + "zz@example.com>", table_message_id=full[:255]
    )
    result = _two_folder_case(tmp_path, [wrong, right], [], full)
    assert result.status == "exported"
    assert result.dest_path is not None
    assert result.dest_path.read_bytes().endswith(b"right")


def test_rejected_prefix_row_in_recorded_folder_falls_back_to_store(
    tmp_path: Path,
) -> None:
    full = "<" + "a" * 260 + "@example.com>"
    decoy = FakeOutlookItem(
        "decoy", "Target", full[:255] + "zz@example.com>", table_message_id=full[:255]
    )
    result = _two_folder_case(
        tmp_path, [decoy], [FakeOutlookItem("other", "Target", full)], full
    )
    assert result.status == "exported"
    assert result.dest_path is not None
    assert result.dest_path.read_bytes().endswith(b"other")


def test_none_row_that_outlook_returns_as_nothing_is_not_not_found(
    tmp_path: Path,
) -> None:
    item = _hidden_copy("ghost")
    # GetItemFromID gives None, no raise
    _, _, run = _table_case(tmp_path, [item], items_by_id={"ghost": None})
    result = run()
    assert result.status == "failed"
    assert result.dest_path is None


def test_table_hit_without_store_id_is_confirmed(tmp_path: Path) -> None:
    _, namespace, run = _table_case(
        tmp_path, [FakeOutlookItem("a", "Target", "<target@example.com>")]
    )
    del namespace.Stores.Item(1).StoreID
    assert run().status == "exported"


# --- #71 route after the review cap: "not the target" needs positive proof ----
# A row is set aside unopened only when the table gives a plain, untruncated,
# non-blank string that differs from the target. Every other shape -- the ones
# listed here and any not yet seen -- must be opened or counted as unreadable,
# so it can never turn into not_found (ruling 3) or hide a copy (ruling 5).

_LONG_OTHER = "<" + "b" * 250 + "@example.com>"
_UNTRUSTED_TABLE_VALUES = {
    "none": None,
    "empty": "",
    "blank": "  \t",
    "brackets_only": "<>",
    "bytes": b"<target@example.com>",
    "empty_bytes": b"",
    "zero": 0,
    "hresult": -2147221233,
    "false": False,
    "error_object": RuntimeError("table cell error"),
    "tuple": ("<target@example.com>",),
    "long_other": _LONG_OTHER,
}


@pytest.mark.parametrize("shape", list(_UNTRUSTED_TABLE_VALUES))
def test_untrusted_table_value_is_opened_not_skipped(
    tmp_path: Path, shape: str
) -> None:
    target = FakeOutlookItem(
        "a",
        "Target",
        "<target@example.com>",
        table_message_id=_UNTRUSTED_TABLE_VALUES[shape],
    )
    _, _, run = _table_case(tmp_path, [target])
    result = run()
    assert result.status == "exported"
    assert result.dest_path is not None


@pytest.mark.parametrize("shape", list(_UNTRUSTED_TABLE_VALUES))
def test_untrusted_table_value_counts_toward_ambiguity(
    tmp_path: Path, shape: str
) -> None:
    visible = FakeOutlookItem("visible", "Target", "<target@example.com>")
    copy = FakeOutlookItem(
        "copy",
        "Target",
        "<target@example.com>",
        table_message_id=_UNTRUSTED_TABLE_VALUES[shape],
    )
    result = _two_folder_case(tmp_path, [], [visible, copy])
    assert result.status == "failed"
    assert "Ambiguous" in (result.detail or "")


@pytest.mark.parametrize("entry", [None, "", "   ", 0, b"a"])
def test_untrusted_row_without_usable_entry_id_is_unreadable(
    tmp_path: Path, entry: object
) -> None:
    item = FakeOutlookItem(
        "a",
        "Target",
        "<target@example.com>",
        table_message_id="",
        table_entry_id=entry,
    )
    _, _, run = _table_case(tmp_path, [item])
    result = run()
    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


@pytest.mark.parametrize("entry", [None, "", "   "])
def test_exact_table_hit_that_cannot_be_opened_does_not_export_another_copy(
    tmp_path: Path, entry: object
) -> None:
    # The recorded folder's table says the message is here, but the row has no
    # usable EntryID: a copy elsewhere must not be exported in its place.
    here = FakeOutlookItem(
        "here", "Target", "<target@example.com>", table_entry_id=entry
    )
    result = _two_folder_case(
        tmp_path, [here], [FakeOutlookItem("other", "Target", "<target@example.com>")]
    )
    assert result.status == "failed"
    assert result.dest_path is None


@pytest.mark.parametrize(
    "outcome",
    ["no_accessor", KeyError("x"), IndexError(0), None, 0, b"<x@example.com>"],
    ids=["no_accessor", "key_error", "index_error", "none", "int", "bytes"],
)
def test_opened_item_with_unreadable_identity_is_not_not_found(
    tmp_path: Path, outcome: object
) -> None:
    item = FakeOutlookItem("a", "Target", "<target@example.com>", table_message_id=None)
    opened = FakeOutlookItem(
        "a",
        "Target",
        accessor=None if outcome == "no_accessor" else _NoIdAccessor(outcome),
    )
    _, _, run = _table_case(tmp_path, [item], items_by_id={"a": opened})
    result = run()
    assert result.status == "failed"
    assert result.dest_path is None


def test_item_without_message_id_is_verified_different(tmp_path: Path) -> None:
    # Real Outlook gives "" for an item that has no Message-ID: that item is
    # really not the target, so a store holding only it is not_found.
    _, _, run = _table_case(tmp_path, [FakeOutlookItem("sent", "Sent mail")])
    assert run().status == "not_found"


def test_duplicated_row_hiding_another_item_is_unreadable(tmp_path: Path) -> None:
    # Row count matches Items.Count, but one row is listed twice and the
    # target never appears: the listing does not show every item was seen.
    other = FakeOutlookItem("other", "Other", "<other@example.com>")
    target = FakeOutlookItem("target", "Target", "<target@example.com>")
    _, _, run = _table_case(
        tmp_path,
        [other, target],
        get_array=_single_final_batch(
            (("<other@example.com>", "other"), ("<other@example.com>", "other"))
        ),
    )
    result = run()
    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


def test_other_message_row_without_entry_id_is_unreadable(tmp_path: Path) -> None:
    item = FakeOutlookItem("a", "Other", "<other@example.com>", table_entry_id="")
    _, _, run = _table_case(tmp_path, [item])
    result = run()
    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


@pytest.mark.parametrize("where", ["recorded", "other"])
def test_table_missing_rows_against_item_count_is_unreadable(
    tmp_path: Path, where: str
) -> None:
    hidden = FakeOutlookItem(
        "ghost", "Target", "<target@example.com>", omit_from_table=True
    )
    if where == "recorded":
        result = _two_folder_case(tmp_path, [hidden], [])
    else:
        result = _two_folder_case(tmp_path, [], [hidden])
    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")


def test_table_missing_rows_blocks_recorded_folder_export(tmp_path: Path) -> None:
    visible = FakeOutlookItem("visible", "Target", "<target@example.com>")
    hidden = FakeOutlookItem(
        "ghost", "Target", "<target@example.com>", omit_from_table=True
    )
    result = _two_folder_case(tmp_path, [visible, hidden], [])
    assert result.status == "failed"
    assert result.dest_path is None
    assert "not found" not in (result.detail or "").lower()
    assert "uniqueness" in (result.detail or "").lower()


def test_imap_message_moved_to_another_folder_exports(tmp_path: Path) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="INBOX",
        uid=42,
        message_id="<moved42@mailattic.test>",
        subject="Moved IMAP Message",
    )
    moved_eml = (
        b"Message-ID: <moved42@mailattic.test>\r\n"
        b"From: alice@example.com\r\n"
        b"Subject: Moved IMAP Message\r\n"
        b"\r\n"
        b"Moved body content.\r\n"
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Archive", "Archive", "/"),
            ImapFolder("Sent", "Sent", "/"),
        ],
        folder_rfc822_by_uid={"Archive": {99: moved_eml}},
        folder_uids_by_header={"Archive": {"moved42@mailattic.test": [99]}},
    )
    imap_client = FakeImapClient(fake_conn)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=imap_client,
    )

    assert result.status == "exported"
    assert result.dest_path is not None
    assert Path(result.dest_path).read_bytes() == moved_eml


def test_imap_recorded_uid_empty_then_full_search_is_not_found(
    tmp_path: Path,
) -> None:
    # The recorded UID is left to the Message-ID search; when that search
    # reads every folder and finds nothing, the message is really gone.
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="INBOX",
        uid=42,
        message_id="<stale42@mailattic.test>",
        subject="Stale UID",
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={42: b""},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Archive", "Archive", "/"),
        ],
    )
    imap_client = FakeImapClient(fake_conn)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=imap_client,
    )

    assert result.status == "not_found"


def test_imap_other_folder_empty_fetch_fails_not_found(tmp_path: Path) -> None:
    # A SEARCH hit whose FETCH returns no bytes was not read, so the result
    # cannot be not_found (#53 ruling 3).
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="INBOX",
        uid=42,
        message_id="<empty42@mailattic.test>",
        subject="Empty Fetch",
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Archive", "Archive", "/"),
        ],
        folder_rfc822_by_uid={"Archive": {99: b""}},
        folder_uids_by_header={"Archive": {"empty42@mailattic.test": [99]}},
    )
    imap_client = FakeImapClient(fake_conn)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=imap_client,
    )

    assert result.status == "failed"
    assert result.dest_path is None


def test_imap_message_moved_to_trash_still_exports(tmp_path: Path) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="INBOX",
        uid=42,
        message_id="<trashed42@mailattic.test>",
        subject="Trashed IMAP Message",
    )
    trashed_eml = (
        b"Message-ID: <trashed42@mailattic.test>\r\n"
        b"From: alice@example.com\r\n"
        b"Subject: Trashed IMAP Message\r\n"
        b"\r\n"
        b"Still on server in Trash.\r\n"
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Trash", "Trash", "/"),
        ],
        folder_rfc822_by_uid={"Trash": {7: trashed_eml}},
        folder_uids_by_header={"Trash": {"trashed42@mailattic.test": [7]}},
    )
    imap_client = FakeImapClient(fake_conn)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=imap_client,
    )

    assert result.status == "exported"
    assert result.dest_path is not None
    assert Path(result.dest_path).read_bytes() == trashed_eml


def test_imap_message_in_multiple_other_folders_is_ambiguous(
    tmp_path: Path,
) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="INBOX",
        uid=42,
        message_id="<ambig42@mailattic.test>",
        subject="Secret Subject",
    )
    copy_eml = (
        b"Message-ID: <ambig42@mailattic.test>\r\n"
        b"From: alice@example.com\r\n"
        b"Subject: Secret Subject\r\n"
        b"\r\n"
        b"Secret Body Content\r\n"
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Archive", "Archive", "/"),
            ImapFolder("Sent", "Sent", "/"),
        ],
        folder_rfc822_by_uid={
            "Archive": {11: copy_eml},
            "Sent": {22: copy_eml},
        },
        folder_uids_by_header={
            "Archive": {"ambig42@mailattic.test": [11]},
            "Sent": {"ambig42@mailattic.test": [22]},
        },
    )
    imap_client = FakeImapClient(fake_conn)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=imap_client,
    )

    assert result.status == "failed"
    assert result.dest_path is None
    detail = result.detail or ""
    assert "Ambiguous" in detail
    assert "Archive" in detail
    assert "Sent" in detail
    assert "Secret Subject" not in detail
    assert "Secret Body Content" not in detail


def test_imap_other_folder_select_failure_fails_not_found(
    tmp_path: Path,
) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="INBOX",
        uid=42,
        message_id="<selfail42@mailattic.test>",
        subject="Select Fail Other",
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Archive", "Archive", "/"),
            ImapFolder("Broken", "Broken", "/"),
        ],
        select_errors={
            "Broken": imaplib.IMAP4.error("NO folder Broken unavailable"),
        },
    )
    imap_client = FakeImapClient(fake_conn)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=imap_client,
    )

    assert result.status == "failed"
    assert result.dest_path is None
    assert "Broken" in (result.detail or "")


def test_imap_skipped_listings_nonempty_with_zero_hits_fails(
    tmp_path: Path,
) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="INBOX",
        uid=42,
        message_id="<skipped42@mailattic.test>",
        subject="Skipped Listing",
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Archive", "Archive", "/"),
        ],
        skipped_listings=["Undecodable folder name &bad-"],
    )
    imap_client = FakeImapClient(fake_conn)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=imap_client,
    )

    assert result.status == "failed"
    assert result.dest_path is None
    assert "could not be decoded" in (result.detail or "")


def test_imap_all_folders_searched_zero_hits_returns_not_found(
    tmp_path: Path,
) -> None:
    db_path, db_id = _seed_imap_message(
        tmp_path,
        folder_name="INBOX",
        uid=42,
        message_id="<gone42@mailattic.test>",
        subject="Really Gone",
    )
    fake_conn = FakeImapConnection(
        rfc822_by_uid={},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Archive", "Archive", "/"),
            ImapFolder("Drafts", "Drafts", "/"),
            ImapFolder("Trash", "Trash", "/"),
        ],
    )
    imap_client = FakeImapClient(fake_conn)

    result = export_original_message(
        db_path,
        db_id,
        destination_dir=tmp_path / "exports",
        imap_client=imap_client,
    )

    assert result.status == "not_found"
    assert result.dest_path is None


# --- programming errors inside the IMAP lookup propagate (#177) ---------------

_LOOKUP_EML = (
    b"Message-ID: <lookup@example.com>\r\n"
    b"From: charlie@example.com\r\n"
    b"Subject: Lookup\r\n"
    b"\r\n"
    b"Body\r\n"
)

_LOOKUP_ENV = {
    "IMAP_HOST": "imap.example.com",
    "IMAP_PORT": "993",
    "IMAP_USER": "me@example.com",
    "IMAP_PASSWORD": "placeholder",
}

# route -> (failing client call, folder selected or being selected, has a recorded
# UID, folder that holds the Message-ID hit)
_LOOKUP_ROUTES: dict[str, tuple[str, str | None, bool, str | None]] = {
    "select-recorded": ("select_folder", "INBOX", False, None),
    "select-other": ("select_folder", "Archive", False, None),
    "search-recorded": ("search_uids_by_message_id", "INBOX", False, None),
    "search-other": ("search_uids_by_message_id", "Archive", False, None),
    "list": ("list_folders", None, False, None),
    "fetch-recorded-uid": ("fetch_rfc822", "INBOX", True, None),
    "fetch-recorded-hit": ("fetch_rfc822", "INBOX", False, "INBOX"),
    "fetch-other-hit": ("fetch_rfc822", "Archive", False, "Archive"),
}


class _FailingImapClient(FakeImapClient):
    """Raises *error* from one client call, optionally in one folder only."""

    def __init__(
        self,
        connection: FakeImapConnection,
        call: str,
        folder: str | None,
        error: Exception,
    ) -> None:
        super().__init__(connection)
        self._failing = (call, folder)
        self._error = error

    def _fail_on(self, call: str, folder: str | None) -> None:
        failing_call, failing_folder = self._failing
        if call == failing_call and failing_folder in (None, folder):
            raise self._error

    def select_folder(self, folder_name: str) -> None:
        self._fail_on("select_folder", folder_name)
        super().select_folder(folder_name)

    def search_uids_by_message_id(self, term: str) -> list[int]:
        self._fail_on("search_uids_by_message_id", self._conn.selected_folder)
        return super().search_uids_by_message_id(term)

    def fetch_rfc822(self, uid: int) -> bytes:
        self._fail_on("fetch_rfc822", self._conn.selected_folder)
        return super().fetch_rfc822(uid)

    def list_folders(self) -> list[Any]:
        self._fail_on("list_folders", None)
        return super().list_folders()


def _lookup_case(
    route: str,
    error: Exception | None = None,
    *,
    eml: bytes = _LOOKUP_EML,
    message_id: str | None = "<lookup@example.com>",
) -> tuple[dict[str, object], FakeImapClient]:
    """A stored IMAP message and a client whose lookup reaches *route*."""
    call, folder, has_uid, hit_folder = _LOOKUP_ROUTES[route]
    hits = {hit_folder: {"lookup@example.com": [7]}} if hit_folder else {}
    connection = FakeImapConnection(
        rfc822_by_uid={7: eml},
        folders=[
            ImapFolder("INBOX", "INBOX", "/"),
            ImapFolder("Archive", "Archive", "/"),
        ],
        folder_uids_by_header={"INBOX": {}, "Archive": {}, **hits},
    )
    client = (
        FakeImapClient(connection)
        if error is None
        else _FailingImapClient(connection, call, folder, error)
    )
    message: dict[str, object] = {
        "id": 1,
        "message_id": message_id,
        "subject": "Lookup",
        "sender_email": "charlie@example.com",
        "sent_at": "2026-06-15T09:00:00+08:00",
        "source_input_mode": "maildir",
        "folder_path": "INBOX",
        "logical_locator": "INBOX/uid-7" if has_uid else "",
    }
    return message, client


def _assert_lookup_propagates(
    entry_point: str,
    message: dict[str, object],
    client: FakeImapClient,
    error: Exception,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = tmp_path / "original.eml"
    monkeypatch.setattr(
        original_export, "_load_default_imap_client", lambda *a, **k: client
    )
    with pytest.raises(type(error)) as raised:
        if entry_point == "fetcher":
            imap_original_fetcher(_LOOKUP_ENV, client_factory=lambda _env: client)(
                message
            )
        elif entry_point == "export-injected":
            export_from_imap(message, destination, imap_client=client)
        else:
            export_from_imap(message, destination)

    assert raised.value is error
    assert not list(tmp_path.iterdir())
    assert client.close_calls == (0 if entry_point == "export-injected" else 1)


_ENTRY_POINTS = ["fetcher", "export-injected", "export-default"]


@pytest.mark.parametrize("entry_point", _ENTRY_POINTS)
@pytest.mark.parametrize("error_type", [TypeError, AttributeError])
@pytest.mark.parametrize("route", list(_LOOKUP_ROUTES))
def test_imap_client_programming_error_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    error_type: type[Exception],
    entry_point: str,
) -> None:
    error = error_type("programming bug")
    message, client = _lookup_case(route, error)

    _assert_lookup_propagates(
        entry_point, message, client, error, tmp_path, monkeypatch
    )


@pytest.mark.parametrize("entry_point", _ENTRY_POINTS)
@pytest.mark.parametrize("error_type", [TypeError, AttributeError])
@pytest.mark.parametrize(
    "route", ["fetch-recorded-uid", "fetch-recorded-hit", "fetch-other-hit"]
)
def test_imap_verification_programming_error_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    error_type: type[Exception],
    entry_point: str,
) -> None:
    error = error_type("programming bug")
    message, client = _lookup_case(route)

    def broken(_rfc822: bytes, _message: object) -> bool:
        raise error

    monkeypatch.setattr(original_export, "_verify_imap_rfc822", broken)

    _assert_lookup_propagates(
        entry_point, message, client, error, tmp_path, monkeypatch
    )


@pytest.mark.parametrize("error_type", [RuntimeError, ValueError])
@pytest.mark.parametrize(
    ("route", "status", "detail"),
    [
        ("select-recorded", "failed", "Failed to SELECT folder 'INBOX'"),
        ("select-other", "failed", "Failed to SELECT folder 'Archive'"),
        ("search-recorded", "failed", "IMAP SEARCH failed"),
        ("search-other", "failed", "Folder 'Archive': IMAP SEARCH failed"),
        ("list", "failed", "Failed to list IMAP folders"),
        ("fetch-recorded-uid", "not_found", "not found"),
        ("fetch-recorded-hit", "failed", "could not be read"),
        ("fetch-other-hit", "failed", "could not be read"),
    ],
)
def test_imap_client_refusal_keeps_its_outcome(
    tmp_path: Path,
    route: str,
    status: str,
    detail: str,
    error_type: type[Exception],
) -> None:
    message, client = _lookup_case(route, error_type("refused"))

    result = export_from_imap(message, tmp_path / "original.eml", imap_client=client)

    assert result.status == status
    assert detail in (result.detail or "")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "error", [OSError("reset"), EOFError("closed"), imaplib.IMAP4.abort("gone")]
)
@pytest.mark.parametrize(
    ("route", "detail"),
    [
        ("select-recorded", "Failed to SELECT folder 'INBOX'"),
        ("list", "Failed to list IMAP folders"),
    ],
)
def test_imap_connection_error_at_select_or_list_is_a_failure(
    tmp_path: Path, route: str, detail: str, error: Exception
) -> None:
    message, client = _lookup_case(route, error)

    result = export_from_imap(message, tmp_path / "original.eml", imap_client=client)

    assert result.status == "failed"
    assert detail in (result.detail or "")


# Header values the stdlib parser raises on: IndexError and RecursionError.
_UNPARSABLE_HEADERS = {
    "index-error": b"From: a,\t\r\n :*ks_c_5601-1987]\r\n\r\n",
    "recursion-error": b"From: " + b"(" * 5000 + b"\r\n\r\n",
}


# The policy hands such a header back as its raw string (#209), so the candidate
# is read and compared like any other one.
@pytest.mark.parametrize(
    ("route", "eml", "message_id", "status", "detail"),
    [
        # Without a Message-ID the From header is compared (recorded UID only).
        (
            "fetch-recorded-uid",
            _UNPARSABLE_HEADERS["index-error"],
            None,
            "failed",
            "has no Message-ID",
        ),
        (
            "fetch-recorded-uid",
            _UNPARSABLE_HEADERS["recursion-error"],
            None,
            "failed",
            "has no Message-ID",
        ),
        # A search hit is verified by its Message-ID header.
        (
            "fetch-other-hit",
            b"Message-ID: " + b"(" * 5000 + b"\r\n\r\n",
            "<lookup@example.com>",
            "not_found",
            "not found",
        ),
        # The stdlib parser raises UnboundLocalError on this Message-ID.
        *(
            (
                route,
                b"Message-ID: <a@[ >\r\n\r\n",
                "<lookup@example.com>",
                "not_found",
                "not found",
            )
            for route in ("fetch-recorded-uid", "fetch-recorded-hit", "fetch-other-hit")
        ),
    ],
    ids=[
        "from-index-error",
        "from-recursion-error",
        "hit-recursion-error",
        "recorded-uid-unbound-local",
        "recorded-hit-unbound-local",
        "other-hit-unbound-local",
    ],
)
def test_imap_invalid_header_data_is_not_this_message(
    tmp_path: Path,
    route: str,
    eml: bytes,
    message_id: str | None,
    status: str,
    detail: str,
) -> None:
    message, client = _lookup_case(route, eml=eml, message_id=message_id)

    result = export_from_imap(message, tmp_path / "original.eml", imap_client=client)

    assert result.status == status
    assert detail in (result.detail or "")
    assert not list(tmp_path.iterdir())


def test_imap_unparsable_message_id_equal_to_the_stored_one_exports(
    tmp_path: Path,
) -> None:
    eml = b"Message-ID: <a@[ >\r\nSubject: Lookup\r\n\r\nBody\r\n"
    message, client = _lookup_case("fetch-recorded-uid", eml=eml, message_id="<a@[ >")

    result = export_from_imap(message, tmp_path / "original.eml", imap_client=client)

    assert result.status == "exported"
    assert (tmp_path / "original.eml").read_bytes() == eml


def test_imap_non_ascii_malformed_message_id_matches_its_own_mail(
    tmp_path: Path,
) -> None:
    eml = "Message-ID: <a@[ 中>\r\nSubject: Lookup\r\n\r\nBody\r\n".encode()
    message, client = _lookup_case("fetch-recorded-uid", eml=eml, message_id="<a@[ 中>")

    result = export_from_imap(message, tmp_path / "original.eml", imap_client=client)

    assert result.status == "exported"
    assert (tmp_path / "original.eml").read_bytes() == eml


def test_imap_from_that_parseaddr_raises_on_is_unreadable(tmp_path: Path) -> None:
    # The policy degrades this From; `parseaddr` then recurses into it again.
    eml = b"From: " + b"(" * 5000 + b")" * 5000 + b"\r\n\r\n"
    message, client = _lookup_case("fetch-recorded-uid", eml=eml, message_id=None)

    result = export_from_imap(message, tmp_path / "original.eml", imap_client=client)

    assert result.status == "failed"
    assert "could not be read" in (result.detail or "")
    assert not list(tmp_path.iterdir())


def test_imap_date_parsing_type_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = TypeError("programming bug")
    message, client = _lookup_case("fetch-recorded-uid", message_id=None)

    def broken(_value: str) -> datetime:
        raise error

    monkeypatch.setattr(original_export, "parsedate_to_datetime", broken)

    _assert_lookup_propagates(
        "export-injected", message, client, error, tmp_path, monkeypatch
    )


# --- #240: a failed IMAP connection says why, without the settings' contents ---

_CONNECT_ACCOUNT = "mailbox.owner@example.com"
_CONNECT_PASSWORD = 'Pa\\ss"w0rd'
_CONNECT_HOST = "imap.example.test"


def _configure_imap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: bytes | None
) -> None:
    """Point the config at a settings file; ``None`` leaves the file missing."""
    env_file = tmp_path / "imap-settings"
    if settings is not None:
        env_file.write_bytes(settings)
    config = tmp_path / "config.toml"
    config.write_text(
        f"imap_env_file = {json.dumps(str(env_file))}\n", encoding="utf-8"
    )
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))


def _imap_settings(**overrides: str) -> bytes:
    values = {
        "IMAP_HOST": _CONNECT_HOST,
        "IMAP_PORT": "993",
        "IMAP_USER": _CONNECT_ACCOUNT,
        "IMAP_PASSWORD": _CONNECT_PASSWORD,
        **overrides,
    }
    return "".join(f"{key}={value}\n" for key, value in values.items()).encode()


def _fake_imap_server(
    monkeypatch: pytest.MonkeyPatch,
    *,
    connect_error: Exception | None = None,
    login_error: Exception | None = None,
) -> None:
    class FakeServer:
        def __init__(self, **_kwargs: object) -> None:
            if connect_error is not None:
                raise connect_error

        def login(self, _user: str, _password: str) -> None:
            assert login_error is not None
            raise login_error

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeServer)


def _export_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> str:
    from mailattic.cli import main

    db_path, db_id = _seed_imap_message(tmp_path)
    exit_code = main(
        [
            "export-original",
            str(db_id),
            "--database",
            str(db_path),
            "--copy-to",
            str(tmp_path / "exports"),
        ]
    )
    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    return captured.err


def test_export_names_the_reason_the_server_was_unreachable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _configure_imap(tmp_path, monkeypatch, _imap_settings())
    _fake_imap_server(
        monkeypatch, connect_error=ConnectionRefusedError(10061, "refused by peer")
    )

    err = _export_failure(tmp_path, capsys)

    assert "ConnectionRefusedError" in err
    assert "refused by peer" in err


@pytest.mark.parametrize(
    ("server", "reason"),
    [
        pytest.param(
            {
                "login_error": imaplib.IMAP4.error(
                    b"[AUTHENTICATIONFAILED] Mailbox.Owner@example.com rejected"
                )
            },
            "AUTHENTICATIONFAILED",
            id="login-refused-naming-the-account",
        ),
        pytest.param(
            {
                "login_error": imaplib.IMAP4.error(
                    "LOGIN command error: BAD "
                    + str([b'unexpected mailbox.owner "Pa\\\\ss\\"w0rd"'])
                )
            },
            "IMAP4.error",
            id="login-command-echoed-back",
        ),
        pytest.param(
            {
                "login_error": imaplib.IMAP4.error(
                    b"[UNAVAILABLE] unknown domain example.com"
                )
            },
            "UNAVAILABLE",
            id="only-the-account-domain-echoed",
        ),
        pytest.param(
            {"login_error": imaplib.IMAP4.error(b'bad token near "w0rd" [w0rd]')},
            "IMAP4.error",
            id="only-the-end-of-the-password-echoed",
        ),
        pytest.param(
            {"login_error": imaplib.IMAP4.abort(b"BYE mailbox%2Eowner%40example.com")},
            "IMAP4.abort",
            id="account-echoed-percent-encoded",
        ),
        pytest.param(
            {
                "login_error": UnicodeEncodeError(
                    "ascii", "\u5bc6", 0, 1, "ordinal not in range(128)"
                )
            },
            "UnicodeEncodeError",
            id="password-not-ascii",
        ),
        pytest.param(
            {
                "connect_error": ssl.SSLCertVerificationError(
                    1, f"certificate is not valid for '{_CONNECT_HOST}'"
                )
            },
            "SSLCertVerificationError",
            id="certificate-names-the-host",
        ),
    ],
)
def test_connection_failure_never_shows_account_password_or_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    server: dict[str, Exception],
    reason: str,
) -> None:
    _configure_imap(tmp_path, monkeypatch, _imap_settings())
    _fake_imap_server(monkeypatch, **server)

    err = _export_failure(tmp_path, capsys)

    # The lines after it describe the mail, whose sender shares the account's domain.
    failure = err.splitlines()[0]
    assert failure.startswith("Export failed: ")
    assert reason in failure
    shown = failure.casefold()
    for secret in (
        "mailbox",
        "example.com",
        "w0rd",
        "5bc6",
        "\u5bc6",
        _CONNECT_HOST,
    ):
        assert secret not in shown


@pytest.mark.parametrize(
    ("settings", "reason", "content"),
    [
        (_imap_settings(IMAP_PORT="99x3"), "ValueError", "99x3"),
        (_imap_settings(IMAP_SECURITY="pl41n"), "ValueError", "pl41n"),
        (b"IMAP_PASSWORD=\xb1K\n", "UnicodeDecodeError", "0xb1"),
    ],
    ids=["port", "security", "not-utf-8"],
)
def test_unusable_imap_settings_are_reported_without_their_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    settings: bytes,
    reason: str,
    content: str,
) -> None:
    _configure_imap(tmp_path, monkeypatch, settings)
    _fake_imap_server(monkeypatch)

    err = _export_failure(tmp_path, capsys)

    assert reason in err
    assert content not in err


def test_missing_imap_settings_are_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _configure_imap(tmp_path, monkeypatch, _imap_settings(IMAP_PASSWORD=""))
    _fake_imap_server(monkeypatch)

    assert "IMAP_PASSWORD" in _export_failure(tmp_path, capsys)


def test_missing_imap_settings_file_is_named_as_the_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _configure_imap(tmp_path, monkeypatch, None)

    assert "settings file was not found" in _export_failure(tmp_path, capsys)


def test_programming_error_while_connecting_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = TypeError("programming bug")
    _configure_imap(tmp_path, monkeypatch, _imap_settings())
    _fake_imap_server(monkeypatch, connect_error=error)
    message, _client = _lookup_case("fetch-recorded-uid")

    with pytest.raises(TypeError) as raised:
        export_from_imap(message, tmp_path / "original.eml")

    assert raised.value is error
