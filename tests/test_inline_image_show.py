"""``bes show`` / ``bes attachments`` reading inline-image facts (issue #187).

Every mail is synthetic, imported with ``bes import --maildir`` into a tmp
database and read back through the CLI.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from mailattic import query
from mailattic.cli import main
from tests.test_inline_image_record import (
    _ISSUE_HTML,
    _ISSUE_IMAGES,
    _QUOTE_HEADER,
    _eml,
    _import,
)

_HEADER = "[新內容內嵌圖片，依出現順序]"
_CANNOT_SPLIT = "這封信分不出新舊界線，下列圖片可能包含引用的舊圖。"
_NOT_RECORDED = "沒有內嵌圖片資訊"

_BOUNDARY_HTML = (
    "<p>請照下圖修改：</p>"
    '<img src="cid:new@example">' + _QUOTE_HEADER + "<p>舊的內容</p>"
    '<img src="cid:old-logo@example">'
)


def _run(capsys: pytest.CaptureFixture[str], *argv: object) -> tuple[int, str, str]:
    capsys.readouterr()
    code = main([str(value) for value in argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _show(capsys, database: Path, message_id: int = 1, *flags: str) -> str:
    code, out, _ = _run(
        capsys, "show", message_id, "--database", database, "--format", "text", *flags
    )
    assert code == 0
    return out


def _block(output: str) -> list[str]:
    """The lines of the inline-image block, header included."""
    lines = output.splitlines()
    return lines[lines.index(_HEADER) :]


def _exported(destination: Path) -> list[str]:
    """Original names of the exported files (``<date>_att<id>_<name>``)."""
    return sorted(path.name.split("_", 2)[2] for path in destination.iterdir())


@pytest.mark.parametrize("flags", [(), ("--new-only",)])
def test_issue_example_with_a_boundary(tmp_path, capsys, flags) -> None:
    database = _import(
        tmp_path,
        _eml(_BOUNDARY_HTML, _ISSUE_IMAGES, reply=True, plain="請照下圖修改："),
    )

    out = _show(capsys, database, 1, *flags)

    assert _block(out) == [
        _HEADER,
        "1. new.png　接在「請照下圖修改：」之後",
        "引用的舊內容另有 1 張內嵌圖片（未列出）",
    ]


@pytest.mark.parametrize("reply", [True, False])
def test_issue_literal_example(tmp_path, capsys, reply) -> None:
    database = _import(
        tmp_path,
        _eml(_ISSUE_HTML, _ISSUE_IMAGES, reply=reply, plain="請照下圖修改："),
    )

    out = _show(capsys, database, 1, "--new-only")

    assert _block(out) == [
        _HEADER,
        *([_CANNOT_SPLIT] if reply else []),
        "1. new.png　接在「請照下圖修改：」之後",
        "2. old-logo.png　接在「…someone@example.com」之後",
    ]

    code, _, _ = _run(
        capsys,
        "attachments",
        "--database",
        database,
        "--message",
        1,
        "--new-inline-images",
        "--copy-to",
        tmp_path / "out",
    )
    assert code == 0
    assert _exported(tmp_path / "out") == ["new.png", "old-logo.png"]


def test_position_lines(tmp_path, capsys) -> None:
    html = (
        '<img src="cid:a@example"><p><img src="cid:b@example"></p>'
        '<p>看這張</p><img src="cid:c@example"><img src="cid:gone@example">'
        '<img src="cid:d@example">'
    )
    database = _import(
        tmp_path,
        _eml(
            html,
            {
                "a@example": "a.png",
                "b@example": "a.png",
                "c@example": "c.png",
                "d@example": "d.png",
            },
        ),
    )

    assert _block(_show(capsys, database)) == [
        _HEADER,
        "1. a.png　位於開頭",
        "2. a.png　緊接在 a.png（第 1 張）之後",
        "3. c.png　接在「看這張」之後",
        "4. 找不到圖片（cid:gone@example）　內文引用了這張圖，信裡沒有對應的部分；"
        "緊接在 c.png 之後",
        "5. d.png　緊接在清單第 4 項之後",
    ]


def test_quoted_only_and_unmatched_in_quote(tmp_path, capsys) -> None:
    html = (
        "<p>收到</p>" + _QUOTE_HEADER + "<p>舊的內容</p>"
        '<img src="cid:a@example"><img src="cid:gone@example">'
    )
    database = _import(tmp_path, _eml(html, {"a@example": "a.png"}, reply=True))

    assert _block(_show(capsys, database)) == [
        _HEADER,
        "引用的舊內容另有 1 張內嵌圖片（未列出）",
        "引用的舊內容另有 1 處圖片引用在信裡沒有對應的部分",
    ]


def _with_logo(number: int, html: str, *, reply: bool = False) -> bytes:
    return _eml(html, {"logo@example": "logo.png"}, reply=reply, number=number)


_NEW_LOGO = '<p>您好</p><img src="cid:logo@example">'
# Quoted-only occurrence, and a reply whose boundary cannot be found.
_QUOTED_LOGO = "<p>收到</p>" + _QUOTE_HEADER + _NEW_LOGO
_UNSPLIT_LOGO = _NEW_LOGO


def _logo_and_photo(number: int) -> bytes:
    # _eml numbers image bytes from 0: the logo goes first so its hash recurs.
    return _eml(
        '<p>署名</p><img src="cid:logo@example"><p>照片如下</p>'
        '<img src="cid:photo@example">',
        {"logo@example": "logo.png", "photo@example": "photo.png"},
        number=number,
    )


def test_two_messages_are_not_repeated(tmp_path, capsys) -> None:
    database = _import(
        tmp_path,
        _logo_and_photo(1),
        _with_logo(2, _NEW_LOGO),
        _with_logo(3, _QUOTED_LOGO, reply=True),
        _with_logo(4, _UNSPLIT_LOGO, reply=True),
    )
    first = _stored_id(database, 1)

    assert "重複出現" not in _show(capsys, database, first)


def _stored_id(database: Path, number: int) -> int:
    connection = sqlite3.connect(database)
    try:
        return connection.execute(
            "SELECT id FROM messages WHERE message_id LIKE ?",
            [f"%inline-{number}@%"],
        ).fetchone()[0]
    finally:
        connection.close()


def test_third_message_makes_it_repeated_and_last(tmp_path, capsys) -> None:
    database = _import(
        tmp_path,
        _logo_and_photo(1),
        _with_logo(2, _NEW_LOGO),
        _with_logo(3, _NEW_LOGO),
    )
    first = _stored_id(database, 1)

    assert _block(_show(capsys, database, first)) == [
        _HEADER,
        "1. photo.png　接在「照片如下」之後",
        "2. logo.png　重複出現，多半是簽名圖",
    ]

    code, out, _ = _run(
        capsys,
        "attachments",
        "--database",
        database,
        "--message",
        first,
        "--new-inline-images",
        "--copy-to",
        tmp_path / "out",
    )
    assert code == 0
    assert _exported(tmp_path / "out") == ["photo.png"]
    assert "略過重複出現的圖（多半是簽名圖）：logo.png" in out


def test_flag_exports_exactly_the_new_image(tmp_path, capsys) -> None:
    database = _import(tmp_path, _eml(_BOUNDARY_HTML, _ISSUE_IMAGES, reply=True))
    base = ["attachments", "--database", database, "--message", 1]
    base.append("--new-inline-images")

    code, out, _ = _run(capsys, *base, "--copy-to", tmp_path / "out")
    assert code == 0
    assert _exported(tmp_path / "out") == ["new.png"]
    assert _CANNOT_SPLIT not in out

    code, _, _ = _run(capsys, *base, "--copy-to", tmp_path / "out", "--skip-existing")
    assert code == 0
    code, _, _ = _run(capsys, *base, "--copy-to", tmp_path / "out")
    assert code == 1
    code, _, _ = _run(capsys, *base, "--copy-to", tmp_path / "out", "--overwrite")
    assert code == 0

    code, out, _ = _run(capsys, *base, "--json")
    payload = json.loads(out)
    assert code == 0
    assert [
        (row["attachment_name"], row["inline"], row["in_new_content"])
        for row in payload["attachments"]
    ] == [("new.png", True, True)]
    assert (payload["skipped_repeated"], payload["unmatched"], payload["note"]) == (
        [],
        [],
        None,
    )


def test_flag_states_cannot_split_and_unmatched(tmp_path, capsys) -> None:
    html = '<p>圖</p><img src="cid:a@example"><img src="cid:gone@example">'
    database = _import(tmp_path, _eml(html, {"a@example": "a.png"}, reply=True))
    base = ["attachments", "--database", database, "--message", 1]
    base.append("--new-inline-images")

    code, out, _ = _run(capsys, *base)
    assert code == 0
    assert _CANNOT_SPLIT in out
    assert "cid:gone@example" in out
    assert "a.png" in out

    payload = json.loads(_run(capsys, *base, "--json")[1])
    assert payload["note"] == _CANNOT_SPLIT
    assert payload["unmatched"] == [
        {"cid": "gone@example", "in_new_content": True, "preceding_text": None}
    ]


def test_flag_usage_errors(tmp_path, capsys) -> None:
    database = _import(tmp_path, _eml(_BOUNDARY_HTML, _ISSUE_IMAGES))
    for extra in ([], ["--message", "1", "--dedupe", "content-hash"]):
        code, out, err = _run(
            capsys,
            "attachments",
            "--database",
            database,
            "--new-inline-images",
            *extra,
        )
        assert (code, out) == (2, "")
        assert "--new-inline-images" in err

    code, out, err = _run(
        capsys,
        "attachments",
        "--database",
        database,
        "--message",
        99,
        "--new-inline-images",
    )
    assert (code, out) == (2, "")
    assert "99" in err


def test_attachments_listing_marks_inline_and_new(tmp_path, capsys) -> None:
    database = _import(tmp_path, _eml(_BOUNDARY_HTML, _ISSUE_IMAGES, reply=True))
    base = ["attachments", "--database", database, "--message", 1]

    rows = json.loads(_run(capsys, *base, "--json")[1])
    assert {
        row["attachment_name"]: (row["inline"], row["in_new_content"]) for row in rows
    } == {"new.png": (True, True), "old-logo.png": (True, False)}

    table = _run(capsys, *base)[1].splitlines()
    assert [cell.strip() for cell in table[0].split("|")][-2:] == [
        "inline",
        "in_new_content",
    ]
    assert sorted(
        tuple(cell.strip() for cell in line.split("|"))[-2:] for line in table[2:]
    ) == [("yes", "no"), ("yes", "yes")]


def test_show_json_carries_the_facts(tmp_path, capsys) -> None:
    html = (
        "<p>圖一</p>"
        '<img src="cid:a@example"><img src="cid:b@example">'
        '<img src="cid:gone@example">'
    )
    database = _import(
        tmp_path, _eml(html, {"a@example": "a.png", "b@example": "b.png"})
    )

    payload = json.loads(
        _run(capsys, "show", 1, "--database", database, "--format", "json")[1]
    )

    assert payload["inline_image_status"] == "recorded_with_images"
    assert payload["inline_boundary_found"] is False
    assert payload["unmatched_inline_refs"] == [
        {"cid": "gone@example", "in_new_content": True, "preceding_text": None}
    ]
    first, second = payload["attachments"]
    keys = (
        "inline",
        "in_new_content",
        "inline_order",
        "preceding_text",
        "follows_attachment_id",
        "repeated",
    )
    assert [first[key] for key in keys] == [True, True, 1, "圖一", None, False]
    assert [second[key] for key in keys] == [True, True, 2, None, first["id"], False]


def _forget_records(database: Path) -> None:
    """A database that was never upgraded."""
    connection = sqlite3.connect(database)
    try:
        connection.execute("DROP TABLE inline_image_refs")
        connection.execute("DROP TABLE inline_image_messages")
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize("mime", ["image/png", "application/octet-stream"])
def test_not_recorded_with_an_image_attachment(tmp_path, capsys, mime) -> None:
    raw = _eml(_BOUNDARY_HTML, _ISSUE_IMAGES).replace(b"image/png", mime.encode())
    database = _import(tmp_path, raw)
    _forget_records(database)

    assert _NOT_RECORDED in _show(capsys, database)
    assert _NOT_RECORDED in _show(capsys, database, 1, "--new-only")

    payload = json.loads(
        _run(capsys, "show", 1, "--database", database, "--format", "json")[1]
    )
    assert payload["inline_image_status"] == "not_recorded"
    assert payload["inline_boundary_found"] is None
    assert payload["attachments"][0]["inline"] is None
    assert payload["attachments"][0]["repeated"] is None

    code, out, err = _run(
        capsys,
        "attachments",
        "--database",
        database,
        "--message",
        1,
        "--new-inline-images",
    )
    assert (code, out) == (2, "")
    assert _NOT_RECORDED in err

    code, out, _ = _run(capsys, "attachments", "--database", database, "--json")
    assert code == 0
    assert "inline" not in json.loads(out)[0]

    assert query.get_inline_images(database, 1, read_only=True).status == (
        "not_recorded"
    )


def test_not_recorded_without_images_says_nothing(tmp_path, capsys) -> None:
    database = _import(tmp_path, _eml("<p>純文字</p>"))
    before = _show(capsys, database)
    _forget_records(database)

    assert _show(capsys, database) == before


def _recorded_none(tmp_path: Path) -> Path:
    """An image attachment the body never references."""
    return _import(
        tmp_path, _eml("<p>純文字</p>", {"a@example": "a.png"}, plain="純文字")
    )


def test_recorded_none_output_is_unchanged(tmp_path, capsys) -> None:
    """Literals as base 2c719f1 prints them, plus the Message-ID in ``text`` (#262)."""
    database = _recorded_none(tmp_path)
    source = tmp_path / "account"

    raw = _run(capsys, "show", 1, "--database", database)[1]
    assert raw == (
        "ID: 1\n"
        "Subject: Placeholder\n"
        "Sender: None <sender@example.com>\n"
        "Sent: 2025-03-03T09:15:00+08:00\n"
        "Received: None\n"
        "PST: imap:operator@example.com:INBOX\n"
        "Folder: INBOX\n"
        "Locator: INBOX/cur/0.eml\n"
        "Input mode: maildir\n"
        f"Requested from: {source}\n"
        "Attachments: a.png\n"
        "Body:\n"
        "純文字\n"
    )
    text = (
        "Message-ID: <inline-1@example.com>\n"
        "From: None <sender@example.com>\n"
        "Sent: 2025-03-03T09:15:00+08:00\n"
        "PST: imap:operator@example.com:INBOX\n"
        "Folder: INBOX\n"
        "To: None <buyer@example.com>\n" + "-" * 40 + "\n純文字\n"
    )
    assert _show(capsys, database) == text
    assert _show(capsys, database, 1, "--new-only") == text

    base = ["attachments", "--database", database, "--message", 1]
    table = _run(capsys, *base)[1]
    assert [cell.strip() for cell in table.splitlines()[0].split("|")] == [
        "att_id",
        "sent_at",
        "exportable",
        "attachment_name",
        "sender_email",
        "subject",
        "rfc_message_id",
        "dedup_key",
    ]
    rows = json.loads(_run(capsys, *base, "--json")[1])
    assert list(rows[0]) == [
        "attachment_id",
        "message_db_id",
        "rfc_message_id",
        "dedup_key",
        "sent_at",
        "sent_at_epoch",
        "sender_email",
        "subject",
        "attachment_name",
        "size_bytes",
        "mime_type",
        "content_hash",
        "storage_path",
        "folder_path",
        "exportable",
        "carrying_messages",
    ]
    code, out, _ = _run(capsys, *base, "--copy-to", tmp_path / "out")
    assert (code, out) == (
        0,
        "copied: 1\nskipped-non-exportable: 0\nskipped-existing: 0\nfailed: 0\n",
    )


def test_recorded_none_with_the_flag(tmp_path, capsys) -> None:
    database = _recorded_none(tmp_path)
    base = ["attachments", "--database", database, "--message", 1]
    base.append("--new-inline-images")

    code, out, _ = _run(capsys, *base)
    assert code == 0
    assert "這封信沒有內嵌圖片。" in out
    assert "a.png" not in out

    payload = json.loads(_run(capsys, *base, "--json")[1])
    assert payload["attachments"] == []
    assert payload["note"] == "這封信沒有內嵌圖片。"


def test_query_results_used_by_mcp_gain_no_keys(tmp_path) -> None:
    database = _import(tmp_path, _eml(_BOUNDARY_HTML, _ISSUE_IMAGES, reply=True))
    message = query.get_message(database, 1)
    rows = query.search_attachments(
        database_path=database, filters=query.SearchFilters()
    )
    keys = {key for item in [message, *message["attachments"], *rows] for key in item}

    assert not {key for key in keys if "inline" in key or "new_content" in key}
    assert "repeated" not in keys


@pytest.mark.parametrize("mime", [None, ""])
def test_not_recorded_image_without_a_mime_type(tmp_path, capsys, mime) -> None:
    database = _import(tmp_path, _eml(_BOUNDARY_HTML, _ISSUE_IMAGES))
    _forget_records(database)
    connection = sqlite3.connect(database)
    try:
        connection.execute("UPDATE message_attachments SET mime_type = ?", [mime])
        connection.commit()
    finally:
        connection.close()

    assert _NOT_RECORDED in _show(capsys, database)


def test_forwarded_non_reply_lists_every_image(tmp_path, capsys) -> None:
    database = _import(tmp_path, _eml(_BOUNDARY_HTML, _ISSUE_IMAGES))

    out = _show(capsys, database)

    assert _CANNOT_SPLIT not in out
    assert "未列出" not in out
    assert [line.split("\u3000")[0] for line in _block(out)[1:]] == [
        "1. new.png",
        "2. old-logo.png",
    ]
