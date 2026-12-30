"""The MAILATTIC_READONLY switch: queries run, every other `bes` command is refused.

Each refusal asserts on the variable's name in the message, because exit 2 alone
is shared with argparse, config and missing-database errors.
"""

from __future__ import annotations

import argparse
import hashlib
import socket
import subprocess
from pathlib import Path
from typing import NoReturn

import pytest

from mailattic.attachment_store import write_attachment
from mailattic.cli import build_parser, main
from mailattic.storage import connect_database
from tests.test_outbound_quoted_reply import _seed_db

SWITCH = "MAILATTIC_READONLY"
STORED_MESSAGE_ID = "<quoted-reply-test@mailattic.test>"
DRAFT_ID = "draft-1"


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Every outgoing connection attempt; none of them gets through."""
    attempts: list[object] = []

    def refuse(address: object, *_args: object, **_kwargs: object) -> NoReturn:
        attempts.append(address)
        raise ConnectionRefusedError("no network in this test")

    monkeypatch.setattr(socket, "create_connection", refuse)
    return attempts


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A synthetic archive with one mail, one stored attachment and one draft."""
    root = tmp_path / "archive"
    root.mkdir()
    monkeypatch.chdir(root)
    database = _seed_db(root)
    stored = write_attachment(
        b"payload", "note.pdf", "application/pdf", root / "attachments"
    )
    connection = connect_database(database)
    try:
        connection.execute(
            "INSERT INTO message_attachments (message_id, attachment_name,"
            " content_hash, size_bytes, mime_type, storage_path)"
            " VALUES (1, 'note.pdf', ?, 7, 'application/pdf', ?)",
            [stored.content_hash, stored.storage_path],
        )
        connection.commit()
    finally:
        connection.close()
    drafts = root / "outbound" / "drafts"
    drafts.mkdir(parents=True)
    (drafts / f"{DRAFT_ID}.eml").write_bytes(
        b"From: me@own.test\r\nTo: buyer@client.test\r\nSubject: Quote\r\n"
        b"Message-ID: <draft-1@own.test>\r\n\r\nHello\r\n"
    )
    (root / "mail.env").write_text(
        "SMTP_HOST=smtp.example.com\nSMTP_PORT=465\nSMTP_USER=me@own.test\n"
        "SMTP_PASSWORD=placeholder\nIMAP_HOST=imap.example.com\nIMAP_PORT=993\n"
        "IMAP_USER=me@own.test\nIMAP_PASSWORD=placeholder\n",
        encoding="utf-8",
    )
    (root / "body.txt").write_text("My reply", encoding="utf-8")
    return root


def _writing_argv(root: Path, command: str) -> list[str]:
    draft = root / "outbound" / "drafts" / f"{DRAFT_ID}.eml"
    fingerprint = hashlib.sha256(draft.read_bytes()).hexdigest()
    return {
        "sync-imap": [
            "sync-imap",
            "--pre-task",
            "--json",
            "--maildir-root",
            "maildir",
            "--log-dir",
            "logs",
        ],
        "draft-reply": ["draft-reply", STORED_MESSAGE_ID, "--body-from", "body.txt"],
        "send-draft": ["send-draft", DRAFT_ID, "--fingerprint", fingerprint],
    }[command] + ["--env-file", "mail.env", "--database", "evidence.db"]


@pytest.mark.parametrize("command", ["sync-imap", "draft-reply", "send-draft"])
def test_refused_before_any_connection_or_write(
    command: str,
    archive: Path,
    connections: list[object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = _writing_argv(archive, command)
    before = _tree(archive)
    monkeypatch.setenv(SWITCH, "1")

    assert main(argv) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"{SWITCH}=1" in captured.err
    assert command in captured.err
    assert connections == []
    assert _tree(archive) == before


@pytest.mark.parametrize("command", ["sync-imap", "draft-reply", "send-draft"])
def test_same_call_does_connect_or_write_when_unset(
    command: str, archive: Path, connections: list[object]
) -> None:
    """The control for the refusals above: these calls do reach their effects."""
    before = _tree(archive)

    main(_writing_argv(archive, command))

    assert connections or _tree(archive) != before


# Every `bes` command, with arguments that get past argparse. A new command must
# be added to one of these tables, or the completeness test below goes red.
ALLOWED: dict[str, list[str]] = {
    "search": ["--keyword", "Original"],
    "attachments": [],
    "show": ["1"],
    "thread": ["1"],
    "contact-history": ["--contact", "alice@example.com"],
    "show-draft": [DRAFT_ID],
    "list-drafts": [],
    "identity list": [],
}
# Allowed too, but takes no `--database`; tests/test_skill_path.py runs it.
ALLOWED_WITHOUT_DATABASE = {"skill-path"}
REFUSED: dict[str, list[str]] = {
    "init-db": [],
    "import": ["--file", "missing.pst"],
    "sync-imap": ["--dry-run"],
    "scrape-archive": ["--dry-run"],
    "rebuild": ["preflight", "--work-dir", "work"],
    "export-original": ["1", "--copy-to", "out", "--json"],
    "draft-reply": [STORED_MESSAGE_ID, "--body-from", "body.txt"],
    "draft-new": ["--to", "a@b.test", "--subject", "s", "--body-from", "body.txt"],
    "send-draft": [DRAFT_ID],
    "send-batch": [DRAFT_ID],
    "identity add": ["me@own.test"],
    "identity remove": ["me@own.test"],
    "db backup": [],
    "db doctor": [],
    "db reindex-fts": [],
    "db verify-cas": [],
    "db prune-cas": [],
    "db abandon-attachment-failure": ["--id", "1", "--reason", "gone"],
}


def _commands(parser: argparse.ArgumentParser, prefix: str = "") -> set[str]:
    groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not groups:
        return {prefix.strip()}
    return {
        command
        for group in groups
        for name, child in group.choices.items()
        for command in _commands(child, f"{prefix} {name}")
    }


def test_every_command_is_classified() -> None:
    assert ALLOWED.keys().isdisjoint(REFUSED)
    assert _commands(build_parser()) == (
        ALLOWED.keys() | ALLOWED_WITHOUT_DATABASE | REFUSED.keys()
    )


@pytest.mark.parametrize("command", ALLOWED)
def test_query_command_runs_and_changes_nothing(
    command: str,
    archive: Path,
    connections: list[object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = [*command.split(), *ALLOWED[command], "--database", "evidence.db"]
    before = _tree(archive)
    assert main(argv) == 0
    unswitched = capsys.readouterr()
    monkeypatch.setenv(SWITCH, "1")

    assert main(argv) == 0

    assert capsys.readouterr() == unswitched
    assert connections == []
    assert _tree(archive) == before


def test_attachment_copy_only_adds_the_requested_files(
    archive: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _tree(archive)
    monkeypatch.setenv(SWITCH, "1")

    argv = ["attachments", "--copy-to", "../out", "--database", "evidence.db"]
    assert main(argv) == 0

    (copied,) = (tmp_path / "out").iterdir()
    assert copied.read_bytes() == b"payload"
    assert _tree(archive) == before


def _copy_argv(destination: str, *extra: str) -> list[str]:
    return [
        *["attachments", "--copy-to", destination, "--json"],
        *["--database", "evidence.db", *extra],
    ]


@pytest.mark.parametrize(
    "destination",
    [
        "../archive/attachments/new",
        "linked-store/new",
        "outbound/../outbound/drafts",
        "outbound/mcp-drafts",
        "linked-drafts",
    ],
)
def test_attachment_copy_into_the_archive_is_refused(
    destination: str,
    archive: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for link, target in (
        ("linked-store", "attachments"),
        ("linked-drafts", "outbound\\drafts"),
    ):
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", link, target], check=True, capture_output=True
        )
    before = _tree(archive)
    monkeypatch.setenv(SWITCH, "1")

    assert main(_copy_argv(destination)) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"{SWITCH}=1" in captured.err
    assert "--copy-to" in captured.err
    assert _tree(archive) == before


@pytest.mark.parametrize("store", ["../flag-store", "../env-store", "attachments"])
def test_each_attachment_store_is_protected_on_its_own(
    store: str,
    archive: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The flag, the environment and the database each name a different store."""
    monkeypatch.setenv("MAILATTIC_ATTACHMENT_ROOT", "../env-store")
    monkeypatch.setenv(SWITCH, "1")
    before = _tree(archive.parent)

    argv = _copy_argv(f"{store}/new", "--attachment-root", "../flag-store")
    assert main(argv) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"--copy-to {Path(store, 'new')} was refused" in captured.err
    assert _tree(archive.parent) == before


@pytest.mark.parametrize("destination", ["attachments/new", "outbound/drafts"])
def test_attachment_copy_into_the_archive_still_works_when_unset(
    destination: str, archive: Path
) -> None:
    before = _tree(archive)

    assert main(_copy_argv(destination)) == 0

    added = _tree(archive).keys() - before.keys()
    assert any((archive / name).is_file() for name in added)


@pytest.mark.parametrize("command", REFUSED)
def test_other_command_is_refused(
    command: str,
    archive: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = _tree(archive)
    monkeypatch.setenv(SWITCH, "1")

    # No --database: the refusal comes before the missing config is looked at.
    assert main([*command.split(), *REFUSED[command]]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"`bes {command}` was refused because {SWITCH}=1" in captured.err
    assert _tree(archive) == before


@pytest.mark.parametrize("value", ["", "0", "true", " 1"])
@pytest.mark.parametrize("command", ["list-drafts", "sync-imap"])
def test_unknown_value_stops_every_command(
    value: str,
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(SWITCH, value)

    assert main([command]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"{SWITCH} is set to {value!r}" in captured.err


def test_top_level_help_names_the_switch(capsys: pytest.CaptureFixture[str]) -> None:
    main([])

    assert f"{SWITCH}=1" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["1", "0"])
def test_help_is_unaffected(
    value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SWITCH, value)

    for argv in ([], ["db"], ["identity"]):
        assert main(argv) == 2
        captured = capsys.readouterr()
        assert captured.out.startswith("usage:")
        assert captured.err == ""
    with pytest.raises(SystemExit) as stopped:
        main(["sync-imap", "--help"])
    assert stopped.value.code == 0
