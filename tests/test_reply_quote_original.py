"""#136: a reply quotes the original's own HTML, with the original .eml as oracle.

The customer's message as it arrived (the RFC822 bytes on the IMAP server) is
the acceptance standard: the quoted block must keep its images, tables and
paragraphs, and every ``cid:`` image it references must travel in the draft.
When the original cannot be fetched the draft falls back to the stored text
and says so; it never falls back silently.
"""

from __future__ import annotations

from collections.abc import Mapping
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from mailattic.cli import build_parser
from mailattic.original_export import imap_original_fetcher
from mailattic.outbound import (
    _prepare_draft_for_send,
    assemble_draft_reply,
    build_quoted_reply_bodies,
)
from mailattic.outbound_commands import _handle_draft_reply
from mailattic.reply_quote import (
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
    assert len(quoted.find_all("p", class_="MsoNormal")) == len(
        original.find_all("p", class_="MsoNormal")
    )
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
        'style="color:red"',
        'href="https://example.com/q"',
        "[if gte mso 9]",
    ):
        assert kept in fragment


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


def test_hidden_conditional_inside_revealed_section_is_refused() -> None:
    html = (
        "<html><body><![if !mso]><!--[if mso]><p>Note</p><![endif]--><![endif]>"
        "<p>Hi</p></body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert quotable.rejection_reason is not None
    assert "nested conditional comment" in quotable.rejection_reason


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
    assert not wrapper.attrs


def test_conditional_comment_carrying_active_content_is_removed() -> None:
    html = (
        "<html><body><p>Hi</p>"
        "<!--[if mso]><script>alert(1)</script><![endif]-->"
        '<!--[if gte mso 9]><p onclick="x()">y</p><![endif]-->'
        "<!--[if gte vml 1]><v:shape><v:imagedata src='x.png'/></v:shape><![endif]-->"
        "</body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    fragment = quotable.html_fragment
    assert "alert(1)" not in fragment and "onclick" not in fragment
    assert "<p>y</p>" in fragment
    assert "<v:imagedata" in fragment  # Outlook's own VML signature stays
    assert (
        "<!--[if gte vml 1]><v:shape><v:imagedata src='x.png'/></v:shape><![endif]-->"
        in fragment
    )


def test_head_conditional_comments_travel_and_head_styles_are_dropped() -> None:
    html = (
        "<html><head><style>p{margin:0}</style>"
        "<!--[if gte mso 9]><xml><o:shapedefaults v:ext='edit'/></xml><![endif]-->"
        "</head><body><p>Hi</p></body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert "o:shapedefaults" in quotable.html_fragment
    assert "p{margin:0}" not in quotable.html_fragment


def test_cid_inside_a_conditional_comment_missing_part_quotes_original(
    tmp_path: Path,
) -> None:
    vml = (
        "<p><!--[if gte vml 1]><v:imagedata src='cid:vml@x'/><![endif]-->"
        '<img src="cid:logo@x"></p>'
    )
    eml = _eml_with_cid(vml, "logo@x")

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    draft = _draft(result)
    assert {str(p["Content-ID"]) for p in draft.walk() if p.get("Content-ID")} == {
        "<logo@x>"
    }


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


def test_cid_inside_a_conditional_comment_is_attached(tmp_path: Path) -> None:
    vml = "<p><!--[if gte vml 1]><v:imagedata src='cid:vml@x'/><![endif]-->Hi</p>"
    eml = _eml_with_cid(vml, "vml@x")

    result = _reply(tmp_path, _fetch_returning(eml))

    draft = _draft(result)
    assert result.quote_source == "original"
    assert result.quote_notice is None
    assert {str(p["Content-ID"]) for p in draft.walk() if p.get("Content-ID")} == {
        "<vml@x>"
    }


def test_ordinary_comment_with_cid_does_not_cause_fallback(tmp_path: Path) -> None:
    html = '<html><body><!-- <img src="cid:old@x"> --><p>Hi</p></body></html>'
    eml = _eml_with_cid(html, None)

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert result.quote_notice is None
    assert (
        "cid:old@x" in _draft(result).get_body(preferencelist=("html",)).get_content()
    )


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
    assert verify_quoted_html(f'<p style="{css}">Hi</p>') is not None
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


def test_document_wrappers_become_divs_and_only_doctype_and_title_drop() -> None:
    html = (
        '<!DOCTYPE html><html xmlns:v="urn:schemas-microsoft-com:vml">'
        "<head><title>Subject line</title><style>p{color:red}</style>"
        "<!--[if gte mso 9]><xml><o:x/></xml><![endif]--></head>"
        '<body lang="EN-US"><p>Hi</p></body></html>'
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    fragment = quotable.html_fragment
    assert "DOCTYPE" not in fragment and "Subject line" not in fragment
    assert "<!--[if gte mso 9]><xml><o:x/></xml><![endif]-->" in fragment
    outer = BeautifulSoup(fragment, "html.parser").find("div")
    assert outer is not None
    assert outer["xmlns:v"] == "urn:schemas-microsoft-com:vml"
    inner = outer.find("div")
    assert inner is not None
    assert inner["lang"] == "EN-US"
    assert "p{color:red}" not in fragment


def test_document_without_body_has_its_html_wrapper_turned_into_a_div() -> None:
    html = '<html lang="en"><head><title>t</title></head><p>Only</p></html>'

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert quotable.html_fragment.strip() == '<div lang="en"><p>Only</p></div>'


def test_every_safe_body_attribute_travels() -> None:
    html = (
        "<html><head><style>#customer{font-weight:bold}</style></head>"
        '<body id="customer" dir="rtl" title="t" data-x="1" onload="steal()"'
        ' topmargin="0"><p>Hello</p></body></html>'
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    soup = BeautifulSoup(quotable.html_fragment, "html.parser")
    outer = soup.find("div")
    assert outer is not None
    wrapper = outer.find("div")
    assert wrapper is not None
    assert wrapper.attrs == {
        "id": "customer",
        "dir": "rtl",
        "title": "t",
        "data-x": "1",
        "topmargin": "0",
    }
    assert "#customer{font-weight:bold}" not in quotable.html_fragment


def test_body_presentation_travels_with_the_quote() -> None:
    html = (
        '<html><body class="blue" lang="ZH-TW" bgcolor="#FFEECC" text="navy"'
        ' link="#0563C1" vlink="#954F72" background="https://example.com/bg.png"'
        ' style="word-wrap:break-word"><p>Hi</p></body></html>'
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    soup = BeautifulSoup(quotable.html_fragment, "html.parser")
    outer = soup.find("div")
    assert outer is not None
    wrapper = outer.find("div")
    assert wrapper is not None
    assert "blue" in wrapper["class"]
    assert wrapper["lang"] == "ZH-TW"
    style = str(wrapper["style"])
    for kept in (
        "background-color:#FFEECC",
        "color:navy",
        'background-image:url("https://example.com/bg.png")',
        "word-wrap:break-word",
    ):
        assert kept in style
    assert "link" not in wrapper.attrs
    assert "vlink" not in wrapper.attrs


def test_body_attribute_values_cannot_break_out_of_css() -> None:
    # Non-standard bgcolor/link colour values are ignored (never injected into CSS).
    bad_colors = (
        '<html><body bgcolor="red;background:url(https://example.com/x)"'
        ' link="red}*{color:red"><p>Hi</p></body></html>'
    )
    quotable_bad = quotable_original_from_rfc822(_original_eml(bad_colors))
    assert quotable_bad is not None and quotable_bad.rejection_reason is None
    assert "background:url" not in quotable_bad.html_fragment
    assert "color:red" not in quotable_bad.html_fragment

    # background URL is percent-encoded so quotes/parens cannot break out of url("...").
    html = (
        '<html><body background="https://example.com/a.png&quot;);color:red;x:(&quot;"'
        "><p>Hi</p></body></html>"
    )
    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    outer = BeautifulSoup(quotable.html_fragment, "html.parser").find("div")
    assert outer is not None
    wrapper = outer.find("div")
    assert wrapper is not None
    style = str(wrapper["style"])
    assert style.count('url("') == 1 and '");color:red' not in style
    assert "<style>" not in quotable.html_fragment


def test_outlook_xml_namespace_declaration_is_kept() -> None:
    pi = (
        '<?xml:namespace prefix = "o" ns = "urn:schemas-microsoft-com:office:office" />'
    )
    html = f"<html><body><p>Hi{pi}<o:p></o:p></p></body></html>"

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert "<?xml:namespace prefix" in quotable.html_fragment
    assert verify_quoted_html("<?php echo 1 ?><p>Hi</p>") is not None


def test_gate_rejects_unclosed_nested_and_unknown_declarations(
    tmp_path: Path,
) -> None:
    assert verify_quoted_html("<!--[if mso]><p>unclosed") is not None
    assert (
        verify_quoted_html(
            "<!--[if mso]><!--[if gte mso 9]><p>x</p><![endif]--><![endif]-->"
        )
        is not None
    )
    assert verify_quoted_html("<!unknown foo><p>Hi</p>") is not None

    eml = _eml_with_cid("<!--[if mso]><p>unclosed", None)
    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "stored_text"
    assert result.quote_note is not None and "unclosed" in result.quote_note
    assert result.quote_notice is not None
    assert "could not be quoted safely" in result.quote_notice


def test_downlevel_revealed_conditional_is_sanitised_and_scanned() -> None:
    html = "<![if !mso]><p onclick='x()'>Hi</p><![endif]>"

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert quotable.rejection_reason is None
    assert "onclick" not in quotable.html_fragment
    assert "<p>Hi</p>" in quotable.html_fragment


def test_unresolved_cid_in_link_href_still_quotes_original(tmp_path: Path) -> None:
    html = (
        '<html><body><p><a href="cid:missing@example.com">link</a>'
        '<map><area href="cid:area@example.com" alt="a"></map></p></body></html>'
    )
    eml = _eml_with_cid(html, None)

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert result.quote_notice is None
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert 'href="cid:missing@example.com"' in draft_html
    assert 'href="cid:area@example.com"' in draft_html


def test_matching_cid_in_link_href_still_attaches_part(tmp_path: Path) -> None:
    html = '<html><body><p><a href="cid:doc@example.com">open</a></p></body></html>'
    eml = _eml_with_cid(html, "doc@example.com")

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert result.quote_notice is None
    draft = _draft(result)
    assert {str(p["Content-ID"]) for p in draft.walk() if p.get("Content-ID")} == {
        "<doc@example.com>"
    }


@pytest.mark.parametrize(
    ("opener", "closer"),
    [
        ("<!--[if !mso]><!-->", "<!--<![endif]-->"),
        ("<!--[if !mso]><!-- -->", "<!--<![endif]-->"),
        ("<!--[if gte mso 9]><!-->", "<!--<![endif]-->"),
    ],
)
def test_hybrid_conditional_comments_quote_original_byte_identical(
    tmp_path: Path, opener: str, closer: str
) -> None:
    html = f"<html><body>{opener}<p>Non-Outlook</p>{closer}</body></html>"
    eml = _eml_with_cid(html, None)

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert result.quote_notice is None
    draft_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert f"{opener}<p>Non-Outlook</p>{closer}" in draft_html


def test_active_content_between_hybrid_markers_is_removed() -> None:
    html = (
        "<html><body>"
        "<!--[if !mso]><!--><p onclick='x()'>Hi</p>"
        "<script>alert(1)</script><!--<![endif]-->"
        "</body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert quotable.rejection_reason is None
    assert "onclick" not in quotable.html_fragment
    assert "<script" not in quotable.html_fragment
    assert "<!--[if !mso]><!--><p>Hi</p><!--<![endif]-->" in quotable.html_fragment


@pytest.mark.parametrize(
    "bad_html",
    [
        "<!--[if !mso]><!--><p>unclosed</p>",
        "<!--[if !mso]><!-- --><p>unclosed</p>",
        "<p>unmatched</p><!--<![endif]-->",
        "<![if !mso]><!--[if !mso]><!--><p>nested</p><!--<![endif]--><![endif]>",
        "<!--[if !mso]><!--><![if !mso]><p>nested</p><![endif]><!--<![endif]-->",
    ],
)
def test_gate_rejects_malformed_or_nested_hybrid_conditionals(bad_html: str) -> None:
    assert verify_quoted_html(bad_html) is not None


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
        raise OSError("connection refused")

    fetch = imap_original_fetcher(IMAP_ENV, client_factory=broken)

    with pytest.raises(OriginalUnavailable, match="connection refused") as exc_info:
        fetch(IMAP_ANCHOR)
    assert exc_info.value.category == "temporary"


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
    assert gate_reason is not None and "<form>" in gate_reason


def test_html_and_body_attributes_keep_nested_divs(tmp_path: Path) -> None:
    # html and body each become a nested div keeping their own classes.
    both_classes = (
        '<html class="theme"><head><style>.theme p{font-weight:bold}</style></head>'
        '<body class="message"><p>Hi</p></body></html>'
    )
    quotable = quotable_original_from_rfc822(_original_eml(both_classes))
    assert quotable is not None and quotable.rejection_reason is None
    outer = BeautifulSoup(quotable.html_fragment, "html.parser").find("div")
    assert outer is not None and outer.get("class") == ["theme"]
    inner = outer.find("div")
    assert inner is not None and inner.get("class") == ["message"]

    # Different value on same-name attribute -> original with both divs keeping theirs.
    diff_lang = '<html lang="en"><body lang="zh-TW"><p>Hi</p></body></html>'
    res_diff = _reply(
        tmp_path / "diff_lang", _fetch_returning(_original_eml(diff_lang))
    )
    assert res_diff.quote_source == "original"
    quotable_diff = quotable_original_from_rfc822(_original_eml(diff_lang))
    assert quotable_diff is not None and quotable_diff.rejection_reason is None
    outer_diff = BeautifulSoup(quotable_diff.html_fragment, "html.parser").find("div")
    assert outer_diff is not None and outer_diff.get("lang") == "en"
    inner_diff = outer_diff.find("div")
    assert inner_diff is not None and inner_diff.get("lang") == "zh-TW"


def test_html_and_body_wrappers_stay_nested_as_divs(tmp_path: Path) -> None:
    html = (
        '<html class="outer"><head><style>.outer .inner p{color:red}</style></head>'
        '<body class="inner"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert ".outer .inner p{color:red}" not in quoted_html
    soup = BeautifulSoup(quoted_html, "html.parser")
    outer = soup.find("div", class_="outer")
    assert outer is not None
    inner = outer.find("div", class_="inner")
    assert inner is not None
    assert inner.find("p") is not None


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
    quoted_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert "background-color:white" in quoted_html


def test_body_text_hint_with_unmatched_class_rule_passes(tmp_path: Path) -> None:
    html = (
        "<html><head><style>.theme{color:blue}</style></head>"
        '<body text="red"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_normal_unquoted_and_quoted_cid_in_css_pass(tmp_path: Path) -> None:
    html = (
        '<html><body><p style="background:url(cid:logo@x)">a</p>'
        '<p style="background:url(&quot;cid:logo@x&quot;)">b</p></body></html>'
    )
    eml = _eml_with_cid(html, "logo@x")
    result = _reply(tmp_path, _fetch_returning(eml))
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


def test_route4_missing_cid_image_quotes_original_as_written(
    tmp_path: Path,
) -> None:
    html = '<html><body><img src="cid:missing@example.test" alt="x"></body></html>'
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    draft = _draft(result)
    draft_html = draft.get_body(preferencelist=("html",)).get_content()
    assert 'src="cid:missing@example.test"' in draft_html
    assert not any(p.get("Content-ID") for p in draft.walk())


def test_route4_link_cid_to_pdf_quotes_original_without_attaching_pdf(
    tmp_path: Path,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = "Original"
    msg["From"] = "customer@example.test"
    msg["To"] = OWN
    msg["Message-ID"] = SEEDED_MESSAGE_ID
    msg.set_content("plain")
    msg.add_alternative(
        '<html><body><a href="cid:doc@example.test">doc</a></body></html>',
        subtype="html",
    )
    html_part = msg.get_body(preferencelist=("html",))
    assert html_part is not None
    html_part.add_related(
        b"%PDF-1.4", maintype="application", subtype="pdf", cid="<doc@example.test>"
    )
    result = _reply(tmp_path, _fetch_returning(msg.as_bytes()))
    assert result.quote_source == "original"
    draft = _draft(result)
    draft_html = draft.get_body(preferencelist=("html",)).get_content()
    assert 'href="cid:doc@example.test"' in draft_html
    assert not any(p.get_content_type() == "application/pdf" for p in draft.walk())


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


def test_route4_safety_removes_scripts_and_unclosed_cond_falls_back(
    tmp_path: Path,
) -> None:
    safe_html = (
        "<html><body><script>alert(1)</script>"
        '<p onclick="x()"><a href="javascript:y()">click</a></p></body></html>'
    )
    res_safe = _reply(tmp_path / "safe", _fetch_returning(_original_eml(safe_html)))
    assert res_safe.quote_source == "original"
    quoted_part = (
        _draft(res_safe)
        .get_body(preferencelist=("html",))
        .get_content()
        .split("<hr>", 1)[1]
    )
    assert "<script" not in quoted_part
    assert "onclick" not in quoted_part
    assert "javascript:" not in quoted_part
    assert "click" in quoted_part

    bad_html = "<html><body><!--[if mso]><p>unclosed</body></html>"
    res_bad = _reply(tmp_path / "bad", _fetch_returning(_original_eml(bad_html)))
    assert res_bad.quote_source == "stored_text"
    assert res_bad.quote_note is not None
    assert "unsupported structure" in res_bad.quote_note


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


def test_noscript_attribute_markup_is_escaped_in_the_quote() -> None:
    html = (
        '<noscript><p title="</noscript><img src=x onerror=alert(1)>">y</p></noscript>'
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert "<img" not in quotable.html_fragment
    assert "&lt;img" in quotable.html_fragment


def test_cid_in_a_text_attribute_does_not_attach_the_part(tmp_path: Path) -> None:
    eml = _eml_with_cid(
        '<p title="cid:private@x" alt="cid:private@x">Hello</p>', "private@x"
    )

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert not [p for p in _draft(result).walk() if p.get("Content-ID")]


def test_srcset_candidates_are_matched_without_their_separators(tmp_path: Path) -> None:
    eml = _eml_with_cid(
        '<img srcset="cid:logo@x, cid:large@x 2x" alt="Logo">', "logo@x"
    )

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "original"
    assert {
        str(p["Content-ID"]) for p in _draft(result).walk() if p.get("Content-ID")
    } == {"<logo@x>"}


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
