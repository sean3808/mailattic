"""The ``bes`` outbound command family: draft-reply / draft-new / show-draft /
send-draft / send-batch / list-drafts.

Owns the argparse declaration, the SMTP settings-file handling and its
missing-file diagnostic (D-20260915-1), the review printing of a draft, the
``<draft_id>=<fingerprint>`` pair syntax and the exit-code mapping. ``cli.py``
only calls ``register_outbound_commands``; the send logic and its authorization
gate (behaviour contract #2) stay in ``outbound.py``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from email import message_from_bytes, policy
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .imap_runtime import load_env_file
from .original_export import imap_original_fetcher
from .outbound import (
    DEFAULT_SMTP_ENV_FILE,
    ENV_VAR_SMTP_ENV_FILE,
    DraftError,
    DraftNewResult,
    DraftReplyError,
    DraftReplyResult,
    SendRefused,
    SmtpConfig,
    _draft_dir,
    _sanitize_for_terminal,
    assemble_draft_new,
    assemble_draft_reply,
    draft_fingerprint,
    list_drafts,
    load_smtp_config,
    own_address_without_smtp_settings,
    reply_font_style,
    resolve_smtp_env_file,
    send_batch,
    send_draft,
)
from .query_commands import add_database_argument

_SMTP_ENV_FILE_KEYS = "SMTP_HOST, SMTP_PORT, SMTP_USER, and SMTP_PASSWORD"
_SMTP_ENV_FILE_HELP = (
    "Path to an SMTP settings .env file containing "
    f"{_SMTP_ENV_FILE_KEYS}. Defaults to the "
    f"{ENV_VAR_SMTP_ENV_FILE} environment variable, then the built-in path "
    f"{DEFAULT_SMTP_ENV_FILE}."
)


def _missing_smtp_env_file_error(resolved_path: Path) -> str:
    # #199: names every resolution layer so the caller knows which one to fix.
    return (
        f"SMTP settings file not found: {resolved_path}. Provide one of: "
        f"--env-file <path>, the {ENV_VAR_SMTP_ENV_FILE} environment variable, "
        f"or the built-in default at {DEFAULT_SMTP_ENV_FILE}. The file must "
        f"contain {_SMTP_ENV_FILE_KEYS}."
    )


def register_outbound_commands(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register draft-reply, draft-new, show-draft, list and send commands."""
    draft_reply_parser = subparsers.add_parser(
        "draft-reply",
        help="Generate an RFC5322 reply-all draft for a stored message.",
    )
    draft_reply_parser.add_argument(
        "message_id",
        type=str,
        help="RFC822 Message-ID string for the original message.",
    )
    draft_reply_parser.add_argument(
        "--body-from",
        required=True,
        type=Path,
        help="Path to a UTF-8 text file containing the reply body.",
    )
    draft_reply_parser.add_argument(
        "--attach",
        action="append",
        type=Path,
        default=None,
        metavar="PATH",
        help="Path to a local file attachment. Repeat to attach multiple files.",
    )
    for flag, bucket in (("--to", "To"), ("--cc", "Cc"), ("--bcc", "Bcc")):
        draft_reply_parser.add_argument(
            flag,
            action="append",
            default=None,
            metavar="ADDR",
            help=(
                f"Add an explicit {bucket} recipient. Repeat to add multiple "
                "recipients."
            ),
        )
    draft_reply_parser.add_argument(
        "--replace-recipients",
        action="store_true",
        help=(
            "Ignore reply-all recipient derivation and use explicit --to/--cc/--bcc "
            "values. Requires at least one --to."
        ),
    )
    draft_reply_parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        metavar="ADDR",
        help=(
            "Remove an address from reply-all-derived recipients. Repeat to exclude "
            "multiple addresses."
        ),
    )
    draft_reply_parser.add_argument(
        "--subject",
        type=str,
        default=None,
        metavar="TEXT",
        help=(
            'Use TEXT as the reply subject instead of "Re: <original subject>". '
            "Used as given (no Re: added); In-Reply-To/References still follow "
            "the anchor message."
        ),
    )
    draft_reply_parser.add_argument(
        "--allow-archive-anchor",
        action="store_true",
        help=(
            "Allow an archive-scraped outbound message as the thread anchor after "
            "manually verifying its recipients."
        ),
    )
    add_database_argument(draft_reply_parser)
    draft_reply_parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help=_SMTP_ENV_FILE_HELP,
    )
    draft_reply_parser.set_defaults(handler=_handle_draft_reply)

    draft_new_parser = subparsers.add_parser(
        "draft-new",
        help="Generate a new-thread draft anchored to no existing message.",
    )
    draft_new_parser.add_argument(
        "--to",
        action="append",
        required=True,
        metavar="ADDR",
        help="Add an explicit To recipient. Repeat to add multiple recipients.",
    )
    draft_new_parser.add_argument(
        "--cc",
        action="append",
        default=None,
        metavar="ADDR",
        help="Add an explicit Cc recipient. Repeat to add multiple recipients.",
    )
    draft_new_parser.add_argument(
        "--bcc",
        action="append",
        default=None,
        metavar="ADDR",
        help="Add an explicit Bcc recipient. Repeat to add multiple recipients.",
    )
    draft_new_parser.add_argument(
        "--subject",
        required=True,
        type=str,
        metavar="TEXT",
        help="Subject line for the new thread (required, non-blank).",
    )
    draft_new_parser.add_argument(
        "--body-from",
        required=True,
        type=Path,
        help="Path to a UTF-8 text file containing the mail body.",
    )
    draft_new_parser.add_argument(
        "--attach",
        action="append",
        type=Path,
        default=None,
        metavar="PATH",
        help="Path to a local file attachment. Repeat to attach multiple files.",
    )
    add_database_argument(draft_new_parser)
    draft_new_parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help=_SMTP_ENV_FILE_HELP,
    )
    draft_new_parser.set_defaults(handler=_handle_draft_new)

    show_draft_parser = subparsers.add_parser(
        "show-draft",
        help="Show a saved draft for review without sending it.",
        description=(
            "Show a saved draft's headers, attachments, inline images, plain "
            "body, rendered HTML, remote images and fingerprint. A reply's "
            "In-Reply-To appears after Subject. Header controls are escaped; "
            "the plain body preserves line breaks and tabs and escapes other "
            "controls. Read-only: does not send or open the database. "
            "Exits 2 if the draft id is invalid or the draft cannot be read."
        ),
    )
    show_draft_parser.add_argument("draft_id", help="Draft identifier.")
    show_draft_parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help=(
            "Database path used to locate drafts; defaults to MAILATTIC_DB, "
            "then the built-in path."
        ),
    )
    show_draft_parser.set_defaults(handler=_handle_show_draft)

    send_draft_parser = subparsers.add_parser(
        "send-draft",
        help=(
            "Send a saved draft: with --fingerprint after the user approved it, "
            "or after typed confirmation in a real terminal."
        ),
    )
    send_draft_parser.add_argument(
        "draft_id", type=str, help="Draft identifier (UUID)."
    )
    send_draft_parser.add_argument(
        "--fingerprint",
        default=None,
        metavar="SHA256",
        help=(
            "The fingerprint draft-reply printed for this draft. Pass it only after "
            "the user reviewed the draft and said to send; the send is refused if "
            "the draft changed since. Without it, a real terminal is required."
        ),
    )
    add_database_argument(send_draft_parser)
    send_draft_parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help=_SMTP_ENV_FILE_HELP,
    )
    send_draft_parser.set_defaults(handler=_handle_send_draft)

    send_batch_parser = subparsers.add_parser(
        "send-batch",
        help="Send multiple saved drafts under a single authorization.",
    )
    send_batch_parser.add_argument(
        "draft_id",
        type=str,
        nargs="+",
        metavar="DRAFT_ID[=SHA256]",
        help=(
            "Draft identifier (UUID). Repeat to send multiple drafts as one batch. "
            "Give every draft as <draft_id>=<fingerprint> (from draft-reply) after "
            "the user approved the batch, or none of them to confirm in a real "
            "terminal. A draft whose fingerprint no longer matches is not sent."
        ),
    )
    add_database_argument(send_batch_parser)
    send_batch_parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help=_SMTP_ENV_FILE_HELP,
    )
    send_batch_parser.set_defaults(handler=_handle_send_batch)

    list_drafts_parser = subparsers.add_parser(
        "list-drafts",
        help="List pending (unsent) draft emails.",
    )
    list_drafts_parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help="SQLite database path (used to locate the outbound/drafts/ directory).",
    )
    list_drafts_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the draft list as JSON. Drafts stuck at 'sending' carry "
        "status, marker_path and next_step.",
    )
    list_drafts_parser.set_defaults(handler=_handle_list_drafts)


def _print_draft_summary(result: DraftReplyResult | DraftNewResult) -> int:
    # This stdout is what the user reviews before a fingerprint send, so
    # data-influenced text must not carry terminal control sequences.
    safe = _sanitize_for_terminal
    print(f"draft_id: {result.draft_id}")
    print(f"From: {safe(result.from_address)}")
    print(f"Subject: {safe(result.subject)}")
    print(f"To: {safe(result.to)}")
    print(f"Cc: {safe(result.cc)}")
    print(f"Bcc: {safe(result.bcc)}")
    print(f"Message-ID: {result.message_id}")
    if result.attachments:
        print(f"Attachments: {len(result.attachments)}")
        for name, size in result.attachments:
            print(f"  - {safe(name)} ({size} bytes)")
    else:
        print("Attachments: none")
    print(f"fingerprint: {result.fingerprint}")
    if result.quote_source == "original":
        print("Quote: original message (cleaned)")
    elif result.quote_source is not None:
        print(f"Quote: stored text ({safe(result.quote_note or '')})")
        if result.quote_notice:
            print(f"Quote notice: {safe(result.quote_notice)}")
    if result.recipient_checks:
        print("Recipient check:")
        for item in result.recipient_checks:
            print(f"  - {safe(item.address)}: {item.mark}")
    return 0


def _load_draft_sender(args: argparse.Namespace) -> tuple[str, dict[str, str]] | int:
    """Return (own_address, env) for a new draft, or an exit code on refusal."""
    resolved_env_file = resolve_smtp_env_file(args.env_file)
    try:
        env = load_env_file(resolved_env_file)
        return load_smtp_config(env).user, env
    except FileNotFoundError:
        # #199: a missing file must not fall back to a sender the user never chose.
        print(_missing_smtp_env_file_error(resolved_env_file), file=sys.stderr)
        return 2
    except (OSError, ValueError):
        # Unreadable or incomplete settings; anything else is a bug and
        # must not be relabelled as "set SMTP_USER". Fonts, like the MCP
        # path, apply only from settings that load (#13).
        try:
            return own_address_without_smtp_settings(args.database), {}
        except DraftReplyError as refusal:
            print(refusal, file=sys.stderr)
            return 2


def _handle_draft_reply(args: argparse.Namespace) -> int:
    sender = _load_draft_sender(args)
    if isinstance(sender, int):
        return sender
    own_address, env = sender

    def warn_archive_anchor() -> None:
        print(
            "WARNING: allowing an archive-scraped reply anchor whose recipients may "
            "be incomplete; --allow-archive-anchor asserts that the caller manually "
            "verified the final envelope.",
            file=sys.stderr,
        )

    try:
        result = assemble_draft_reply(
            database_path=args.database,
            message_id=args.message_id,
            own_address=own_address,
            body_from=args.body_from,
            to=args.to,
            cc=args.cc,
            bcc=args.bcc,
            exclude=args.exclude,
            replace_recipients=args.replace_recipients,
            attachments=args.attach,
            allow_archive_anchor=args.allow_archive_anchor,
            on_archive_anchor=warn_archive_anchor,
            subject=args.subject,
            font_style=reply_font_style(env),
            fetch_original=imap_original_fetcher(env),
        )
    except DraftReplyError as exc:
        print(exc, file=sys.stderr)
        return 2

    return _print_draft_summary(result)


def _handle_draft_new(args: argparse.Namespace) -> int:
    sender = _load_draft_sender(args)
    if isinstance(sender, int):
        return sender
    own_address, env = sender

    try:
        result = assemble_draft_new(
            database_path=args.database,
            own_address=own_address,
            to=args.to,
            subject=args.subject,
            body_from=args.body_from,
            cc=args.cc,
            bcc=args.bcc,
            attachments=args.attach,
            font_style=reply_font_style(env),
        )
    except (DraftError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2

    return _print_draft_summary(result)


def _handle_list_drafts(args: argparse.Namespace) -> int:
    drafts = list_drafts(args.database)
    if args.json:
        print(json.dumps(drafts, ensure_ascii=False, indent=2))
        return 0
    if not drafts:
        print("No pending drafts.")
        return 0
    for draft in drafts:
        line = (
            f"draft_id: {draft['draft_id']}  "
            f"subject: {draft['subject']}  "
            f"to: {draft['recipients']}  "
            f"created: {draft['created_at']}"
        )
        if "status" in draft:
            line += f"  status: {draft['status']}"
        print(line)
        if "next_step" in draft:
            print(
                "  A send was started and has not completed (it may still be "
                "running, or it failed); this mail may or may not have been "
                f"sent. {draft['next_step']}"
            )
    return 0


def _load_smtp_env(
    env_file: Path | None,
) -> tuple[SmtpConfig, dict[str, str]] | int:
    """Resolve and parse the SMTP env file once for SMTP config and the APPEND.

    ``send-draft`` / ``send-batch`` need the same env file for two things:
    the SMTP submission config, and the best-effort IMAP APPEND-to-Sent
    (design Decision 3, add-mutf7-folder-codec). Parsing it once and reusing
    the mapping for both avoids a redundant second file read. On failure the
    error is printed and the exit code (2) is returned instead.
    """
    resolved_env_file = resolve_smtp_env_file(env_file)
    try:
        env = load_env_file(resolved_env_file)
        smtp_config = load_smtp_config(env)
    except FileNotFoundError:
        print(_missing_smtp_env_file_error(resolved_env_file), file=sys.stderr)
        return 2
    except Exception:
        print("Could not load SMTP config; check --env-file", file=sys.stderr)
        return 2
    return smtp_config, env


def _format_partial_refusal(result: Mapping[str, Any]) -> str:
    refused = "; ".join(
        f"{item['address']} ({item['code']} {item['reason']})"
        for item in result["refused"]
    )
    return f"{result['warning']}\n  Refused: {refused}"


def _handle_send_draft(args: argparse.Namespace) -> int:
    loaded = _load_smtp_env(args.env_file)
    if isinstance(loaded, int):
        return loaded
    smtp_config, env = loaded

    try:
        result = send_draft(
            draft_id=args.draft_id,
            database_path=args.database,
            smtp_config=smtp_config,
            env=env,
            fingerprint=args.fingerprint,
        )
        if result.get("record_warning"):
            print(
                f"Record warning: draft_id={result['draft_id']} "
                f"message_id={result['message_id']}: {result['record_warning']}",
                file=sys.stderr,
            )
        if result.get("refused"):
            print(f"Partially sent: message_id={result['message_id']}")
            print(_format_partial_refusal(result), file=sys.stderr)
            return 3
        print(f"Sent: message_id={result['message_id']}")
        return 0
    except SendRefused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"Draft not found: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 2


def _handle_send_batch(args: argparse.Namespace) -> int:
    loaded = _load_smtp_env(args.env_file)
    if isinstance(loaded, int):
        return loaded
    smtp_config, env = loaded

    pairs = [item.partition("=") for item in args.draft_id]
    paired = [sep == "=" for _draft_id, sep, _sha in pairs]
    if any(paired) and not all(paired):
        print(
            "send-batch: give every draft as <draft_id>=<fingerprint>, or none of "
            "them (then a terminal confirmation is required)",
            file=sys.stderr,
        )
        return 2

    try:
        results = send_batch(
            draft_ids=[draft_id for draft_id, _sep, _sha in pairs],
            database_path=args.database,
            smtp_config=smtp_config,
            env=env,
            fingerprints=(
                {draft_id: sha for draft_id, _sep, sha in pairs}
                if all(paired)
                else None
            ),
        )
    except SendRefused as exc:
        # Whole-batch abort (duplicate ids / non-TTY / empty token): only the
        # refusal is printed -- there is no per-draft outcome to report.
        print(str(exc), file=sys.stderr)
        return 1

    any_failed = False
    for result in results:
        draft_id = result["draft_id"]
        outcome = result["outcome"]
        if result.get("record_warning"):
            print(
                f"Record warning: draft_id={draft_id} "
                f"message_id={result['message_id']}: {result['record_warning']}",
                file=sys.stderr,
            )
        message_id_suffix = (
            f" message_id={message_id}"
            if (message_id := result.get("message_id"))
            else ""
        )
        if outcome == "sent":
            print(f"Sent: draft_id={draft_id} message_id={result.get('message_id')}")
        elif outcome == "partial":
            any_failed = True
            print(
                f"Partial: draft_id={draft_id}{message_id_suffix}\n"
                f"{_format_partial_refusal(result)}",
                file=sys.stderr,
            )
        elif outcome == "skipped":
            print(
                f"Skipped: draft_id={draft_id} ({result.get('reason', '')})"
                f"{message_id_suffix}"
            )
        else:
            any_failed = True
            print(
                f"Failed: draft_id={draft_id} ({result.get('reason', '')})"
                f"{message_id_suffix}",
                file=sys.stderr,
            )
    return 1 if any_failed else 0


_HTML_BLOCK_TAGS = {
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
_HTML_SKIPPED_TAGS = {"style", "script", "head", "title"}


class _HtmlText(HTMLParser):
    """Render HTML as text; a merged cell appears once, unlike parser.py tables."""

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
        if tag in _HTML_SKIPPED_TAGS:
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
        elif tag in {"td", "th"} or tag in _HTML_BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _HTML_SKIPPED_TAGS:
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
        elif tag in _HTML_BLOCK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.current.append(data)

    def text(self) -> str:
        self._flush()
        return "\n".join(self.lines)


def _escape_review_text(value: object, *, keep_lines: bool = False) -> str:
    """Escape mail-supplied controls for terminal display."""
    text = str(value)
    if not keep_lines:
        return _sanitize_for_terminal(text)
    text = text.replace("\r\n", "\n")
    return "".join(
        part if part in ("\n", "\t") else _sanitize_for_terminal(part)
        for part in re.split(r"([\n\t])", text)
    )


class _UnreadableDraft(ValueError):
    """A draft whose headers, parts or bodies cannot be parsed or decoded."""


def _read_draft(raw: bytes) -> tuple[list[str], str | None]:
    """Parse a draft into its review lines up to the plain part, and the HTML."""
    msg = message_from_bytes(raw, policy=policy.default)
    if not isinstance(msg, EmailMessage):
        raise _UnreadableDraft("the file did not parse as an email message")
    out: list[str] = []
    for name in ("From", "To", "Cc", "Bcc", "Subject"):
        header = msg.get(name, "")
        out.append(f"{name}: {_escape_review_text(header)}")
        if name != "Subject" and getattr(header, "defects", ()):
            raw_value = next(
                value
                for key, value in msg.raw_items()
                if key.casefold() == name.lower()
            )
            out.append(f"{name} raw: {_escape_review_text(raw_value)}")

    if msg.get("In-Reply-To") is not None:
        out.append(f"In-Reply-To: {_escape_review_text(msg['In-Reply-To'])}")

    attachments: list[str] = []
    inline: list[str] = []
    for part in msg.walk():
        is_body_text = part.get_content_maintype() == "text" and not part.get_filename()
        if part.is_multipart() or is_body_text:
            continue
        size = len(part.get_payload(decode=True) or b"")
        name = part.get_filename() or part.get("Content-ID", "") or "(no name)"
        if part.get("Content-ID") and part.get_content_disposition() != "attachment":
            inline.append(f"  - {_escape_review_text(name)} ({size} bytes)")
        else:
            attachments.append(f"  - {_escape_review_text(name)} ({size} bytes)")
    out.append(f"Attachments: {len(attachments) or 'none'}")
    out.extend(attachments)
    out.append(f"Inline images: {len(inline) or 'none'}")
    out.extend(inline)

    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    out.append("")
    out.append("===== plain-text part =====")
    out.append(
        _escape_review_text(plain.get_content().rstrip(), keep_lines=True)
        if plain is not None
        else "(none)"
    )
    return out, None if html is None else html.get_content()


def _review_draft(raw: bytes) -> str:
    """Render a saved draft for review."""
    # The email package raises these lazily, on whichever header or part is
    # read first (IndexError is a LookupError, UnicodeError a ValueError). The
    # HTML rendering below stays outside so a bug there is not blamed on the
    # draft.
    try:
        out, html = _read_draft(raw)
    except (LookupError, ValueError) as exc:
        raise _UnreadableDraft(str(exc)) from exc
    out.append("")
    out.append("===== HTML part, as text (what the recipient sees) =====")
    if html is None:
        out.append("(none)")
    else:
        parser = _HtmlText()
        parser.feed(html)
        out.append(_escape_review_text(parser.text(), keep_lines=True) or "(empty)")
        remote = [
            src for src in parser.images if src.startswith(("http://", "https://"))
        ]
        if remote:
            out.append("")
            out.append("Remote images (load when the recipient opens the mail):")
            out.extend(f"  - {_escape_review_text(src)}" for src in remote)
    out.append("")
    out.append(f"fingerprint: {draft_fingerprint(raw)}")
    return "\n".join(out)


def _handle_show_draft(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"[0-9A-Za-z-]+", args.draft_id):
        safe_id = _sanitize_for_terminal(repr(args.draft_id))
        print(
            f"show-draft: not a draft id: {safe_id}",
            file=sys.stderr,
        )
        return 2
    path = _draft_dir(args.database) / f"{args.draft_id}.eml"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        print(f"show-draft: cannot read draft in {path.parent}: {exc}", file=sys.stderr)
        return 2
    try:
        text = _review_draft(raw)
    except _UnreadableDraft as exc:
        print(f"show-draft: {path} cannot be read as a draft: {exc}", file=sys.stderr)
        return 2
    print(f"draft: {path}")
    print(text)
    return 0
