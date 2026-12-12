"""Tests for the three-layer database path fallback in bes CLI.

Priority: --database flag > MAILATTIC_DB env var > config key.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from mailattic.cli import main
from mailattic.storage import (
    ENV_VAR_DB,
    resolve_database_default,
)


def test_flag_wins_over_env_var(tmp_path: Path) -> None:
    """--database flag takes priority over MAILATTIC_DB env var."""
    flag_db = tmp_path / "flag.db"
    env_db = tmp_path / "env.db"
    # init via flag path
    with patch.dict(os.environ, {ENV_VAR_DB: str(env_db)}):
        exit_code = main(["init-db", "--database", str(flag_db)])
    assert exit_code == 0
    assert flag_db.exists()
    assert not env_db.exists()


def test_env_var_wins_over_absolute_default(tmp_path: Path) -> None:
    """MAILATTIC_DB env var takes priority over config key."""
    env_db = tmp_path / "env_chosen.db"
    with patch.dict(os.environ, {ENV_VAR_DB: str(env_db)}, clear=False):
        resolved = resolve_database_default()
    assert resolved == env_db


def test_empty_env_var_falls_to_absolute_default(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f"database = {json.dumps(str(tmp_path / 'configured.db'))}\n", encoding="utf-8"
    )
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    with patch.dict(os.environ, {ENV_VAR_DB: ""}, clear=False):
        resolved = resolve_database_default()
    assert resolved == tmp_path / "configured.db"


def test_whitespace_only_env_var_falls_to_absolute_default(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f"database = {json.dumps(str(tmp_path / 'configured.db'))}\n", encoding="utf-8"
    )
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    with patch.dict(os.environ, {ENV_VAR_DB: "   "}, clear=False):
        resolved = resolve_database_default()
    assert resolved == tmp_path / "configured.db"


def test_unset_env_var_falls_to_absolute_default(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f"database = {json.dumps(str(tmp_path / 'configured.db'))}\n", encoding="utf-8"
    )
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    env = {k: v for k, v in os.environ.items() if k != ENV_VAR_DB}
    with patch.dict(os.environ, env, clear=True):
        resolved = resolve_database_default()
    assert resolved == tmp_path / "configured.db"
