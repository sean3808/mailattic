from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

_LOG_FILENAME_TZ = ZoneInfo("Asia/Taipei")

REQUIRED_SYNC_ENV = (
    "IMAP_HOST",
    "IMAP_PORT",
    "IMAP_USER",
    "IMAP_PASSWORD",
    "IMAP_ACCOUNT_NAME",
)

DEFAULT_IMAP_SECURITY = "tls"
SUPPORTED_IMAP_SECURITY = (DEFAULT_IMAP_SECURITY, "plain")


@dataclass(frozen=True, slots=True)
class SyncExecutionResult:
    pulled_messages: int
    folder_count: int
    candidate_messages: int
    inserted_messages: int
    deduplicated_messages: int
    failure_count: int
    exit_code: int
    failure_stage: str | None = None
    failure_message: str | None = None
    # #255: start-of-sync attachment retry; informational, never part of exit_code.
    attachments_recovered: int = 0
    attachments_still_failing: int = 0
    attachments_source_missing: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "pulled_messages": self.pulled_messages,
            "folder_count": self.folder_count,
            "candidate_messages": self.candidate_messages,
            "inserted_messages": self.inserted_messages,
            "deduplicated_messages": self.deduplicated_messages,
            "failure_count": self.failure_count,
            "exit_code": self.exit_code,
            "failure_stage": self.failure_stage,
            "failure_message": self.failure_message,
            "attachments_recovered": self.attachments_recovered,
            "attachments_still_failing": self.attachments_still_failing,
            "attachments_source_missing": self.attachments_source_missing,
        }


def load_env_file(env_file: str | Path) -> dict[str, str]:
    path = Path(env_file).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Environment file was not found: {path}")

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator:
            continue
        normalized_key = key.strip()
        normalized_value = value.strip().strip("'\"")
        values[normalized_key] = normalized_value
    return values


def validate_sync_environment(env: Mapping[str, str]) -> None:
    missing = [name for name in REQUIRED_SYNC_ENV if not env.get(name)]
    if missing:
        missing_text = ", ".join(missing)
        raise ValueError(f"Missing required environment variables: {missing_text}")
    resolve_imap_security(env)


def resolve_imap_security(env: Mapping[str, str]) -> str:
    """Return the selected IMAP transport, defaulting to implicit TLS."""
    value = env.get("IMAP_SECURITY", DEFAULT_IMAP_SECURITY).strip().lower()
    if value not in SUPPORTED_IMAP_SECURITY:
        supported = ", ".join(SUPPORTED_IMAP_SECURITY)
        raise ValueError(f"IMAP_SECURITY must be one of: {supported}; got {value!r}")
    return value


def _append_sync_log(
    *,
    log_dir: str | Path,
    start_at: datetime,
    end_at: datetime,
    result: SyncExecutionResult,
) -> None:
    directory = Path(log_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    log_path = (
        directory
        / f"mbsync-{start_at.astimezone(_LOG_FILENAME_TZ).date().isoformat()}.log"
    )
    fields = [
        f"start={start_at.isoformat()}",
        f"end={end_at.isoformat()}",
        f"new={result.inserted_messages}",
        f"deduped={result.deduplicated_messages}",
        f"exit={result.exit_code}",
    ]
    if result.failure_stage:
        fields.append(f"stage={result.failure_stage}")
    if result.failure_message:
        fields.append(f"message={result.failure_message}")
    log_path.open("a", encoding="utf-8").write(" ".join(fields) + "\n")
