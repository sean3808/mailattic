"""Where each entry point looks for the attachment store (#235).

Priority: --attachment-root flag > MAILATTIC_ATTACHMENT_ROOT > beside the
database. A blank variable counts as unset, as it does for MAILATTIC_DB.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.mcp_writer import MailWriter
from mailattic.storage import initialize_database


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A database whose folder is not the current directory."""
    cwd = tmp_path / "caller"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return initialize_database(tmp_path / "store" / "mail.db").resolve()


def _reported_root(capsys: pytest.CaptureFixture[str], *argv: str) -> Path:
    main(["db", "verify-cas", *argv])
    prefix = "attachment_root: "
    lines = capsys.readouterr().out.splitlines()
    [root] = [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]
    return Path(root)


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_variable_means_beside_the_database(
    database: Path,
    blank: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("MAILATTIC_ATTACHMENT_ROOT", blank)

    root = _reported_root(capsys, "--database", str(database))

    assert root == database.parent / "attachments"


def test_blank_variable_does_not_move_the_mcp_store(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAILATTIC_ATTACHMENT_ROOT", "")

    writer = MailWriter.for_database(database)

    assert writer.attachment_root == database.parent / "attachments"


def test_flag_beats_variable_beats_beside_the_database(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from_env = tmp_path / "from-env"
    from_flag = tmp_path / "from-flag"
    common = ("--database", str(database))

    assert _reported_root(capsys, *common) == database.parent / "attachments"

    monkeypatch.setenv("MAILATTIC_ATTACHMENT_ROOT", str(from_env))
    assert _reported_root(capsys, *common) == from_env.resolve()

    flagged = _reported_root(capsys, *common, "--attachment-root", str(from_flag))
    assert flagged == from_flag.resolve()
