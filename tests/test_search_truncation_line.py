from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.storage import initialize_database
from tests.test_query import _seed_single_message


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    database = initialize_database(tmp_path / "mail.db")
    logs = tmp_path / "logs"
    logs.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(f"log_dir = {json.dumps(str(logs))}\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    for index in range(3):
        _seed_single_message(
            database,
            label=f"Example {index}",
            sender_email="sender@example.com",
            sent_at="2026-10-14T12:00:00+00:00",
            locator=f"Inbox/{index}",
        )
    return database


@pytest.mark.parametrize("flags", [[], ["--json"], ["--json", "--full-body"]])
def test_cut_results_report_limit(archive, capsys, flags) -> None:
    assert main(["search", "--database", str(archive), "--limit", "2", *flags]) == 0
    captured = capsys.readouterr()
    assert len(captured.err.splitlines()) == 1
    assert "search: results cut at --limit 2" in captured.err
    assert "dates" in captured.err and "sender domain" in captured.err
    assert "raise --limit" in captured.err
    if "--json" in flags:
        assert len(json.loads(captured.out)) == 2


@pytest.mark.parametrize("limit", [3, 4])
def test_uncut_results_have_no_line(archive, capsys, limit) -> None:
    assert main(["search", "--database", str(archive), "--limit", str(limit)]) == 0
    assert capsys.readouterr().err == ""


def test_negative_limit_is_rejected(archive, capsys) -> None:
    assert main(["search", "--database", str(archive), "--limit", "-1"]) == 2
    assert "Search limit must be zero or greater." in capsys.readouterr().out


def test_maximum_limit_does_not_overflow(archive, capsys) -> None:
    assert (
        main(
            [
                "search",
                "--database",
                str(archive),
                "--limit",
                str(sys.maxsize),
                "--json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert len(json.loads(captured.out)) == 3
    assert captured.err == ""


def test_zero_limit_without_matches_reports_freshness(archive, capsys) -> None:
    assert (
        main(
            ["search", "--database", str(archive), "--limit", "0", "--sender", "absent"]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert len(captured.err.splitlines()) == 1
    assert "no successful sync recorded" in captured.err
