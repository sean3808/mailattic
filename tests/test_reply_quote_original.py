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
    quote_notice_for_category,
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
    # The sender's paragraph styles travel with the quote.
    assert "p.MsoNormal" in str(quoted.find("style"))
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
def test_form_controls_fall_back_instead_of_disappearing(
    tmp_path: Path, control: str
) -> None:
    # Sean ruling on #136: removing what the customer can see would quote
    # something other than what they sent, so the quote falls back and says so.
    html = f"<html><body><p>Hi</p>{control}</body></html>"

    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))

    assert result.quote_source == "stored_text"
    assert result.quote_note is not None and "form" in result.quote_note
    assert result.quote_notice == quote_notice_for_category("unquotable")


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
    assert "[if mso]" not in quotable.html_fragment
    assert "<p>Hi</p>" in quotable.html_fragment


def test_styled_form_with_action_falls_back_instead_of_stripping_attrs() -> None:
    html = (
        '<html><body><form action="https://example.com/x" method="post" '
        'class="note" style="margin:0;color:#333"><p>Note</p></form></body></html>'
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert quotable.rejection_reason is not None
    assert "<form>" in quotable.rejection_reason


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


def test_two_different_images_under_one_content_id_fall_back(tmp_path: Path) -> None:
    eml = _eml_with_two_parts_under_one_cid(LOGO_PNG + b"different")

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "stored_text"
    assert result.quote_note is not None and "logo@x" in result.quote_note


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
def test_active_styles_fall_back_instead_of_dropping_the_layout(
    tmp_path: Path, html: str
) -> None:
    # Sean ruling on #136: dropping a style rule changes the original's layout.
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))

    assert result.quote_source == "stored_text"
    assert result.quote_note is not None and "active style rule" in result.quote_note
    assert result.quote_notice == quote_notice_for_category("unquotable")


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

    assert verify_quoted_html(f"<a {attribute}>x</a>", ()) is not None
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


def test_head_conditional_comments_travel_with_the_head_styles() -> None:
    html = (
        "<html><head><style>p{margin:0}</style>"
        "<!--[if gte mso 9]><xml><o:shapedefaults v:ext='edit'/></xml><![endif]-->"
        "</head><body><p>Hi</p></body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert "o:shapedefaults" in quotable.html_fragment
    assert quotable.html_fragment.index("p{margin:0}") < quotable.html_fragment.index(
        "o:shapedefaults"
    )


def test_cid_inside_a_conditional_comment_must_resolve(tmp_path: Path) -> None:
    vml = (
        "<p><!--[if gte vml 1]><v:imagedata src='cid:vml@x'/><![endif]-->"
        '<img src="cid:logo@x"></p>'
    )
    eml = _eml_with_cid(vml, "logo@x")

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "stored_text"
    assert result.quote_note is not None and "vml@x" in result.quote_note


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


def test_unresolved_cid_falls_back_to_stored_text(tmp_path: Path) -> None:
    eml = _eml_with_cid('<p><img src="cid:gone@x"></p>', None)

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "stored_text"
    assert result.quote_note is not None and "gone@x" in result.quote_note
    assert "cid:" not in str(_quoted_soup(_draft(result)))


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


def test_style_tag_import_and_expression_are_caught() -> None:
    html = (
        "<html><head>"
        "<style>@import url(https://evil.example/a.css);</style>"
        "<style>p{width:expression(alert(1))}</style>"
        "<style>p{color:blue}</style>"
        "</head><body><p>Hi</p></body></html>"
    )

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None
    assert quotable.rejection_reason is not None
    assert "active style rule" in quotable.rejection_reason
    assert (
        verify_quoted_html("<style>@import 'x.css';</style><p>Hi</p>", ()) is not None
    )
    assert (
        verify_quoted_html("<style>p{width:expression(1)}</style><p>Hi</p>", ())
        is not None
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
    assert verify_quoted_html(f"<style>{css}</style><p>Hi</p>", ()) is not None
    assert verify_quoted_html(f'<p style="{css}">Hi</p>', ()) is not None
    html = f"<html><head><style>{css}</style></head><body><p>Hi</p></body></html>"
    quotable = quotable_original_from_rfc822(_original_eml(html))
    assert quotable is not None and quotable.rejection_reason is not None
    assert "active style rule" in quotable.rejection_reason


def test_word_vml_behavior_rule_and_escaped_selector_are_kept() -> None:
    # Every Word-generated mail carries this; it must not count as active.
    css = r"v\:* {behavior:url(#default#VML);} o\:* {behavior:url(#default#VML);}"
    html = f"<html><head><style>{css}</style></head><body><p>Hi</p></body></html>"

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert css in quotable.html_fragment


def test_escaped_cid_in_css_must_resolve(tmp_path: Path) -> None:
    html = (
        r'<html><body><p style="background:url(c\69 d:bg@example.com)">'
        "x</p></body></html>"
    )

    result = _reply(tmp_path, _fetch_returning(_eml_with_cid(html, None)))

    assert result.quote_source == "stored_text"
    assert result.quote_note is not None and "bg@example.com" in result.quote_note


@pytest.mark.parametrize(
    "html",
    [
        # A gateway disclaimer after </body> or after </html>.
        "<html><body><p>First</p></body><p>Second</p></html>",
        "<html><body><p>First</p></body></html><p>Disclaimer</p>",
        # Content between </head> and <body>, and before <html>.
        (
            "Lead<html><head><style>p{}</style></head><p>Pre</p><body><p>B</p></body>"
            "</html>"
        ),
    ],
)
def test_visible_content_outside_body_falls_back(html: str) -> None:
    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is not None
    assert "outside its <body>" in quotable.rejection_reason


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
    assert fragment.index("p{color:red}") < fragment.index('<div lang="EN-US">')


def test_document_without_body_has_its_html_wrapper_turned_into_a_div() -> None:
    html = '<html lang="en"><head><title>t</title></head><p>Only</p></html>'

    quotable = quotable_original_from_rfc822(_original_eml(html))

    assert quotable is not None and quotable.rejection_reason is None
    assert quotable.html_fragment.strip() == '<div lang="en"><p>Only</p></div>'


def test_every_safe_body_attribute_travels_so_its_styles_still_apply() -> None:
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
    assert "#customer{font-weight:bold}" in quotable.html_fragment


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
    rules = soup.find("style")
    assert rules is not None
    assert "a:link{color:#0563C1}" in rules.get_text()
    assert "a:visited{color:#954F72}" in rules.get_text()


def test_body_attribute_values_cannot_break_out_of_css() -> None:
    # Non-standard bgcolor/link colour values fall back rather than entering CSS.
    bad_colors = (
        '<html><body bgcolor="red;background:url(https://example.com/x)"'
        ' link="red}*{color:red"><p>Hi</p></body></html>'
    )
    rejected = quotable_original_from_rfc822(_original_eml(bad_colors))
    assert rejected is not None and rejected.rejection_reason is not None
    assert "legacy HTML colour" in rejected.rejection_reason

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
    assert verify_quoted_html("<?php echo 1 ?><p>Hi</p>", ()) is not None


def test_gate_rejects_unclosed_nested_and_unknown_declarations(
    tmp_path: Path,
) -> None:
    assert verify_quoted_html("<!--[if mso]><p>unclosed", ()) is not None
    assert (
        verify_quoted_html(
            "<!--[if mso]><!--[if gte mso 9]><p>x</p><![endif]--><![endif]-->", ()
        )
        is not None
    )
    assert verify_quoted_html("<!unknown foo><p>Hi</p>", ()) is not None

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


def test_unresolved_cid_in_non_href_attribute_still_falls_back(tmp_path: Path) -> None:
    html = '<html><body><p><a o:href="cid:missing@example.com">x</a></p></body></html>'
    eml = _eml_with_cid(html, None)

    result = _reply(tmp_path, _fetch_returning(eml))

    assert result.quote_source == "stored_text"
    assert result.quote_note is not None and "missing@example.com" in result.quote_note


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
    assert verify_quoted_html(bad_html, ()) is not None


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
    fallback = _reply(tmp_path / "undecoded", _fetch_returning(undecoded_only))
    assert fallback.quote_source == "stored_text"
    assert fallback.quote_note is not None
    assert "logo+blue@example.test" in fallback.quote_note

    decoded_part = _eml_with_cid(html, "logo+blue@example.test")
    quoted = _reply(tmp_path / "decoded", _fetch_returning(decoded_part))
    assert quoted.quote_source == "original"
    quotable = quotable_original_from_rfc822(decoded_part)
    assert quotable is not None and quotable.rejection_reason is None
    assert len(quotable.inline_parts) == 1
    assert quotable.inline_parts[0].content_id == "logo+blue@example.test"


def test_form_element_falls_back_instead_of_rewriting(tmp_path: Path) -> None:
    styled_form = (
        "<html><head><style>form.note{border:3px solid red}</style></head>"
        '<body><form class="note"><p>Note</p></form></body></html>'
    )
    res_styled = _reply(
        tmp_path / "styled", _fetch_returning(_original_eml(styled_form))
    )
    assert res_styled.quote_source == "stored_text"
    assert res_styled.quote_note is not None and "<form>" in res_styled.quote_note

    bare_form = "<html><body><form><p>x</p></form></body></html>"
    res_bare = _reply(tmp_path / "bare", _fetch_returning(_original_eml(bare_form)))
    assert res_bare.quote_source == "stored_text"
    assert res_bare.quote_note is not None and "<form>" in res_bare.quote_note

    gate_reason = verify_quoted_html("<form><p>x</p></form>", ())
    assert gate_reason is not None and "<form>" in gate_reason


def test_body_link_attributes_respect_stylesheet_cascade(tmp_path: Path) -> None:
    # Covered by top-level `a` rule -> drop hint, keep original with no link rule.
    covered = (
        "<html><head><style>a {color:blue}</style></head>"
        '<body link="red"><p><a href="https://example.com">x</a></p></body></html>'
    )
    res_covered = _reply(tmp_path / "covered", _fetch_returning(_original_eml(covered)))
    assert res_covered.quote_source == "original"
    assert (
        "mailattic-quoted-body"
        not in _draft(res_covered).get_body(preferencelist=("html",)).get_content()
    )

    # Non-covering rule -> cannot judge cascade -> fallback.
    non_covering = (
        "<html><head><style>.x a {color:blue}</style></head>"
        '<body link="red"><p><a href="https://example.com">x</a></p></body></html>'
    )
    res_non_covering = _reply(
        tmp_path / "non_covering", _fetch_returning(_original_eml(non_covering))
    )
    assert res_non_covering.quote_source == "stored_text"
    assert res_non_covering.quote_note is not None
    assert "link" in res_non_covering.quote_note.casefold()

    # Typical Outlook shape -> covered, stays original with no generated link rule.
    outlook = (
        "<html><head><style>"
        "a:link, span.MsoHyperlink {color:#0563C1}"
        "a:visited, span.MsoHyperlinkFollowed {color:#954F72}"
        "</style></head>"
        '<body link="#0563C1" vlink="#954F72">'
        '<p><a href="https://example.com">x</a></p></body></html>'
    )
    res_outlook = _reply(tmp_path / "outlook", _fetch_returning(_original_eml(outlook)))
    assert res_outlook.quote_source == "original"
    assert (
        "mailattic-quoted-body"
        not in _draft(res_outlook).get_body(preferencelist=("html",)).get_content()
    )

    # No <style> anywhere in render view -> scoped rule emitted as before.
    no_style = (
        '<html><body link="red">'
        '<p><a href="https://example.com">x</a></p></body></html>'
    )
    res_no_style = _reply(
        tmp_path / "no_style", _fetch_returning(_original_eml(no_style))
    )
    assert res_no_style.quote_source == "original"
    assert (
        "mailattic-quoted-body a:link{color:red}"
        in _draft(res_no_style).get_body(preferencelist=("html",)).get_content()
    )

    # Covering rule only inside @media -> not top-level -> fallback.
    in_media = (
        "<html><head><style>@media screen { a {color:blue} }</style></head>"
        '<body link="red"><p><a href="https://example.com">x</a></p></body></html>'
    )
    res_in_media = _reply(
        tmp_path / "in_media", _fetch_returning(_original_eml(in_media))
    )
    assert res_in_media.quote_source == "stored_text"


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


def test_modern_outlook_link_hints_and_non_competing_rules(tmp_path: Path) -> None:
    outlook_style = (
        "<!--\r\n"
        "/* Font Definitions */\r\n"
        '@font-face\r\n\t{font-family:"\\65B0\\7D30\\660E\\9AD4";}\r\n'
        "a:link, span.MsoHyperlink\r\n\t{mso-style-priority:99;color:#467886;}\r\n"
        "span.EmailStyle19\r\n\t{color:windowtext;}\r\n"
        "-->"
    )
    modern_outlook = (
        f"<html><head><style>{outlook_style}</style></head>"
        '<body link="#467886" vlink="#96607D">'
        '<p><a href="https://example.com">x</a></p></body></html>'
    )
    res_modern = _reply(
        tmp_path / "modern", _fetch_returning(_original_eml(modern_outlook))
    )
    assert res_modern.quote_source == "original"
    modern_html = _draft(res_modern).get_body(preferencelist=("html",)).get_content()
    assert "mailattic-quoted-body a:visited{color:#96607D}" in modern_html
    assert "a:link" not in modern_html.split("mailattic-quoted-body a:visited")[0][-40:]
    assert "mailattic-quoted-body a:link" not in modern_html

    # Extra .x {color:red} with <a class="x"> -> competes for visited -> fallback.
    with_class_rule = modern_outlook.replace(
        "-->", "a:link, span.MsoHyperlink {color:#467886;} .x {color:red}\r\n-->"
    ).replace(
        '<a href="https://example.com">', '<a class="x" href="https://example.com">'
    )
    res_class = _reply(
        tmp_path / "with_class", _fetch_returning(_original_eml(with_class_rule))
    )
    assert res_class.quote_source == "stored_text"

    # Extra a:link.y {color:red} -> outside closed selector grammar -> fallback.
    with_link_y = modern_outlook.replace("-->", "a:link.y {color:red}\r\n-->")
    res_link_y = _reply(
        tmp_path / "with_link_y", _fetch_returning(_original_eml(with_link_y))
    )
    assert res_link_y.quote_source == "stored_text"

    # Extra .x {color:red} inside @media -> could compete -> fallback.
    with_media_rule = modern_outlook.replace(
        "-->", "@media screen { .x {color:red} }\r\n-->"
    )
    res_media = _reply(
        tmp_path / "with_media", _fetch_returning(_original_eml(with_media_rule))
    )
    assert res_media.quote_source == "stored_text"

    # First rule right after <!-- covers both link and vlink -> no scoped rules.
    cdo_first = (
        "<html><head><style><!--\r\na:link, a:visited {color:#123456}\r\n-->"
        "</style></head>"
        '<body link="#467886" vlink="#96607D">'
        '<p><a href="https://example.com">x</a></p></body></html>'
    )
    res_cdo = _reply(tmp_path / "cdo_first", _fetch_returning(_original_eml(cdo_first)))
    assert res_cdo.quote_source == "original"
    assert (
        "mailattic-quoted-body"
        not in _draft(res_cdo).get_body(preferencelist=("html",)).get_content()
    )


def test_style_with_media_attribute_falls_back_when_link_hint_present(
    tmp_path: Path,
) -> None:
    html = (
        '<html><head><style media="print">a{color:red}</style></head>'
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "stylesheet rules the quote cannot reproduce" in result.quote_note


def test_style_with_all_property_falls_back_when_link_hint_present(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>a{all:initial}</style></head>"
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "stylesheet rules the quote cannot reproduce" in result.quote_note


def test_html_and_body_wrappers_stay_nested_as_divs(tmp_path: Path) -> None:
    html = (
        '<html class="outer"><head><style>.outer .inner p{color:red}</style></head>'
        '<body class="inner"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert ".outer .inner p{color:red}" in quoted_html
    soup = BeautifulSoup(quoted_html, "html.parser")
    outer = soup.find("div", class_="outer")
    assert outer is not None
    inner = outer.find("div", class_="inner")
    assert inner is not None
    assert inner.find("p") is not None


def test_non_canonical_cid_in_img_src_falls_back(tmp_path: Path) -> None:
    html = '<html><body><img src="c&#9;id:logo@example.test"></body></html>'
    eml = _eml_with_cid(html, "logo@example.test")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert (
        "inline-image reference in a form mail clients read differently"
        in result.quote_note
    )


def test_non_canonical_cid_in_css_url_falls_back(tmp_path: Path) -> None:
    html = (
        r'<html><body><p style="background:url(c\9 id:logo@example.test)">x</p>'
        "</body></html>"
    )
    eml = _eml_with_cid(html, "logo@example.test")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert (
        "inline-image reference in a form mail clients read differently"
        in result.quote_note
    )


def test_style_type_text_css_passes_allowlist(tmp_path: Path) -> None:
    html = (
        '<html><head><style type="TEXT/CSS">p{color:black}</style></head>'
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_class_selector_without_matching_anchor_passes_with_vlink(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>.MsoChpDefault{font-size:10pt}</style></head>"
        '<body vlink="purple"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_class_selector_with_matching_anchor_falls_back_with_vlink(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>.MsoChpDefault{font-size:10pt}</style></head>"
        '<body vlink="purple">'
        '<p><a class="MsoChpDefault" href="https://example.com">x</a></p>'
        "</body></html>"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "stylesheet rules the quote cannot reproduce" in result.quote_note


def test_backslash_outside_string_falls_back_when_link_hint_present(
    tmp_path: Path,
) -> None:
    html = (
        r"<html><head><style>a\:link{color:red}</style></head>"
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "stylesheet rules the quote cannot reproduce" in result.quote_note


def test_important_in_non_competing_rule_falls_back_when_link_hint_present(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>p{color:black !important}</style></head>"
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "stylesheet rules the quote cannot reproduce" in result.quote_note


def test_outlook_vml_conditional_style_block_passes_with_link_hints(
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
    quoted_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert "mailattic-quoted-body a:visited{color:#96607D}" in quoted_html
    assert "mailattic-quoted-body a:link" not in quoted_html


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


def test_double_dot_selector_drops_whole_rule_including_trailing_a(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>..x a {color:red}</style></head>"
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"
    quoted_html = _draft(result).get_body(preferencelist=("html",)).get_content()
    assert "mailattic-quoted-body a:link{color:green}" in quoted_html


def test_non_wildcard_colon_escape_falls_back_when_link_hint_present(
    tmp_path: Path,
) -> None:
    html = (
        r"<html><head><style>x\:y {color:red}</style></head>"
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "stylesheet rules the quote cannot reproduce" in result.quote_note


def test_style_targeting_div_falls_back_when_wrapper_created(tmp_path: Path) -> None:
    html = "<style>div>p{display:none}</style><body><p>Visible</p></body>"
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "div" in result.quote_note


def test_outlook_div_with_excluding_class_passes(tmp_path: Path) -> None:
    html = (
        "<html><head><style>div.WordSection1{page:WordSection1}</style></head>"
        '<body><div class="WordSection1"><p>x</p></div></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_style_targeting_div_inside_media_falls_back(tmp_path: Path) -> None:
    html = (
        "<html><head><style>@media screen{div>p{display:none}}</style></head>"
        "<body><p>x</p></body></html>"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"


def test_style_with_of_type_pseudo_falls_back_when_wrapper_created(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>p:first-of-type{color:red}</style></head>"
        "<body><p>x</p></body></html>"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"


def test_style_targeting_div_matching_wrapper_class_falls_back(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head><style>div.x>p{color:red}</style></head>"
        '<body class="x"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"


def test_fragment_without_wrappers_allows_div_selector(tmp_path: Path) -> None:
    html = "<style>div>p{display:none}</style><div><p>x</p></div>"
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_invalid_color_value_does_not_cover_link_hint(tmp_path: Path) -> None:
    html = (
        "<html><head><style>a:link{color:bogus}</style></head>"
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"


def test_legacy_body_color_value_falls_back(tmp_path: Path) -> None:
    html = '<html><body bgcolor="ff0000"><p>x</p></body></html>'
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "legacy HTML colour" in result.quote_note


def test_duplicate_non_canonical_cid_in_css_falls_back(tmp_path: Path) -> None:
    html = (
        r'<html><body><p style="background:url(&quot;cid:logo@x&quot;),'
        r'url(&quot;c\9 id:logo@x&quot;)">x</p></body></html>'
    )
    eml = _eml_with_cid(html, "logo@x")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert (
        "inline-image reference in a form mail clients read differently"
        in result.quote_note
    )


def test_duplicate_non_canonical_cid_in_attr_falls_back(tmp_path: Path) -> None:
    html = '<html><body><img srcset="cid:a@x 1x, c&#9;id:a@x 2x"></body></html>'
    eml = _eml_with_cid(html, "a@x")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert (
        "inline-image reference in a form mail clients read differently"
        in result.quote_note
    )


def test_tab_inside_cid_id_falls_back(tmp_path: Path) -> None:
    html = '<html><body><img src="cid:lo&#9;go@x"></body></html>'
    eml = _eml_with_cid(html, "logo@x")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert (
        "inline-image reference in a form mail clients read differently"
        in result.quote_note
    )


def test_body_text_hint_with_matching_class_rule_falls_back(tmp_path: Path) -> None:
    html = (
        "<html><head><style>.theme{color:blue}</style></head>"
        '<body class="theme" text="red"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "stylesheet rules the quote cannot reproduce" in result.quote_note


def test_body_text_hint_with_body_rule_falls_back(tmp_path: Path) -> None:
    html = (
        "<html><head><style>body{color:blue}</style></head>"
        '<body text="red"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"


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
    assert "mailattic-quoted-body a:visited{color:#96607D}" in quoted_html


def test_body_text_hint_with_unmatched_class_rule_passes(tmp_path: Path) -> None:
    html = (
        "<html><head><style>.theme{color:blue}</style></head>"
        '<body text="red"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_body_bgcolor_hint_with_media_rule_falls_back(tmp_path: Path) -> None:
    html = (
        "<html><head><style>@media screen{p{color:blue}}</style></head>"
        '<body bgcolor="white"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"


def test_original_using_reserved_quote_class_falls_back(tmp_path: Path) -> None:
    html = (
        "<html><head><style>.mailattic-quoted-body > p{display:none}</style></head>"
        '<body link="green"><p>x</p></body></html>'
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "reserved class name" in result.quote_note


def test_cid_with_closing_paren_in_img_src_falls_back(tmp_path: Path) -> None:
    html = '<html><body><img src="cid:logo@x)trailer"></body></html>'
    eml = _eml_with_cid(html, "logo@x")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert (
        "inline-image reference in a form mail clients read differently"
        in result.quote_note
    )


def test_cid_with_opening_paren_in_img_src_falls_back(tmp_path: Path) -> None:
    html = '<html><body><img src="cid:lo(go@x"></body></html>'
    eml = _eml_with_cid(html, "lo(go@x")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert (
        "inline-image reference in a form mail clients read differently"
        in result.quote_note
    )


def test_normal_unquoted_and_quoted_cid_in_css_pass(tmp_path: Path) -> None:
    html = (
        '<html><body><p style="background:url(cid:logo@x)">a</p>'
        '<p style="background:url(&quot;cid:logo@x&quot;)">b</p></body></html>'
    )
    eml = _eml_with_cid(html, "logo@x")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "original"


@pytest.mark.parametrize(
    "css",
    [
        ":is(div){display:none}",
        ":where(div) p{display:none}",
        "p:not(.x){display:none}",
        ":root{color:red}",
    ],
)
def test_functional_pseudo_or_root_in_style_falls_back_with_wrapper(
    tmp_path: Path, css: str
) -> None:
    html = f"<html><head><style>{css}</style></head><body><p>x</p></body></html>"
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "div" in result.quote_note


def test_css_comment_inside_quoted_cid_is_not_stripped(tmp_path: Path) -> None:
    html = (
        '<html><body><p style="background:url(&quot;cid:pic@x/*x*/&quot;)">x</p>'
        "</body></html>"
    )
    eml = _eml_with_cid(html, "pic@x")
    result = _reply(tmp_path, _fetch_returning(eml))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "pic@x/*x*/" in result.quote_note

    ok_html = (
        '<html><body><p style="background:url(&quot;cid:pic@x&quot;)/*c*/">x</p>'
        "</body></html>"
    )
    ok_result = _reply(
        tmp_path / "ok", _fetch_returning(_eml_with_cid(ok_html, "pic@x"))
    )
    assert ok_result.quote_source == "original"


def test_unicode_nbsp_is_not_css_or_html_whitespace(tmp_path: Path) -> None:
    css_nbsp = (
        "<html><head><style>a{color:\u00a0red}</style></head>"
        '<body link="green"><p><a href="https://example.com">x</a></p></body></html>'
    )
    res_css = _reply(tmp_path / "css", _fetch_returning(_original_eml(css_nbsp)))
    assert res_css.quote_source == "stored_text"

    html_nbsp = '<html><body bgcolor="\u00a0#ff0000"><p>x</p></body></html>'
    res_html = _reply(tmp_path / "html", _fetch_returning(_original_eml(html_nbsp)))
    assert res_html.quote_source == "stored_text"


@pytest.mark.parametrize(
    "html",
    [
        "<body link=green></body><a href=x>t</a>",
        "<html><body><p>x</p></body></html><p>disclaimer</p>",
        "<html><body><p>a</p></body><body><p>b</p></body></html>",
    ],
)
def test_content_outside_body_or_multiple_bodies_falls_back(
    tmp_path: Path, html: str
) -> None:
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "stored_text"
    assert result.quote_note is not None
    assert "outside" in result.quote_note or "<body>" in result.quote_note


def test_head_movable_tag_and_trailing_comments_outside_body_pass(
    tmp_path: Path,
) -> None:
    html = (
        "<html><head></head><style>p{}</style><body><p>x</p></body>"
        "<!-- trailing --></html>\n<!--[if mso]><![endif]-->"
    )
    result = _reply(tmp_path, _fetch_returning(_original_eml(html)))
    assert result.quote_source == "original"


def test_non_image_or_svg_cid_parts_fall_back(tmp_path: Path) -> None:
    pdf_msg = EmailMessage()
    pdf_msg["Subject"] = "Original"
    pdf_msg["From"] = "customer@example.com"
    pdf_msg["To"] = "me@example.com"
    pdf_msg.set_content("plain")
    pdf_msg.add_alternative(
        '<html><body><a href="cid:doc@x">doc</a></body></html>', subtype="html"
    )
    pdf_html = pdf_msg.get_body(preferencelist=("html",))
    assert pdf_html is not None
    pdf_html.add_related(
        b"%PDF-1.4", maintype="application", subtype="pdf", cid="<doc@x>"
    )
    res_pdf = _reply(tmp_path / "pdf", _fetch_returning(pdf_msg.as_bytes()))
    assert res_pdf.quote_source == "stored_text"
    assert res_pdf.quote_note is not None
    assert "attached file" in res_pdf.quote_note
    assert not any(
        p.get_content_type() == "application/pdf" for p in _draft(res_pdf).walk()
    )

    svg_msg = EmailMessage()
    svg_msg["Subject"] = "Original"
    svg_msg["From"] = "customer@example.com"
    svg_msg["To"] = "me@example.com"
    svg_msg.set_content("plain")
    svg_msg.add_alternative(
        '<html><body><img src="cid:i@x"></body></html>', subtype="html"
    )
    svg_html = svg_msg.get_body(preferencelist=("html",))
    assert svg_html is not None
    svg_html.add_related(
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        maintype="image",
        subtype="svg+xml",
        cid="<i@x>",
    )
    res_svg = _reply(tmp_path / "svg", _fetch_returning(svg_msg.as_bytes()))
    assert res_svg.quote_source == "stored_text"
