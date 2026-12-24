"""``search --json`` and ``show --format text`` carry the RFC Message-ID (#262)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.models import PstSource, build_normalized_message
from mailattic.storage import (
    connect_database,
    initialize_database,
    persist_message,
)


@pytest.fixture
def db(tmp_path: Path) -> tuple[Path, int, int]:
    """One mail with a Message-ID and one without. Returns (db, with_id, without_id)."""
    path = initialize_database(tmp_path / "probe.db")
    source = PstSource(
        path=tmp_path / "s.pst", input_mode="file", requested_from=tmp_path / "s.pst"
    )
    conn = connect_database(path)
    ids = []
    for label, message_id in (("with-id", "<with-id@t.example>"), ("without-id", None)):
        message = build_normalized_message(
            {
                "subject": label,
                "sender": {"email": "a@x.example"},
                "to": [{"email": "b@x.example"}],
                "sent_at": "2026-09-01T08:00:00+08:00",
                "body_text": "quote",
                "message_id": message_id,
            },
            source=source,
            folder_path="Inbox",
            logical_locator=label,
        )
        ids.append(persist_message(conn, message).stored_message_id)
    conn.commit()
    conn.close()
    return path, ids[0], ids[1]


def test_search_json_carries_message_id_or_null(
    db: tuple[Path, int, int], capsys: pytest.CaptureFixture[str]
) -> None:
    path, _, _ = db
    assert main(["search", "--database", str(path), "--json"]) == 0
    hits = json.loads(capsys.readouterr().out)
    assert {hit["subject"]: hit["message_id"] for hit in hits} == {
        "with-id": "<with-id@t.example>",
        "without-id": None,
    }


def test_show_text_prints_message_id_only_when_the_mail_has_one(
    db: tuple[Path, int, int], capsys: pytest.CaptureFixture[str]
) -> None:
    path, with_id, without_id = db
    show = ["show", "--database", str(path), "--format", "text"]

    assert main([*show, str(with_id)]) == 0
    assert "Message-ID: <with-id@t.example>\n" in capsys.readouterr().out

    assert main([*show, str(without_id)]) == 0
    out = capsys.readouterr().out
    assert "Message-ID" not in out
    assert "quote" in out


def test_thread_text_names_the_message_id_once(
    db: tuple[Path, int, int], capsys: pytest.CaptureFixture[str]
) -> None:
    path, with_id, _ = db
    assert (
        main(["thread", "--database", str(path), "--format", "text", str(with_id)]) == 0
    )
    assert capsys.readouterr().out.count("<with-id@t.example>") == 1
