"""Public CLI coverage for reviewing saved drafts."""

from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.outbound import draft_fingerprint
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
    assert "| example | 250 |" in out
    assert f"fingerprint: {draft_fingerprint(draft.read_bytes())}" in out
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


def test_body_lone_cr_survives_mime_and_is_escaped(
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
    assert "html\\x0dinside" in out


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
    assert "In-Reply-To:" in out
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
