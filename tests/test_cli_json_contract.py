"""The JSON output contract of `search --json` and `sync-imap --pre-task --json` (#283).

Each test drives ``mailattic.cli.main``; only the IMAP client is faked. Fields
listed in docs/cli-reference.md are compared by value and type, so renaming or
removing one turns a test red. Fields outside that list are never looked at.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.identity import add_self_address
from mailattic.imap_state import database_lock_path, hold_sync_locks
from mailattic.models import build_normalized_message
from mailattic.storage import (
    connect_database,
    initialize_database,
    persist_message,
    record_sync_run_end,
    record_sync_run_start,
)
from tests.test_imap_native import _TEST_ENV, _FakeNativeClient
from tests.test_query import _TEST_SOURCE


def guaranteed(payload: dict, expected: dict) -> None:
    """Every expected key is present with that value and exactly that type."""
    assert expected.keys() <= payload.keys(), expected.keys() - payload.keys()
    for key, value in expected.items():
        assert (type(payload[key]), payload[key]) == (type(value), value), key


# ---------------------------------------------------------------------------
# search --json
# ---------------------------------------------------------------------------


@pytest.fixture
def mail_database(tmp_path: Path) -> Path:
    """One mail with every field filled, one with every nullable field empty."""
    path = initialize_database(tmp_path / "mail.db")
    full = {
        "subject": "Alpha order",
        "sender": {"name": "Alice", "email": "alice@example.com"},
        "to": [{"name": "Bob", "email": "bob@example.com"}, {"name": "Team"}],
        "cc": [{"email": "carol@example.com"}],
        "bcc": [{"name": "Dan", "email": "dan@example.com"}],
        "sent_at": "2026-03-02T09:30:00+08:00",
        "body_text": "Body of the order.",
        "message_id": "<alpha@example.com>",
        "in_reply_to": "<root@example.com>",
        "references": "<first@example.com> <root@example.com>",
        "attachments": [{"attachment_name": "quote.pdf"}],
    }
    connection = connect_database(path)
    try:
        for locator, raw in (("full", full), ("empty", {})):
            persist_message(
                connection,
                build_normalized_message(
                    raw,
                    source=_TEST_SOURCE,
                    folder_path="Inbox",
                    logical_locator=locator,
                ),
            )
        add_self_address(connection, "alice@example.com")
        connection.commit()
    finally:
        connection.close()
    return path


def search(capsys, database: Path, *flags: str) -> list[dict]:
    assert main(["search", "--database", str(database), "--json", *flags]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("flags", [(), ("--full-body",)])
def test_search_guaranteed_fields(mail_database, capsys, flags) -> None:
    filled, empty = search(capsys, mail_database, *flags)

    guaranteed(
        filled,
        {
            "id": 1,
            "message_id": "<alpha@example.com>",
            "sent_at": "2026-03-02T09:30:00+08:00",
            "sent_at_epoch": 1772415000,
            "direction": "outbound",
            "sender_name": "Alice",
            "sender_email": "alice@example.com",
            "subject": "Alpha order",
        },
    )
    guaranteed(filled["attachments"][0], {"attachment_name": "quote.pdf"})
    guaranteed(
        empty,
        {
            "id": 2,
            "message_id": None,
            "sent_at": None,
            "sent_at_epoch": None,
            "direction": None,
            "sender_name": None,
            "sender_email": None,
            "subject": "",
            "attachments": [],
        },
    )


def test_search_full_body_guaranteed_fields(mail_database, capsys) -> None:
    filled, empty = search(capsys, mail_database, "--full-body")

    guaranteed(
        filled,
        {
            "rendered_body_text": "Body of the order.",
            "in_reply_to": "<root@example.com>",
            "references": "<first@example.com> <root@example.com>",
            "to": [
                {"name": "Bob", "email": "bob@example.com"},
                {"name": "Team", "email": None},
            ],
            "cc": [{"name": None, "email": "carol@example.com"}],
            "bcc": [{"name": "Dan", "email": "dan@example.com"}],
        },
    )
    assert type(filled["dedup_key"]) is str and filled["dedup_key"]
    guaranteed(
        empty,
        {
            "rendered_body_text": "",
            "in_reply_to": None,
            "references": None,
            "to": [],
            "cc": [],
            "bcc": [],
        },
    )


def test_search_inbound_direction_and_zero_hits(mail_database, capsys) -> None:
    connection = connect_database(mail_database)
    try:
        connection.execute("DELETE FROM self_addresses")
        connection.commit()
    finally:
        connection.close()

    guaranteed(search(capsys, mail_database)[0], {"direction": "inbound"})
    assert search(capsys, mail_database, "--sender", "nobody@example.com") == []


def test_search_errors_exit_2_without_json(tmp_path: Path, capsys) -> None:
    missing = ["search", "--database", str(tmp_path / "none.db"), "--json"]

    assert main(missing) == 2
    assert capsys.readouterr().out.startswith("Database file was not found")


# ---------------------------------------------------------------------------
# sync-imap --pre-task --json
# ---------------------------------------------------------------------------


@pytest.fixture
def sync_argv(tmp_path: Path, monkeypatch) -> list[str]:
    """`sync-imap --pre-task --json` against a fake server with no folders."""
    env_file = tmp_path / "contract-test.env"
    env_file.write_text(
        "".join(f"{key}={value}\n" for key, value in _TEST_ENV.items()),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "mailattic.imap_native.NativeImapClient",
        lambda env: _FakeNativeClient(folders=[]),
    )
    return [
        "sync-imap",
        "--pre-task",
        "--json",
        "--database",
        str(tmp_path / "mail.db"),
        "--env-file",
        str(env_file),
        "--maildir-root",
        str(tmp_path / "maildir"),
        "--log-dir",
        str(tmp_path / "logs"),
    ]


def pre_task(capsys, argv: list[str], exit_code: int = 0) -> dict:
    assert main(argv) == exit_code
    return json.loads(capsys.readouterr().out)


def record_run(
    tmp_path: Path, age: timedelta, outcome: str = "completed", **failure: str
) -> str:
    """Record one finished run that ended *age* ago; return that end time."""
    ended_at = datetime.now(tz=UTC) - age
    connection = connect_database(initialize_database(tmp_path / "mail.db"))
    try:
        record_sync_run_start(connection, started_at=ended_at - timedelta(seconds=10))
        record_sync_run_end(connection, ended_at=ended_at, outcome=outcome, **failure)
    finally:
        connection.close()
    return ended_at.isoformat()


SYNCED_OK = {
    "status": "synced",
    "exit_code": 0,
    "failure_stage": None,
    "failure_message": None,
    "attachments_recovered": 0,
    "attachments_still_failing": 0,
    "attachments_source_missing": 0,
}

SKIPPED_OK = {
    "status": "skipped",
    "last_sync_failed": False,
    "last_sync_exit_code": 0,
    "last_sync_failure_stage": None,
    "last_sync_failure_message": None,
}


def test_pre_task_synced_then_skipped(sync_argv, capsys) -> None:
    first = pre_task(capsys, sync_argv)
    guaranteed(first, SYNCED_OK | {"last_sync_at": None})

    second = pre_task(capsys, sync_argv)
    guaranteed(second, SKIPPED_OK)
    assert datetime.fromisoformat(second["last_sync_at"]).tzinfo is not None
    assert type(second["elapsed_seconds"]) is float


def test_pre_task_synced_failure_exits_1(sync_argv, monkeypatch, capsys) -> None:
    def unreachable(env: object) -> object:
        raise OSError("connection refused")

    monkeypatch.setattr("mailattic.imap_native.NativeImapClient", unreachable)
    error = "OSError: connection refused"

    guaranteed(
        pre_task(capsys, sync_argv, exit_code=1),
        {
            "status": "synced",
            "exit_code": 1,
            "failure_stage": "connect",
            "failure_message": error,
        },
    )
    # The next call reports that failure under different keys, and exits 0.
    guaranteed(
        pre_task(capsys, sync_argv),
        {
            "status": "skipped",
            "last_sync_failed": True,
            "last_sync_exit_code": 1,
            "last_sync_failure_stage": "connect",
            "last_sync_failure_message": error,
        },
    )


def test_pre_task_skipped_reports_the_recorded_run(
    tmp_path: Path, sync_argv, capsys
) -> None:
    ended_at = record_run(tmp_path, timedelta(minutes=4))

    guaranteed(pre_task(capsys, sync_argv), SKIPPED_OK | {"last_sync_at": ended_at})


def test_pre_task_skipped_while_another_sync_runs(
    tmp_path: Path, sync_argv, capsys
) -> None:
    initialize_database(tmp_path / "mail.db")
    with hold_sync_locks(database_lock_path(tmp_path / "mail.db")):
        outcome = pre_task(capsys, sync_argv)

    guaranteed(
        outcome,
        {
            "status": "skipped",
            "last_sync_at": None,
            "elapsed_seconds": None,
            "last_sync_failed": True,
            "last_sync_exit_code": None,
            "last_sync_failure_stage": "in_progress",
        },
    )
    assert type(outcome["last_sync_failure_message"]) is str


def test_pre_task_synced_after_unreadable_record_adds_last_sync_keys(
    tmp_path: Path, sync_argv, capsys
) -> None:
    ended_at = record_run(tmp_path, timedelta(hours=1))
    connection = connect_database(tmp_path / "mail.db")
    try:
        record_sync_run_start(connection, started_at=datetime.now(tz=UTC))
        connection.execute("UPDATE sync_state SET started_at = 'not-a-time'")
        connection.commit()
    finally:
        connection.close()

    guaranteed(
        pre_task(capsys, sync_argv),
        SKIPPED_OK | SYNCED_OK | {"last_sync_at": ended_at},
    )


def test_pre_task_failed_before_syncing(tmp_path: Path, sync_argv, capsys) -> None:
    (tmp_path / "contract-test.env").unlink()

    outcome = pre_task(capsys, sync_argv, exit_code=1)

    guaranteed(outcome, {"status": "failed", "exit_code": 1})
    assert outcome["error"].startswith("Environment file was not found")


def test_pre_task_usage_error_exits_2_without_json(sync_argv, capsys) -> None:
    assert main([*sync_argv, "--allow-bulk-fetch"]) == 2
    assert capsys.readouterr().out == ""
