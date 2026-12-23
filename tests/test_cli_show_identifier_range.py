"""Commands taking a stored id answer an out-of-range number alike (#240, #249)."""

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


def _identifier_args(command: str, identifier: str, tmp_path: Path) -> list[str]:
    if command == "attachments":
        return ["attachments", f"--message={identifier}"]
    return ["export-original", identifier, "--copy-to", str(tmp_path / "exports")]


@pytest.mark.parametrize(
    ("command", "identifier"),
    [
        ("attachments", "9223372036854775808"),
        ("attachments", "-9223372036854775809"),
        ("export-original", "9223372036854775808"),
        ("export-original", "-9223372036854775809"),
        pytest.param("export-original", "9" * 4301, id="export-original-4301-digits"),
    ],
)
def test_attachments_and_export_refuse_the_number_like_show(
    database: str,
    command: str,
    identifier: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["show", "--database", database, "9223372036854775808"]) == 2
    refusal = capsys.readouterr().err

    exit_code = main(
        [*_identifier_args(command, identifier, tmp_path), "--database", database]
    )

    assert exit_code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == refusal


@pytest.mark.parametrize(
    ("command", "expected_exit"), [("attachments", 0), ("export-original", 1)]
)
def test_attachments_and_export_look_up_the_largest_storable_identifier(
    database: str,
    command: str,
    expected_exit: int,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = _identifier_args(command, "9223372036854775807", tmp_path)

    assert main([*args, "--database", database]) == expected_exit
    assert "64-bit" not in capsys.readouterr().err
