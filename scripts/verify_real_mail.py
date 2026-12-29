"""Drive the working tree's bes and bes-mcp with recent real mail and compare the
answers with the Python standard library's own reading of the same files.

    uv run python -X utf8 scripts/verify_real_mail.py

Prints check names and counts only, never mail content. Exit 0: every check held.
1: at least one did not. 2: it could not run, which proves nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WORK = REPO / ".project-runtime" / "verify-mailattic"
TAIPEI = timezone(timedelta(hours=8))
SELF = "verify@example.invalid"
NOBODY = "nobody@example.invalid"


class CannotRun(Exception):
    pass


@dataclass
class Mail:
    """One message as the standard library reads it."""

    message_id: str
    epoch: int | None
    sender: str
    to: set[str]
    cc: set[str]
    subject: str | None  # None: the header does not decode cleanly, so no verdict
    parent: str
    files: set[str] = field(default_factory=set)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _subject(message: Message) -> str | None:
    raw = message.get("Subject", "")
    try:
        text = str(make_header(decode_header(raw)))
    except Exception:
        return None
    if "\ufffd" in text or any(0xDC80 <= ord(c) <= 0xDCFF for c in text):
        return None
    return _clean(text)


def _addresses(message: Message, *names: str) -> set[str]:
    """Lower-case addresses, or nothing when any of them cannot be read."""
    # Unfold first: getaddresses gives up on a quoted name folded in the middle.
    values = [
        re.sub(r"\r?\n", "", str(v))
        for name in names
        for v in message.get_all(name, [])
    ]
    found = {address.lower() for _, address in getaddresses(values)}
    return found if all("@" in address for address in found) else set()


def read_mail(path: Path) -> Mail | None:
    message = message_from_bytes(path.read_bytes(), policy=policy.compat32)
    message_id = str(message.get("Message-ID", "")).strip()
    if not re.fullmatch(r"<[^<>\s]+>", message_id):
        return None
    try:
        sent = parsedate_to_datetime(str(message.get("Date", "")))
        sent = sent if sent.tzinfo else sent.replace(tzinfo=TAIPEI)
        epoch = int(sent.timestamp())
    except ValueError:
        epoch = None
    mail = Mail(
        message_id=message_id,
        epoch=epoch,
        sender=next(iter(_addresses(message, "From")), ""),
        to=_addresses(message, "To"),
        cc=_addresses(message, "Cc"),
        subject=_subject(message),
        parent=str(message.get("In-Reply-To", "")).strip(),
    )
    for part in _own_parts(message):
        if part.get_content_disposition() == "attachment" and part.get_filename():
            payload = part.get_payload(decode=True) or b""
            if payload:
                mail.files.add(hashlib.sha256(payload).hexdigest())
    return mail


def _own_parts(message: Message) -> list[Message]:
    """Leaf parts, without those of a mail attached to this one: bes keeps it whole."""
    if message.get_content_maintype() == "message":
        return []
    if not message.is_multipart():
        return [message]
    return [leaf for part in message.get_payload() for leaf in _own_parts(part)]


class Run:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.database = folder / "scratch.db"
        self.settings = folder / "fake-mail-settings.txt"
        self.results: dict[str, dict[str, object]] = {}
        config = folder / "config.toml"
        config.write_text(
            f"database = '{self.database}'\nsmtp_env_file = '{self.settings}'\n",
            encoding="utf-8",
        )
        # Port 9 refuses at once: nothing here can reach a mail server.
        pairs = {"HOST": "127.0.0.1", "PORT": "9", "USER": SELF, "PASSWORD": "fake"}
        self.settings.write_text(
            "".join(
                f"{p}_{k}={v}\n" for p in ("SMTP", "IMAP") for k, v in pairs.items()
            ),
            encoding="utf-8",
        )
        # Nothing inherited may name the production store or a real settings file.
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith("MAILATTIC_")
        }
        self.env |= {"MAILATTIC_CONFIG": str(config), "PYTHONIOENCODING": "utf-8"}

    def bes(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "mailattic", *args],
            env=self.env,
            cwd=self.folder,
            capture_output=True,
            text=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=300,
        )

    def rows(self, *args: str) -> list[dict]:
        done = self.bes(*args)
        if done.returncode:
            raise AssertionError(f"exit {done.returncode}")
        return json.loads(done.stdout)

    def check(self, name: str, compared: int, wrong: int) -> None:
        """A check that compared nothing has not passed."""
        ok = compared > 0 and wrong == 0
        self.results[name] = {"ok": ok, "compared": compared, "wrong": wrong}
        print(f"{'ok  ' if ok else 'FAIL'} {name}: compared {compared}, wrong {wrong}")


def sample(source: Path, target: Path, count: int) -> list[Path]:
    """Copy the newest files: sync adds and removes files in the source meanwhile."""
    files = [
        p for p in source.rglob("*") if p.is_file() and p.parent.name in ("cur", "new")
    ]
    copied = []
    for path in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[:count]:
        place = target / path.relative_to(source)
        place.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(path, place)
        except FileNotFoundError:
            continue
        copied.append(place)
    return copied


def check_import(run: Run, account: Path, files: list[Path]) -> dict[str, list[Mail]]:
    """Import the sample. Returns every copy of each mail: a mail can sit in two
    folders with small differences, and bes stores the one it meets first."""
    summary = run.rows(
        "import", "--maildir", str(account), "--account-email", SELF, "--json"
    )
    seen = summary["imported_messages"] + summary["duplicate_messages"]
    run.check("import accounts for every file", len(files), abs(len(files) - seen))
    run.check("import has no failures", len(files), summary["failure_count"])
    truth: dict[str, list[Mail]] = {}
    for path in files:
        mail = read_mail(path)
        if mail:
            truth.setdefault(mail.message_id, []).append(mail)
    return truth


def check_fields(run: Run, truth: dict[str, list[Mail]]) -> dict[str, dict]:
    stored = run.rows("search", "--json", "--full-body", "--limit", "100000")
    by_id = {str(row["message_id"]): row for row in stored}
    run.check("every message is stored", len(truth), len(truth.keys() - by_id.keys()))
    pairs = [(copies, by_id[i]) for i, copies in truth.items() if i in by_id]

    def compare(
        name: str, known: Callable[[Mail], object], same: Callable[[Mail, dict], bool]
    ) -> None:
        # No verdict where the standard library itself cannot read a copy.
        rows = [(copies, row) for copies, row in pairs if all(map(known, copies))]
        wrong = [1 for copies, row in rows if not any(same(m, row) for m in copies)]
        run.check(name, len(rows), len(wrong))

    def listed(row: dict, name: str) -> set[str]:
        return {(x["email"] or "").lower() for x in row[name]}

    compare("sent time", lambda m: m.epoch, lambda m, r: r["sent_at_epoch"] == m.epoch)
    compare(
        "sender",
        lambda m: m.sender,
        lambda m, r: (r["sender_email"] or "").lower() == m.sender,
    )
    compare(
        "subject",
        lambda m: m.subject,
        lambda m, r: _clean(r["subject"] or "") == m.subject,
    )
    compare("To", lambda m: m.to, lambda m, r: listed(r, "to") == m.to)
    compare("Cc", lambda m: m.cc, lambda m, r: listed(r, "cc") == m.cc)
    compare(
        "attachment bytes",
        lambda m: m.files,
        lambda m, r: m.files <= {a["content_hash"] for a in r["attachments"]},
    )
    return by_id


def check_queries(run: Run, truth: dict[str, Mail], by_id: dict[str, dict]) -> None:
    def ids(*args: str) -> set[str]:
        rows = run.rows("search", "--json", "--limit", "100000", *args)
        return {str(row["message_id"]) for row in rows}

    days = Counter(
        datetime.fromtimestamp(m.epoch, TAIPEI).date().isoformat()
        for m in truth.values()
        if m.epoch
    )
    day = days.most_common(1)[0][0]
    expected = {
        i
        for i, m in truth.items()
        if m.epoch and datetime.fromtimestamp(m.epoch, TAIPEI).date().isoformat() == day
    }
    found = ids("--from-date", day, "--to-date", day) & truth.keys()
    run.check("search by day", len(expected), len(expected ^ found))

    sender = Counter(m.sender for m in truth.values() if m.sender).most_common(1)[0][0]
    expected = {i for i, m in truth.items() if m.sender == sender}
    found = ids("--sender", sender) & truth.keys()
    run.check("search by sender", len(expected), len(expected ^ found))

    codes = Counter(
        code
        for m in truth.values()
        for code in set(
            re.findall(r"(?<![\w-])[A-Za-z]{2,}\d{4,}(?![\w-])", m.subject or "")
        )
    )
    wanted = [code for code, _ in codes.most_common(3)]
    missing = total = 0
    for code in wanted:
        pattern = re.compile(rf"(?<![\w-]){code}(?![\w-])")
        expected = {i for i, m in truth.items() if pattern.search(m.subject or "")}
        total += len(expected)
        missing += len(expected - ids("--keyword", f'"{code}"'))
    run.check("search by keyword", total, missing)

    none = run.bes("search", "--json", "--keyword", "qzxvnotinanymail")
    good = (
        none.returncode == 0
        and json.loads(none.stdout) == []
        and "last successful sync:" in none.stderr
    )
    run.check("no hits says how fresh the archive is", 1, 0 if good else 1)

    replies = [
        m for m in truth.values() if m.parent in truth and m.parent != m.message_id
    ][:3]
    wrong = 0
    for mail in replies:
        thread = {
            str(r["message_id"])
            for r in run.rows("thread", mail.message_id, "--format", "json")
        }
        wrong += not {mail.message_id, mail.parent} <= thread
    run.check("thread holds a reply and its parent", len(replies), wrong)

    out = run.folder / "exported"
    out.mkdir()
    mail = next((m for i, m in truth.items() if m.files and i in by_id), None)
    if mail:
        row = str(by_id[mail.message_id]["id"])
        done = run.bes("attachments", "--message", row, "--copy-to", str(out), "--json")
        landed = {
            hashlib.sha256(p.read_bytes()).hexdigest()
            for p in out.rglob("*")
            if p.is_file()
        }
        lost = len(mail.files - landed)
        run.check(
            "exported attachment bytes", len(mail.files), lost + (done.returncode != 0)
        )
    else:
        run.check("exported attachment bytes", 0, 0)


def check_drafts(run: Run, truth: dict[str, Mail]) -> None:
    text = "驗證用草稿，不會寄出。"
    body = run.folder / "body.txt"
    body.write_text(text + "\n", encoding="utf-8")
    attached = run.folder / "附件.bin"
    attached.write_bytes(bytes(range(256)))
    anchor = next(m for m in truth.values() if m.sender and m.subject)
    outbound = run.folder / "outbound"
    commands = {
        "draft-new": ("draft-new", "--to", NOBODY, "--subject", "驗證 draft"),
        "draft-reply": (
            "draft-reply",
            anchor.message_id,
            "--replace-recipients",
            "--to",
            NOBODY,
        ),
    }
    for name, command in commands.items():
        made = run.bes(*command, "--body-from", str(body), "--attach", str(attached))
        shown = dict(re.findall(r"^(draft_id|fingerprint): (\S+)$", made.stdout, re.M))
        path = outbound / "drafts" / f"{shown.get('draft_id')}.eml"
        if made.returncode or not path.is_file():
            run.check(f"{name} says what it wrote", 1, 1)
            continue
        raw = path.read_bytes()
        eml = message_from_bytes(raw, policy=policy.default)
        plain = eml.get_body(("plain",))
        facts = [
            hashlib.sha256(raw).hexdigest() == shown["fingerprint"],
            _addresses(eml, "To", "Cc") == {NOBODY},
            plain is not None and text in plain.get_content(),
            bytes(range(256))
            in [p.get_payload(decode=True) for p in eml.iter_attachments()],
            name == "draft-new" or eml["In-Reply-To"] == anchor.message_id,
        ]
        run.check(f"{name} says what it wrote", len(facts), facts.count(False))
        # Another error also exits non-zero, so the reason has to be the right one.
        refusals = [
            (("send-draft", shown["draft_id"]), "authorization required"),
            (
                ("send-draft", shown["draft_id"], "--fingerprint", "0" * 64),
                "fingerprint mismatch",
            ),
        ]
        wrong = 0
        for command, reason in refusals:
            answer = run.bes(*command)
            wrong += answer.returncode != 1 or reason not in answer.stderr
        markers = (
            list((outbound / "markers").glob("*"))
            if (outbound / "markers").is_dir()
            else []
        )
        run.check(f"{name}: unreviewed send is refused", 2, wrong + len(markers))


async def _mcp_answers(run: Run, sender: str) -> tuple[set[str], set[int]]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from mailattic.mcp_server import main; main()"],
        env=run.env,
        cwd=str(run.folder),
    )
    with (run.folder / "mcp-stderr.txt").open("w", encoding="utf-8") as errors:
        async with (
            stdio_client(server, errlog=errors) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            answer = await session.call_tool(
                "mail_search", {"sender": sender, "limit": 5}
            )
            rows = [
                json.loads(part.text) for part in answer.content if part.type == "text"
            ]
    return tools, {row["id"] for row in rows if isinstance(row, dict) and "id" in row}


def check_mcp(run: Run, truth: dict[str, Mail]) -> None:
    sender = Counter(m.sender for m in truth.values() if m.sender).most_common(1)[0][0]
    newest = run.rows("search", "--json", "--sender", sender, "--limit", "5")
    expected = {row["id"] for row in newest}
    tools, answered = asyncio.run(_mcp_answers(run, sender))
    needed = {
        "mail_search",
        "mail_show",
        "mail_thread",
        "mail_attachments",
        "mail_send",
    }
    run.check("MCP offers its tools", len(needed), len(needed - tools))
    run.check(
        "MCP search answers as the CLI does", len(expected), len(expected ^ answered)
    )


def maildir_account() -> Path:
    override = os.environ.get("MAILATTIC_CONFIG", "").strip()
    config = (
        Path(override)
        if override
        else Path(os.environ.get("APPDATA", "")) / "mailattic" / "config.toml"
    )
    try:
        root = Path(tomllib.loads(config.read_text(encoding="utf-8"))["maildir_root"])
        accounts = [p for p in root.iterdir() if p.is_dir()]
    except (OSError, KeyError, tomllib.TOMLDecodeError) as error:
        raise CannotRun(f"no maildir_root to read ({type(error).__name__})") from None
    if not accounts:
        raise CannotRun("maildir_root holds no account folder")
    return accounts[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--messages", type=int, default=300, help="newest files to use")
    parser.add_argument(
        "--maildir", type=Path, help="account folder; default: maildir_root"
    )
    parser.add_argument(
        "--keep", action="store_true", help="keep the scratch mail to debug"
    )
    args = parser.parse_args()
    started = time.monotonic()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = WORK / f"run-{stamp}-{os.getpid()}"
    folder.mkdir(parents=True)
    status = 2
    run = None
    try:
        account = folder / "maildir"
        files = sample(args.maildir or maildir_account(), account, args.messages)
        if not files:
            raise CannotRun("the maildir holds no mail")
        run = Run(folder)
        copies = check_import(run, account, files)
        by_id = check_fields(run, copies)
        # Queries need one reading per mail, so leave out mails whose copies differ.
        truth = {i: c[0] for i, c in copies.items() if all(m == c[0] for m in c)}
        check_queries(run, truth, by_id)
        check_drafts(run, truth)
        check_mcp(run, truth)
        status = 0 if all(r["ok"] for r in run.results.values()) else 1
    except CannotRun as error:
        print(f"cannot run: {error}", file=sys.stderr)
    except Exception as error:
        # The message can quote mail; the type and place cannot.
        trace, line = error.__traceback__, 0
        while trace:
            if trace.tb_frame.f_code.co_filename == __file__:
                line = trace.tb_lineno
            trace = trace.tb_next
        print(f"FAIL stopped at line {line}: {type(error).__name__}", file=sys.stderr)
        status = 1
    finally:
        if run:
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True
            ).stdout.strip()
            summary = {"commit": commit, "exit": status, "checks": run.results}
            place = WORK / f"summary-{stamp}-{os.getpid()}.json"
            place.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
            print(f"evidence: {place.relative_to(REPO).as_posix()}")
        if args.keep:
            print("kept the scratch mail: delete the run folder when done")
        else:
            shutil.rmtree(folder)
    print(f"exit {status} after {time.monotonic() - started:.0f} s")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
