from __future__ import annotations

import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .config import ConfigError, path_or
from .datetime_bounds import TAIPEI
from .imap_native import (
    BULK_FETCH_THRESHOLD,
    NativeImapClient,
    resolve_folders,
    skipped_listings,
    status_uidvalidity,
    sync_native,
)
from .imap_runtime import (
    SyncExecutionResult,
    load_env_file,
    validate_sync_environment,
)
from .imap_state import (
    ImapSyncState,
    SyncInProgressError,
    check_sync_lock,
    database_lock_path,
    hold_sync_locks,
    mirror_lock_path,
)
from .query import SyncFreshness, read_sync_freshness
from .storage import resolve_database_default


def _build_legacy_ssl_context() -> ssl.SSLContext:
    # server 的 TLS 設定與預設 SSL context 不相容，故放寬 TLS 檢查
    # （兩項成因見 outbound.build_smtp_ssl_context 的 docstring）。
    # Trust 來自「user 擁有並控制 mail server」，不依賴 PKI。
    # 若日後 server 改用正規設定，可改回 ssl.create_default_context()。
    ctx = ssl.create_default_context()
    ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# Minimum seconds between pre-task sync runs (15 minutes)
PRE_TASK_MIN_INTERVAL_SECONDS = 15 * 60
# A recorded time further ahead of the clock than this is not a recent one.
CLOCK_SKEW_SECONDS = 5


@dataclass(frozen=True, slots=True)
class DryRunSummary:
    estimated_new_messages: int
    folder_count: int
    bulk_guard_folders: list[tuple[str, int]] = field(default_factory=list)
    skipped_folders: list[str] = field(default_factory=list)


def estimate_sync_run(
    *,
    env_file: str | Path | None = None,
    maildir_root: str | Path | None = None,
    folder: str | None = None,
    client_factory=None,
    database_path: str | Path | None = None,
) -> DryRunSummary:
    env_file = path_or(env_file, "imap_env_file")
    maildir_root = path_or(maildir_root, "maildir_root")
    env = load_env_file(env_file)
    validate_sync_environment(env)
    account_name = env["IMAP_ACCOUNT_NAME"]
    state = ImapSyncState(_mirror_path(maildir_root, account_name))
    factory = client_factory or (lambda e: NativeImapClient(e))
    client = factory(env)
    try:
        folders_to_check = resolve_folders(client=client, folder=folder)
        skipped_folders = skipped_listings(client, folder)
        estimated_new_messages = 0
        bulk_guard_folders: list[tuple[str, int]] = []
        for imap_folder in folders_to_check:
            uidvalidity = status_uidvalidity(client, imap_folder)
            if database_path is None:
                watermark = state.get_watermark(
                    imap_folder.wire_name, imap_folder.delimiter, uidvalidity
                )
            else:
                watermark = state.effective_watermark(
                    Path(database_path).expanduser().resolve(),
                    account_name,
                    env["IMAP_USER"],
                    imap_folder.wire_name,
                    imap_folder.delimiter,
                    uidvalidity,
                )
            client.select_folder(imap_folder.wire_name)
            uids = client.search_uids_after(watermark)
            count = len(uids)
            estimated_new_messages += count
            if watermark is None and count > BULK_FETCH_THRESHOLD:
                bulk_guard_folders.append((imap_folder.wire_name, count))
        return DryRunSummary(
            estimated_new_messages=estimated_new_messages,
            folder_count=len(folders_to_check),
            bulk_guard_folders=bulk_guard_folders,
            skipped_folders=skipped_folders,
        )
    finally:
        client.close()


def count_full_resync(
    *,
    env_file: str | Path | None = None,
    folder: str | None = None,
) -> tuple[int, int]:
    """(folders, messages) a full resync would re-walk; writes nothing (#189).

    A listing the client skipped makes the total unknown, so it raises.
    """
    env = load_env_file(path_or(env_file, "imap_env_file"))
    validate_sync_environment(env)
    client = NativeImapClient(env)
    try:
        folders = resolve_folders(client=client, folder=folder)
        skipped = skipped_listings(client, folder)
        if skipped:
            raise RuntimeError(f"skipped folder: {'; '.join(skipped)}")
        messages = 0
        for imap_folder in folders:
            status_uidvalidity(client, imap_folder)
            client.select_folder(imap_folder.wire_name)
            messages += len(client.search_uids_after(None))
        return len(folders), messages
    finally:
        client.close()


def _mirror_path(maildir_root: str | Path, account_name: str) -> Path:
    return (
        Path(maildir_root).expanduser().resolve()
        / account_name
        / ".imap_watermarks.json"
    )


def run_sync_imap(
    *,
    database_path: str | Path | None = None,
    env_file: str | Path | None = None,
    maildir_root: str | Path | None = None,
    log_dir: str | Path | None = None,
    attachment_root: Path | None = None,
    folder: str | None = None,
    full_resync: bool = False,
    release_folder: str | None = None,
    confirm_full_resync: Callable[[], None] | None = None,
) -> SyncExecutionResult:
    """Run one writing sync, alone on its database and progress mirror (#191).

    Raises :class:`SyncInProgressError` at once, having written nothing, when
    another sync holds either. ``confirm_full_resync`` is asked under the lock,
    before the progress is cleared; raising from it cancels the run.
    """
    database_path = resolve_database_default(database_path)
    env_file = path_or(env_file, "imap_env_file")
    maildir_root = path_or(maildir_root, "maildir_root")
    log_dir = path_or(log_dir, "log_dir")
    env = load_env_file(env_file)
    validate_sync_environment(env)
    account_name = env["IMAP_ACCOUNT_NAME"]
    state_path = _mirror_path(maildir_root, account_name)
    with hold_sync_locks(
        database_lock_path(Path(database_path)), mirror_lock_path(state_path)
    ):
        if full_resync:
            if confirm_full_resync is not None:
                confirm_full_resync()
            ImapSyncState(state_path).clear_all()
        return sync_native(
            env=env,
            database_path=Path(database_path).expanduser().resolve(),
            maildir_root=Path(maildir_root).expanduser().resolve(),
            state_path=state_path,
            log_dir=Path(log_dir).expanduser().resolve(),
            attachment_root=attachment_root,
            folder=folder,
            confirm_fn=(lambda _: True) if full_resync else None,
            release_folder=release_folder,
        )


def _check_no_running_sync(
    database_path: Path,
    env_file: str | Path | None,
    maildir_root: str | Path | None,
) -> None:
    """Writes nothing; raises :class:`SyncInProgressError` for a running sync.

    A mirror whose path cannot be resolved is not checked: no sync could be
    started on it with these settings, and the skip itself writes nothing.
    """
    check_sync_lock(database_lock_path(database_path))
    try:
        env = load_env_file(path_or(env_file, "imap_env_file"))
        state_path = _mirror_path(
            path_or(maildir_root, "maildir_root"), env["IMAP_ACCOUNT_NAME"]
        )
    except (ConfigError, FileNotFoundError, KeyError):
        return
    check_sync_lock(mirror_lock_path(state_path))


def _in_progress_result(
    exc: SyncInProgressError, last_sync_at: datetime | None, now: datetime
) -> dict[str, object]:
    """The ``skipped`` shape for a sync that is running right now (#191)."""
    return {
        "status": "skipped",
        "last_sync_at": last_sync_at.isoformat() if last_sync_at else None,
        "elapsed_seconds": (now - last_sync_at).total_seconds()
        if last_sync_at
        else None,
        "last_sync_failed": True,
        "last_sync_exit_code": None,
        "last_sync_failure_stage": "in_progress",
        "last_sync_failure_message": str(exc),
    }


# ---------------------------------------------------------------------------
# Freshness of the database: the zero-hit line and the 15-minute pre-task gate
# ---------------------------------------------------------------------------


def sync_failure_wording(stage: str | None) -> str:
    return {
        "unfinished": "last sync did not complete",
        "state_unreadable": "last sync status unknown",
    }.get(stage, "last sync failed")


def archive_freshness_line(database_path: str | Path) -> str:
    """Describe the last successful sync and any later uncertain state."""
    freshness = read_sync_freshness(database_path)
    success = freshness.last_success_at
    if success is not None:
        time = success.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M:%S %Z")
    elif freshness.failure_stage == "state_unreadable":
        time = "unknown"
    else:
        time = "never recorded"
    line = f"last successful sync: {time}"
    if freshness.failed:
        wording = sync_failure_wording(freshness.failure_stage)
        line += f"; {wording}; archive may be incomplete"
    elif success is None:
        line += "; no successful sync recorded; archive may be incomplete"
    return line


def _last_sync_fields(freshness: SyncFreshness) -> dict[str, object]:
    # Fixed shape: every key always present, null when not applicable
    # (same convention as mail_sync_status), so callers never branch
    # on key presence.
    return {
        "last_sync_failed": freshness.failed,
        "last_sync_exit_code": freshness.exit_code,
        "last_sync_failure_stage": freshness.failure_stage,
        "last_sync_failure_message": freshness.failure_message,
    }


def pre_task_sync_imap(
    *,
    database_path: str | Path | None = None,
    env_file: str | Path | None = None,
    maildir_root: str | Path | None = None,
    log_dir: str | Path | None = None,
    attachment_root: Path | None = None,
    folder: str | None = None,
    min_interval_seconds: int = PRE_TASK_MIN_INTERVAL_SECONDS,
    now: datetime | None = None,
) -> dict[str, object]:
    """Run sync-imap with a 15-minute minimum-interval guard.

    If the last finished sync recorded in the database, successful or not, ended
    less than *min_interval_seconds* ago, skip the sync and return a skipped
    status dict.  Otherwise, run the normal sync and return the result.  While
    another sync runs, the result is ``skipped`` with stage ``in_progress``,
    however recent the last one is.  A database that cannot be read gives no
    time, and neither does a time in the future, so both run the sync.

    *now* is injectable so tests do not depend on the wall clock.

    Returns a dict with at least:
      ``status``        - ``"skipped"`` or ``"synced"``
      ``last_sync_at``  - ISO-8601 string of last-sync end time (or None)
    When ``status == "skipped"`` and the last sync failed (non-zero exit),
    ``last_sync_failed=True`` and ``last_sync_exit_code`` are also included.
    When ``status == "synced"``, all :class:`SyncExecutionResult` fields are
    also included; when the record could not be read before that sync, so are the
    ``last_sync_*`` failure keys, as they stand after it.
    """
    database_path = resolve_database_default(database_path)
    # Up front: a missing setting must not surface only on the calls that sync.
    log_dir = path_or(log_dir, "log_dir")
    effective_now = now if now is not None else datetime.now(tz=UTC)

    freshness = read_sync_freshness(database_path)
    last_sync_at = freshness.last_attempt_at
    elapsed = (
        (effective_now - last_sync_at).total_seconds()
        if last_sync_at is not None
        else None
    )

    if elapsed is not None and -CLOCK_SKEW_SECONDS <= elapsed < min_interval_seconds:
        try:
            _check_no_running_sync(database_path, env_file, maildir_root)
        except SyncInProgressError as exc:
            return _in_progress_result(exc, last_sync_at, effective_now)
        return {
            "status": "skipped",
            "last_sync_at": last_sync_at.isoformat() if last_sync_at else None,
            "elapsed_seconds": elapsed,
            **_last_sync_fields(freshness),
        }

    try:
        result = run_sync_imap(
            database_path=database_path,
            env_file=env_file,
            maildir_root=maildir_root,
            log_dir=log_dir,
            attachment_root=attachment_root,
            folder=folder,
        )
    except SyncInProgressError as exc:
        return _in_progress_result(exc, last_sync_at, effective_now)
    outcome = {
        "status": "synced",
        "last_sync_at": last_sync_at.isoformat() if last_sync_at else None,
        **result.to_dict(),
    }
    if freshness.failure_stage == "state_unreadable":
        # A clean exit does not prove the record is readable again; a failed one
        # may not have reached the database at all, so its own result counts.
        after = (
            read_sync_freshness(database_path)
            if result.exit_code == 0
            else SyncFreshness(
                failed=True,
                exit_code=result.exit_code,
                failure_stage=result.failure_stage,
                failure_message=result.failure_message,
            )
        )
        outcome.update(_last_sync_fields(after))
    return outcome
