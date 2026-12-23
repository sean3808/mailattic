"""Public configuration resolution and command-line behavior."""

import argparse
import importlib
import json
import re

import pytest

from mailattic.cli import build_parser, main
from mailattic.config import ConfigError, config_path, path_for
from mailattic.mcp_server import build_parser as build_mcp_parser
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


@pytest.mark.parametrize(
    "key",
    [
        "database",
        "imap_env_file",
        "smtp_env_file",
        "maildir_root",
        "log_dir",
        "mail_server_env_file",
    ],
)
def test_relative_config_value_rejected_in_any_cwd(key, tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text(f"{key} = 'relative/path'\n", encoding="utf-8")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    for dirname in ("first", "second"):
        cwd = tmp_path / dirname
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        with pytest.raises(ConfigError) as exc:
            path_for(key)
        assert str(config) in str(exc.value)
        assert key in str(exc.value)
        assert "absolute" in str(exc.value)


@pytest.mark.parametrize("appdata", [None, "", "   "])
@pytest.mark.parametrize("override", [None, "", "   "])
def test_missing_appdata_and_override_raise_config_error(
    appdata, override, monkeypatch
):
    if override is None:
        monkeypatch.delenv("MAILATTIC_CONFIG", raising=False)
    else:
        monkeypatch.setenv("MAILATTIC_CONFIG", override)
    if appdata is None:
        monkeypatch.delenv("APPDATA", raising=False)
    else:
        monkeypatch.setenv("APPDATA", appdata)
    with pytest.raises(ConfigError, match="APPDATA"):
        config_path()
    with pytest.raises(ConfigError) as exc:
        path_for("database")
    assert "APPDATA" in str(exc.value)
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
    # The database answers; where the logs go does not matter to it.
    assert "last successful sync: never recorded" in captured.err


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


def test_all_database_help_describes_config_without_paths():
    def visit(parser):
        yield parser
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    yield from visit(child)

    checked = 0
    for parser in (*visit(build_parser()), build_mcp_parser()):
        if not any("--database" in action.option_strings for action in parser._actions):
            continue
        help_text = " ".join(parser.format_help().split())
        assert "MAILATTIC_DB" in help_text
        assert "config key database" in help_text
        assert not re.search(r"[A-Za-z]:\\", help_text)
        assert "IT_Projects" not in help_text
        checked += 1
    assert checked > 0


def test_imports_need_no_config(monkeypatch, tmp_path):
    monkeypatch.setenv("MAILATTIC_CONFIG", str(tmp_path / "missing.toml"))
    import mailattic
    import mailattic.cli

    importlib.reload(mailattic)
    importlib.reload(mailattic.cli)


def test_relative_config_override_rejected_in_any_cwd(tmp_path, monkeypatch):
    for directory in (tmp_path, tmp_path / "sub"):
        directory.mkdir(exist_ok=True)
        monkeypatch.chdir(directory)
        monkeypatch.setenv("MAILATTIC_CONFIG", "config.toml")
        with pytest.raises(ConfigError, match="MAILATTIC_CONFIG"):
            config_path()
        with pytest.raises(ConfigError, match="database"):
            path_for("database")


@pytest.mark.parametrize(
    ("config_text", "flags", "key"),
    [
        (None, [], "database"),
        ("database = 'unused'\n", ["--database", "x.db"], "log_dir"),
    ],
)
def test_pre_task_json_config_error_keeps_json_contract(
    config_text, flags, key, tmp_path, monkeypatch, capsys
):
    config = tmp_path / "config.toml"
    if config_text is not None:
        config.write_text(
            f"database = {json.dumps(str(tmp_path / 'm.db'))}\n", encoding="utf-8"
        )
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    monkeypatch.delenv("MAILATTIC_DB", raising=False)
    code = main(["sync-imap", "--pre-task", "--json", *flags])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["status"] == "failed"
    assert f"required key {key}" in payload["error"]
