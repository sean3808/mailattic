"""#136: a reply quotes the original's own HTML, with the original .eml as oracle.

The customer's message as it arrived (the RFC822 bytes on the IMAP server) is
the acceptance standard: the quoted block must keep its images, tables and
paragraphs, and every ``cid:`` image it references must travel in the draft.
When the original cannot be fetched the draft falls back to the stored text
and says so; it never falls back silently.
"""

from __future__ import annotations

import asyncio
import imaplib
import json
import sqlite3
from collections.abc import Mapping
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from mailattic.cli import build_parser, main
from mailattic.imap_native import NativeImapClient
from mailattic.mcp_server import create_server
from mailattic.original_export import imap_original_fetcher
from mailattic.outbound import (
    _prepare_draft_for_send,
    assemble_draft_reply,
    build_quoted_reply_bodies,
)
from mailattic.outbound_commands import _handle_draft_reply
from mailattic.reply_quote import (
    InlinePart,
    OriginalUnavailable,
    quotable_original_from_rfc822,
    verify_quoted_html,
)
from tests.test_original_export import FakeImapClient, FakeImapConnection
from tests.test_outbound_draft import PLACEHOLDER_SMTP_SETTINGS, _seed_message

SEEDED_MESSAGE_ID = "<test-msg-123@mailattic.test>"
OWN = "sean3808@mailattic.test"
LOGO_PNG = b"\x89PNG\r\n\x1a\n" + b"logo-bytes" * 8

ORIGINAL_HTML = """<html><head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8">
<style><!--
p.MsoNormal {margin:0cm; font-size:11.0pt; font-family:"Calibri",sans-serif;}
--></style></head>
<body lang="EN-US" style="word-wrap:break-word">
<div class="WordSection1">
<p class="MsoNormal">Dear Sean</p>
<p class="MsoNormal">Please find the revised invoice as requested.</p>
<table border="1" cellpadding="0">
<tr><td><p class="MsoNormal">No</p></td><td><p class="MsoNormal">Item</p></td>
<td><p class="MsoNormal">Qty</p></td></tr>
<tr><td><p class="MsoNormal">1</p></td><td><p class="MsoNormal">RED DYE</p></td>
<td><p class="MsoNormal">310</p></td></tr></table>
<p class="MsoNormal">Best regards</p>
<p class="MsoNormal">
<img width="120" src="cid:image001.png@01DB0000.00000000" alt="logo"></p>
<p class="MsoNormal"><img src="https://example.com/sig/line.png" alt=""></p>
<p class="MsoNormal">Alice Chen<br>Logistics</p>
</div></body></html>"""


def _original_eml(html_body: str = ORIGINAL_HTML, *, with_html: bool = True) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Alice Chen <client@example.com>"
    msg["To"] = OWN
    msg["Subject"] = "Test subject"
    msg["Message-ID"] = SEEDED_MESSAGE_ID
    msg.set_content(
        "Dear Sean\n\nPlease find the revised invoice as requested.\n\n"
        "[https://example.com/sig/line.png]\nAlice Chen\n"
    )
    if with_html:
        msg.add_alternative(html_body, subtype="html")
        msg.get_body(preferencelist=("html",)).add_related(
            LOGO_PNG,
            "image",
            "png",
            cid="<image001.png@01DB0000.00000000>",
            filename="image001.png",
        )
    return msg.as_bytes()


def _fetch_returning(payload: bytes):
    def fetch(_message: Mapping[str, object]) -> bytes:
        return payload

    return fetch


def _fetch_raising(reason: str):
    def fetch(_message: Mapping[str, object]) -> bytes:
        raise OriginalUnavailable(reason)

    return fetch


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def _reply(tmp_path: Path, fetch, **kwargs):
    return assemble_draft_reply(
        _seed_message(tmp_path),
        SEEDED_MESSAGE_ID,
        own_address=OWN,
        draft_dir=tmp_path / "outbound" / "drafts",
        body_text="Thanks, noted.",
        fetch_original=fetch,
        **kwargs,
    )


def _draft(result) -> EmailMessage:
    return message_from_bytes(
        Path(result.draft_path).read_bytes(), policy=policy.default
    )


def _quoted_soup(draft: EmailMessage) -> BeautifulSoup:
    html_body = draft.get_body(preferencelist=("html",)).get_content()
    return BeautifulSoup(html_body.split("<hr>", 1)[1], "html.parser")


def _body_soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "html.parser")
    return soup.body or soup


# --- the original .eml as oracle ---------------------------------------------


def test_reply_quotes_the_originals_html_structure(tmp_path: Path) -> None:
    result = _reply(tmp_path, _fetch_returning(_original_eml()))

    original = _body_soup(ORIGINAL_HTML)
    quoted = _quoted_soup(_draft(result))
    # Same visible text, same images in the same order, same table cells.
    assert quoted.get_text(" ", strip=True).endswith(original.get_text(" ", strip=True))
    assert [img["src"] for img in quoted.find_all("img")] == [
        img["src"] for img in original.find_all("img")
    ]
    assert [td.get_text(strip=True) for td in quoted.find_all("td")] == [
        td.get_text(strip=True) for td in original.find_all("td")
    ]
    assert len(quoted.find_all("p")) == len(original.find_all("p"))
    # The sender's <style> block does not travel: it would reach our reply too.
    assert quoted.find("style") is None
    # The flattened text never reaches the customer.
    assert "[https://" not in str(quoted)
    assert result.quote_source == "original"


def test_every_quoted_cid_image_travels_in_the_draft(tmp_path: Path) -> None:
    result = _reply(tmp_path, _fetch_returning(_original_eml()))

    draft = _draft(result)
    cids = {
        img["src"][4:]
        for img in _quoted_soup(draft).find_all("img")
        if img["src"].startswith("cid:")
    }
    parts = {
        str(part["Content-ID"]).strip("<>"): part
        for part in draft.walk()
        if part.get("Content-ID")
    }
    assert cids == {"image001.png@01DB0000.00000000"}
    assert cids <= parts.keys()
    image = parts["image001.png@01DB0000.00000000"]
    assert image.get_content() == LOGO_PNG
    assert image.get_content_disposition() == "inline"
    # The image sits next to the HTML it belongs to, not in the attachment list.
    assert draft.get_body(preferencelist=("related",)) is not None
    assert list(draft.iter_attachments()) == []


def test_plain_alternative_still_quotes_the_stored_text(tmp_path: Path) -> None:
    result = _reply(tmp_path, _fetch_returning(_original_eml()))

    plain = _draft(result).get_body(preferencelist=("plain",)).get_content()
    assert "Thanks, noted." in plain
    assert "<p" not in plain
    assert result.body_text.startswith("Thanks, noted.")


def test_draft_with_quoted_original_prepares_for_send(tmp_path: Path) -> None:
    result = _reply(
        tmp_path,
        _fetch_returning(_original_eml()),
        attachments=[_write(tmp_path / "invoice.pdf", b"%PDF-1.4 x")],
    )

    prepared = _prepare_draft_for_send(result.draft_id, tmp_path / "evidence.db")

    assert prepared.fingerprint == result.fingerprint
    assert [p.get_filename() for p in prepared.msg.iter_attachments()] == [
        "invoice.pdf"
    ]
    assert prepared.msg.get_body(preferencelist=("related",)) is not None


def test_font_style_does_not_restyle_the_quoted_original() -> None:
    quotable = quotable_original_from_rfc822(_original_eml())
    assert quotable is not None
    original = {
        "sender_name": "Alice Chen",
        "sender_email": "client@example.com",
        "sent_at": "2026-05-26T09:03:07",
        "subject": "Test subject",
        "body_text": "flattened",
        "to": [],
        "cc": [],
    }

    _, html_body = build_quoted_reply_bodies(
        original,
        "My reply",
        font_style="font-family: 'Aptos', sans-serif",
        quotable=quotable,
    )

    wrapper, _, after = html_body.partition("</div><!-- reply -->")
    assert wrapper.startswith('<div style="font-family:')
    assert "My reply" in wrapper and "<b>From:</b>" in wrapper
    assert "Dear Sean" in after and "Dear Sean" not in wrapper
    assert "flattened" not in html_body


# --- extraction and sanitising -----------------------------------------------


def test_active_content_is_removed_and_everything_else_kept() -> None:
    html = (
        '<html><body onload="steal()"><script>alert(1)</script>'
        '<p onclick="x()" style="color:red">Hi <a href="javascript:x()">a</a> '
        '<a href="https://example.com/q">b</a></p>'
        '<iframe src="https://example.com"></iframe><object></object><embed>'
        '<base href="https://example.com/"><!--[if gte mso 9]><x:o/><![endif]-->'
        "</body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    fragment = quotable.html_fragment
    for gone in (
        "<script",
        "alert(1)",
        "onload",
        "onclick",
        "javascript:",
        "<iframe",
        "<object",
        "<embed",
        'example.com"',
        "<base",
    ):
        assert gone not in fragment
    for kept in (
        "color: red",
        'href="https://example.com/q"',
    ):
        assert kept in fragment
    assert "[if gte mso 9]" not in fragment


@pytest.mark.parametrize(
    "control",
    [
        "<input value='Approve'>",
        "<button>Approve</button>",
        "<select><option>Blue</option></select>",
        "<textarea>Notes</textarea>",
        "<form action='https://example.com'><button>Approve</button></form>",
        "<!--[if mso]><button>Approve</button><![endif]-->",
    ],
)
def test_form_controls_are_removed_and_still_quote_original(
    tmp_path: Path, control: str
) -> None:
    html = f"<html><body><p>Hi</p>{control}</body></html>"

    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))

    assert result.quote_source == "original"
    quoted_html = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    for tag in ("<input", "<button", "<select", "<textarea", "<form"):
        assert tag not in quoted_html
    assert "<p>Hi</p>" in quoted_html


def test_form_inside_removed_active_content_does_not_break_sanitising() -> None:
    html = (
        "<html><body><p>Hi</p>"
        "<object><form action='https://example.com'><p>x</p></form></object>"
        "</body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert "<object" not in quotable.html_fragment
    assert "<form" not in quotable.html_fragment
    assert "<p>Hi</p>" in quotable.html_fragment


@pytest.mark.parametrize(
    "inner", ["<form><p>Note</p></form>", "<script>alert(1)</script>"]
)
def test_conditional_comment_inside_removed_object_does_not_break_drafting(
    inner: str,
) -> None:
    html = (
        f"<html><body><object><!--[if mso]>{inner}<![endif]--></object>"
        "<p>Hi</p></body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert "<object" not in quotable.html_fragment
    # The <object> is unwrapped, so its fallback content (here a conditional
    # comment) stays, sanitised like any other.
    assert "<form" not in quotable.html_fragment
    assert "<script" not in quotable.html_fragment
    assert "alert(1)" not in quotable.html_fragment
    assert "<p>Hi</p>" in quotable.html_fragment


def test_styled_form_with_action_is_unwrapped_keeping_content() -> None:
    html = (
        '<html><body><form action="https://example.com/x" method="post" '
        'class="note" style="margin:0;color:#333"><p>Note</p></form></body></html>'
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert quotable.rejection_reason is None
    assert "<form" not in quotable.html_fragment
    assert "action=" not in quotable.html_fragment
    assert "<p>Note</p>" in quotable.html_fragment


def _eml_with_two_parts_under_one_cid(second_payload: bytes) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = SEEDED_MESSAGE_ID
    msg.set_content("x")
    msg.get_body(preferencelist=("plain",)).add_related(
        LOGO_PNG, "image", "png", cid="<logo@x>", filename="a.png"
    )
    msg.add_alternative('<p><img src="cid:logo@x"></p>', subtype="html")
    msg.get_body(preferencelist=("html",)).add_related(
        second_payload, "image", "png", cid="<logo@x>", filename="b.png"
    )
    return msg.as_bytes()


def test_two_different_images_under_one_content_id_neither_attached(
    tmp_path: Path,
) -> None:
    eml = _eml_with_two_parts_under_one_cid(LOGO_PNG + b"different")

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert not any(p.get("Content-ID") for p in _draft(result).walk())


def test_the_same_image_repeated_under_one_content_id_still_quotes(
    tmp_path: Path,
) -> None:
    eml = _eml_with_two_parts_under_one_cid(LOGO_PNG)

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"


@pytest.mark.parametrize(
    "html",
    [
        '<html><body><p style="width: expression(alert(1))">e</p></body></html>',
        r'<html><body><a style="background:url(java\9 script:alert(1))">x</a>'
        "</body></html>",
        "<html><head><style>@import url(https://example.com/a.css);"
        "p{color:blue}</style></head><body><p>Hi</p></body></html>",
        "<html><head><style>p{width:expression(alert(1))}</style></head>"
        "<body><p>Hi</p></body></html>",
        "<html><body><!--[if mso]><style>@import 'x.css';</style><![endif]-->"
        "<p>Hi</p></body></html>",
        '<html><body><div style="width:expression(1)"><p>Note</p></div></body></html>',
    ],
)
def test_active_styles_are_removed_and_still_quote_original(
    tmp_path: Path, html: str
) -> None:
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))

    assert result.quote_source == "original"
    quoted_html = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    assert "expression(" not in quoted_html
    assert "@import" not in quoted_html
    assert "javascript:" not in quoted_html


def test_meta_refresh_is_removed_even_without_a_body() -> None:
    html = '<meta http-equiv="refresh" content="0;url=https://example.com/x"><p>Hi</p>'

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert "refresh" not in quotable.html_fragment
    assert "<p>Hi</p>" in quotable.html_fragment


def test_script_urls_are_refused_in_any_attribute() -> None:
    html = (
        "<html><body>"
        '<svg><set attributeName="href" to="javascript:alert(1)"/></svg>'
        '<a href="data:text/html,x">d</a>'
        '<img src="data:image/png;base64,AAAA">'
        '<p style="color: red">kept</p>'
        "</body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    fragment = quotable.html_fragment
    for gone in ("javascript:", "data:text/html"):
        assert gone not in fragment
    assert 'src="data:image/png;base64,AAAA"' in fragment
    assert 'style="color: red"' in fragment


@pytest.mark.parametrize(
    "attribute",
    [
        'href="java&#x09;script:alert(1)"',
        'href="java&#10;script:alert(1)"',
        'href="&#x01; javascript:alert(1)"',
        'href="vb&#13;script:msgbox(1)"',
        'href="da&#9;ta:text/html,x"',
    ],
)
def test_script_urls_split_by_tabs_or_controls_are_refused(attribute: str) -> None:
    # A URL parser drops tabs and newlines anywhere and controls at the edges
    # before it reads the scheme, so these are still active links.
    html = f"<html><body><a {attribute}>x</a></body></html>"

    assert verify_quoted_html(f"<a {attribute}>x</a>") is not None
    quotable = quotable_original_from_rfc822(_original_eml(html))
    assert quotable is not None and quotable.rejection_reason is None
    wrapper = BeautifulSoup(quotable.html_fragment, "html.parser").find("a")
    assert wrapper is not None
    assert "href" not in wrapper.attrs


def _eml_with_cid(html_body: str, content_id: str | None) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = SEEDED_MESSAGE_ID
    msg.set_content("x")
    msg.add_alternative(html_body, subtype="html")
    if content_id is not None:
        msg.get_body(preferencelist=("html",)).add_related(
            LOGO_PNG, "image", "png", cid=f"<{content_id}>", filename="a.png"
        )
    return msg.as_bytes()


def test_cid_with_an_html_special_character_still_resolves(tmp_path: Path) -> None:
    eml = _eml_with_cid('<p><img src="cid:img&amp;1@x"></p>', "img&1@x")

    result = _reply(tmp_path, _fetch_returning(eml))

    draft = _draft(result)
    assert result.quote_source == "original"
    assert {str(p["Content-ID"]) for p in draft.walk() if p.get("Content-ID")} == {
        "<img&1@x>"
    }


def test_plain_only_original_has_nothing_to_quote_as_html() -> None:
    assert quotable_original_from_rfc822(_original_eml(with_html=False)) is None


def test_mislabelled_charset_is_decoded_like_ingest() -> None:
    msg = EmailMessage()
    msg["Message-ID"] = SEEDED_MESSAGE_ID
    msg.set_content("x")
    msg.add_alternative(
        "<html><body><p>染廠來電，仍未收到藥劑</p></body></html>".encode("big5"),
        "text",
        "html",
        cte="base64",
    )
    html_part = msg.get_body(preferencelist=("html",))
    html_part.set_param("charset", "big5")

    quotable = quotable_original_from_rfc822(msg.as_bytes())

    assert quotable is not None
    assert "染廠來電，仍未收到藥劑" in quotable.html_fragment


# --- fallback is never silent ------------------------------------------------


@pytest.mark.parametrize(
    ("fetch", "note", "expected_notice_phrase"),
    [
        (None, "original fetch not configured", "fix the send settings"),
        (
            _fetch_raising("Original message not found on IMAP server."),
            "Original message not found on IMAP server.",
            "regenerate the draft later, or reply from Outlook",
        ),
        (
            _fetch_returning(_original_eml(with_html=False)),
            "original has no HTML body",
            "the original was plain text",
        ),
    ],
)
def test_unavailable_original_falls_back_to_stored_text_and_says_why(
    tmp_path: Path, fetch, note: str, expected_notice_phrase: str
) -> None:
    result = _reply(tmp_path, fetch)

    assert result.quote_source == "stored_text"
    assert result.quote_note == note
    assert result.quote_notice is not None
    assert expected_notice_phrase in result.quote_notice
    assert "original body" in str(_quoted_soup(_draft(result)))


def test_style_tag_import_and_expression_are_removed() -> None:
    html = (
        "<html><head>"
        "<style>@import url(https://evil.example/a.css);</style>"
        "<style>p{width:expression(alert(1))}</style>"
        "<style>p{color:blue}</style>"
        "</head><body><p>Hi</p></body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert quotable.rejection_reason is None
    assert "@import" not in quotable.html_fragment
    assert "expression(" not in quotable.html_fragment
    assert "<style" not in quotable.html_fragment
    assert verify_quoted_html("<style>@import 'x.css';</style><p>Hi</p>") is not None
    assert (
        verify_quoted_html("<style>p{width:expression(1)}</style><p>Hi</p>") is not None
    )


@pytest.mark.parametrize(
    "css",
    [
        r"@\69mport url(https://example.com/a.css);",
        r"@\000069 mport url(https://example.com/a.css);",
        r"@i\mport url(https://example.com/a.css);",
        "@imp/**/ort url(https://example.com/a.css);",
        r"p{width:e\78pression(alert(1))}",
        "p{width:expr/* x */ession(alert(1))}",
        r"p{background:url(java\73 cript:alert(1))}",
    ],
)
def test_css_escapes_and_comments_do_not_hide_active_style(css: str) -> None:
    # A renderer decodes CSS escapes and drops comments before reading the rule.
    assert verify_quoted_html(f"<style>{css}</style><p>Hi</p>") is not None
    html = f"<html><head><style>{css}</style></head><body><p>Hi</p></body></html>"
    quotable = quotable_original_from_rfc822(_original_eml(html))
    assert quotable is not None and quotable.rejection_reason is None
    assert "<style>" not in quotable.html_fragment


def test_word_vml_behavior_rule_does_not_block_the_quote() -> None:
    # Every Word-generated mail carries this; the block is dropped like any
    # <style>, and the quote still goes out as the original.
    css = r"v\:* {behavior:url(#default#VML);} o\:* {behavior:url(#default#VML);}"
    html = f"<html><head><style>{css}</style></head><body><p>Hi</p></body></html>"

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert "behavior:" not in quotable.html_fragment
    assert "<p>Hi</p>" in quotable.html_fragment


def test_escaped_cid_in_css_with_missing_part_quotes_original(tmp_path: Path) -> None:
    html = (
        r'<html><body><p style="background:url(c\69 d:bg@example.com)">'
        "x</p></body></html>"
    )

    result = _reply(tmp_path, _fetch_returning(_eml_with_cid(html, None)))

    assert result.quote_source == "original"


def test_cli_reports_the_quote_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = _seed_message(tmp_path)
    body = _write(tmp_path / "body.txt", b"Thanks, noted.")
    env_file = tmp_path / "placeholder.env"
    env_file.write_text(PLACEHOLDER_SMTP_SETTINGS, encoding="utf-8")
    args = build_parser().parse_args(
        [
            "draft-reply",
            SEEDED_MESSAGE_ID,
            "--body-from",
            str(body),
            "--database",
            str(db_path),
            "--env-file",
            str(env_file),
        ]
    )

    assert _handle_draft_reply(args) == 0

    out = capsys.readouterr().out
    assert "Quote: stored text (" in out
    assert "Quote notice:" in out
    assert "regenerating will not change this" in out


# --- the IMAP fetcher --------------------------------------------------------

IMAP_ENV = {
    "IMAP_HOST": "imap.example.com",
    "IMAP_PORT": "993",
    "IMAP_USER": OWN,
    "IMAP_PASSWORD": "placeholder",
}
IMAP_ANCHOR = {
    "message_id": SEEDED_MESSAGE_ID,
    "pst_source": f"imap:{OWN}:INBOX",
    "source_input_mode": "maildir",
    "folder_path": "INBOX",
    "logical_locator": "INBOX/uid-7",
}


def test_fetcher_returns_the_verified_original_from_imap() -> None:
    original = _original_eml()
    fake = FakeImapClient(FakeImapConnection({7: original}))
    fetch = imap_original_fetcher(IMAP_ENV, client_factory=lambda _env: fake)

    assert fetch(IMAP_ANCHOR) == original
    assert fake.close_calls == 1


def test_fetcher_finds_a_moved_original_by_message_id() -> None:
    original = _original_eml()
    fake = FakeImapClient(
        FakeImapConnection({42: original}, {"test-msg-123@mailattic.test": [42]})
    )
    fetch = imap_original_fetcher(IMAP_ENV, client_factory=lambda _env: fake)

    assert fetch(IMAP_ANCHOR) == original


def test_fetcher_reports_an_original_gone_from_the_server() -> None:
    fake = FakeImapClient(FakeImapConnection({}))
    fetch = imap_original_fetcher(IMAP_ENV, client_factory=lambda _env: fake)

    with pytest.raises(OriginalUnavailable, match="not found"):
        fetch(IMAP_ANCHOR)
    assert fake.close_calls == 1


def test_fetcher_refuses_without_imap_settings() -> None:
    fetch = imap_original_fetcher({"SMTP_USER": OWN})

    with pytest.raises(OriginalUnavailable, match="IMAP"):
        fetch(IMAP_ANCHOR)


def test_fetcher_does_not_reach_outlook_for_a_pst_anchor() -> None:
    fetch = imap_original_fetcher(
        IMAP_ENV, client_factory=lambda _env: pytest.fail("must not connect")
    )
    pst_anchor = {
        **IMAP_ANCHOR,
        "pst_source": "C:/archive/mailbox.pst",
        "source_input_mode": "file",
    }

    with pytest.raises(OriginalUnavailable, match="PST"):
        fetch(pst_anchor)


def test_fetcher_turns_connection_failure_into_unavailable() -> None:
    def broken(_env):
        raise ConnectionResetError("connection refused")

    fetch = imap_original_fetcher(IMAP_ENV, client_factory=broken)

    with pytest.raises(OriginalUnavailable, match="connection refused") as exc_info:
        fetch(IMAP_ANCHOR)
    assert exc_info.value.category == "temporary"


def test_fetcher_propagates_unexpected_connection_error() -> None:
    def broken(_env):
        raise TypeError("connection bug")

    fetch = imap_original_fetcher(IMAP_ENV, client_factory=broken)

    with pytest.raises(TypeError, match="connection bug"):
        fetch(IMAP_ANCHOR)


def test_fetcher_turns_imap_lookup_error_into_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_client, _message):
        raise imaplib.IMAP4.error("lookup failed")

    monkeypatch.setattr("mailattic.original_export._find_imap_rfc822", broken)
    fake = FakeImapClient(FakeImapConnection({}))
    fetch = imap_original_fetcher(IMAP_ENV, client_factory=lambda _env: fake)

    with pytest.raises(OriginalUnavailable, match="lookup failed") as exc_info:
        fetch(IMAP_ANCHOR)
    assert exc_info.value.category == "temporary"


def test_fetcher_propagates_unexpected_lookup_error_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_client, _message):
        raise TypeError("lookup bug")

    monkeypatch.setattr("mailattic.original_export._find_imap_rfc822", broken)
    fake = FakeImapClient(FakeImapConnection({}))
    fetch = imap_original_fetcher(IMAP_ENV, client_factory=lambda _env: fake)

    with pytest.raises(TypeError, match="lookup bug"):
        fetch(IMAP_ANCHOR)
    assert fake.close_calls == 1


def test_mcp_draft_reply_returns_quote_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from mailattic.mcp_server import create_server

    db_path = _seed_message(tmp_path)
    env_file = tmp_path / "smtp.env"
    env_file.write_text(PLACEHOLDER_SMTP_SETTINGS, encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_SMTP_ENV_FILE", str(env_file))

    server = create_server(database_path=db_path)
    res = asyncio.run(
        server.call_tool(
            "mail_draft_reply",
            {"message_id": SEEDED_MESSAGE_ID, "body_text": "Noted."},
        )
    )
    data = res.structured_content
    assert data is not None
    assert data["quote_source"] == "stored_text"
    assert data["quote_notice"] is not None
    assert "regenerating will not change this" in data["quote_notice"]


def test_cid_urls_are_percent_decoded_before_matching(tmp_path: Path) -> None:
    # RFC 2392: cid:logo%2Bblue@example.test maps to <logo+blue@example.test>.
    html = '<p><img src="cid:logo%2Bblue@example.test"></p>'

    undecoded_only = _eml_with_cid(html, "logo%2Bblue@example.test")
    res_undecoded = _reply(tmp_path / "undecoded", _fetch_returning(undecoded_only))
    assert res_undecoded.quote_source == "original"
    quotable_undecoded = quotable_original_from_rfc822(undecoded_only)
    assert quotable_undecoded is not None and quotable_undecoded.inline_parts == ()

    decoded_part = _eml_with_cid(html, "logo+blue@example.test")
    quoted = _reply(tmp_path / "decoded", _fetch_returning(decoded_part))
    assert quoted.quote_source == "original"
    quotable = quotable_original_from_rfc822(decoded_part)
    assert quotable is not None and quotable.rejection_reason is None
    assert len(quotable.inline_parts) == 1
    assert quotable.inline_parts[0].content_id == "logo+blue@example.test"


def test_form_element_is_unwrapped_keeping_content(tmp_path: Path) -> None:
    styled_form = (
        "<html><head><style>form.note{border:3px solid red}</style></head>"
        '<body><form class="note"><p>Note</p></form></body></html>'
    )
    res_styled = _reply(
        tmp_path / "styled", _fetch_returning(_original_eml(styled_form))
    )
    assert res_styled.quote_source == "original"
    styled_html = _draft(res_styled).get_body(preferencelist=("html",)).get_content()
    assert "<form" not in styled_html.split("<hr>", 1)[1]
    assert "<p>Note</p>" in styled_html

    bare_form = "<html><body><form><p>x</p></form></body></html>"
    res_bare = _reply(tmp_path / "bare", _fetch_returning(_original_eml(bare_form)))
    assert res_bare.quote_source == "original"
    bare_html = _draft(res_bare).get_body(preferencelist=("html",)).get_content()
    assert "<form" not in bare_html.split("<hr>", 1)[1]
    assert "<p>x</p>" in bare_html

    gate_reason = verify_quoted_html("<form><p>x</p></form>")
    assert gate_reason is not None and "form" in gate_reason.lower()


def test_style_type_text_css_quotes_original(tmp_path: Path) -> None:
    html = (
        '<html><head><style type="TEXT/CSS">p{color:black}</style></head>'
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_outlook_vml_conditional_style_block_quotes_original(
    tmp_path: Path,
) -> None:
    vml_style = (
        "<!--[if !mso]>\r\n"
        "<style>\r\n"
        "v\\:* {behavior:url(#default#VML);}\r\n"
        "o\\:* {behavior:url(#default#VML);}\r\n"
        "w\\:* {behavior:url(#default#VML);}\r\n"
        ".shape {behavior:url(#default#VML);}\r\n"
        "</style>\r\n"
        "<![endif]-->"
    )
    live_style = (
        "<!--\r\n"
        "a:link, span.MsoHyperlink {color:#467886;}\r\n"
        "span.EmailStyle19 {color:windowtext;}\r\n"
        "-->"
    )
    html = (
        f"<html><head>{vml_style}<style>{live_style}</style></head>"
        '<body link="#467886" vlink="#96607D">'
        '<p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_double_dot_selector_rule_is_dropped_and_passes(tmp_path: Path) -> None:
    html = (
        "<html><head><style>"
        "..MsoChpDefault {mso-style-type:export-only;}"
        "</style></head>"
        '<body link="#467886" vlink="#96607D">'
        '<p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_outlook_div_with_excluding_class_passes(tmp_path: Path) -> None:
    html = (
        "<html><head><style>div.WordSection1{page:WordSection1}</style></head>"
        '<body><div class="WordSection1"><p>x</p></div></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_fragment_without_wrappers_allows_div_selector(tmp_path: Path) -> None:
    html = "<style>div>p{display:none}</style><div><p>x</p></div>"
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_outlook_live_style_with_bgcolor_and_link_hints_passes(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>"
        "a:link, span.MsoHyperlink{color:#467886}"
        "span.EmailStyle19{color:windowtext}"
        "</style></head>"
        '<body bgcolor="white" link="#467886" vlink="#96607D">'
        '<p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_body_text_hint_with_unmatched_class_rule_passes(tmp_path: Path) -> None:
    html = (
        "<html><head><style>.theme{color:blue}</style></head>"
        '<body text="red"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_head_movable_tag_and_trailing_comments_outside_body_pass(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head></head><style>p{}</style><body><p>x</p></body>"
        "<!-- trailing --></html>\n<!--[if mso]><![endif]-->"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


# --- Route 4: best-effort quote + safety cleanup ---


def test_route4_style_rule_with_body_link_hint_quotes_original(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>a{color:red}</style></head>"
        '<body link="green"><p><a href="https://example.test/">link</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert "a{color:red}" not in draft_html
    assert "https://example.test/" in draft_html


def test_route4_media_important_and_all_initial_styles_do_not_block_quote(
    tmp_path: Path,
) -> None:
    html = (
        '<html><head><style media="print">p{color:black}</style>'
        "<style>@media screen{p{color:blue!important;all:initial}}</style></head>"
        "<body><p>Hello</p></body></html>"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert "<style" not in draft_html
    assert "<p>Hello</p>" in draft_html


def test_route4_tab_in_cid_scheme_still_attaches_image(tmp_path: Path) -> None:
    html = '<html><body><img src="c&#9;id:logo@example.test"></body></html>'
    eml = _eml_with_cid(html, "logo@example.test")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "original"
    draft = _draft(result)
    cids = [str(p.get("Content-ID", "")) for p in draft.walk() if p.get("Content-ID")]
    assert any("logo@example.test" in cid for cid in cids)


def test_route4_outside_body_and_reserved_class_quote_original(
    tmp_path: Path,
) -> None:
    html = (
        '<html><body><p class="mailattic-quoted-body">inside</p></body>'
        "<p>outside</p></html>"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert "inside" in draft_html
    assert "outside" in draft_html


def test_route4_form_unwrapped_and_controls_removed_keeping_text(
    tmp_path: Path,
) -> None:
    html = (
        '<html><body><form action="https://x.example.test/">'
        '<input name="q"><button>Go</button> visible text</form></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    quoted_part = draft_html.split("<hr>", 1)[1]
    assert "<form" not in quoted_part
    assert "<input" not in quoted_part
    assert "<button" not in quoted_part
    assert "action=" not in quoted_part
    assert "visible text" in quoted_part


def test_route4_active_css_removed_from_style_attr_and_tag(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>p{width:expression(1)}</style></head>"
        '<body><p style="background:url(javascript:alert(1))">Hi</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    quoted_part = draft_html.split("<hr>", 1)[1]
    assert "expression(" not in quoted_part
    assert "javascript:" not in quoted_part
    assert "Hi" in quoted_part


def test_route4_verify_quoted_html_fails_closed_on_script() -> None:
    reason = verify_quoted_html("<p>Hi</p><script>alert(1)</script>")
    assert reason is not None
    assert "script" in reason.lower()


# --- Route 4, codex round: global CSS, parser differentials, resource scope ---


def test_svg_style_hiding_markup_is_removed_and_gate_rejects_style() -> None:
    # html.parser reads <style> as raw text; inside <svg> a browser reads markup.
    html = "<p>x</p><svg><style><script>alert(1)</script></style></svg>"

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert "<script" not in quotable.html_fragment
    assert "<style" not in quotable.html_fragment
    assert "<p>x</p>" in quotable.html_fragment
    assert verify_quoted_html("<svg><style><script></script></style></svg>")


def test_original_stylesheet_cannot_reach_our_reply(tmp_path: Path) -> None:
    html = (
        "<html><head><style>table{display:none}</style></head>"
        "<body><p>Orig</p></body></html>"
    )

    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))

    assert result.quote_source == "original"
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert "display:none" not in draft_html
    assert "<style" not in draft_html


def test_quote_sits_in_its_own_clipping_box_after_the_reply(tmp_path: Path) -> None:
    html = '<html><body><p style="position:fixed;top:0">Orig</p></body></html>'

    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))

    assert result.quote_source == "original"
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    box = '<div style="position:relative;overflow-x:auto;overflow-y:hidden">'
    assert draft_html.index("Thanks, noted.") < draft_html.index(box)
    assert draft_html.index(box) < draft_html.index("Orig")
    assert "position:fixed" not in draft_html


def test_object_fallback_text_is_kept_and_params_removed() -> None:
    html = (
        '<object type="image/png" data="x.png"><param name="movie" value="x">'
        "<p>Order total: 100</p></object>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert "<p>Order total: 100</p>" in quotable.html_fragment
    assert "<object" not in quotable.html_fragment
    assert "<param" not in quotable.html_fragment


# --- Route 5: allowlist sanitiser + html5lib post-condition gate ---


def test_route5_ac01_svg_style_script_removed_and_text_kept(tmp_path: Path) -> None:
    html = "<svg><style><script>alert(1)</script></style></svg><p>x</p>"
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    assert "<script" not in quoted
    assert "<svg" not in quoted
    assert "<p>x</p>" in quoted


def test_route5_ac02_style_tag_display_none_does_not_hide_reply(tmp_path: Path) -> None:
    html = "<style>table{display:none}</style><p>Orig</p>"
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert "<style" not in draft_html
    assert "display:none" not in draft_html
    assert "Thanks, noted." in draft_html
    assert "Orig" in draft_html


def test_route5_ac03_unsafe_css_properties_and_var_stripped(tmp_path: Path) -> None:
    html = (
        '<p style="--p:fixed;position:var(--p);inset:0;background:white;'
        'color:blue">A</p>'
        '<p style="position:fixed;top:0">B</p>'
        '<p style="margin-top:-1000px">C</p>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split('<div style="position:relative;overflow-x:auto;overflow-y:hidden">', 1)[
            1
        ]
    )
    for forbidden in ("position", "inset", "margin", "var("):
        assert forbidden not in quoted
    assert "color: blue" in quoted
    assert "A" in quoted and "B" in quoted and "C" in quoted


def test_route5_ac04_https_url_containing_cid_substring_attaches_nothing(
    tmp_path: Path,
) -> None:
    eml = _eml_with_cid(
        '<img src="https://example.test/render?label=cid:private@example.test">',
        "private@example.test",
    )
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "original"
    assert not [p for p in _draft(result).walk() if p.get("Content-ID")]


def test_route5_ac05_text_attribute_cid_attaches_nothing(tmp_path: Path) -> None:
    eml = _eml_with_cid(
        '<p title="cid:private@x" alt="cid:private@x">Hello</p>',
        "private@x",
    )
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "original"
    assert not [p for p in _draft(result).walk() if p.get("Content-ID")]


def test_route5_ac06_tab_in_cid_scheme_normalises_to_canonical_src(
    tmp_path: Path,
) -> None:
    eml = _eml_with_cid('<img src="c&#9;id:logo@x">', "logo@x")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "original"
    draft = _draft(result)
    assert {str(p["Content-ID"]) for p in draft.walk() if p.get("Content-ID")} == {
        "<logo@x>"
    }
    quoted = draft.get_body(preferencelist=("html",)).get_content().split("<hr>", 1)[1]
    assert 'src="cid:logo@x"' in quoted


def test_route5_ac07_cid_entity_and_percent_encoded_resolve(tmp_path: Path) -> None:
    eml_amp = _eml_with_cid('<p><img src="cid:img&amp;1@x"></p>', "img&1@x")
    res_amp = _reply(tmp_path / "amp", _fetch_returning(eml_amp))
    assert res_amp.quote_source == "original"
    assert {
        str(p["Content-ID"]) for p in _draft(res_amp).walk() if p.get("Content-ID")
    } == {"<img&1@x>"}

    eml_pct = _eml_with_cid('<p><img src="cid:logo%2Bblue@x"></p>', "logo+blue@x")
    res_pct = _reply(tmp_path / "pct", _fetch_returning(eml_pct))
    assert res_pct.quote_source == "original"
    assert {
        str(p["Content-ID"]) for p in _draft(res_pct).walk() if p.get("Content-ID")
    } == {"<logo+blue@x>"}


def test_route5_ac08_missing_cid_removes_src_keeps_alt_no_fallback(
    tmp_path: Path,
) -> None:
    eml = _eml_with_cid('<img src="cid:missing@x" alt="m">', None)
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "original"
    draft = _draft(result)
    assert not [p for p in draft.walk() if p.get("Content-ID")]
    quoted = draft.get_body(preferencelist=("html",)).get_content().split("<hr>", 1)[1]
    assert 'alt="m"' in quoted
    assert "cid:missing@x" not in quoted


def test_route5_ac09_non_image_and_svg_cid_parts_never_attached(
    tmp_path: Path,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = "Original"
    msg["From"] = "customer@example.test"
    msg["To"] = OWN
    msg["Message-ID"] = SEEDED_MESSAGE_ID
    msg.set_content("plain")
    msg.add_alternative(
        '<html><body><a href="cid:doc@x">doc</a>'
        '<img src="cid:svg@x" alt="s"></body></html>',
        subtype="html",
    )
    html_part = msg.get_body(preferencelist=("html",))
    assert html_part is not None
    html_part.add_related(
        b"%PDF-1.4", maintype="application", subtype="pdf", cid="<doc@x>"
    )
    html_part.add_related(b"<svg/>", maintype="image", subtype="svg+xml", cid="<svg@x>")
    result = _reply(tmp_path, _fetch_returning(msg.as_bytes()))
    assert result.quote_source == "original"
    draft = _draft(result)
    assert not [p for p in draft.walk() if p.get("Content-ID")]


def test_route5_ac10_xmp_literal_markup_is_escaped_and_visible(tmp_path: Path) -> None:
    html = "<xmp>Keep the literal <link> here</xmp>"
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    assert "Keep the literal &lt;link&gt; here" in quoted


def test_route5_ac11_form_and_controls_unwrapped_keeping_text(tmp_path: Path) -> None:
    html = (
        "<button>Approve</button><textarea>Notes here</textarea>"
        "<select><option>Choice A</option></select>"
        '<form action="https://x.example.test/"><p>visible</p></form>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    for word in ("Approve", "Notes here", "Choice A", "visible"):
        assert word in quoted
    for gone in ("<form", "<button", "<textarea", "<select", "action="):
        assert gone not in quoted


def test_route5_ac12_object_fallback_text_kept_without_object(tmp_path: Path) -> None:
    html = '<object data="x"><p>Order total: 100</p></object>'
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    assert "Order total: 100" in quoted
    assert "<object" not in quoted


def test_route5_ac13_noscript_escape_has_no_onerror_and_no_live_img_x(
    tmp_path: Path,
) -> None:
    html = (
        '<noscript><p title="</noscript><img src=x onerror=alert(1)>">y</p></noscript>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    assert "onerror" not in quoted
    assert 'src="x"' not in quoted


def test_route5_ac14_script_urls_and_events_stripped(tmp_path: Path) -> None:
    html = (
        '<a href="javascript:alert(1)">a</a>'
        '<a href="java&#9;script:alert(1)">b</a>'
        '<a href="data:text/html,<script>alert(1)</script>">c</a>'
        '<p onclick="alert(1)">d</p>'
        "<script>alert(1)</script>"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    for bad in ("javascript:", "data:text/html", "onclick", "<script", "alert(1)"):
        assert bad not in quoted


def test_route5_ac15_outlook_shaped_original_keeps_text_and_single_img(
    tmp_path: Path,
) -> None:
    outlook_html = (
        '<html xmlns:v="urn:schemas-microsoft-com:vml">'
        "<head><style>p.MsoNormal{margin:0cm}</style>"
        "<!--[if gte mso 9]><xml><o:shapedefaults/></xml><![endif]--></head>"
        '<body lang="EN-US" link="#0563C1">'
        '<p class="MsoNormal">Hello from Outlook</p>'
        "<!--[if gte vml 1]><v:shape>"
        '<v:imagedata src="cid:image001.png@01DB0000.00000000"/>'
        "</v:shape><![endif]-->"
        '<![if !vml]><img src="cid:image001.png@01DB0000.00000000" '
        'alt="sig"><![endif]>'
        "</body></html>"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(outlook_html)))
    assert result.quote_source == "original"
    draft = _draft(result)
    cids = [str(p["Content-ID"]) for p in draft.walk() if p.get("Content-ID")]
    assert cids == ["<image001.png@01DB0000.00000000>"]
    box = '<div style="position:relative;overflow-x:auto;overflow-y:hidden">'
    quoted = (
        draft.get_body(preferencelist=("html",))
        .get_content()
        .split(box, 1)[1]
        .rsplit("</div><!-- quote -->", 1)[0]
    )
    assert "Hello from Outlook" in quoted
    assert "<!--" not in quoted


def test_route5_ac16_verify_quoted_html_rejects_violations_and_cid_mismatch() -> None:
    assert verify_quoted_html("<script>alert(1)</script>") is not None
    assert verify_quoted_html('<p data-evil="1">x</p>') is not None
    assert verify_quoted_html('<p style="position:fixed">x</p>') is not None
    assert verify_quoted_html("<p>x</p><!-- c -->") is not None
    assert verify_quoted_html('<img src="cid:missing@x">') is not None
    orphan = InlinePart(
        content_id="orphan@x",
        maintype="image",
        subtype="png",
        payload=LOGO_PNG,
        filename="a.png",
    )
    assert verify_quoted_html("<p>no img</p>", inline_parts=(orphan,)) is not None


@pytest.mark.parametrize(
    "pre_open",
    ["<pre>", '<pre style="color:red">', '<pre title="a&gt;b">'],
)
def test_pre_starting_with_a_blank_line_quotes_original_and_keeps_it(
    tmp_path: Path, pre_open: str
) -> None:
    # The parser drops the newline right after <pre>; a sanitiser serialiser
    # that does not double it back loses one per pass, so the gate's
    # idempotence check used to refuse this shape (real-mail sample, #136).
    html = f"<p>Before</p>{pre_open}\n\nFirst line after a blank\nSecond</pre>"
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original", result.quote_note
    quoted = (
        _draft(result)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    pre = BeautifulSoup(quoted, "html5lib").find("pre")
    assert pre is not None
    assert pre.get_text() == "\nFirst line after a blank\nSecond"


def test_cid_lookup_ignores_images_inside_an_attached_message() -> None:
    # The outer body is what the customer saw; an attached .eml is someone
    # else's mail. Its images must neither shadow nor supply the outer cids.
    inner = EmailMessage()
    inner["Subject"] = "forwarded"
    inner.set_content("inner text")
    inner.add_alternative("<p>inner</p>", subtype="html")
    inner_html = inner.get_body(preferencelist=("html",))
    inner_html.add_related(
        b"\x89PNG\r\n\x1a\ninner-shared",
        maintype="image",
        subtype="png",
        cid="<shared@x>",
    )
    inner_html.add_related(
        b"\x89PNG\r\n\x1a\ninner-only", maintype="image", subtype="png", cid="<inner@x>"
    )

    outer = EmailMessage()
    outer["Subject"] = "outer"
    outer.set_content("outer text")
    outer.add_alternative(
        '<p>Outer</p><img src="cid:shared@x" alt="s"><img src="cid:inner@x" alt="i">',
        subtype="html",
    )
    outer.get_body(preferencelist=("html",)).add_related(
        LOGO_PNG, maintype="image", subtype="png", cid="<shared@x>"
    )
    outer.add_attachment(inner)

    quotable = quotable_original_from_rfc822(outer.as_bytes())
    assert quotable is not None
    assert quotable.rejection_reason is None
    assert [(p.content_id, p.payload) for p in quotable.inline_parts] == [
        ("shared@x", LOGO_PNG)
    ]
    assert 'src="cid:inner@x"' not in quotable.html_fragment


# --- hostile MIME headers and pathological CSS (closeout red team) ----------


def _related_eml(image_headers: str, src: str) -> bytes:
    return (
        "From: c@e.test\r\nTo: sean3808@mailattic.test\r\nSubject: T\r\n"
        f"Message-ID: {SEEDED_MESSAGE_ID}\r\nMIME-Version: 1.0\r\n"
        "Content-Type: multipart/related; boundary=b1\r\n\r\n--b1\r\n"
        "Content-Type: text/html; charset=utf-8\r\n\r\n"
        f"<p>Hello<img src={src}></p>\r\n--b1\r\nContent-Type: image/png\r\n"
        + image_headers
        + "Content-Transfer-Encoding: base64\r\n\r\niVBORw0KGgo=\r\n--b1--\r\n"
    ).encode()


def test_newline_in_inline_image_filename_still_drafts_with_the_image(
    tmp_path: Path,
) -> None:
    eml = _related_eml(
        "Content-Disposition: inline; filename*=utf-8''a%0Ab.png\r\n"
        "Content-ID: <img1@x>\r\n",
        "cid:img1@x",
    )

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    images = [p for p in _draft(result).walk() if p.get("Content-ID")]
    assert [str(p["Content-ID"]) for p in images] == ["<img1@x>"]
    assert images[0].get_filename() is None


def test_newline_in_content_id_is_not_attached_and_still_drafts(
    tmp_path: Path,
) -> None:
    eml = _related_eml(
        "Content-Disposition: inline\r\nContent-ID: =?utf-8?q?<img1=0A2@x>?=\r\n",
        "cid:img1%0A2@x",
    )

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert not any(p.get("Content-ID") for p in _draft(result).walk())


@pytest.mark.parametrize(
    "part",
    [
        InlinePart("a\nb@x", "image", "png", LOGO_PNG, None),
        InlinePart("a@x", "image", "png", LOGO_PNG, "a\r\nb.png"),
    ],
)
def test_gate_refuses_inline_parts_carrying_line_breaks(part: InlinePart) -> None:
    from mailattic.reply_quote import _canonical_cid_url

    fragment = f'<p><img src="{_canonical_cid_url(part.content_id)}"></p>'

    assert verify_quoted_html(fragment, inline_parts=(part,)) is not None


def test_deeply_nested_css_drops_the_style_and_still_quotes() -> None:
    message = EmailMessage()
    message.set_content("plain")
    nested = "(" * 1200 + "red" + ")" * 1200
    message.add_alternative(f"<p style='color: {nested}'>x</p>", subtype="html")

    quotable = quotable_original_from_rfc822(message.as_bytes())

    assert quotable is not None and quotable.rejection_reason is None
    assert "style=" not in quotable.html_fragment
    assert ">x</p>" in quotable.html_fragment


def test_attribute_check_that_raises_drops_the_attribute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mailattic.reply_quote as rq

    def _boom(tag: str, attr: str, value: str, attachable: object) -> str | None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(rq, "_filter_attribute_with_index", _boom)

    cleaned = rq._clean_fragment('<p style="color:red" title="t">x</p>', {})

    assert "style" not in cleaned and "title" not in cleaned
    assert ">x</p>" in cleaned


def test_css_nesting_check_is_iterative_and_capped() -> None:
    import tinycss2

    from mailattic.reply_quote import _MAX_CSS_NESTING, _tokens_are_safe

    def nested(depth: int) -> list[object]:
        return tinycss2.parse_component_value_list("(" * depth + "red" + ")" * depth)

    # Called directly (not through nh3's exception-swallowing filter): a
    # recursive walk would raise RecursionError here instead of answering.
    assert _tokens_are_safe(nested(1200)) is False
    assert _tokens_are_safe(nested(_MAX_CSS_NESTING)) is True
    assert _tokens_are_safe(nested(_MAX_CSS_NESTING + 1)) is False


def _eml_with_generic_binary_inline(payload: bytes) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = SEEDED_MESSAGE_ID
    msg.set_content("x")
    msg.add_alternative('<p>Hi<img src="cid:pic@x" alt="pic"></p>', subtype="html")
    msg.get_body(preferencelist=("html",)).add_related(
        payload, "application", "octet-stream", cid="<pic@x>", filename="pic.png"
    )
    return msg.as_bytes()


def test_png_labelled_as_generic_binary_is_quoted_as_an_image(
    tmp_path: Path,
) -> None:
    result = _reply(
        tmp_path, _fetch_returning(_eml_with_generic_binary_inline(LOGO_PNG))
    )

    assert result.quote_source == "original"
    draft = _draft(result)
    images = [p for p in draft.walk() if p.get("Content-ID")]
    assert [(p.get_content_type(), p.get_payload(decode=True)) for p in images] == [
        ("image/png", LOGO_PNG)
    ]
    assert _quoted_soup(draft).find("img")["src"] == "cid:pic@x"


def test_generic_binary_without_an_image_signature_is_not_attached(
    tmp_path: Path,
) -> None:
    eml = _eml_with_generic_binary_inline(b"%PDF-1.7 not a picture")

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert not any(p.get("Content-ID") for p in _draft(result).walk())


# --- #249: the quote note never repeats what the IMAP server wrote ------------

IMAP_LOGIN = "mailbox-owner@example.com"
ECHO_ENV = {**IMAP_ENV, "IMAP_USER": IMAP_LOGIN}


class _EchoingServer:
    """An IMAP connection that repeats the login name when answering one command."""

    def __init__(
        self, command: str, reply: tuple[str, list[object]] | Exception
    ) -> None:
        self._command = command
        self._reply = reply

    def _answer(self, command: str, normal: tuple[str, list[object]]):
        if command != self._command:
            return normal
        if isinstance(self._reply, Exception):
            raise self._reply
        return self._reply

    def select(self, mailbox: str, readonly: bool = False):
        return self._answer(f"SELECT {mailbox}", ("OK", [b"1"]))

    def list(self):
        return self._answer("LIST", ("OK", [b'() "/" "INBOX"', b'() "/" "Archive"']))

    def uid(self, command: str, *_args: str):
        normal = ("NO", [b"gone"]) if command == "FETCH" else ("OK", [b""])
        return self._answer(command, normal)

    def close(self) -> None: ...

    def logout(self) -> None: ...


@pytest.mark.parametrize(
    ("command", "reply", "reason"),
    [
        pytest.param(
            "SEARCH",
            ("NO", [f"[NOPERM] {IMAP_LOGIN} may not search".encode()]),
            "[NOPERM]",
            id="search-refused",
        ),
        pytest.param(
            "SEARCH",
            imaplib.IMAP4.error(f"BAD {IMAP_LOGIN}"),
            "IMAP4.error",
            id="search-error",
        ),
        pytest.param(
            "SEARCH",
            imaplib.IMAP4.abort(f"BYE {IMAP_LOGIN}"),
            "IMAP4.abort",
            id="search-abort",
        ),
        pytest.param(
            "FETCH",
            imaplib.IMAP4.error(f"BAD {IMAP_LOGIN}"),
            "IMAP4.error",
            id="fetch-error",
        ),
        pytest.param(
            'SELECT "INBOX"',
            imaplib.IMAP4.error(f"BAD {IMAP_LOGIN}"),
            "IMAP4.error",
            id="select-error",
        ),
        pytest.param(
            'SELECT "Archive"',
            imaplib.IMAP4.abort(f"BYE {IMAP_LOGIN}"),
            "IMAP4.abort",
            id="select-other-abort",
        ),
        pytest.param(
            'SELECT "INBOX"',
            ("NO", [f"[NONEXISTENT] {IMAP_LOGIN} has no such folder".encode()]),
            "[NONEXISTENT]",
            id="select-refused",
        ),
        pytest.param(
            'SELECT "INBOX"',
            ("NO", [f"{IMAP_LOGIN} may not".encode()]),
            "no recognised reason code",
            id="select-refused-without-a-code",
        ),
        pytest.param(
            "LIST",
            ("NO", [f"[NOPERM] {IMAP_LOGIN} may not list".encode()]),
            "[NOPERM]",
            id="list-refused",
        ),
        pytest.param(
            "LIST",
            imaplib.IMAP4.error(f"BAD {IMAP_LOGIN}"),
            "IMAP4.error",
            id="list-error",
        ),
        pytest.param(
            "LIST",
            ("OK", [f"unreadable {IMAP_LOGIN}".encode()]),
            "could not be parsed",
            id="list-line-unparseable",
        ),
        pytest.param(
            "LIST",
            ("OK", [(b'() "/" {27}', f"\xe9{IMAP_LOGIN}".encode())]),
            "not ASCII",
            id="list-name-not-ascii",
        ),
    ],
)
def test_fetcher_lookup_failure_gives_the_reason_without_the_servers_words(
    command: str, reply: tuple[str, list[object]] | Exception, reason: str
) -> None:
    client = NativeImapClient(ECHO_ENV, _connection=_EchoingServer(command, reply))
    fetch = imap_original_fetcher(ECHO_ENV, client_factory=lambda _env: client)

    with pytest.raises(OriginalUnavailable) as exc_info:
        fetch(IMAP_ANCHOR)

    assert reason in str(exc_info.value)
    assert "mailbox-owner" not in str(exc_info.value)
    assert exc_info.value.category == "temporary"


@pytest.mark.parametrize("entry", ["cli", "mcp"])
@pytest.mark.parametrize(
    ("login_error", "reason", "notice"),
    [
        pytest.param(
            imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] {IMAP_LOGIN} rejected"),
            "[AUTHENTICATIONFAILED]",
            "regenerate the draft later",
            id="login-refused",
        ),
        # imaplib raises this for a password that is not ASCII, and quotes it.
        pytest.param(
            UnicodeEncodeError("ascii", "\u5bc6", 0, 1, "ordinal not in range(128)"),
            "UnicodeEncodeError",
            "fix the send settings",
            id="password-not-ascii",
        ),
    ],
)
def test_reply_draft_reports_a_failed_login_without_its_contents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    login_error: Exception,
    reason: str,
    notice: str,
    entry: str,
) -> None:
    class RefusingServer:
        def __init__(self, **_kwargs: object) -> None: ...

        def login(self, _user: str, _password: str) -> None:
            raise login_error

    monkeypatch.setattr(imaplib, "IMAP4_SSL", RefusingServer)
    db_path = _seed_message(tmp_path)
    connection = sqlite3.connect(db_path)
    connection.execute(
        "UPDATE messages SET pst_source = 'imap:INBOX', source_input_mode = 'maildir',"
        " folder_path = 'INBOX', logical_locator = 'INBOX/uid-7'"
    )
    connection.commit()
    connection.close()
    env_file = tmp_path / "placeholder.env"
    imap_settings = "".join(f"{key}={value}\n" for key, value in ECHO_ENV.items())
    env_file.write_text(PLACEHOLDER_SMTP_SETTINGS + imap_settings, encoding="utf-8")

    if entry == "cli":
        body = _write(tmp_path / "body.txt", b"Noted.")
        command = ["draft-reply", SEEDED_MESSAGE_ID, "--body-from", str(body)]
        options = ["--database", str(db_path), "--env-file", str(env_file)]
        assert main([*command, *options]) == 0
        captured = capsys.readouterr()
        shown = captured.out + captured.err
    else:
        monkeypatch.setenv("MAILATTIC_SMTP_ENV_FILE", str(env_file))
        result = asyncio.run(
            create_server(database_path=db_path).call_tool(
                "mail_draft_reply",
                {"message_id": SEEDED_MESSAGE_ID, "body_text": "Noted."},
            )
        )
        shown = json.dumps(result.structured_content, ensure_ascii=False)

    assert reason in shown
    assert notice in shown
    for secret in ("mailbox-owner", "\u5bc6", "5bc6"):
        assert secret not in shown
