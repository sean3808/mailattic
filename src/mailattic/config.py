"""Per-machine path configuration, loaded only when a path is needed."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path


class ConfigError(Exception):
    """A required configuration path could not be read."""


def config_path() -> Path:
    override = os.environ.get("MAILATTIC_CONFIG", "")
    if override.strip():
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise ConfigError(
                f"MAILATTIC_CONFIG must be an absolute path, got a relative one: {path}"
            )
        return path
    appdata = os.environ.get("APPDATA", "")
    if not appdata.strip():
        raise ConfigError(
            "Cannot locate %APPDATA%\\mailattic\\config.toml: "
            "APPDATA is unset or blank and MAILATTIC_CONFIG is unset"
        )
    return Path(appdata) / "mailattic" / "config.toml"


def path_for(key: str) -> Path:
    try:
        path = config_path()
    except ConfigError as exc:
        raise ConfigError(f"{exc}; required key {key}") from exc
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(
            f"Config {path}: cannot read required key {key}: {exc}"
        ) from exc
    value = config.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"Config {path}: required key {key} must be a non-empty string"
        )
    resolved = Path(value).expanduser()
    if not resolved.is_absolute():
        raise ConfigError(f"Config {path}: key {key} must be an absolute path")
    return resolved


def path_or(value: str | Path | None, key: str) -> Path | str:
    """Return an explicit value unchanged, else the configured path for ``key``."""
    return value if value is not None else path_for(key)
