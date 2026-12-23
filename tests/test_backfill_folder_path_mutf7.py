"""Tests for scripts/backfill_folder_path_mutf7.py.

Covers the acceptance criteria in
openspec/changes/add-mutf7-folder-codec/tasks.md task 4.1 and design.md
Decision 4: dry-run reports the affected IMAP-sourced rows without writing,
a confirmed run repairs `folder_path` / `pst_source` / `logical_locator`
(only the folder-name segment), a second confirmed run is a no-op, and a
PST-sourced row is never touched even when its folder text resembles a
modified UTF-7 shift sequence.

Uses a temporary SQLite database built from the real schema
(`initialize_database`); this test never opens the real
mailattic.db.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import backfill_folder_path_mutf7 as script_module  # noqa: E402
from backfill_folder_path_mutf7 import (  # noqa: E402
    compute_backfill_plan,
    run_backfill,
)

from mailattic.storage import (  # noqa: E402
    connect_database,
    initialize_database,
)

_WIRE_FOLDER = "&W8RO9lCZTv0-"
_DISPLAY_FOLDER = "寄件備份"


def _insert_message(
    db_path: Path,
    *,
    dedup_key: str,
    pst_source: str,
    folder_path: str,
    logical_locator: str,
) -> int:
    conn = connect_database(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO messages (
                subject, sender_email, body_text, pst_source, folder_path,
                logical_locator, dedup_key, recipient_search_text
            ) VALUES (?, ?, '', ?, ?, ?, ?, '')
            """,
            (
                f"fixture for {dedup_key}",
                "someone@example.com",
                pst_source,
                folder_path,
                logical_locator,
                dedup_key,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _fetch_row(db_path: Path, db_id: int) -> dict:
    conn = connect_database(db_path)
    try:
        row = conn.execute(
            "SELECT folder_path, pst_source, logical_locator FROM messages "
            "WHERE id = ?",
            [db_id],
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


@pytest.fixture
def db_with_imap_row(tmp_path: Path) -> tuple[Path, int]:
    db_path = tmp_path / "fixture.db"
    initialize_database(db_path)
    db_id = _insert_message(
        db_path,
        dedup_key="imap-row-dedup",
        pst_source=f"imap:sean3808@mailattic.test:{_WIRE_FOLDER}",
        folder_path=_WIRE_FOLDER,
        logical_locator=f"{_WIRE_FOLDER}/uid-1.eml",
    )
    return db_path, db_id


def test_dry_run_reports_but_does_not_write(
    db_with_imap_row: tuple[Path, int],
) -> None:
    db_path, db_id = db_with_imap_row

    exit_code = run_backfill(db_path, confirm=False)

    assert exit_code == 0
    row = _fetch_row(db_path, db_id)
    assert row["folder_path"] == _WIRE_FOLDER
    assert row["pst_source"] == f"imap:sean3808@mailattic.test:{_WIRE_FOLDER}"
    assert row["logical_locator"] == f"{_WIRE_FOLDER}/uid-1.eml"


def test_compute_backfill_plan_reports_the_eligible_row(
    db_with_imap_row: tuple[Path, int],
) -> None:
    db_path, db_id = db_with_imap_row
    conn = connect_database(db_path)
    try:
        rows_scanned, plans, skipped = compute_backfill_plan(conn)
    finally:
        conn.close()

    assert rows_scanned == 1
    assert len(plans) == 1
    assert plans[0].row_id == db_id
    assert plans[0].new_folder_path == _DISPLAY_FOLDER
    assert skipped == []


def test_confirm_repairs_all_three_columns(
    db_with_imap_row: tuple[Path, int],
) -> None:
    db_path, db_id = db_with_imap_row

    exit_code = run_backfill(db_path, confirm=True)

    assert exit_code == 0
    row = _fetch_row(db_path, db_id)
    assert row["folder_path"] == _DISPLAY_FOLDER
    assert row["pst_source"] == f"imap:sean3808@mailattic.test:{_DISPLAY_FOLDER}"
    assert row["logical_locator"] == f"{_DISPLAY_FOLDER}/uid-1.eml"
    # Only the folder segment changed — the account and the message-path
    # segment survive intact.
    assert row["pst_source"].startswith("imap:sean3808@mailattic.test:")
    assert row["logical_locator"].endswith("/uid-1.eml")


def test_second_confirmed_run_is_idempotent(
    db_with_imap_row: tuple[Path, int],
) -> None:
    db_path, db_id = db_with_imap_row

    first_exit = run_backfill(db_path, confirm=True)
    assert first_exit == 0
    row_after_first = _fetch_row(db_path, db_id)

    second_exit = run_backfill(db_path, confirm=True)
    assert second_exit == 0
    row_after_second = _fetch_row(db_path, db_id)

    assert row_after_second == row_after_first
    assert row_after_second["folder_path"] == _DISPLAY_FOLDER


def test_inconsistent_pst_source_shape_leaves_the_whole_row_untouched(
    tmp_path: Path,
) -> None:
    """A row whose `pst_source` does not end with the folder-name segment
    stored in `folder_path` (unexpected shape) must be left completely
    untouched -- `folder_path` included -- rather than partially repaired,
    and reported as a skipped row (Codex semantic review, all-or-nothing
    repair)."""
    db_path = tmp_path / "fixture.db"
    initialize_database(db_path)
    unexpected_pst_source = (
        f"imap:sean3808@mailattic.test:{_WIRE_FOLDER}-unexpected-suffix"
    )
    db_id = _insert_message(
        db_path,
        dedup_key="inconsistent-row-dedup",
        pst_source=unexpected_pst_source,
        folder_path=_WIRE_FOLDER,
        logical_locator=f"{_WIRE_FOLDER}/uid-2.eml",
    )

    conn = connect_database(db_path)
    try:
        rows_scanned, plans, skipped = compute_backfill_plan(conn)
    finally:
        conn.close()

    assert rows_scanned == 1
    assert plans == []
    assert len(skipped) == 1
    assert skipped[0].row_id == db_id

    confirmed_exit = run_backfill(db_path, confirm=True)
    assert confirmed_exit == 0
    row = _fetch_row(db_path, db_id)
    assert row["folder_path"] == _WIRE_FOLDER
    assert row["pst_source"] == unexpected_pst_source
    assert row["logical_locator"] == f"{_WIRE_FOLDER}/uid-2.eml"


def test_pst_source_folder_segment_must_match_folder_path_exactly(
    tmp_path: Path,
) -> None:
    """A `pst_source` whose folder segment merely ENDS WITH `folder_path`, but
    is not exactly it, must leave the whole row untouched.

    `imap:<account>:prefix&W8RO9lCZTv0-` ends with the wire folder name, but
    its folder segment is `prefix&W8RO9lCZTv0-`, not `&W8RO9lCZTv0-`. A
    trailing-substring match would rewrite it to `imap:<account>:prefix寄件備份`
    while setting `folder_path` to `寄件備份`, leaving the row permanently
    inconsistent (Codex semantic review). The suffix match is anchored on the
    ':' separator to prevent exactly this.
    """
    db_path = tmp_path / "fixture.db"
    initialize_database(db_path)
    # Two shapes whose folder segment merely ENDS WITH folder_path: one plain,
    # one where the extra text is itself colon-separated (which a ':'-anchored
    # suffix match would still have accepted).
    prefixed_pst_source = f"imap:sean3808@mailattic.test:prefix{_WIRE_FOLDER}"
    colon_prefixed_pst_source = f"imap:sean3808@mailattic.test:prefix:{_WIRE_FOLDER}"
    plain_id = _insert_message(
        db_path,
        dedup_key="prefixed-folder-segment-dedup",
        pst_source=prefixed_pst_source,
        folder_path=_WIRE_FOLDER,
        logical_locator=f"{_WIRE_FOLDER}/uid-3.eml",
    )
    colon_id = _insert_message(
        db_path,
        dedup_key="colon-prefixed-folder-segment-dedup",
        pst_source=colon_prefixed_pst_source,
        folder_path=_WIRE_FOLDER,
        logical_locator=f"{_WIRE_FOLDER}/uid-4.eml",
    )

    assert run_backfill(db_path, confirm=True) == 0

    plain_row = _fetch_row(db_path, plain_id)
    assert plain_row["folder_path"] == _WIRE_FOLDER
    assert plain_row["pst_source"] == prefixed_pst_source
    assert plain_row["logical_locator"] == f"{_WIRE_FOLDER}/uid-3.eml"

    colon_row = _fetch_row(db_path, colon_id)
    assert colon_row["folder_path"] == _WIRE_FOLDER
    assert colon_row["pst_source"] == colon_prefixed_pst_source
    assert colon_row["logical_locator"] == f"{_WIRE_FOLDER}/uid-4.eml"


def test_pst_sourced_row_is_never_touched(tmp_path: Path) -> None:
    """A PST-sourced row whose folder name merely resembles a shift sequence
    must never be rewritten, in dry-run or confirmed mode."""
    db_path = tmp_path / "fixture.db"
    initialize_database(db_path)
    # `&W8RO9lCZTv0-` decodes to a real value, so it is a strong stand-in for
    # "text that resembles a modified UTF-7 shift sequence" while still being
    # something the codec would happily decode if given the chance.
    pst_folder = f"Inbox/{_WIRE_FOLDER}"
    db_id = _insert_message(
        db_path,
        dedup_key="pst-row-dedup",
        pst_source=r"D:\mail\archive_2020-2023.pst",
        folder_path=pst_folder,
        logical_locator=f"{pst_folder}/msg-1",
    )

    dry_run_exit = run_backfill(db_path, confirm=False)
    assert dry_run_exit == 0
    row = _fetch_row(db_path, db_id)
    assert row["folder_path"] == pst_folder

    confirmed_exit = run_backfill(db_path, confirm=True)
    assert confirmed_exit == 0
    row = _fetch_row(db_path, db_id)
    assert row["folder_path"] == pst_folder
    assert row["pst_source"] == r"D:\mail\archive_2020-2023.pst"
    assert row["logical_locator"] == f"{pst_folder}/msg-1"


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


def test_main_database_flag_wins_over_env_and_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_paths: list[Path],
) -> None:
    flag_db, env_db, _config_db = _database_and_config(tmp_path, monkeypatch)
    monkeypatch.setenv("MAILATTIC_DB", str(env_db))

    assert script_module.main(["--database", str(flag_db)]) == 0
    assert resolved_paths == [flag_db.resolve()]


def test_main_env_var_wins_over_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_paths: list[Path],
) -> None:
    _flag_db, env_db, _config_db = _database_and_config(tmp_path, monkeypatch)
    monkeypatch.setenv("MAILATTIC_DB", str(env_db))

    assert script_module.main([]) == 0
    assert resolved_paths == [env_db.resolve()]


@pytest.mark.parametrize("env_value", [None, "", "   "])
def test_main_reads_config_when_env_var_is_unset_or_blank(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_paths: list[Path],
    env_value: str | None,
) -> None:
    _flag_db, _env_db, config_db = _database_and_config(tmp_path, monkeypatch)
    if env_value is not None:
        monkeypatch.setenv("MAILATTIC_DB", env_value)

    assert script_module.main([]) == 0
    assert resolved_paths == [config_db.resolve()]


def test_main_fails_naming_the_missing_config_key(
    resolved_paths: list[Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The autouse fixture points MAILATTIC_CONFIG at a file that does not exist."""
    assert script_module.main([]) == 2

    error = capsys.readouterr().err
    assert "missing-config.toml" in error
    assert "required key database" in error
    assert resolved_paths == []


def test_main_refuses_a_missing_database_without_creating_it(
    tmp_path: Path,
    resolved_paths: list[Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "absent.db"

    assert script_module.main(["--database", str(missing)]) == 1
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
