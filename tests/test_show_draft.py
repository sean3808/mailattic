"""Public CLI coverage for reviewing saved drafts."""

import hashlib
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.storage import initialize_database
from tests.test_outbound_quoted_reply import _seed_db


def _save(tmp_path: Path, raw: bytes, name: str = "draft") -> Path:
    folder = tmp_path / "outbound" / "drafts"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.eml"
    path.write_bytes(raw)
    return path


def _show(tmp_path: Path, name: str = "draft") -> int:
    return main(["show-draft", name, "--database", str(tmp_path / "mail.db")])


@pytest.fixture
def settings(tmp_path: Path) -> tuple[Path, Path]:
    env = tmp_path / "smtp.env"
    env.write_text(
        "SMTP_HOST=smtp.example.com\nSMTP_PORT=465\nSMTP_USER=me@own.test\nSMTP_PASSWORD=secret\n",
        encoding="utf-8",
    )
    body = tmp_path / "body.txt"
    body.write_text(
        "Hello\n\n| item | price |\n|---|---|\n| example | 250 |\n", encoding="utf-8"
    )
    return env, body


def test_real_new_draft(
    tmp_path: Path, settings: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    env, body = settings
    db = initialize_database(tmp_path / "mail.db")
    attachment = tmp_path / "quote.pdf"
    attachment.write_bytes(b"fake pdf")
    assert (
        main(
            [
                "draft-new",
                "--to",
                "Client <buyer@client.test>",
                "--cc",
                "sales@client.test",
                "--subject",
                "Quote",
                "--body-from",
                str(body),
                "--attach",
                str(attachment),
                "--database",
                str(db),
                "--env-file",
                str(env),
            ]
        )
        == 0
    )
    capsys.readouterr()
    (draft,) = (tmp_path / "outbound/drafts").glob("*.eml")
    assert _show(tmp_path, draft.stem) == 0
    out = capsys.readouterr().out
    assert "To: Client <buyer@client.test>" in out
    assert "Cc: sales@client.test" in out
    assert "Subject: Quote" in out
    assert "quote.pdf (8 bytes)" in out
    assert "| example | 250 |" in out.split("===== HTML part")[1]
    assert f"fingerprint: {hashlib.sha256(draft.read_bytes()).hexdigest()}" in out
    assert "In-Reply-To:" not in out
    assert "\\x0d" not in out
    assert not (tmp_path / "outbound/markers").exists()


def test_real_reply_draft(
    tmp_path: Path, settings: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    env, body = settings
    db = _seed_db(tmp_path)
    assert (
        main(
            [
                "draft-reply",
                "<quoted-reply-test@mailattic.test>",
                "--body-from",
                str(body),
                "--database",
                str(db),
                "--env-file",
                str(env),
            ]
        )
        == 0
    )
    capsys.readouterr()
    (draft,) = (tmp_path / "outbound/drafts").glob("*.eml")
    assert main(["show-draft", draft.stem, "--database", str(db)]) == 0
    out = capsys.readouterr().out
    assert (
        "Subject: Re: Test subject\nIn-Reply-To: <quoted-reply-test@mailattic.test>"
        in out
    )
    assert "Original body text" in out
    assert not (tmp_path / "outbound/markers").exists()


def test_body_lone_cr_is_escaped_in_plain_and_folded_in_html(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = (
        b'MIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary="x"\r\n'
        b"\r\n--x\r\nContent-Type: text/plain; charset=utf-8\r\n"
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\nplain=0Dinside\r\n"
        b"--x\r\nContent-Type: text/html; charset=utf-8\r\n"
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
        b"<p>html=0Dinside</p>\r\n--x--\r\n"
    )
    msg = message_from_bytes(raw, policy=policy.default)
    assert "plain\rinside" in msg.get_body(preferencelist=("plain",)).get_content()
    assert "html\rinside" in msg.get_body(preferencelist=("html",)).get_content()
    _save(tmp_path, raw)
    assert _show(tmp_path) == 0
    out = capsys.readouterr().out
    assert "plain\\x0dinside" in out
    assert "html inside" in out
    assert "\r" not in out


def test_plain_body_escapes_controls_and_preserves_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _save(
        tmp_path,
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
        b"line one=1B[8m\r\nline two=0C",
    )
    assert _show(tmp_path) == 0
    out = capsys.readouterr().out
    assert "line one\\x1b[8m\nline two" in out
    assert "\\x0c" not in out


def test_malformed_address_header_shows_escaped_raw_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _save(
        tmp_path,
        b"From: me@own.test\r\nTo: a@x.test; b@y.test\r\n"
        b"Cc: cc@x.test\r\nBcc: bcc@x.test\r\n\r\nbody",
    )
    assert _show(tmp_path) == 0
    out = capsys.readouterr().out
    assert "To: a@x.test, <>\nTo raw: a@x.test; b@y.test\nCc:" in out
    assert "From raw:" not in out
    assert "Cc raw:" not in out
    assert "Bcc raw:" not in out


def test_malformed_raw_header_escapes_control_characters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _save(tmp_path, b"To: a@x.test; b@y.test\x1b\r\n\tcontinued\r\n\r\nbody")
    assert _show(tmp_path) == 0
    out = capsys.readouterr().out
    assert "To raw: a@x.test; b@y.test\\x1b\\x0d\\x0a\\x09continued" in out
    assert "\x1b" not in out


def test_inter_tag_lone_cr_does_not_become_table_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _save(
        tmp_path,
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
        b"<table><tr>=0D<td>a</td>=0D<td>b</td>=0D</tr></table>",
    )
    assert _show(tmp_path) == 0
    out = capsys.readouterr().out
    assert "| a | b |" in out
    assert "\\x0d" not in out


def test_renderer_errors_are_not_reported_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(tmp_path, b"Content-Type: text/html\r\n\r\n<p>body</p>")

    def fail_render(*args: object) -> None:
        raise ValueError("renderer bug")

    monkeypatch.setattr("mailattic.outbound_commands._HtmlText.feed", fail_render)
    with pytest.raises(ValueError, match="renderer bug"):
        _show(tmp_path)


@pytest.mark.parametrize("tag_whitespace", [b"=0D", b"=0D=0A"])
def test_carriage_return_inside_html_tag_is_not_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tag_whitespace: bytes
) -> None:
    raw = (
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
        b"<table><tr><td" + tag_whitespace + b"class=a>item</td>"
        b"<td>300</td></tr></table>"
    )
    _save(tmp_path, raw)
    assert _show(tmp_path) == 0
    out = capsys.readouterr().out
    assert "| item | 300 |" in out
    assert "\\x0d" not in out


def test_headers_escape_controls_and_cannot_forge_recipient(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = (
        b"From: =?utf-8?b?RnJvbRtuYW1l?= <me@own.test>\r\n"
        b"To: =?utf-8?b?VG8bbmFtZQ==?= <buyer@client.test>\r\n"
        b"Cc: =?utf-8?b?Q2MbbmFtZQ==?= <cc@client.test>\r\n"
        b"Bcc: =?utf-8?b?QmNjG25hbWU=?= <bcc@client.test>\r\n"
        b"Subject: =?utf-8?b?UXVvdGUKVG86IGZha2VAeC50ZXN0?=\r\n"
        b"In-Reply-To: =?utf-8?b?PGEJYkB4LnRlc3Q+?=\r\n\r\nbody"
    )
    _save(tmp_path, raw)
    assert _show(tmp_path) == 0
    out = capsys.readouterr().out
    assert "Subject: Quote\\x0aTo: fake@x.test" in out
    assert len([line for line in out.splitlines() if line.startswith("To:")]) == 1
    assert "From: From\\x1bname" in out
    assert "To: To\\x1bname" in out
    assert "Cc: Cc\\x1bname" in out
    assert "Bcc: Bcc\\x1bname" in out
    assert "In-Reply-To: <a\\x09b@x.test>" in out
    assert "\x1b" not in out


def test_html_table_inline_and_remote_images(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    msg = EmailMessage()
    msg["Subject"] = "Re: quote"
    msg.set_content("stored text only")
    msg.add_alternative(
        "<head><style>hidden</style></head>"
        "<table><tr><td>item</td><td>300</td></tr></table>"
        '<img src="cid:one"><img src="https://img.example.com/logo.png">',
        subtype="html",
    )
    msg.get_payload()[1].add_related(
        b"image",
        maintype="image",
        subtype="png",
        cid="<one>",
        disposition="inline",
        filename="one.png",
    )
    _save(tmp_path, bytes(msg))
    assert _show(tmp_path) == 0
    out = capsys.readouterr().out
    assert "Inline images: 1" in out and "Attachments: none" in out
    assert "| item | 300 |" in out and "hidden" not in out
    assert "  - https://img.example.com/logo.png" in out
    assert "300" not in out.split("===== plain-text part =====")[1].split("=====")[0]


def test_fallback_missing_bad_id_and_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MAILATTIC_DB", str(tmp_path / "missing.db"))
    draft = _save(tmp_path, b"Subject: hello\r\n\r\nbody")
    assert main(["show-draft", "draft"]) == 0
    assert f"draft: {draft}" in capsys.readouterr().out
    assert not (tmp_path / "missing.db").exists()
    assert main(["show-draft", "missing"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and str(draft.parent) in captured.err
    assert main(["show-draft", "../../secrets"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "not a draft id" in captured.err
    _save(tmp_path, b"Content-Type: text/html; charset=x-no-such-charset\r\n\r\nbody")
    assert main(["show-draft", "draft"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "cannot be read as a draft" in captured.err


@pytest.mark.parametrize(
    "header",
    [
        b"To: () :[",
        b"From: ():/",
        b"Content-Type: text/plain; *;utf-8*",
        b"Content-Disposition: attachment; filename*",
    ],
)
def test_headers_the_email_package_cannot_parse_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], header: bytes
) -> None:
    _save(tmp_path, header + b"\r\n\r\nbody")
    assert _show(tmp_path) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "cannot be read as a draft" in captured.err
