"""The skill consumes the released CLI even outside the platform checkout."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._skill_fake_release import make_fake_release

SCRIPT = (
    Path(__file__).resolve().parents[1] / "skills/mailattic/scripts/ball-in-court.py"
)


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("explicit_database", [False, True])
@pytest.mark.parametrize(
    ("direction", "body", "expected"),
    [
        ("inbound", "請報價?", "[BALL-IN-COURT]"),
        ("inbound", "Thank you", "[likely-handled]"),
        ("outbound", "Please confirm", "[our-side]"),
    ],
)
def test_skill_uses_global_release_from_other_cwd(
    tmp_path: Path,
    single: bool,
    explicit_database: bool,
    direction: str,
    body: str,
    expected: str,
):
    message = {
        "id": 42,
        "sent_at": "2026-09-16T01:00:00",
        "sender_email": "released@example.com",
        "direction": direction,
        "body_text": body,
    }
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(message if single else [message]), encoding="utf-8")
    log = tmp_path / "args.txt"
    make_fake_release(
        tmp_path, f'echo %* > "{log}"\ntype "{payload}"\n', with_worktree_decoys=True
    )
    env = {
        **os.environ,
        "PATH": f"{tmp_path};{os.environ['PATH']}",
        "PYTHONPATH": str(tmp_path),
        "PYTHONIOENCODING": "utf-8",
    }
    args = [
        sys.executable,
        str(SCRIPT),
        "--seed-db-id",
        "42",
    ]
    if explicit_database:
        args.extend(["--database", str(tmp_path / "isolated.db")])
    if single:
        args.append("--no-thread")

    result = subprocess.run(
        args, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8"
    )

    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
    assert "released@example.com" in result.stdout
    command = log.read_text()
    assert ("show 42" if single else "thread 42") in command
    assert "--format json" in command
    if explicit_database:
        assert str(tmp_path / "isolated.db") in command
    else:
        assert "--database" not in command


@pytest.mark.parametrize(
    ("response", "code", "error"),
    [
        ("[]", 0, "thread empty"),
        ("not JSON", 0, "Expecting value"),
        ("", 2, "BES failed"),
    ],
)
def test_skill_reports_cli_failures(
    tmp_path: Path, response: str, code: int, error: str
):
    make_fake_release(
        tmp_path, f"echo {response or 'BES failed 1>&2'}\nexit /b {code}\n"
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--seed-db-id", "42"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path};{os.environ['PATH']}",
            "PYTHONIOENCODING": "utf-8",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode != 0
    assert error in result.stderr
    assert "[BALL-IN-COURT]" not in result.stdout


def test_released_bes_does_not_inherit_virtual_env(tmp_path: Path):
    record = tmp_path / "virtual-env.txt"
    sentinel = str(tmp_path / "unique-virtual-env-sentinel")
    make_fake_release(
        tmp_path,
        f'if defined VIRTUAL_ENV echo PRESENT %VIRTUAL_ENV%> "{record}"\n'
        f'if not defined VIRTUAL_ENV echo ABSENT> "{record}"\n'
        "echo []\n",
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--seed-db-id", "42"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path};{os.environ['PATH']}",
            "PYTHONIOENCODING": "utf-8",
            "VIRTUAL_ENV": sentinel,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode != 0
    assert "thread empty" in result.stderr
    assert record.is_file()
    assert record.read_text(encoding="utf-8").strip() == "ABSENT"
