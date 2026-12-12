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
        return Path(override).expanduser()
    return Path(os.environ.get("APPDATA", "")) / "mailattic" / "config.toml"


def path_for(key: str) -> Path:
    path = config_path()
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
    return Path(value).expanduser()
