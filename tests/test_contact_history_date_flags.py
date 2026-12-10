from __future__ import annotations

import json
from pathlib import Path

import pytest

from mailattic.cli import main
from mailattic.models import PstSource, build_normalized_message
from mailattic.storage import connect_database, initialize_database, persist_message


@pytest.fixture
def database(tmp_path: Path) -> Path:
    db = initialize_database(tmp_path / "history.db")
    source_path = Path("C:/mail/example.pst")
    source = PstSource(path=source_path, input_mode="file", requested_from=source_path)
    conn = connect_database(db)
    try:
        for index, sent_at in enumerate(
            (
                "2025-12-31T23:59:59+08:00",
                "2026-01-01T00:00:00+08:00",
                "2026-01-02T23:59:59+08:00",
                "2026-01-03T00:00:00+08:00",
            )
        ):
            message = build_normalized_message(
                {
                    "subject": f"Example {index}",
                    "sender": {"email": "person@example.test"},
                    "to": [{"email": "reader@example.test"}],
                    "sent_at": sent_at,
                    "body_text": "Example",
                    "message_id": f"<example-{index}@example.test>",
                },
                source=source,
                folder_path="Inbox",
                logical_locator=f"Inbox/{index}",
            )
            persist_message(conn, message)
        conn.commit()
    finally:
        conn.close()
    return db


def run_cli(database: Path, *flags: str) -> int:
    return main(
        [
            "contact-history",
            "--domain",
            "example.test",
            "--database",
            str(database),
            "--format",
            "json",
            *flags,
        ]
    )


@pytest.mark.parametrize(
    ("start", "end"), [("2026-01-01", "2026-01-02"), ("2026-1-1", "2026-1-2")]
)
@pytest.mark.parametrize(
    ("bounds", "expected_count"), [("from", 3), ("to", 3), ("both", 2)]
)
def test_date_aliases_include_taipei_day_boundaries(
    database, capsys, start, end, bounds, expected_count
):
    shared_flags = []
    old_flags = []
    if bounds in ("from", "both"):
        shared_flags.extend(("--from-date", start))
        old_flags.extend(("--date-from", start))
    if bounds in ("to", "both"):
        shared_flags.extend(("--to-date", end))
        old_flags.extend(("--date-to", end))
    assert run_cli(database, *shared_flags) == 0
    shared = json.loads(capsys.readouterr().out)
    assert run_cli(database, *old_flags) == 0
    old = json.loads(capsys.readouterr().out)
    assert shared == old
    assert shared["total_messages"] == expected_count


@pytest.mark.parametrize(
    ("first", "second"),
    [("--from-date", "--date-from"), ("--to-date", "--date-to")],
)
def test_conflicting_aliases_fail_before_opening_database(
    tmp_path, capsys, first, second
):
    missing_db = tmp_path / "missing" / "history.db"
    with pytest.raises(SystemExit) as result:
        run_cli(missing_db, first, "2026-01-01", second, "2026-01-02")
    assert result.value.code == 2
    error = capsys.readouterr().err
    assert first in error and second in error
    assert not missing_db.exists()


@pytest.mark.parametrize(
    ("first", "second"),
    [("--from-date", "--date-from"), ("--to-date", "--date-to")],
)
def test_equal_alias_values_succeed(database, first, second):
    assert run_cli(database, first, "2026-01-01", second, "2026-01-01") == 0


@pytest.mark.parametrize(
    "flag", ["--from-date", "--date-from", "--to-date", "--date-to"]
)
def test_bad_date_names_used_flag(database, capsys, flag):
    assert run_cli(database, flag, "not-a-date") == 2
    assert flag in capsys.readouterr().err
