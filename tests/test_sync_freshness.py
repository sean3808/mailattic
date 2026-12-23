"""How fresh a database is, answered by that database alone (#241).

Every scenario goes through what an agent calls: ``pre_task_sync_imap`` and the
stderr line of a zero-hit ``bes search``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mailattic.cli import main
from mailattic.imap_native import sync_native
from mailattic.imap_runtime import SyncExecutionResult, _append_sync_log
from mailattic.imap_sync import pre_task_sync_imap
from mailattic.query import get_sync_status
from mailattic.storage import (
    initialize_database,
    record_sync_run_end,
    record_sync_run_start,
)
from tests.test_imap_native import _TEST_ENV, _FakeNativeClient

NOW = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)
_DONE = SyncExecutionResult(
    pulled_messages=0,
    folder_count=1,
    candidate_messages=0,
    inserted_messages=0,
    deduplicated_messages=0,
    failure_count=0,
    exit_code=0,
)
_SKIPPED_KEYS = {
    "status",
    "last_sync_at",
    "elapsed_seconds",
    "last_sync_failed",
    "last_sync_exit_code",
    "last_sync_failure_stage",
    "last_sync_failure_message",
}
_STATUS_KEYS = {
    "last_sync_started_at",
    "last_sync_ended_at",
    "last_sync_status",
    "latest_message_at",
}

# The table and the statements of `bes` before #241, typed out on purpose:
# an installed older `bes` keeps running them against the same database.
_OLD_TABLE = """
CREATE TABLE sync_state (
    sync_key TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('running', 'completed', 'failed'))
)
"""
_OLD_START = """
INSERT INTO sync_state (sync_key, started_at, ended_at, outcome)
VALUES (?, ?, NULL, 'running')
ON CONFLICT(sync_key) DO UPDATE SET
    started_at = excluded.started_at,
    ended_at = NULL,
    outcome = 'running'
"""
_OLD_END = "UPDATE sync_state SET ended_at = ?, outcome = ? WHERE sync_key = ?"


def _ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


def _record(database: Path, outcome: str, ended_at: datetime, **failure: str) -> None:
    with closing(sqlite3.connect(database)) as connection:
        record_sync_run_start(connection, started_at=ended_at - timedelta(minutes=1))
        if outcome != "running":
            record_sync_run_end(
                connection, ended_at=ended_at, outcome=outcome, **failure
            )


def _old_bes_run(database: Path, outcome: str, ended_at: datetime) -> None:
    started_at = (ended_at - timedelta(minutes=1)).isoformat()
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(_OLD_START, ["native_sync", started_at])
        if outcome != "running":
            connection.execute(_OLD_END, [ended_at.isoformat(), outcome, "native_sync"])
        connection.commit()


@pytest.fixture
def logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The configured log directory; every run in it succeeded just now."""
    log_dir = tmp_path / "logs"
    config = tmp_path / "config.toml"
    config.write_text(f"log_dir = {json.dumps(str(log_dir))}\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    _append_sync_log(log_dir=log_dir, start_at=_ago(3), end_at=_ago(2), result=_DONE)
    return log_dir


@pytest.fixture
def run_sync(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock(return_value=_DONE)
    monkeypatch.setattr("mailattic.imap_sync.run_sync_imap", mock)
    return mock


@pytest.fixture
def pre_task(logs: Path, run_sync: MagicMock):
    def call(database: Path) -> dict[str, object]:
        return pre_task_sync_imap(database_path=database, log_dir=logs, now=NOW)

    return call


def _zero_hit_line(database: Path, capsys: pytest.CaptureFixture[str]) -> str:
    assert main(["search", "--database", str(database)]) == 0
    return capsys.readouterr().err


# --- The database answers, not this machine's log ---------------------------


def test_never_synced_database_is_not_fresh_because_of_a_log(
    tmp_path: Path, pre_task, capsys
) -> None:
    database = initialize_database(tmp_path / "mail.db")

    outcome = pre_task(database)

    assert outcome["status"] == "synced"
    assert outcome["last_sync_at"] is None
    line = _zero_hit_line(database, capsys)
    assert "never recorded; no successful sync recorded" in line
    assert "archive may be incomplete" in line


def test_restored_backup_is_as_old_as_its_own_last_sync(
    tmp_path: Path, pre_task, capsys
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(database, "completed", _ago(24 * 60))
    backup = tmp_path / "backup.db"
    with (
        closing(sqlite3.connect(database)) as source,
        closing(sqlite3.connect(backup)) as target,
    ):
        source.backup(target)
    _record(database, "completed", _ago(2))
    assert pre_task(database)["status"] == "skipped"

    for leftover in ("mail.db-wal", "mail.db-shm"):
        (tmp_path / leftover).unlink(missing_ok=True)
    backup.replace(database)
    outcome = pre_task(database)

    assert outcome["status"] == "synced"
    assert outcome["last_sync_at"] == _ago(24 * 60).isoformat()
    line = _zero_hit_line(database, capsys)
    assert "2026-10-13 23:00:00" in line
    assert "2026-10-14" not in line


# --- What counts as a success -----------------------------------------------


@pytest.mark.parametrize(
    ("run", "failed", "exit_code", "stage"),
    [
        ({}, False, 0, None),
        ({"folder": "INBOX"}, False, 0, None),
        ({"fail_on_uid": 2}, True, 1, "sync"),
        ({"bulk_threshold": 1}, True, 1, "bulk_guard"),
        ({"unreachable": True}, True, 1, "connect"),
    ],
    ids=["clean", "one-folder", "stopped-at-uid", "bulk-guarded", "unreachable"],
)
def test_each_kind_of_finished_run(
    tmp_path: Path, logs: Path, run_sync: MagicMock, run, failed, exit_code, stage
) -> None:
    def client(env: object) -> _FakeNativeClient:
        if run.get("unreachable"):
            raise OSError("connection refused")
        return _FakeNativeClient(
            search_map={"INBOX": [1, 2, 3]}, fail_on_uid=run.get("fail_on_uid")
        )

    database = tmp_path / "mail.db"
    result = sync_native(
        env=_TEST_ENV,
        database_path=database,
        maildir_root=tmp_path / "maildir",
        state_path=tmp_path / ".imap_watermarks.json",
        log_dir=tmp_path / "other-logs",
        client_factory=client,
        folder=run.get("folder"),
        bulk_threshold=run.get("bulk_threshold", 500),
    )

    outcome = pre_task_sync_imap(database_path=database, log_dir=logs)

    run_sync.assert_not_called()
    assert set(outcome) == _SKIPPED_KEYS
    assert outcome["status"] == "skipped"
    assert outcome["last_sync_failed"] is failed
    assert outcome["last_sync_exit_code"] == exit_code == result.exit_code
    assert outcome["last_sync_failure_stage"] == stage
    assert outcome["last_sync_failure_message"] == result.failure_message
    status = get_sync_status(database, read_only=True)
    assert set(status) == _STATUS_KEYS
    assert status["last_sync_status"] == ("failed" if failed else "completed")
    assert outcome["last_sync_at"] == status["last_sync_ended_at"]


def test_interrupted_run_keeps_the_earlier_success_and_says_so(
    tmp_path: Path, pre_task, run_sync: MagicMock, capsys
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(database, "completed", _ago(5))
    _record(database, "running", _ago(1))

    outcome = pre_task(database)

    run_sync.assert_not_called()
    assert set(outcome) == _SKIPPED_KEYS
    assert outcome["last_sync_at"] == _ago(5).isoformat()
    assert outcome["last_sync_failed"] is True
    assert outcome["last_sync_exit_code"] is None
    assert outcome["last_sync_failure_stage"] == "unfinished"
    assert set(get_sync_status(database, read_only=True)) == _STATUS_KEYS
    line = _zero_hit_line(database, capsys)
    assert "2026-10-14 22:55:00" in line
    assert "last sync did not complete" in line


def test_interrupted_run_without_a_recent_success_syncs_again(
    tmp_path: Path, pre_task
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(database, "running", _ago(1))

    assert pre_task(database)["status"] == "synced"


def test_failed_run_starts_the_interval_but_not_the_success_time(
    tmp_path: Path, pre_task, run_sync: MagicMock, capsys
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(database, "completed", _ago(24 * 60))
    _record(database, "failed", _ago(4), failure_stage="connect")

    outcome = pre_task(database)

    run_sync.assert_not_called()
    assert outcome["last_sync_at"] == _ago(4).isoformat()
    assert outcome["last_sync_failed"] is True
    line = _zero_hit_line(database, capsys)
    assert "2026-10-13 23:00:00" in line
    assert "last sync failed" in line


def test_success_ends_an_earlier_failure(
    tmp_path: Path, pre_task, run_sync: MagicMock, capsys
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(database, "failed", _ago(6), failure_stage="connect")
    _record(database, "completed", _ago(4))

    outcome = pre_task(database)

    run_sync.assert_not_called()
    assert outcome["last_sync_failed"] is False
    assert outcome["last_sync_failure_stage"] is None
    assert "archive may be incomplete" not in _zero_hit_line(database, capsys)


# --- An older `bes` on the same database -------------------------------------


@pytest.mark.parametrize("known_success", [None, 60])
def test_success_of_an_older_bes_never_makes_the_database_fresher(
    tmp_path: Path, pre_task, known_success: int | None
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    if known_success is not None:
        _record(database, "completed", _ago(known_success))
    _old_bes_run(database, "completed", _ago(2))

    outcome = pre_task(database)

    assert outcome["status"] == "synced"
    expected = None if known_success is None else _ago(known_success).isoformat()
    assert outcome["last_sync_at"] == expected


@pytest.mark.parametrize(
    ("outcome", "last_sync_at", "stage"),
    [("failed", _ago(2), None), ("running", _ago(9), "unfinished")],
)
def test_unsuccessful_run_of_an_older_bes_is_not_a_clean_skip(
    tmp_path: Path, pre_task, capsys, outcome: str, last_sync_at: datetime, stage
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(database, "completed", _ago(9))
    _old_bes_run(database, outcome, _ago(2))

    result = pre_task(database)

    assert result["status"] == "skipped"
    assert result["last_sync_failed"] is True
    assert result["last_sync_at"] == last_sync_at.isoformat()
    assert result["last_sync_failure_stage"] == stage
    line = _zero_hit_line(database, capsys)
    assert "2026-10-14 22:51:00" in line
    assert "archive may be incomplete" in line


def test_failure_of_an_older_bes_does_not_borrow_an_earlier_reason(
    tmp_path: Path, pre_task
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(
        database,
        "failed",
        _ago(9),
        failure_stage="bulk_guard",
        failure_message="'INBOX': too many",
    )
    _old_bes_run(database, "failed", _ago(2))

    outcome = pre_task(database)

    assert outcome["last_sync_at"] == _ago(2).isoformat()
    assert outcome["last_sync_exit_code"] == 1
    assert outcome["last_sync_failure_stage"] is None
    assert outcome["last_sync_failure_message"] is None


def test_success_of_an_older_bes_does_not_clear_a_known_failure(
    tmp_path: Path, pre_task
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(database, "failed", _ago(9), failure_stage="connect")
    _old_bes_run(database, "completed", _ago(2))

    outcome = pre_task(database)

    assert outcome["last_sync_at"] == _ago(9).isoformat()
    assert outcome["last_sync_failed"] is True


# --- A database an older `bes` made ------------------------------------------


@pytest.mark.parametrize("has_table", [False, True])
def test_reads_work_on_an_older_database_and_leave_it_as_it_is(
    tmp_path: Path, pre_task, capsys, has_table: bool
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("DROP TABLE sync_state")
        if has_table:
            connection.execute(_OLD_TABLE)
        connection.commit()
    if has_table:
        _old_bes_run(database, "completed", _ago(2))

    def columns() -> list[str]:
        with closing(sqlite3.connect(database)) as connection:
            return [r[1] for r in connection.execute("PRAGMA table_info(sync_state)")]

    before = columns()

    assert "never recorded" in _zero_hit_line(database, capsys)
    assert pre_task(database)["status"] == "synced"  # the sync itself is a mock
    status = get_sync_status(database, read_only=True)
    assert set(status) == _STATUS_KEYS
    assert status["last_sync_status"] == ("completed" if has_table else "never_synced")
    assert columns() == before

    initialize_database(database)
    assert pre_task(database)["status"] == "synced"
    assert get_sync_status(database, read_only=True) == status


# --- A record that cannot be read --------------------------------------------


def test_unreadable_database_prints_a_skip_without_a_time(
    tmp_path: Path, logs: Path, run_sync: MagicMock, capsys
) -> None:
    database = tmp_path / "broken.db"
    database.write_bytes(b"this is not an sqlite database")

    code = main(
        ["sync-imap", "--pre-task", "--database", str(database), "--log-dir", str(logs)]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "last sync status unknown" in out
    assert "None" not in out


@pytest.mark.parametrize("column", ["last_success_ended_at", "last_failure"])
def test_garbage_in_a_new_column_is_replaced_by_a_sync(
    tmp_path: Path, pre_task, column: str
) -> None:
    database = initialize_database(tmp_path / "mail.db")
    _record(database, "completed", _ago(60))
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(f"UPDATE sync_state SET {column} = 'not-a-value'")
        connection.commit()

    assert pre_task(database)["status"] == "synced"
