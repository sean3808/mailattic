# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Decide what a zero-hit mail search means, after one throttle-gated sync.

A search that returns 0 hits may only mean the target mail has not been synced
yet. This script runs the released global `bes sync-imap --pre-task --json`
once and prints exactly one verdict line first:

  [search-again]    a sync just ran and succeeded; search once more. A second
                    0 is a verified "no matching mail in the DB".   exit 0
  [true-negative]   the last sync succeeded within 15 minutes; the DB is fresh
                    and the 0 hits stand. Do not search again.      exit 0
  [cannot-confirm]  the sync failed, did not complete, or its state is unknown;
                    the mail store may be incomplete. Never report the mail as
                    nonexistent.                                     exit 3

Exit 2 means the script itself could not run (no released bes, bad output).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

SEARCH_AGAIN = "[search-again]"
TRUE_NEGATIVE = "[true-negative]"
CANNOT_CONFIRM = "[cannot-confirm]"


def released_bes() -> str:
    """Absolute path of the uv-tool `bes`; never the caller's venv shadow."""
    tool_bin = subprocess.run(
        [shutil.which("uv") or "uv", "tool", "dir", "--bin"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    bes = shutil.which(str(Path(tool_bin) / "bes")) if tool_bin else None
    if not bes:
        raise FileNotFoundError("Released BES not found in uv tool bin; install BES")
    return bes


def verdict(outcome: dict[str, object], exit_code: int) -> tuple[str, str]:
    """Map one `--pre-task --json` outcome to (verdict, reason)."""
    status = outcome.get("status")
    if exit_code != 0 or status == "failed":
        detail = outcome.get("error") or f"exit code {exit_code}"
        return CANNOT_CONFIRM, f"sync failed ({detail})"
    if status == "synced":
        return SEARCH_AGAIN, f"synced at {outcome.get('last_sync_at')}"
    if status == "skipped":
        if outcome.get("last_sync_failed") is False:
            return (
                TRUE_NEGATIVE,
                f"last sync succeeded at {outcome.get('last_sync_at')}",
            )
        stage = outcome.get("last_sync_failure_stage")
        reason = {
            "unfinished": "last sync did not complete",
            "state_unreadable": "last sync status unknown",
        }.get(str(stage), "last sync failed")
        return CANNOT_CONFIRM, reason
    return CANNOT_CONFIRM, f"unrecognised sync status {status!r}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--database", default=None, help="Override MAILATTIC_DB")
    args = parser.parse_args()

    try:
        command = [released_bes(), "sync-imap", "--pre-task", "--json"]
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"zero-hit-verdict: {exc}", file=sys.stderr)
        return 2
    if args.database is not None:
        command.extend(["--database", args.database])
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    result = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", env=env
    )
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    try:
        outcome = json.loads(result.stdout)
    except json.JSONDecodeError:
        print(
            f"{CANNOT_CONFIRM} sync output was not JSON (exit code "
            f"{result.returncode}); the mail store may be incomplete"
        )
        return 3
    if not isinstance(outcome, dict):
        print(
            f"{CANNOT_CONFIRM} unexpected sync output; the mail store may be incomplete"
        )
        return 3

    label, reason = verdict(outcome, result.returncode)
    print(f"{label} {reason}")
    return 3 if label == CANNOT_CONFIRM else 0


if __name__ == "__main__":
    sys.exit(main())
