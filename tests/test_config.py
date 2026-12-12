"""Public configuration resolution and command-line behavior."""

import argparse
import importlib
import json
import re

import pytest

from mailattic.cli import build_parser, main
from mailattic.config import ConfigError, path_for
from mailattic.outbound import resolve_smtp_env_file
from mailattic.storage import initialize_database, resolve_database_default


@pytest.fixture(
    params=[
        ("database", "MAILATTIC_DB", resolve_database_default),
        ("smtp_env_file", "MAILATTIC_SMTP_ENV_FILE", resolve_smtp_env_file),
    ]
)
def path_resolution(request, tmp_path, monkeypatch):
    key, env_name, resolver = request.param
    configured = tmp_path / "configured"
    config = tmp_path / "config.toml"
    config.write_text(f"{key} = {json.dumps(str(configured))}\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    return env_name, resolver, configured


def test_config_fallback(path_resolution):
    _, resolver, configured = path_resolution
    assert resolver() == configured


def test_env_overrides_config(path_resolution, tmp_path, monkeypatch):
    env_name, resolver, _ = path_resolution
    environment = tmp_path / "environment"
    monkeypatch.setenv(env_name, str(environment))
    assert resolver() == environment


def test_flag_overrides_env(path_resolution, tmp_path, monkeypatch):
    env_name, resolver, _ = path_resolution
    monkeypatch.setenv(env_name, str(tmp_path / "environment"))
    explicit = tmp_path / "explicit"
    assert resolver(explicit) == explicit


@pytest.mark.parametrize("content", ["database = 3", "database = ''", "invalid = ["])
def test_invalid_config_reports_key_and_path(content, tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text(content, encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    with pytest.raises(ConfigError) as exc:
        path_for("database")
    assert str(config) in str(exc.value)
    assert "database" in str(exc.value)


@pytest.mark.parametrize("present", [False, True])
def test_cli_missing_config_or_key_reports_path_and_key(
    present, tmp_path, monkeypatch, capsys
):
    config = tmp_path / "config.toml"
    if present:
        config.write_text("log_dir = 'elsewhere'\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    assert main(["init-db"]) == 2
    error = capsys.readouterr().err
    assert str(config) in error and "database" in error


@pytest.mark.parametrize("config_present", [False, True])
def test_zero_hits_without_log_config_is_success(
    config_present, tmp_path, monkeypatch, capsys
):
    database = initialize_database(tmp_path / "mail.db")
    config = tmp_path / "config.toml"
    if config_present:
        config.write_text(f"database = {json.dumps(str(database))}\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    args = ["search", "--json"]
    if not config_present:
        args += ["--database", str(database)]
    assert main(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == []
    assert "last successful sync: unknown; last sync status unknown" in captured.err


def test_all_help_has_no_machine_paths():
    def visit(parser):
        yield parser
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    yield from visit(child)

    for parser in visit(build_parser()):
        help_text = parser.format_help()
        assert not re.search(r"[A-Za-z]:\\", help_text)
        assert "IT_Projects" not in help_text


def test_imports_need_no_config(monkeypatch, tmp_path):
    monkeypatch.setenv("MAILATTIC_CONFIG", str(tmp_path / "missing.toml"))
    import mailattic
    import mailattic.cli

    importlib.reload(mailattic)
    importlib.reload(mailattic.cli)
