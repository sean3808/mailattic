from __future__ import annotations

import pytest

from mailattic.imap_runtime import validate_sync_environment


def _runtime_env() -> dict[str, str]:
    return {
        "IMAP_HOST": "imap.example.com",
        "IMAP_PORT": "993",
        "IMAP_USER": "test@example.com",
        "IMAP_PASSWORD": "secret",
        "IMAP_ACCOUNT_NAME": "testaccount",
    }


def test_validate_sync_environment_accepts_missing_security_as_tls_default() -> None:
    validate_sync_environment(_runtime_env())


def test_validate_sync_environment_accepts_explicit_tls_security() -> None:
    validate_sync_environment(_runtime_env() | {"IMAP_SECURITY": "tls"})


def test_validate_sync_environment_accepts_explicit_plain_security() -> None:
    env = _runtime_env() | {"IMAP_SECURITY": "plain", "IMAP_PORT": "143"}

    validate_sync_environment(env)


@pytest.mark.parametrize("value", ["starttls", "ssl", "true", "", "opportunistic"])
def test_validate_sync_environment_rejects_unknown_security(value: str) -> None:
    env = _runtime_env() | {"IMAP_SECURITY": value}

    with pytest.raises(
        ValueError,
        match=r"IMAP_SECURITY must be one of: tls, plain",
    ):
        validate_sync_environment(env)


def test_missing_password_is_rejected_before_startup() -> None:
    env = _runtime_env()
    del env["IMAP_PASSWORD"]

    with pytest.raises(ValueError, match="IMAP_PASSWORD"):
        validate_sync_environment(env)
