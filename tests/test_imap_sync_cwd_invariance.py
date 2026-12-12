"""Configured absolute paths stay independent of the caller's cwd."""

import json

import pytest

from mailattic.config import path_for
from mailattic.storage import resolve_database_default


@pytest.mark.parametrize(
    "key", ["database", "imap_env_file", "maildir_root", "log_dir"]
)
def test_configured_path_is_cwd_independent(key, tmp_path, monkeypatch):
    target = tmp_path / "target" / key
    config = tmp_path / "config.toml"
    config.write_text(f"{key} = {json.dumps(str(target))}\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    actual = resolve_database_default() if key == "database" else path_for(key)
    assert actual == target
