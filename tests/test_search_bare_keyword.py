from __future__ import annotations

import json
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.storage import initialize_database
from tests.test_query import _seed_single_message


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = initialize_database(tmp_path / "mail.db")
    for label in ("Alpha", "Bravo"):
        _seed_single_message(
            path,
            label=label,
            locator=label,
            sender_email="sender@example.com",
            sent_at="2026-10-14T12:00:00+00:00",
        )
    return path


def search(capsys, *args: str) -> list[dict]:
    assert main(["search", "--json", *args]) == 0
    return json.loads(capsys.readouterr().out)


def test_bare_word_is_the_keyword_wherever_it_stands(database, capsys) -> None:
    where = ["--database", str(database)]
    expected = search(capsys, *where, "--keyword", "Alpha")
    assert len(expected) == 1

    assert search(capsys, "Alpha", *where) == expected
    assert search(capsys, *where, "Alpha") == expected
    assert search(capsys, *where, "Alpha", "--sender", "sender@example.com") == expected


@pytest.mark.parametrize(
    "words", [["Alpha", "--keyword", "Alpha"], ["--keyword", "Alpha", "Bravo"]]
)
def test_bare_word_and_flag_together_are_refused(database, capsys, words) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["search", "--database", str(database), *words])
    assert stopped.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_unquoted_second_word_is_refused(database, capsys) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["search", "--database", str(database), "Alpha", "Bravo"])
    assert stopped.value.code == 2
    assert "Bravo" in capsys.readouterr().err
