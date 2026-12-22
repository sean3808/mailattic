"""#189: release one bulk-guarded folder; say what --full-resync costs first."""

from __future__ import annotations

import imaplib
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.imap_native import ImapFolder, sync_native
from mailattic.imap_state import ImapSyncState
from mailattic.storage import connect_database, initialize_database

ENV = {"IMAP_ACCOUNT_NAME": "audit", "IMAP_USER": "audit@example.com"}


class _Client:
    """Folders keyed by wire name; each holds UIDs 1..n."""

    def __init__(self, sizes: dict[str, int], display: dict[str, str] | None = None):
        self.sizes = sizes
        self.display = display or {}
        self.selected = ""
        self.skipped_listings: list[str] = []

    def list_folders(self):
        return [ImapFolder(self.display.get(w, w), w, "/") for w in self.sizes]

    def get_uidvalidity(self, folder):
        return 1

    def select_folder(self, folder):
        self.selected = folder

    def search_uids_after(self, watermark):
        return list(range((watermark or 0) + 1, self.sizes[self.selected] + 1))

    def fetch_rfc822(self, uid):
        key = f"{self.selected}-{uid}".replace("&", "amp")
        return (
            "From: source@example.com\r\nTo: audit@example.com\r\n"
            f"Subject: {key}\r\nMessage-ID: <{key}@example.com>\r\n"
            "Date: Fri, 2 Oct 2026 12:00:00 +0800\r\n"
            f"\r\nBody {key}\r\n"
        ).encode()

    def close(self):
        pass


def _paths(root: Path) -> dict[str, Path]:
    return {
        "database_path": root / "data.db",
        "maildir_root": root / "maildir",
        "state_path": root / "maildir" / "audit" / ".imap_watermarks.json",
        "log_dir": root / "logs",
    }


def _sync(root: Path, client: _Client, **kw):
    return sync_native(env=ENV, client_factory=lambda _: client, **_paths(root), **kw)


def _db_progress(root: Path) -> dict[str, int]:
    with connect_database(root / "data.db", read_only=True) as conn:
        rows = conn.execute("SELECT folder, last_uid FROM imap_sync_progress")
        return dict(rows)


def _mirror(root: Path) -> dict[str, int]:
    state = ImapSyncState(_paths(root)["state_path"])
    return {folder: uid for folder, _, _, uid in state.entries()}


def _message_count(root: Path) -> int:
    with connect_database(root / "data.db", read_only=True) as conn:
        return conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]


def _cli_args(root: Path, *extra: str) -> list[str]:
    env_file = root / "env"
    env_file.write_text(
        "IMAP_HOST=h\nIMAP_PORT=993\nIMAP_USER=audit@example.com\n"
        "IMAP_PASSWORD=x\nIMAP_ACCOUNT_NAME=audit\n",
        encoding="utf-8",
    )
    return [
        "sync-imap",
        "--database",
        str(root / "data.db"),
        "--env-file",
        str(env_file),
        "--maildir-root",
        str(root / "maildir"),
        "--log-dir",
        str(root / "logs"),
        *extra,
    ]


def _use_client(monkeypatch, client: _Client) -> None:
    for module in ("imap_native", "imap_sync"):
        monkeypatch.setattr(f"mailattic.{module}.NativeImapClient", lambda _env: client)


@pytest.fixture(autouse=True)
def _database(tmp_path: Path) -> None:
    initialize_database(tmp_path / "data.db")


def test_release_applies_to_the_named_folder_only(tmp_path: Path) -> None:
    client = _Client({"Alpha": 3, "Beta": 3})

    result = _sync(tmp_path, client, bulk_threshold=2, release_folder="Alpha")

    assert result.exit_code == 1
    assert result.failure_count == 1
    assert result.failure_stage == "bulk_guard"
    assert result.pulled_messages == 3
    assert _db_progress(tmp_path) == {"Alpha": 3}
    assert _mirror(tmp_path) == {"Alpha": 3}


def test_release_matches_a_display_name(tmp_path: Path) -> None:
    client = _Client({"&ZeVnLIqe-": 3}, {"&ZeVnLIqe-": "日本語"})

    result = _sync(tmp_path, client, bulk_threshold=2, release_folder="日本語")

    assert result.exit_code == 0
    assert result.pulled_messages == 3


def test_release_exact_wire_name_wins_over_display_name(tmp_path: Path) -> None:
    client = _Client({"&-AB": 3, "&AB": 3}, {"&-AB": "&AB"})

    result = _sync(tmp_path, client, bulk_threshold=2, release_folder="&AB")

    assert result.exit_code == 1
    assert _db_progress(tmp_path) == {"&AB": 3}


def test_ambiguous_release_name_releases_neither(tmp_path: Path) -> None:
    client = _Client({"one": 3, "two": 3}, {"one": "Same", "two": "Same"})

    with pytest.raises(RuntimeError, match="ambiguously"):
        _sync(tmp_path, client, bulk_threshold=2, release_folder="Same")

    assert _message_count(tmp_path) == 0


def test_cli_release_fetches_folder_and_leaves_other_progress(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    assert _sync(tmp_path, _Client({"INBOX": 2, "Sent": 1})).exit_code == 0
    mirror_before, db_before = _mirror(tmp_path), _db_progress(tmp_path)
    _use_client(monkeypatch, _Client({"INBOX": 4, "Sent": 2, "New": 501}))

    exit_code = main(_cli_args(tmp_path, "--folder", "New", "--allow-bulk-fetch"))

    assert exit_code == 0, capsys.readouterr()
    assert _mirror(tmp_path) == mirror_before | {"New": 501}
    assert _db_progress(tmp_path) == db_before | {"New": 501}


def test_refusal_names_folder_count_and_release_command(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _use_client(monkeypatch, _Client({"New Box": 501}))

    assert main(_cli_args(tmp_path)) == 1

    log = next((tmp_path / "logs").glob("mbsync-*.log")).read_text(encoding="utf-8")
    for text in (capsys.readouterr().out, log):
        assert "New Box" in text
        assert "501" in text
        assert 'bes sync-imap --folder "New Box" --allow-bulk-fetch' in text
        assert "--full-resync" not in text
    assert "bulk_guard" in log


def test_every_blocked_folder_is_named_in_output_and_log(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _use_client(monkeypatch, _Client({"First": 501, "Second": 502}))

    assert main(_cli_args(tmp_path)) == 1

    log = next((tmp_path / "logs").glob("mbsync-*.log")).read_text(encoding="utf-8")
    for text in (capsys.readouterr().out, log):
        for folder, count in (("First", 501), ("Second", 502)):
            assert f"'{folder}': {count} UIDs" in text
            assert f'--folder "{folder}" --allow-bulk-fetch' in text


class _BrokenFirstFolder(_Client):
    def select_folder(self, folder):
        if folder == "Broken":
            raise RuntimeError("SELECT rejected")
        super().select_folder(folder)


def test_blocked_folders_are_named_after_an_earlier_other_failure(
    tmp_path: Path,
) -> None:
    client = _BrokenFirstFolder({"Broken": 1, "First": 3, "Second": 4})

    result = _sync(tmp_path, client, bulk_threshold=2)

    assert result.exit_code == 1
    assert result.failure_stage == "sync"
    message = result.failure_message or ""
    assert "SELECT rejected" in message
    assert '--folder "First" --allow-bulk-fetch' in message
    assert '--folder "Second" --allow-bulk-fetch' in message
    assert "\n" not in message


def test_folder_without_the_flag_stays_blocked(tmp_path: Path, monkeypatch) -> None:
    _use_client(monkeypatch, _Client({"New": 501}))

    assert main(_cli_args(tmp_path, "--folder", "New")) == 1

    assert _message_count(tmp_path) == 0
    assert _db_progress(tmp_path) == {}


def test_dry_run_warning_points_to_release_command(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _use_client(monkeypatch, _Client({"New Box": 501}))

    assert main(_cli_args(tmp_path, "--dry-run")) == 0

    out = capsys.readouterr().out
    assert "501" in out
    assert 'bes sync-imap --folder "New Box" --allow-bulk-fetch' in out
    assert "--full-resync" not in out


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        (["--allow-bulk-fetch"], "requires --folder"),
        (["--allow-bulk-fetch", "--folder", "A", "--full-resync"], "--full-resync"),
        (["--allow-bulk-fetch", "--folder", "A", "--pre-task"], "--pre-task"),
    ],
)
def test_release_usage_errors_touch_nothing(
    tmp_path: Path, monkeypatch, capsys, flags: list[str], reason: str
) -> None:
    def _forbidden(*args, **kwargs):
        raise AssertionError("must not be reached")

    for target in (
        "mailattic.imap_native.NativeImapClient",
        "mailattic.imap_sync.NativeImapClient",
        "mailattic.imap_sync.load_env_file",
        "builtins.input",
    ):
        monkeypatch.setattr(target, _forbidden)

    assert main(_cli_args(tmp_path, *flags)) == 2

    err = capsys.readouterr().err
    assert "--allow-bulk-fetch" in err
    assert reason in err


def _seed_mirror(root: Path) -> Path:
    assert _sync(root, _Client({"INBOX": 2, "Sent": 1})).exit_code == 0
    return _paths(root)["state_path"]


@pytest.mark.parametrize(
    ("flags", "counted"),
    [
        ([], "2 folders, 12 messages"),
        (["--folder", "Sent"], "1 folders, 7 messages"),
    ],
)
def test_full_resync_counts_before_asking_and_no_changes_nothing(
    tmp_path: Path, monkeypatch, capsys, flags: list[str], counted: str
) -> None:
    state_path = _seed_mirror(tmp_path)
    before = state_path.read_bytes()
    _use_client(monkeypatch, _Client({"INBOX": 5, "Sent": 7}))
    seen: list[str] = []

    def _answer_no(prompt: str) -> str:
        seen.append(capsys.readouterr().out)
        return "n"

    monkeypatch.setattr("builtins.input", _answer_no)

    assert main(_cli_args(tmp_path, "--full-resync", *flags)) == 0

    assert counted in seen[0]
    assert ("ALL folders" in seen[0]) is bool(flags)
    assert state_path.read_bytes() == before


class _ConnectFails:
    def __init__(self, env) -> None:
        raise imaplib.IMAP4.error("login rejected")


class _SearchFails(_Client):
    def search_uids_after(self, watermark):
        raise imaplib.IMAP4.error("SEARCH rejected")


class _ListingSkipped(_Client):
    def list_folders(self):
        self.skipped_listings = ["unreadable folder name"]
        return super().list_folders()


@pytest.mark.parametrize(
    ("factory", "reason"),
    [
        (_ConnectFails, "login rejected"),
        (lambda _env: _SearchFails({"INBOX": 5}), "SEARCH rejected"),
        (lambda _env: _ListingSkipped({"INBOX": 5}), "unreadable folder name"),
    ],
)
def test_full_resync_count_failure_clears_nothing(
    tmp_path: Path, monkeypatch, capsys, factory, reason: str
) -> None:
    state_path = _seed_mirror(tmp_path)
    before = state_path.read_bytes()
    monkeypatch.setattr("mailattic.imap_sync.NativeImapClient", factory)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("prompted"))

    assert main(_cli_args(tmp_path, "--full-resync")) != 0

    captured = capsys.readouterr()
    assert reason in captured.err
    assert "nothing cleared" in captured.err
    assert "config" not in captured.out + captured.err
    assert state_path.read_bytes() == before


def test_interrupted_resync_recovers_with_sync_then_release(tmp_path: Path) -> None:
    sizes = {"INBOX": 3, "Small": 2, "Big": 4}
    assert _sync(tmp_path, _Client(sizes)).exit_code == 0
    total = _message_count(tmp_path)
    # Interrupted --full-resync: the mirror holds one folder, the DB holds all.
    state_path = _paths(tmp_path)["state_path"]
    state_path.unlink()
    state = ImapSyncState(state_path)
    state.bind_database(str((tmp_path / "data.db").resolve()))
    state.set_watermark("INBOX", "/", 1, 3)

    normal = _sync(tmp_path, _Client(sizes), bulk_threshold=3)
    assert normal.failure_stage == "bulk_guard"
    assert normal.failure_count == 1

    released = _sync(
        tmp_path,
        _Client(sizes),
        bulk_threshold=3,
        folder="Big",
        release_folder="Big",
    )

    assert released.exit_code == 0
    assert _message_count(tmp_path) == total
    assert _mirror(tmp_path) == _db_progress(tmp_path) == sizes
