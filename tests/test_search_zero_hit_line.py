from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.storage import initialize_database, record_sync_run_start
from tests.test_query import _seed_single_message


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    database = initialize_database(tmp_path / "mail.db")
    logs = tmp_path / "logs"
    logs.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(f"log_dir = {json.dumps(str(logs))}\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    return database, logs


def write_log(logs: Path, *lines: str) -> None:
    (logs / "mbsync-20261014.log").write_text("\n".join(lines), encoding="utf-8")


SUCCESS = "start=2026-10-14T14:00:00+00:00 end=2026-10-14T15:00:00+00:00 exit=0"
FAILURE = "start=2026-10-14T15:01:00+00:00 end=2026-10-14T15:02:00+00:00 exit=1"


@pytest.mark.parametrize("flags", [[], ["--json"], ["--json", "--full-body"]])
def test_zero_hits_reports_success_time(archive, capsys, flags) -> None:
    database, logs = archive
    write_log(logs, SUCCESS)
    assert main(["search", "--database", str(database), *flags]) == 0
    captured = capsys.readouterr()
    assert len(captured.err.splitlines()) == 1
    assert "2026-10-14 23:00:00" in captured.err
    assert "archive may be incomplete" not in captured.err
    if "--json" in flags:
        assert json.loads(captured.out) == []
    else:
        assert captured.out == ""


def test_results_at_limit_zero_report_cut(archive, capsys) -> None:
    database, logs = archive
    write_log(logs, SUCCESS)
    _seed_single_message(
        database,
        label="Example",
        sender_email="sender@example.com",
        sent_at="2026-10-14T12:00:00+00:00",
        locator="Inbox/1",
    )
    assert main(["search", "--database", str(database)]) == 0
    assert capsys.readouterr().err == ""
    assert main(["search", "--database", str(database), "--limit", "0"]) == 0
    assert "search: results cut at --limit 0" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("failed", "last sync failed"),
        ("unfinished", "last sync did not complete"),
        ("unreadable", "last sync status unknown"),
        ("never", "no successful sync recorded"),
    ],
)
def test_uncertain_sync_warns(archive, capsys, state, expected) -> None:
    database, logs = archive
    if state != "never":
        write_log(logs, SUCCESS, *([FAILURE] if state == "failed" else []))
    if state in {"unfinished", "unreadable"}:
        with sqlite3.connect(database) as connection:
            record_sync_run_start(
                connection, started_at=datetime(2026, 10, 14, 16, tzinfo=UTC)
            )
            if state == "unreadable":
                connection.execute("UPDATE sync_state SET started_at = 'invalid'")
    assert main(["search", "--database", str(database), "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == []
    assert len(captured.err.splitlines()) == 1
    assert expected in captured.err
    assert "archive may be incomplete" in captured.err
    if state != "never":
        assert "2026-10-14 23:00:00" in captured.err


def test_search_error_has_no_freshness_line(archive, capsys) -> None:
    database, _ = archive
    assert main(["search", "--database", str(database), "--full-body"]) == 2
    assert "last successful sync" not in capsys.readouterr().err


def test_failed_record_takes_precedence_over_later_unfinished_run(
    archive, capsys
) -> None:
    database, logs = archive
    write_log(logs, SUCCESS, FAILURE)
    with sqlite3.connect(database) as connection:
        record_sync_run_start(
            connection, started_at=datetime(2026, 10, 14, 16, tzinfo=UTC)
        )
    assert main(["search", "--database", str(database)]) == 0
    stderr = capsys.readouterr().err
    assert "last sync failed" in stderr
    assert "last sync did not complete" not in stderr
    assert "archive may be incomplete" in stderr


def test_log_without_exit_is_a_success(archive, capsys) -> None:
    database, logs = archive
    write_log(logs, "start=2026-10-14T14:00:00+00:00 end=2026-10-14T15:00:00+00:00")
    assert main(["search", "--database", str(database)]) == 0
    stderr = capsys.readouterr().err
    assert "2026-10-14 23:00:00" in stderr
    assert "archive may be incomplete" not in stderr
