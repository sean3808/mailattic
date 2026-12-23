"""Whose address a sender value is, and which addresses mean "me".

A stored sender can be packed as ``Display Name<address>``, so every "is the
sender this address / in this domain" question goes through this module:
:func:`extract_address` in Python, :func:`sender_is_address` and
:func:`sender_in_domain` in SQL (#239).

Operator-declared self addresses (issue #168):

Which email addresses mean "me" is an operator setting, not a code
constant: the set lives in the ``self_addresses`` table, is maintained by
``bes identity``, and is read by every consumer (CLI / MCP / Python API)
through :func:`resolve_self_addresses` -- one definition, no second
implementation.

An absent table (a database created before this table existed) or an empty
one means "not declared": there is no built-in address to fall back to
(issue #268), so nothing is classified as sent by the operator until
``bes identity add`` has run.
"""

from __future__ import annotations

import re
import sqlite3

from .models import _escape_like

# Matches the trailing `<address>` of a `Display Name<address>` sender value.
# Real mail can carry sender values stored this way (issue #169) --
# exact string comparison against such a row always misses.
_ANGLE_ADDRESS_RE = re.compile(r"<([^<>]*)>\s*$")


def normalise_address(value: str) -> str:
    """Return *value* trimmed and lowercased, rejecting non-addresses.

    Stored addresses are compared with lowercased sender addresses
    (:func:`extract_address`), so the normalisation has to happen on the way
    in -- otherwise ``Sean@X`` and ``sean@x`` become two rows that behave
    differently.
    """
    address = value.strip().lower()
    # rpartition, not partition: a quoted local part may legally contain '@'
    # (`"a@b"@example.com`), and real mail can carry those.
    local, separator, domain = address.rpartition("@")
    if not local or not separator or not domain or any(c.isspace() for c in address):
        raise ValueError(f"Not an email address: {value!r}")
    return address


def _table_exists(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'self_addresses'"
    ).fetchone()
    return row is not None


def list_self_addresses(connection: sqlite3.Connection) -> list[str]:
    """Return the stored addresses (empty list when unset or pre-migration)."""
    if not _table_exists(connection):
        return []
    rows = connection.execute(
        "SELECT address FROM self_addresses ORDER BY address"
    ).fetchall()
    return [row[0] for row in rows]


def resolve_self_addresses(connection: sqlite3.Connection) -> frozenset[str]:
    """Return the declared self-address set for *connection*, lowercased.

    Empty when nothing is declared. Callers compare against
    :func:`extract_address`, so the lowercasing is guaranteed here rather
    than trusted to hold: ``normalise_address`` already lowercases
    everything written through ``bes identity``, but a row inserted by hand
    would otherwise never match and silently classify as inbound.
    """
    return frozenset(a.lower() for a in list_self_addresses(connection))


def extract_address(value: str) -> str:
    """Return the bare, lowercased email portion of a raw sender value.

    Handles the ``Display Name<email>`` shape (angle brackets win when
    present); a plain address is just trimmed and lowercased.
    """
    match = _ANGLE_ADDRESS_RE.search(value)
    address = match.group(1) if match else value
    return address.strip().lower()


def _sender_address_match(sender: str | None, address: str | None) -> int:
    if not sender or not address:
        return 0
    return 1 if extract_address(sender) == extract_address(address) else 0


def _sender_domain_match(sender: str | None, domain: str | None) -> int:
    if not sender or not domain:
        return 0
    suffix = "@" + domain.strip().lstrip("@").lower()
    return 1 if extract_address(sender).endswith(suffix) else 0


def register_sender_functions(connection: sqlite3.Connection) -> None:
    """Add the SQL functions the two sender conditions below call."""
    connection.create_function(
        "sender_address_match", 2, _sender_address_match, deterministic=True
    )
    connection.create_function(
        "sender_domain_match", 2, _sender_domain_match, deterministic=True
    )


# "The sender is ..." for SQL, answered here and nowhere else: comparing the
# column directly misses every packed ``Name<address>`` (#23, #239). A plain
# value is compared in SQL; only one that contains ``<`` and the wanted text
# reaches the Python function, so a search does not call it for every mail.


def sender_is_address(column: str, address: str) -> tuple[str, list[object]]:
    """SQL condition and parameters: the sender in *column* is *address*."""
    wanted = address.strip().lower()
    return (
        f"(LOWER({column}) = ? "
        f"OR ({column} LIKE '%<%' AND {column} LIKE ? ESCAPE '\\' "
        f"AND sender_address_match({column}, ?)))",
        [wanted, f"%{_escape_like(wanted)}%", wanted],
    )


def sender_in_domain(column: str, domain: str) -> tuple[str, list[object]]:
    """SQL condition and parameters: the sender in *column* is at *domain*."""
    bare = domain.lstrip("@")
    escaped = _escape_like(bare)
    return (
        f"({column} LIKE ? ESCAPE '\\' "
        f"OR ({column} LIKE '%<%' AND {column} LIKE ? ESCAPE '\\' "
        f"AND sender_domain_match({column}, ?)))",
        [f"%@{escaped}", f"%@{escaped}%", bare],
    )


def compute_direction(
    sender_email: str | None, self_addresses: frozenset[str]
) -> str | None:
    """Return ``"outbound"`` / ``"inbound"`` for *sender_email*, or ``None``.

    ``None`` only when the sender is missing -- direction is never guessed
    (issue #169). A sender in *self_addresses* (already normalised, see
    :func:`resolve_self_addresses`) is ``"outbound"``, including a message
    the operator sent to themselves.
    """
    if not sender_email or not sender_email.strip():
        return None
    return "outbound" if extract_address(sender_email) in self_addresses else "inbound"


def add_self_address(connection: sqlite3.Connection, value: str) -> bool:
    """Declare *value* as self. Returns False when it was already declared."""
    address = normalise_address(value)
    cursor = connection.execute(
        "INSERT OR IGNORE INTO self_addresses (address) VALUES (?)", (address,)
    )
    return cursor.rowcount > 0


def remove_self_address(connection: sqlite3.Connection, value: str) -> bool:
    """Undeclare *value*. Returns False when it was not declared."""
    address = normalise_address(value)
    cursor = connection.execute(
        "DELETE FROM self_addresses WHERE address = ?", (address,)
    )
    return cursor.rowcount > 0
