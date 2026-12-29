"""Maintenance scripts must not carry their own default mail database (#263).

Every entry point resolves the database as ``--database`` > ``MAILATTIC_DB`` >
the config file. A script that falls back to a path of its own silently works on
another database, so a database file name written in a script fails here unless
it is listed below with the reason it is not the mail database.
"""

import ast
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
# A string that ends in a database file name, with or without a SQLite URI query.
DATABASE_NAME = re.compile(r"\.(?:db|sqlite3?)(?:\?.*)?$", re.IGNORECASE)

# (script, literal) -> why this database file is not a default for the mail database.
NOT_A_MAIL_DATABASE_DEFAULT = {
    ("scripts/body_rederive_apply.py", "{stem}-apply-preimage.db"): (
        "restore sidecar, written next to the --stage file the caller names"
    ),
    ("scripts/body_rederive_stage.py", "message-id-fallback.db"): (
        "temporary lookup store inside the work directory of the --stage file"
    ),
    ("scripts/build_probe_fixture_db.py", "probe-fixture.db"): (
        "synthetic fixture that this script generates"
    ),
    ("scripts/verify_real_mail.py", "scratch.db"): (
        "scratch store in the run's own folder, deleted when the run ends"
    ),
}


def _database_literals(source: str) -> list[tuple[int, str]]:
    """Line and text of each database file name in code; docstrings do not count."""
    tree = ast.parse(source)
    docstrings = {
        id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)
    }
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and DATABASE_NAME.search(node.value)
    ]


def _tracked_scripts() -> list[str]:
    # Tracked files only: gitignored one-off scripts exist on some machines, and
    # scanning the directory would give a different result there than in CI.
    return subprocess.run(
        ["git", "ls-files", "--", "scripts/*.py"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.splitlines()


@pytest.mark.parametrize(
    "source",
    [
        pytest.param('DB = REPO_ROOT / "mailattic.db"', id="repo-root"),
        pytest.param('DB = f"{REPO_ROOT}/mailattic.db"', id="f-string"),
        pytest.param('DB = r"C:\\somewhere\\mailattic.db"', id="absolute-path"),
        pytest.param('p.add_argument("--database", default="mail.db")', id="argparse"),
        pytest.param('DB = "file:/srv/mailattic.db?mode=ro"', id="sqlite-uri"),
    ],
)
def test_a_database_path_written_in_code_is_found(source: str) -> None:
    assert [line for line, _ in _database_literals(source)] == [1]


def test_usage_text_naming_a_database_is_not_a_default() -> None:
    assert _database_literals('"""Run with --database copy.db"""') == []


def test_tracked_scripts_define_no_mail_database_default() -> None:
    found = {
        (script, literal): line
        for script in _tracked_scripts()
        for line, literal in _database_literals(
            (REPO_ROOT / script).read_text(encoding="utf-8")
        )
    }
    assert found, "The scan found nothing, not even the listed exceptions."

    offenders = [
        f"{script}:{line}: {literal!r}"
        for (script, literal), line in found.items()
        if (script, literal) not in NOT_A_MAIL_DATABASE_DEFAULT
    ]
    assert not offenders, (
        "Resolve the database as --database > MAILATTIC_DB > config instead of a "
        "path in the script; if this is not the mail database, list it in "
        "NOT_A_MAIL_DATABASE_DEFAULT with the reason:\n" + "\n".join(offenders)
    )

    stale = sorted(NOT_A_MAIL_DATABASE_DEFAULT.keys() - found.keys())
    assert not stale, f"Exceptions that match nothing any more, remove them: {stale}"
