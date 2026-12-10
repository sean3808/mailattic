# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Print what a saved draft will actually send, for the review before sending.

`draft-reply` appends the quoted original to the body you wrote, so the body
file is not what the recipients get. This reads the final `.eml` and prints:
headers (From / To / Cc / Bcc / Subject), attachments with sizes, inline
images, the plain-text part, the HTML part rendered as text (what the
recipient sees, tables kept as `|` rows), remote image addresses, and the
fingerprint (SHA-256 of the `.eml` bytes, the value `send-draft` checks).

Give the draft as a path (`--eml`) or as a draft id plus the database; the
draft lives in `<database dir>/outbound/drafts/<draft_id>.eml`. The database
comes from `--database`, else the MAILATTIC_DB environment variable.

The HTML rendering is a review aid, simpler than bes's own: a merged cell
appears once, not once per column. Control characters from the mail are
shown as `\\xHH`: in header values, names and addresses every one of them
(line breaks included, so a value cannot fake an extra header line), in the
two body sections all but line breaks and tabs.

Read-only. Exit 0 on success; exit 2 when the draft cannot be found or read.
"""

import argparse
import hashlib
import os
import re
import sys
import unicodedata
from email import message_from_bytes, policy
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path

_BLOCK = {
    "p",
    "div",
    "br",
    "tr",
    "li",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "table",
    "hr",
}
_SKIP = {"style", "script", "head", "title"}


class _HtmlText(HTMLParser):
    """Render HTML as reviewable text: blocks on lines, cells joined by `|`."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self.current: list[str] = []
        self.cells: list[str] | None = None
        self.skip_depth = 0
        self.images: list[str] = []

    def _take_text(self) -> str:
        """The buffered text with whitespace collapsed; empties the buffer."""
        text = " ".join("".join(self.current).split())
        self.current = []
        return text

    def _flush(self) -> None:
        text = self._take_text()
        if self.cells is not None:
            if text:
                self.cells.append(text)
            return
        if text:
            self.lines.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self.skip_depth += 1
            return
        if tag == "img":
            src = dict(attrs).get("src") or ""
            self.images.append(src)
            self.current.append(f"[image {src}]")
            return
        if tag == "tr":
            self._flush()
            self.cells = []
        elif tag in {"td", "th"} or tag in _BLOCK:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if tag in {"td", "th"}:
            if self.cells is not None:
                self.cells.append(self._take_text())
        elif tag == "tr":
            if self.cells is not None:
                self._flush()
                row = self.cells
                self.cells = None
                if any(row):
                    self.lines.append("| " + " | ".join(row) + " |")
        elif tag in _BLOCK:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.current.append(data)

    def text(self) -> str:
        self._flush()
        return "\n".join(self.lines)


def shown(value: object, *, keep_lines: bool = False) -> str:
    """Mail-supplied text with control characters made visible as `\\xHH`."""
    text = str(value)
    kept = ""
    if keep_lines:
        # bes writes drafts with CRLF line ends; a line end is not a control.
        text = text.replace("\r\n", "\n")
        kept = "\n\t"
    return "".join(
        ch if ch in kept or unicodedata.category(ch) != "Cc" else f"\\x{ord(ch):02x}"
        for ch in text
    )


def resolve_eml(args: argparse.Namespace) -> Path:
    if args.eml:
        return Path(args.eml)
    if not re.fullmatch(r"[0-9A-Za-z-]+", args.draft_id):
        raise ValueError(f"not a draft id: {args.draft_id!r}")
    database = args.database or os.environ.get("MAILATTIC_DB", "").strip()
    if not database:
        raise ValueError(
            "give --eml <path>, or a draft id with --database / MAILATTIC_DB"
        )
    return (
        Path(database).resolve().parent / "outbound" / "drafts" / f"{args.draft_id}.eml"
    )


def review(raw: bytes) -> str:
    msg = message_from_bytes(raw, policy=policy.default)
    if not isinstance(msg, EmailMessage):
        raise ValueError("the file did not parse as an email message")
    out = [
        f"{name}: {shown(msg.get(name, ''))}"
        for name in ("From", "To", "Cc", "Bcc", "Subject")
    ]

    attachments: list[str] = []
    inline: list[str] = []
    for part in msg.walk():
        is_body_text = part.get_content_maintype() == "text" and not part.get_filename()
        if part.is_multipart() or is_body_text:
            continue
        size = len(part.get_payload(decode=True) or b"")
        name = part.get_filename() or part.get("Content-ID", "") or "(no name)"
        if part.get("Content-ID") and part.get_content_disposition() != "attachment":
            inline.append(f"  - {shown(name)} ({size} bytes)")
        else:
            attachments.append(f"  - {shown(name)} ({size} bytes)")
    out.append(f"Attachments: {len(attachments) or 'none'}")
    out.extend(attachments)
    out.append(f"Inline images: {len(inline) or 'none'}")
    out.extend(inline)

    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    out.append("")
    out.append("===== plain-text part =====")
    out.append(
        shown(plain.get_content().rstrip(), keep_lines=True)
        if plain is not None
        else "(none)"
    )
    out.append("")
    out.append("===== HTML part, as text (what the recipient sees) =====")
    if html is None:
        out.append("(none)")
    else:
        parser = _HtmlText()
        parser.feed(html.get_content())
        out.append(shown(parser.text(), keep_lines=True) or "(empty)")
        remote = [
            src for src in parser.images if src.startswith(("http://", "https://"))
        ]
        if remote:
            out.append("")
            out.append("Remote images (load when the recipient opens the mail):")
            out.extend(f"  - {shown(src)}" for src in remote)
    out.append("")
    out.append(f"fingerprint: {hashlib.sha256(raw).hexdigest()}")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "draft_id", nargs="?", help="draft_id printed by draft-reply / draft-new"
    )
    parser.add_argument("--eml", help="path of the draft .eml (instead of a draft id)")
    parser.add_argument("--database", help="mail database path (default: MAILATTIC_DB)")
    args = parser.parse_args()
    if not args.eml and not args.draft_id:
        parser.error("give a draft_id or --eml")

    try:
        path = resolve_eml(args)
        raw = path.read_bytes()
    except (OSError, ValueError) as exc:
        print(f"show-draft: {exc}", file=sys.stderr)
        return 2
    try:
        text = review(raw)
    except (LookupError, ValueError, UnicodeError) as exc:
        print(f"show-draft: {path} cannot be read as a draft: {exc}", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8")
    print(f"draft: {path}")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
