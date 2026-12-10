"""show-draft.py reads back what a saved draft will really send.

The draft under test is produced by the real `draft-new` handler, so the
script is checked against the MIME shape bes actually writes.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from email.message import EmailMessage
from pathlib import Path

import pytest

from mailattic.cli import build_parser
from mailattic.outbound import draft_fingerprint
from mailattic.outbound_commands import _handle_draft_new
from mailattic.storage import initialize_database

SCRIPT = Path(__file__).resolve().parents[1] / "skills/mailattic/scripts/show-draft.py"


def _run(
    *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", **(env or {})},
    )


@pytest.fixture
def real_draft(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[Path, Path]:
    db_path = initialize_database(tmp_path / "mail.db")
    env_file = tmp_path / "smtp.env"
    env_file.write_text(
        "SMTP_HOST=smtp.example.com\nSMTP_PORT=465\n"
        "SMTP_USER=me@own.test\nSMTP_PASSWORD=secret\n",
        encoding="utf-8",
    )
    body = tmp_path / "body.txt"
    body.write_text(
        "您好，報價如下：\n\n| 品項 | 單價 |\n|---|---|\n| 範例料號 | 250 |\n",
        encoding="utf-8",
    )
    attachment = tmp_path / "報價單.pdf"
    attachment.write_bytes(b"%PDF-1.4 fake" * 10)
    args = build_parser().parse_args(
        [
            "draft-new",
            "--to",
            "客戶 <buyer@client.example>",
            "--cc",
            "sales@client.example",
            "--subject",
            "報價（範例）",
            "--body-from",
            str(body),
            "--attach",
            str(attachment),
            "--database",
            str(db_path),
            "--env-file",
            str(env_file),
        ]
    )
    assert _handle_draft_new(args) == 0
    printed = capsys.readouterr().out
    (draft,) = (tmp_path / "outbound" / "drafts").glob("*.eml")
    fingerprint = re.search(r"^fingerprint: (\w+)$", printed, re.M)
    assert fingerprint and fingerprint.group(1) == draft_fingerprint(draft.read_bytes())
    return db_path, draft


def test_reads_back_real_draft_by_id(real_draft: tuple[Path, Path]) -> None:
    db_path, draft = real_draft
    result = _run(draft.stem, "--database", str(db_path))
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "To: 客戶 <buyer@client.example>" in out
    assert "Cc: sales@client.example" in out
    assert "Subject: 報價（範例）" in out
    assert re.search(r"- 報價單\.pdf \(130 bytes\)", out)
    # The plain part repeats the Markdown source, so look only at the HTML part.
    html_section = out.split("===== HTML part")[1]
    assert "| 範例料號 | 250 |" in html_section
    assert f"fingerprint: {draft_fingerprint(draft.read_bytes())}" in out
    # bes writes CRLF; a review full of "\x0d" line ends is unreadable.
    assert "\\x0d" not in out
    assert "您好，報價如下：\n" in out


def test_database_falls_back_to_mailattic_db(real_draft: tuple[Path, Path]) -> None:
    db_path, draft = real_draft
    result = _run(draft.stem, env={"MAILATTIC_DB": str(db_path)})
    assert result.returncode == 0, result.stderr
    assert f"draft: {draft.resolve()}" in result.stdout


def test_eml_path_and_missing_draft(
    real_draft: tuple[Path, Path], tmp_path: Path
) -> None:
    _db_path, draft = real_draft
    assert _run("--eml", str(draft)).returncode == 0
    missing = _run("--eml", str(tmp_path / "nope.eml"))
    assert missing.returncode == 2
    assert missing.stdout == ""


def test_control_characters_from_the_mail_are_escaped(tmp_path: Path) -> None:
    # A subject or body carrying ESC sequences must not repaint the review
    # Sean reads before a send (same rule as bes's own review printout).
    msg = EmailMessage()
    msg["From"] = "me@own.test"
    msg["To"] = "buyer@client.example"
    msg["Subject"] = "Quote\x1b[2Jhidden"
    msg.set_content("line one\x1b[8m\nline two\n")
    eml = tmp_path / "ctl.eml"
    eml.write_bytes(bytes(msg))

    out = _run("--eml", str(eml)).stdout
    assert "\x1b" not in out
    assert "Subject: Quote\\x1b[2Jhidden" in out
    assert "line one\\x1b[8m\nline two" in out


def test_header_line_break_cannot_fake_a_recipient_line(tmp_path: Path) -> None:
    # An encoded-word subject decodes to "Quote\nTo: fake@x.test"; printed
    # raw, the review would show an extra To: line that is not a recipient.
    eml = tmp_path / "forged.eml"
    eml.write_bytes(
        b"From: me@own.test\r\nTo: buyer@client.example\r\n"
        b"Subject: =?utf-8?b?UXVvdGUKVG86IGZha2VAeC50ZXN0?=\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nbody\r\n"
    )
    out = _run("--eml", str(eml)).stdout
    assert "Subject: Quote\\x0aTo: fake@x.test" in out
    assert [line for line in out.splitlines() if line.startswith("To:")] == [
        "To: buyer@client.example"
    ]


def test_unreadable_draft_and_bad_id_exit_2(tmp_path: Path) -> None:
    eml = tmp_path / "bad.eml"
    eml.write_bytes(
        b"From: me@own.test\r\nContent-Type: text/html; charset=x-no-such-charset\r\n"
        b"\r\n<p>body</p>\r\n"
    )
    unreadable = _run("--eml", str(eml))
    assert unreadable.returncode == 2
    assert "cannot be read as a draft" in unreadable.stderr
    assert unreadable.stdout == ""

    bad_id = _run("../../secrets", "--database", str(tmp_path / "mail.db"))
    assert bad_id.returncode == 2
    assert "not a draft id" in bad_id.stderr


def test_no_database_given_exits_2(tmp_path: Path) -> None:
    result = _run("some-id", env={"MAILATTIC_DB": ""})
    assert result.returncode == 2
    assert "--database" in result.stderr


def test_html_quote_is_rendered_and_remote_images_listed(tmp_path: Path) -> None:
    # Shape of a reply whose HTML quotes the cleaned original (#136): the plain
    # part carries only stored text, the HTML part carries the table and images.
    msg = EmailMessage()
    msg["From"] = "me@own.test"
    msg["To"] = "buyer@client.example"
    msg["Subject"] = "Re: 報價"
    msg.set_content("回覆內容\n\n> stored text only")
    msg.add_alternative(
        "<html><head><style>p{color:red}</style></head><body>"
        "<p>回覆內容</p><blockquote><table><tr><th>品項</th><th>單價</th></tr>"
        "<tr><td>範例料號</td><td>300</td></tr></table>"
        '<img src="cid:image001.png@01D0"><img src="https://img.example/logo.png">'
        "</blockquote></body></html>",
        subtype="html",
    )
    html_part = msg.get_payload()[1]
    # Same keywords as outbound._add_inline_parts.
    html_part.add_related(
        b"\x89PNG fake",
        maintype="image",
        subtype="png",
        cid="<image001.png@01D0>",
        disposition="inline",
        filename="image001.png",
    )
    eml = tmp_path / "reply.eml"
    eml.write_bytes(bytes(msg))

    out = _run("--eml", str(eml)).stdout
    html_section = out.split("===== HTML part")[1]
    assert "| 品項 | 單價 |" in html_section
    assert "| 範例料號 | 300 |" in html_section
    assert "color:red" not in out
    assert "Inline images: 1" in out
    assert "Attachments: none" in out
    assert "  - https://img.example/logo.png" in out
    plain_section = out.split("===== plain-text part =====")[1].split("=====")[0]
    assert "300" not in plain_section  # the table exists only in the HTML part
