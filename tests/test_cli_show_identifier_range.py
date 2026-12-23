"""`bes show` answers an out-of-range number the way `bes thread` does (#240)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.storage import initialize_database


@pytest.fixture
def database(tmp_path: Path) -> str:
    return str(initialize_database(tmp_path / "mail.db"))


@pytest.mark.parametrize("identifier", ["9223372036854775808", "-9223372036854775809"])
@pytest.mark.parametrize(
    "command",
    [
        ["thread"],
        ["show"],
        ["show", "--headers"],
        ["show", "--format", "json"],
    ],
    ids=" ".join,
)
def test_out_of_range_identifier_exits_2_with_one_line(
    database: str,
    command: list[str],
    identifier: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main([*command, "--database", database, identifier])

    assert exit_code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    [line] = captured.err.strip().splitlines()
    assert "within the signed 64-bit range" in line


def test_largest_storable_identifier_is_looked_up(
    database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(["show", "--database", database, "9223372036854775807"])

    assert exit_code == 2
    assert "was not found" in capsys.readouterr().err
