"""Database resolution of scripts/backfill_raw_headers.py ``main``.

Never opens the real mailattic.db: every database is an empty file under
``tmp_path`` and the backfill itself is replaced by a recorder.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import backfill_raw_headers as script_module  # noqa: E402


@pytest.fixture
def resolved_paths(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record the database ``main`` resolves, without ever opening it."""
    paths: list[Path] = []

    def _record(database_path: Path, *_args: object, **_kwargs: object) -> int:
        paths.append(database_path)
        return 0

    monkeypatch.setattr(script_module, "run_backfill", _record)
    return paths


def _database_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    """Create flag/env/config databases and point the config at the third."""
    flag_db, env_db, config_db = (
        tmp_path / name for name in ("flag.db", "env.db", "configured.db")
    )
    for path in (flag_db, env_db, config_db):
        path.touch()
    config = tmp_path / "config.toml"
    config.write_text(f"database = {json.dumps(str(config_db))}\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    return flag_db, env_db, config_db


@pytest.fixture
def pst_args(tmp_path: Path) -> list[str]:
    """The required ``--pst`` argument, pointing at a file that exists."""
    pst = tmp_path / "archive.pst"
    pst.touch()
    return ["--pst", str(pst)]


def test_main_database_flag_wins_over_env_and_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_paths: list[Path],
    pst_args: list[str],
) -> None:
    flag_db, env_db, _config_db = _database_and_config(tmp_path, monkeypatch)
    monkeypatch.setenv("MAILATTIC_DB", str(env_db))

    assert script_module.main([*pst_args, "--database", str(flag_db)]) == 0
    assert resolved_paths == [flag_db.resolve()]


def test_main_env_var_wins_over_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_paths: list[Path],
    pst_args: list[str],
) -> None:
    _flag_db, env_db, _config_db = _database_and_config(tmp_path, monkeypatch)
    monkeypatch.setenv("MAILATTIC_DB", str(env_db))

    assert script_module.main([*pst_args]) == 0
    assert resolved_paths == [env_db.resolve()]


@pytest.mark.parametrize("env_value", [None, "", "   "])
def test_main_reads_config_when_env_var_is_unset_or_blank(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_paths: list[Path],
    env_value: str | None,
    pst_args: list[str],
) -> None:
    _flag_db, _env_db, config_db = _database_and_config(tmp_path, monkeypatch)
    if env_value is not None:
        monkeypatch.setenv("MAILATTIC_DB", env_value)

    assert script_module.main([*pst_args]) == 0
    assert resolved_paths == [config_db.resolve()]


def test_main_fails_naming_the_missing_config_key(
    resolved_paths: list[Path],
    capsys: pytest.CaptureFixture[str],
    pst_args: list[str],
) -> None:
    """The autouse fixture points MAILATTIC_CONFIG at a file that does not exist."""
    assert script_module.main([*pst_args]) == 2

    error = capsys.readouterr().err
    assert "missing-config.toml" in error
    assert "required key database" in error
    assert resolved_paths == []


def test_main_refuses_a_missing_database_without_creating_it(
    tmp_path: Path,
    resolved_paths: list[Path],
    capsys: pytest.CaptureFixture[str],
    pst_args: list[str],
) -> None:
    missing = tmp_path / "absent.db"

    assert script_module.main([*pst_args, "--database", str(missing)]) == 1
    assert "Database not found" in capsys.readouterr().err
    assert not missing.exists()
    assert resolved_paths == []


def test_help_names_the_config_key_as_the_fallback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        script_module.main(["--help"])

    help_text = " ".join(capsys.readouterr().out.split())
    assert "$MAILATTIC_DB env var, else the `database` key of the config" in help_text
