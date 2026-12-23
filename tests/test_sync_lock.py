"""One writing sync per database and per progress mirror (#191)."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.imap_native import ImapFolder
from mailattic.imap_runtime import SyncExecutionResult
from mailattic.imap_state import database_lock_path, hold_sync_locks
from mailattic.imap_sync import pre_task_sync_imap, run_sync_imap
from mailattic.storage import (
    initialize_database,
    record_sync_run_end,
    record_sync_run_start,
)

_MESSAGES = 3
_IN_PROGRESS = "another sync is running"

# A real `bes sync-imap` process with a fake IMAP server. Events are files:
# `constructed` = an IMAP client was built, `fetching` = the first fetch is in
# flight (the sync then holds until `release` appears).
_CHILD = """
import sys, time
from pathlib import Path

import mailattic.imap_native as imap_native
import mailattic.imap_sync as imap_sync
from mailattic.cli import main

events = Path(sys.argv[1])
hold = sys.argv[2] == "hold"
count = int(sys.argv[3])


class Fake:
    def __init__(self, env):
        (events / "constructed").touch()

    def list_folders(self):
        return [imap_native.ImapFolder("INBOX", "INBOX", "/", listed=True)]

    def get_uidvalidity(self, name):
        return 1

    def select_folder(self, name):
        pass

    def search_uids_after(self, watermark):
        return [u for u in range(1, count + 1) if u > (watermark or 0)]

    def fetch_rfc822(self, uid):
        if hold and uid == 1:
            (events / "fetching").touch()
            deadline = time.monotonic() + 90
            while not (events / "release").exists():
                if time.monotonic() > deadline:
                    raise RuntimeError("never released")
                time.sleep(0.02)
        return (
            f"From: a@example.test\\r\\nTo: b@example.test\\r\\nSubject: s{uid}\\r\\n"
            f"Message-ID: <{uid}@example.test>\\r\\n"
            "Date: Mon, 21 Dec 2026 10:00:00 +0800\\r\\n\\r\\nbody\\r\\n"
        ).encode()

    def close(self):
        pass


imap_native.NativeImapClient = Fake
imap_sync.NativeImapClient = Fake
sys.exit(main(sys.argv[4:]))
"""


class _Mailbox:
    """The paths of one sync target: database, progress mirror, logs."""

    def __init__(self, root: Path, database: str = "a.db", maildir: str = "a") -> None:
        self.root = root
        self.database = root / database
        self.maildir = root / f"maildir-{maildir}"
        self.log_dir = root / "logs"
        self.env_file = root / ".env.acct"
        self.env_file.write_text(
            "IMAP_HOST=mail.mailattic.test\n"
            "IMAP_PORT=993\n"
            "IMAP_USER=b@example.test\n"
            "IMAP_PASSWORD=placeholder\n"
            "IMAP_ACCOUNT_NAME=acct\n",
            encoding="utf-8",
        )
        self.mirror = self.maildir / "acct" / ".imap_watermarks.json"

    def argv(self, *extra: str) -> list[str]:
        return [
            "sync-imap",
            "--database",
            str(self.database),
            "--env-file",
            str(self.env_file),
            "--maildir-root",
            str(self.maildir),
            "--log-dir",
            str(self.log_dir),
            *extra,
        ]


def _spawn(events: Path, mode: str, argv: list[str]) -> subprocess.Popen[str]:
    events.mkdir(exist_ok=True)
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(events), mode, str(_MESSAGES), *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def _finish(process: subprocess.Popen[str]) -> tuple[int, str]:
    out, err = process.communicate(timeout=120)
    return process.returncode, out + err


@contextmanager
def _running_sync(mailbox: _Mailbox):
    """A sync held mid-fetch in its own process; released and reaped on exit."""
    events = mailbox.root / "holder"
    process = _spawn(events, "hold", mailbox.argv())
    try:
        deadline = time.monotonic() + 60
        while not (events / "fetching").exists():
            assert process.poll() is None, _finish(process)
            assert time.monotonic() < deadline, "first sync never started fetching"
            time.sleep(0.02)
        yield process
    finally:
        (events / "release").touch()
        if process.poll() is None:
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()


def _rows(database: Path, sql: str) -> list[tuple]:
    connection = sqlite3.connect(database)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def _record_recent_success(mailbox: _Mailbox) -> None:
    ended_at = datetime.now(UTC) - timedelta(minutes=2)
    connection = sqlite3.connect(initialize_database(mailbox.database))
    try:
        record_sync_run_start(connection, started_at=ended_at)
        record_sync_run_end(connection, ended_at=ended_at, outcome="completed")
    finally:
        connection.close()


def _trace(mailbox: _Mailbox) -> tuple:
    """Everything a skipped run must leave untouched."""
    files = {
        str(path.relative_to(mailbox.root)): path.read_bytes()
        for top in (mailbox.log_dir, mailbox.maildir)
        for path in top.rglob("*")
        if path.is_file() and not path.name.endswith(".lock")
    }
    return _rows(mailbox.database, "SELECT * FROM sync_state"), files


def _message_ids(database: Path) -> list[str]:
    return sorted(r[0] for r in _rows(database, "SELECT message_id FROM messages"))


def test_second_sync_skips_while_the_first_runs(tmp_path: Path) -> None:
    mailbox = _Mailbox(tmp_path)
    with _running_sync(mailbox) as first:
        before = _trace(mailbox)
        events = tmp_path / "second"
        code, output = _finish(_spawn(events, "run", mailbox.argv()))

        assert code == 0, output
        assert _IN_PROGRESS in output
        assert "may not be current" in output
        assert "started 20" in output
        assert not (events / "constructed").exists()
        assert _trace(mailbox) == before
    code, output = _finish(first)

    assert code == 0, output
    assert len(_message_ids(mailbox.database)) == _MESSAGES
    assert len(set(_message_ids(mailbox.database))) == _MESSAGES


@pytest.mark.parametrize(
    ("database", "maildir"),
    [("a.db", "b"), ("b.db", "a")],
    ids=["same-database", "same-mirror"],
)
def test_sharing_either_side_excludes(
    tmp_path: Path, database: str, maildir: str
) -> None:
    with _running_sync(_Mailbox(tmp_path)):
        second = _Mailbox(tmp_path, database, maildir)
        code, output = _finish(_spawn(tmp_path / "second", "run", second.argv()))

    assert code == 0, output
    assert _IN_PROGRESS in output
    assert not (tmp_path / "second" / "constructed").exists()


def test_unrelated_syncs_both_complete(tmp_path: Path) -> None:
    other = _Mailbox(tmp_path, "b.db", "b")
    with _running_sync(_Mailbox(tmp_path)) as first:
        code, output = _finish(_spawn(tmp_path / "second", "run", other.argv()))
        assert code == 0, output
        assert _IN_PROGRESS not in output
    code, output = _finish(first)

    assert code == 0, output
    assert len(_message_ids(other.database)) == _MESSAGES


def test_killed_sync_does_not_block_the_next_one(tmp_path: Path) -> None:
    mailbox = _Mailbox(tmp_path)
    with _running_sync(mailbox) as first:
        first.kill()
        first.wait(timeout=60)

    code, output = _finish(_spawn(tmp_path / "second", "run", mailbox.argv()))

    assert code == 0, output
    assert _IN_PROGRESS not in output
    assert len(_message_ids(mailbox.database)) == _MESSAGES


def test_full_resync_refuses_before_prompt_and_connection(tmp_path: Path) -> None:
    mailbox = _Mailbox(tmp_path)
    mailbox.mirror.parent.mkdir(parents=True)
    mailbox.mirror.write_text('{"INBOX\\u0000/\\u00001": 0}', encoding="utf-8")
    with _running_sync(mailbox):
        mirror = mailbox.mirror.read_bytes()
        events = tmp_path / "second"
        code, output = _finish(_spawn(events, "run", mailbox.argv("--full-resync")))

        assert code == 1, output
        assert _IN_PROGRESS in output
        assert "Continue?" not in output
        assert not (events / "constructed").exists()
        assert mailbox.mirror.read_bytes() == mirror


def test_full_resync_holds_the_lock_while_asking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mailbox = _Mailbox(tmp_path)
    monkeypatch.setattr("mailattic.imap_sync.NativeImapClient", _EmptyServer)
    during_prompt: list[tuple[int, str]] = []

    def answer_no(prompt: str) -> str:
        during_prompt.append(
            _finish(_spawn(tmp_path / "second", "run", mailbox.argv()))
        )
        return "n"

    monkeypatch.setattr("builtins.input", answer_no)

    assert main(mailbox.argv("--full-resync")) == 0
    code, output = during_prompt[0]
    assert code == 0, output
    assert _IN_PROGRESS in output


@pytest.mark.parametrize("recent", [False, True], ids=["no-record", "recent-record"])
def test_pre_task_json_reports_in_progress(tmp_path: Path, recent: bool) -> None:
    mailbox = _Mailbox(tmp_path)
    if recent:
        _record_recent_success(mailbox)
    with _running_sync(mailbox):
        before = _trace(mailbox)
        code, output = _finish(
            _spawn(tmp_path / "second", "run", mailbox.argv("--pre-task", "--json"))
        )
        assert _trace(mailbox) == before

    assert code == 0, output
    assert not (tmp_path / "second" / "constructed").exists()
    payload = json.loads(output)
    assert set(payload) == {
        "status",
        "last_sync_at",
        "elapsed_seconds",
        "last_sync_failed",
        "last_sync_exit_code",
        "last_sync_failure_stage",
        "last_sync_failure_message",
    }
    assert payload["status"] == "skipped"
    assert payload["last_sync_failed"] is True
    assert payload["last_sync_exit_code"] is None
    assert payload["last_sync_failure_stage"] == "in_progress"
    assert _IN_PROGRESS in payload["last_sync_failure_message"]
    assert (payload["last_sync_at"] is not None) is recent
    assert (payload["elapsed_seconds"] is not None) is recent


def test_pre_task_text_reports_in_progress(tmp_path: Path, capsys) -> None:
    mailbox = _Mailbox(tmp_path)
    with _running_sync(mailbox):
        code = main(mailbox.argv("--pre-task"))

    output = capsys.readouterr().out
    assert code == 0
    assert _IN_PROGRESS in output
    assert "exit code: 0" in output


def test_python_api_sees_the_running_sync(tmp_path: Path) -> None:
    mailbox = _Mailbox(tmp_path)
    paths = {
        "database_path": mailbox.database,
        "env_file": mailbox.env_file,
        "maildir_root": mailbox.maildir,
        "log_dir": mailbox.log_dir,
    }
    _record_recent_success(mailbox)
    with _running_sync(mailbox):
        with pytest.raises(RuntimeError, match=_IN_PROGRESS):
            run_sync_imap(**paths)
        outcome = pre_task_sync_imap(**paths)

    assert outcome["last_sync_failure_stage"] == "in_progress"


def test_dry_run_ignores_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    mailbox = _Mailbox(tmp_path)
    monkeypatch.setattr("mailattic.imap_sync.NativeImapClient", _EmptyServer)
    with _running_sync(mailbox):
        code = main(mailbox.argv("--dry-run"))

    assert code == 0
    assert "dry-run estimated" in capsys.readouterr().out


@pytest.mark.parametrize("side", ["database", "mirror"])
@pytest.mark.parametrize("mode", [(), ("--pre-task",), ("--full-resync",)])
def test_unopenable_lock_file_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    side: str,
    mode: tuple[str, ...],
) -> None:
    mailbox = _Mailbox(tmp_path)
    mailbox.mirror.parent.mkdir(parents=True)
    mailbox.mirror.write_text("{}", encoding="utf-8")
    blocked = (
        mailbox.database.with_name(mailbox.database.name + ".sync-lock")
        if side == "database"
        else mailbox.mirror.with_name(mailbox.mirror.name + ".lock")
    )
    blocked.mkdir()  # a directory where the lock file belongs cannot be opened
    monkeypatch.setattr("mailattic.imap_sync.NativeImapClient", _EmptyServer)
    monkeypatch.setattr("mailattic.imap_native.NativeImapClient", _EmptyServer)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    code = main(mailbox.argv(*mode))

    captured = capsys.readouterr()
    assert code != 0
    assert "lock file" in captured.out + captured.err
    assert _IN_PROGRESS not in captured.out + captured.err
    assert mailbox.mirror.read_text(encoding="utf-8") == "{}"
    assert not mailbox.database.exists()
    assert not mailbox.log_dir.exists()


def test_full_resync_holds_the_lock_while_syncing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mailbox = _Mailbox(tmp_path)
    monkeypatch.setattr("mailattic.imap_sync.NativeImapClient", _EmptyServer)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    during_sync: list[tuple[int, str]] = []

    def sync_while_another_tries(**kwargs) -> SyncExecutionResult:
        during_sync.append(_finish(_spawn(tmp_path / "second", "run", mailbox.argv())))
        return SyncExecutionResult(0, 0, 0, 0, 0, 0, 0)

    monkeypatch.setattr("mailattic.imap_sync.sync_native", sync_while_another_tries)

    assert main(mailbox.argv("--full-resync")) == 0
    code, output = during_sync[0]
    assert code == 0, output
    assert _IN_PROGRESS in output


def test_failing_lock_call_is_an_error_not_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    mailbox = _Mailbox(tmp_path)

    def broken(*args: object) -> None:
        raise OSError(errno.EINVAL, "locking unavailable")

    monkeypatch.setattr(
        "msvcrt.locking" if sys.platform == "win32" else "fcntl.flock", broken
    )
    monkeypatch.setattr("mailattic.imap_native.NativeImapClient", _EmptyServer)

    code = main(mailbox.argv())

    output = "".join(capsys.readouterr())
    assert code != 0
    assert "cannot lock sync lock file" in output
    assert _IN_PROGRESS not in output
    assert not mailbox.database.exists()


def test_unwritable_lock_file_is_reported_as_a_lock_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    mailbox = _Mailbox(tmp_path)

    def disk_full(*args: object) -> None:
        raise OSError(errno.ENOSPC, "no space left")

    monkeypatch.setattr("os.ftruncate", disk_full)

    code = main(mailbox.argv("--full-resync"))

    output = "".join(capsys.readouterr())
    assert code != 0
    assert "cannot write sync lock file" in output
    assert "cannot count messages" not in output


@pytest.mark.parametrize("side", ["database", "mirror"])
def test_unopenable_lock_file_fails_the_pre_task_gate(
    tmp_path: Path, capsys, side: str
) -> None:
    mailbox = _Mailbox(tmp_path)
    _record_recent_success(mailbox)
    mailbox.mirror.parent.mkdir(parents=True)
    blocked = (
        mailbox.database.with_name(mailbox.database.name + ".sync-lock")
        if side == "database"
        else mailbox.mirror.with_name(mailbox.mirror.name + ".lock")
    )
    blocked.mkdir()

    code = main(mailbox.argv("--pre-task"))

    output = "".join(capsys.readouterr())
    assert code != 0
    assert "cannot open sync lock file" in output


def test_lock_released_during_the_retries_does_not_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    mailbox = _Mailbox(tmp_path)
    monkeypatch.setattr("mailattic.imap_native.NativeImapClient", _EmptyServer)
    holder = hold_sync_locks(database_lock_path(mailbox.database))
    holder.__enter__()
    released: list[bool] = []

    def release_at_first_pause(seconds: float) -> None:
        if not released:
            holder.__exit__(None, None, None)
            released.append(True)

    monkeypatch.setattr("time.sleep", release_at_first_pause)

    code = main(mailbox.argv())

    output = capsys.readouterr().out
    assert released
    assert code == 0, output
    assert _IN_PROGRESS not in output


def test_retries_on_a_held_lock_stay_under_half_a_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    mailbox = _Mailbox(tmp_path)
    pauses: list[float] = []
    with hold_sync_locks(database_lock_path(mailbox.database)):
        monkeypatch.setattr("time.sleep", pauses.append)
        code = main(mailbox.argv())

    assert code == 0
    assert _IN_PROGRESS in capsys.readouterr().out
    assert 0 < sum(pauses) < 0.5


class _EmptyServer:
    def __init__(self, env) -> None:
        pass

    def list_folders(self) -> list[ImapFolder]:
        return []

    def close(self) -> None:
        pass
