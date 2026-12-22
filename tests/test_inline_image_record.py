"""Inline-image facts recorded at import time (issue #187).

Seams: ``bes import --maildir``, ``import_maildir_message``, and the two
``inline_image_*`` tables. All mail here is synthetic.
"""

from __future__ import annotations

import sqlite3
from email.message import EmailMessage
from pathlib import Path

import pytest

from mailattic import parser, query
from mailattic.cli import main
from mailattic.ingest import import_maildir_message
from mailattic.models import MaildirSource
from mailattic.storage import connect_database, initialize_database

_PNG = b"\x89PNG\r\n\x1a\n"

_QUOTE_HEADER = (
    "<p>From: someone@example.com</p>"
    "<p>Sent: Monday, 3 March 2025 09:00</p>"
    "<p>To: other@example.com</p>"
)

_ISSUE_HTML = (
    "<p>請照下圖修改：</p>"
    '<img src="cid:new@example">'
    '<div style="border-top:solid #E1E1E1 1.0pt"><b>From:</b> someone@example.com</div>'
    '<img src="cid:old-logo@example">'
)


def _eml(
    html: str,
    images: dict[str, str] | None = None,
    *,
    reply: bool = False,
    plain: str | None = None,
    number: int = 1,
) -> bytes:
    """A mail with an HTML body and one image part per ``{content-id: name}``."""
    message = EmailMessage()
    message["Message-ID"] = f"<inline-{number}@example.com>"
    message["Date"] = "Mon, 3 Mar 2025 09:15:00 +0800"
    message["From"] = "sender@example.com"
    message["To"] = "buyer@example.com"
    message["Subject"] = "Placeholder"
    if reply:
        message["In-Reply-To"] = "<earlier@example.com>"
    if plain is None:
        message.set_content(html, subtype="html")
    else:
        message.set_content(plain)
        message.add_alternative(html, subtype="html")
    if images:
        message.make_mixed()
        for index, (content_id, name) in enumerate(images.items()):
            message.add_attachment(
                _PNG + bytes([index]),
                maintype="image",
                subtype="png",
                filename=name,
                disposition="inline",
                cid=f"<{content_id}>",
            )
    return message.as_bytes()


def _import(tmp_path: Path, *mails: bytes) -> Path:
    cur = tmp_path / "account" / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    for index, raw in enumerate(mails):
        (cur / f"{index}.eml").write_bytes(raw)
    database = tmp_path / "scratch.db"
    code = main(
        [
            "import",
            "--database",
            str(database),
            "--maildir",
            str(tmp_path / "account"),
            "--account-email",
            "operator@example.com",
        ]
    )
    assert code == 0
    return database


def _rows(database: Path, sql: str) -> list[tuple]:
    connection = sqlite3.connect(database)
    try:
        return [tuple(row) for row in connection.execute(sql)]
    finally:
        connection.close()


def _messages(database: Path) -> list[tuple]:
    """``(is_reply, boundary_found)`` of every recorded message."""
    return _rows(database, "SELECT is_reply, boundary_found FROM inline_image_messages")


def _refs(database: Path) -> list[tuple]:
    """``(order, name, in_new, preceding, follows, dot_collapsed)`` per reference."""
    return _rows(
        database,
        "SELECT r.ref_order, a.attachment_name, r.in_new, r.preceding_text,"
        " r.follows_ref_order, r.dot_collapsed"
        " FROM inline_image_refs r"
        " LEFT JOIN message_attachments a ON a.id = r.attachment_id"
        " ORDER BY r.message_id, r.ref_order",
    )


_ISSUE_IMAGES = {"new@example": "new.png", "old-logo@example": "old-logo.png"}


@pytest.mark.parametrize("reply", [True, False])
def test_issue_example_has_no_recognisable_boundary(
    tmp_path: Path, reply: bool
) -> None:
    database = _import(
        tmp_path,
        _eml(_ISSUE_HTML, _ISSUE_IMAGES, reply=reply, plain="請照下圖修改："),
    )

    assert _messages(database) == [(int(reply), 0)]
    assert _refs(database) == [
        (1, "new.png", 1, "請照下圖修改：", None, 0),
        (2, "old-logo.png", 1, "…someone@example.com", None, 0),
    ]


def test_quoted_image_is_not_new_content(tmp_path: Path) -> None:
    html = (
        "<p>請照下圖修改：</p>"
        '<img src="cid:new@example">' + _QUOTE_HEADER + "<p>舊的內容</p>"
        '<img src="cid:old-logo@example">'
    )

    database = _import(tmp_path, _eml(html, _ISSUE_IMAGES, reply=True))

    assert _messages(database) == [(1, 1)]
    assert _refs(database) == [
        (1, "new.png", 1, "請照下圖修改：", None, 0),
        (2, "old-logo.png", 0, "舊的內容", None, 0),
    ]


def test_each_image_keeps_its_own_sentence(tmp_path: Path) -> None:
    html = (
        "<p>這是一段很長的說明文字，最後要講的是外箱標籤請改成這樣：</p>"
        '<p><img src="cid:a@example"></p>'
        "<p>內盒維持原樣：</p>"
        '<p><img src="cid:b@example"></p>'
    )

    database = _import(
        tmp_path, _eml(html, {"a@example": "a.png", "b@example": "b.png"})
    )

    assert _refs(database) == [
        (1, "a.png", 1, "…明文字，最後要講的是外箱標籤請改成這樣：", None, 0),
        (2, "b.png", 1, "內盒維持原樣：", None, 0),
    ]


def test_image_in_a_table_cell(tmp_path: Path) -> None:
    html = (
        "<p>規格如下</p><table><tr><td>品項甲</td>"
        '<td colspan="2"><img src="cid:a@example"></td></tr></table>'
    )

    database = _import(tmp_path, _eml(html, {"a@example": "a.png"}))

    (row,) = _refs(database)
    assert row[:3] == (1, "a.png", 1)
    assert row[3] is not None and "品項甲" in row[3]


def test_image_quoted_and_new_is_one_new_reference(tmp_path: Path) -> None:
    html = (
        "<p>再看一次</p>"
        '<img src="cid:a@example">'
        + _QUOTE_HEADER
        + '<p>原本的話</p><img src="cid:a@example">'
    )

    database = _import(tmp_path, _eml(html, {"a@example": "a.png"}, reply=True))

    assert _refs(database) == [(1, "a.png", 1, "再看一次", None, 0)]


def test_image_at_the_start_and_image_after_an_image(tmp_path: Path) -> None:
    html = '<img src="cid:a@example"><p><img src="cid:b@example"></p><p>結尾</p>'

    database = _import(
        tmp_path, _eml(html, {"a@example": "a.png", "b@example": "b.png"})
    )

    assert _refs(database) == [
        (1, "a.png", 1, None, None, 0),
        (2, "b.png", 1, None, 1, 0),
    ]


def test_doubled_dot_and_url_encoding_still_match(tmp_path: Path) -> None:
    html = '<p>圖</p><img src="CID:A%401..2">'

    database = _import(tmp_path, _eml(html, {"a@1.2": "a.png"}))

    assert _refs(database) == [(1, "a.png", 1, "圖", None, 1)]


def test_unmatched_cid_is_recorded_without_an_attachment(tmp_path: Path) -> None:
    html = '<p>圖</p><img src="cid:gone@example">'

    database = _import(tmp_path, _eml(html))

    assert _rows(
        database, "SELECT cid, attachment_id, in_new FROM inline_image_refs"
    ) == [("gone@example", None, 1)]


def test_mail_without_cid_is_recorded_without_extra_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feeds: list[str] = []
    feed = parser._HTMLTextExtractor.feed
    monkeypatch.setattr(
        parser._HTMLTextExtractor,
        "feed",
        lambda self, data: (feeds.append(data), feed(self, data))[1],
    )

    database = _import(tmp_path, _eml("<p>純文字</p>"))

    assert _messages(database) == [(0, 0)]
    assert _refs(database) == []
    assert len(feeds) == 1  # the body conversion itself


def test_pst_style_parse_records_nothing(tmp_path: Path) -> None:
    path = tmp_path / "one.eml"
    path.write_bytes(_eml(_ISSUE_HTML, _ISSUE_IMAGES))

    assert "inline_images" not in parser._parse_eml_file(path)


def test_body_text_is_the_same_as_the_unrecorded_parse(tmp_path: Path) -> None:
    html = (
        "<table><tr><td>品項</td><td>圖</td></tr>"
        '<tr><td>甲</td><td><img src="cid:a@example"></td></tr></table>'
    )

    database = _import(tmp_path, _eml(html, {"a@example": "a.png"}))

    # What base 2c719f1 extracts for this HTML.
    assert _rows(database, "SELECT body_text FROM messages") == [("品項 | 圖\n甲 |",)]
    assert len(_refs(database)) == 1


def test_single_message_import_records(tmp_path: Path) -> None:
    folder = tmp_path / "INBOX"
    (folder / "new").mkdir(parents=True)
    path = folder / "new" / "uid-1.eml"
    path.write_bytes(_eml(_ISSUE_HTML, _ISSUE_IMAGES))
    database = initialize_database(tmp_path / "scratch.db")
    source = MaildirSource(
        path=folder,
        account_email="operator@example.com",
        account_name="account",
        folder_name="INBOX",
        requested_from=tmp_path,
    )
    connection = connect_database(database)
    try:
        first = import_maildir_message(
            connection=connection, source=source, message_path=path
        )
        again = import_maildir_message(
            connection=connection, source=source, message_path=path
        )
        connection.commit()
    finally:
        connection.close()

    assert (first.imported_messages, again.duplicate_messages) == (1, 1)
    assert len(_messages(database)) == 1
    assert len(_refs(database)) == 2


def _assert_persisted_but_not_recorded(database: Path) -> None:
    assert _rows(database, "SELECT COUNT(*) FROM messages") == [(1,)]
    assert _messages(database) == []
    assert _refs(database) == []
    ((stage, error),) = _rows(
        database, "SELECT error_stage, error_message FROM ingest_failures"
    )
    assert stage == "attachment-inline-record"
    assert "secret" not in error


def test_write_failure_keeps_the_message_and_no_partial_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = initialize_database(tmp_path / "scratch.db")
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON inline_image_refs"
            " WHEN NEW.ref_order = 2"
            " BEGIN SELECT RAISE(ABORT, 'secret mail text'); END"
        )
        connection.commit()
    finally:
        connection.close()

    _import(tmp_path, _eml(_ISSUE_HTML, _ISSUE_IMAGES))

    _assert_persisted_but_not_recorded(database)
    (warning,) = [
        line for line in capsys.readouterr().err.splitlines() if "inline-image" in line
    ]
    assert "attachment-inline-record" in warning
    for content in ("secret", "Placeholder", "example.com", ".eml", "INBOX"):
        assert content not in warning


def test_compute_failure_keeps_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(text: str) -> str:
        raise RuntimeError("secret mail text")

    monkeypatch.setattr(query, "strip_quote_tail", boom)

    database = _import(tmp_path, _eml(_ISSUE_HTML, _ISSUE_IMAGES))

    _assert_persisted_but_not_recorded(database)


def test_upgraded_database_leaves_existing_messages_unrecorded(
    tmp_path: Path,
) -> None:
    database = _import(tmp_path, _eml(_ISSUE_HTML, _ISSUE_IMAGES))
    connection = sqlite3.connect(database)
    try:
        connection.execute("DROP TABLE inline_image_refs")
        connection.execute("DROP TABLE inline_image_messages")
        connection.commit()
    finally:
        connection.close()
    before = _rows(database, "SELECT * FROM messages")

    # The old mail is still staged, so this import sees it again as a duplicate.
    _import(tmp_path)

    assert _rows(database, "SELECT * FROM messages") == before
    assert _messages(database) == []
    assert _refs(database) == []


def test_table_separators_are_not_text(tmp_path: Path) -> None:
    html = (
        '<table><tr><td>品項甲</td><td><img src="cid:a@example"></td>'
        '<td><img src="cid:b@example"></td></tr></table>'
    )

    database = _import(
        tmp_path, _eml(html, {"a@example": "a.png", "b@example": "b.png"})
    )

    assert _refs(database) == [
        (1, "a.png", 1, "品項甲", None, 0),
        (2, "b.png", 1, None, 1, 0),
    ]


def test_empty_cid_does_not_match_a_part_without_content_id(tmp_path: Path) -> None:
    message = EmailMessage()
    message.set_content('<p>圖</p><img src="cid:<>">', subtype="html")
    message.add_attachment(
        _PNG, maintype="image", subtype="png", filename="plain-attachment.png"
    )

    database = _import(tmp_path, message.as_bytes())

    assert _rows(database, "SELECT attachment_id FROM inline_image_refs") == [(None,)]


def _sides(database: Path) -> list[tuple]:
    """``(name, in_new)`` per reference."""
    return [(row[1], row[2]) for row in _refs(database)]


def test_leading_image_above_a_top_banner_hides_nothing(tmp_path: Path) -> None:
    html = (
        '<img src="cid:logo@example"><p>[EXTERNAL]</p><p>請看新圖</p>'
        '<img src="cid:new@example">'
    )
    images = {"logo@example": "logo.png", "new@example": "new.png"}

    database = _import(tmp_path, _eml(html, images, reply=True))

    assert _messages(database) == [(1, 0)]
    assert _sides(database) == [("logo.png", 1), ("new.png", 1)]


def test_image_on_the_line_right_before_a_quote_header(tmp_path: Path) -> None:
    html = (
        "<p>新的內容</p>"
        '<p><img src="cid:new@example">From: someone@example.com</p>'
        "<p>Sent: Monday, 3 March 2025 09:00</p>"
        '<p>舊的內容</p><img src="cid:old-logo@example">'
    )

    database = _import(tmp_path, _eml(html, _ISSUE_IMAGES, reply=True))

    assert _messages(database) == [(1, 1)]
    assert _refs(database) == [
        (1, "new.png", 1, "新的內容", None, 0),
        (2, "old-logo.png", 0, "舊的內容", None, 0),
    ]


def test_table_that_changes_layout_with_markers_still_splits(tmp_path: Path) -> None:
    """Image-only cells turn a plain table into a data table with repeated text."""
    html = (
        '<table><tr><td rowspan="2">品項甲</td><td><img src="cid:a@example"></td></tr>'
        '<tr><td><img src="cid:b@example"></td></tr></table><p>以上</p>'
        + _QUOTE_HEADER
        + '<p>舊的內容</p><img src="cid:c@example">'
    )
    images = {"a@example": "a.png", "b@example": "b.png", "c@example": "c.png"}

    database = _import(tmp_path, _eml(html, images, reply=True))

    assert _sides(database) == [("a.png", 1), ("b.png", 1), ("c.png", 0)]


def test_interleaved_reply_splits_by_line(tmp_path: Path) -> None:
    html = (
        "<p>&gt; 問題一</p><p>&gt; 第二行</p>"
        '<p><img src="cid:q@example"></p>'
        "<p>&gt; 第三行</p><p>回答如下</p>"
        '<img src="cid:a@example">'
    )
    images = {"q@example": "q.png", "a@example": "a.png"}

    database = _import(tmp_path, _eml(html, images, reply=True))

    assert _messages(database) == [(1, 1)]
    assert _sides(database) == [("q.png", 0), ("a.png", 1)]
    assert _refs(database)[1][3] == "回答如下"


def test_every_image_of_a_non_reply_is_new(tmp_path: Path) -> None:
    html = (
        "<p>轉寄給你</p><p>-----Original Message-----</p><p>原本的話</p>"
        '<img src="cid:a@example">'
    )

    database = _import(tmp_path, _eml(html, {"a@example": "a.png"}))

    # The boundary is still recorded as stripping finds it.
    assert _messages(database) == [(0, 1)]
    assert _refs(database) == [(1, "a.png", 1, "原本的話", None, 0)]


@pytest.mark.parametrize(
    ("html", "preceding"),
    [
        (
            "<p>Please change the outer carton label\r\nto look like\r\nthis:</p>",
            "…l to look like this:",
        ),
        ("<p>外箱標籤請改成\r\n下面這樣：</p>", "外箱標籤請改成 下面這樣："),
        ("<pre>第一行\n第二行</pre>", "第二行"),
    ],
)
def test_source_line_wraps_do_not_cut_the_preceding_text(
    tmp_path: Path, html: str, preceding: str
) -> None:
    database = _import(
        tmp_path, _eml(html + '<img src="cid:a@example">', {"a@example": "a.png"})
    )

    assert _refs(database) == [(1, "a.png", 1, preceding, None, 0)]


def test_sender_text_cannot_forge_an_image_marker(tmp_path: Path) -> None:
    html = '<p>圖\ue1009\ue101</p><img src="cid:a@example">'

    database = _import(tmp_path, _eml(html, {"a@example": "a.png"}))

    assert _refs(database) == [(1, "a.png", 1, "圖9", None, 0)]
