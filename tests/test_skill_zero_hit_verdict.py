"""The zero-hit verdict script turns one pre-task sync outcome into a verdict.

Payload shapes mirror `imap_sync.pre_task_sync_imap` and the CLI's config-error
JSON (`cli._print_sync_config_error`).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "skills/mailattic/scripts/zero-hit-verdict.py"
)

_SKIPPED_OK = {
    "status": "skipped",
    "last_sync_at": "2026-12-10T08:00:00+08:00",
    "elapsed_seconds": 120.0,
    "last_sync_failed": False,
    "last_sync_exit_code": 0,
    "last_sync_failure_stage": None,
    "last_sync_failure_message": None,
}


def _skipped_failed(stage: str | None) -> dict[str, object]:
    return {
        **_SKIPPED_OK,
        "last_sync_failed": True,
        "last_sync_exit_code": 1 if stage is None else None,
        "last_sync_failure_stage": stage,
    }


CASES = [
    pytest.param(
        {
            "status": "synced",
            "last_sync_at": "2026-12-10T08:00:00+08:00",
            "exit_code": 0,
        },
        0,
        "[search-again]",
        0,
        id="synced",
    ),
    pytest.param(_SKIPPED_OK, 0, "[true-negative]", 0, id="skipped-fresh"),
    pytest.param(
        _skipped_failed("fetch"),
        0,
        "[cannot-confirm] last sync failed",
        3,
        id="skipped-last-failed",
    ),
    pytest.param(
        _skipped_failed("unfinished"),
        0,
        "[cannot-confirm] last sync did not complete",
        3,
        id="skipped-unfinished",
    ),
    pytest.param(
        _skipped_failed("state_unreadable"),
        0,
        "[cannot-confirm] last sync status unknown",
        3,
        id="skipped-unreadable",
    ),
    pytest.param(
        {"status": "synced", "last_sync_at": None, "exit_code": 1},
        1,
        "[cannot-confirm] sync failed",
        3,
        id="synced-nonzero",
    ),
    pytest.param(
        {"status": "failed", "exit_code": 1, "error": "IMAP_HOST missing"},
        1,
        "[cannot-confirm] sync failed (IMAP_HOST missing)",
        3,
        id="config-error",
    ),
]


def _fake_release(tmp_path: Path, stdout: str, exit_code: int) -> dict[str, str]:
    released = tmp_path / "released bin"
    released.mkdir()
    payload = tmp_path / "payload.json"
    payload.write_text(stdout, encoding="utf-8")
    log = tmp_path / "args.txt"
    env_log = tmp_path / "venv.txt"
    (released / "bes.cmd").write_text(
        f'@echo off\necho %* > "{log}"\necho [%VIRTUAL_ENV%] > "{env_log}"\n'
        f'type "{payload}"\nexit /b {exit_code}\n',
        encoding="utf-8",
    )
    # A bes earlier on PATH (a caller venv shadow) must not be used.
    (tmp_path / "bes.cmd").write_text("@echo off\necho SHADOW\nexit /b 9\n")
    (tmp_path / "uv.cmd").write_text(f"@echo off\necho {released}\n")
    # The script must never import the working tree.
    poison = tmp_path / "mailattic"
    poison.mkdir()
    (poison / "__init__.py").write_text("raise RuntimeError('working tree imported')")
    return {
        **os.environ,
        "PATH": f"{tmp_path};{os.environ['PATH']}",
        "PYTHONPATH": str(tmp_path),
        "PYTHONIOENCODING": "utf-8",
        "VIRTUAL_ENV": str(tmp_path / "caller-venv"),
    }


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


@pytest.mark.parametrize(("outcome", "bes_exit", "expected", "script_exit"), CASES)
def test_verdict_for_each_sync_outcome(
    tmp_path: Path,
    outcome: dict[str, object],
    bes_exit: int,
    expected: str,
    script_exit: int,
) -> None:
    result = _run(_fake_release(tmp_path, json.dumps(outcome), bes_exit))
    first_line = result.stdout.splitlines()[0]
    assert first_line.startswith(expected), result.stdout + result.stderr
    assert result.returncode == script_exit
    assert (tmp_path / "args.txt").read_text().split() == [
        "sync-imap",
        "--pre-task",
        "--json",
    ]
    # The caller's VIRTUAL_ENV is scrubbed before the released tool runs.
    assert (tmp_path / "venv.txt").read_text().strip() == "[]"


def test_database_override_is_forwarded(tmp_path: Path) -> None:
    db = tmp_path / "scratch.db"
    result = _run(
        _fake_release(tmp_path, json.dumps(_SKIPPED_OK), 0), "--database", str(db)
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "args.txt").read_text().split()[-2:] == ["--database", str(db)]


@pytest.mark.parametrize("stdout", ["Traceback: boom", "[1, 2]"])
def test_output_that_is_not_a_json_object_cannot_confirm(
    tmp_path: Path, stdout: str
) -> None:
    result = _run(_fake_release(tmp_path, stdout, 1))
    assert result.stdout.startswith("[cannot-confirm]")
    assert result.returncode == 3


def test_missing_release_exits_2(tmp_path: Path) -> None:
    empty = tmp_path / "empty bin"
    empty.mkdir()
    (tmp_path / "uv.cmd").write_text(f"@echo off\necho {empty}\n")
    result = _run({**os.environ, "PATH": f"{tmp_path};{os.environ['PATH']}"})
    assert result.returncode == 2
    assert result.stdout == ""
