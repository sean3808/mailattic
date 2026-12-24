"""Every file that states the minimum Python version states the same one (#263).

``requires-python`` in ``pyproject.toml`` is the source. Raising it once left
``CONTRIBUTING.md`` behind (#205), so each copy is compared with it here.
"""

import re
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LOWER_BOUND = re.compile(r">=\s*(3\.\d+(?:\.\d+)?)")
PYTHON_VERSION = re.compile(r"(?<![\d.])3\.\d+(?:\.\d+)?(?!\d)")
SCRIPT_REQUIRES = re.compile(r"^# requires-python = \"(?P<spec>[^\"]*)\"", re.MULTILINE)

# Skill script -> (its own lower minimum, why it is allowed to differ).
LOWER_SKILL_SCRIPT_FLOORS = {
    "skills/mailattic/scripts/ball-in-court.py": (
        "3.13",
        "standalone script run from other projects: it only reads the JSON that "
        "`bes` prints, so the mail-parsing bugs behind the project minimum "
        "do not reach it",
    ),
}


def _read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def _lower_bound(spec: str, relative_path: str) -> str:
    match = LOWER_BOUND.search(spec)
    assert match, f"{relative_path}: no `>=` Python lower bound in {spec!r}"
    return match.group(1)


def _project_floor() -> str:
    project = tomllib.loads(_read("pyproject.toml"))["project"]
    return _lower_bound(project["requires-python"], "pyproject.toml")


@pytest.mark.parametrize(
    "relative_path", ["README.md", "README.zh-TW.md", "CONTRIBUTING.md"]
)
def test_documented_minimum_matches_pyproject(relative_path: str) -> None:
    floor = _project_floor()
    series = floor.rsplit(".", 1)[0] if floor.count(".") == 2 else floor
    stated = [
        (number, versions)
        for number, line in enumerate(_read(relative_path).splitlines(), start=1)
        if "python" in line.lower() and (versions := PYTHON_VERSION.findall(line))
    ]
    assert stated, f"{relative_path}: states no minimum Python version"

    # A line names the minimum first and may then name its series ("3.13.14 or a
    # later 3.13 release").
    wrong = [
        f"{relative_path}:{number}: {versions}"
        for number, versions in stated
        if versions[0] != floor or not set(versions) <= {floor, series}
    ]
    assert not wrong, f"pyproject.toml requires >={floor}, but:\n" + "\n".join(wrong)


def test_python_version_file_matches_pyproject() -> None:
    stated = _lower_bound(_read(".python-version"), ".python-version")
    assert stated == _project_floor(), ".python-version differs from pyproject.toml"


def test_skill_scripts_match_pyproject_or_are_listed() -> None:
    scripts = subprocess.run(
        ["git", "ls-files", "--", "skills/mailattic/scripts/*.py"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.splitlines()
    stated = {
        script: _lower_bound(match["spec"], script)
        for script in scripts
        if (match := SCRIPT_REQUIRES.search(_read(script)))
    }
    floor = _project_floor()
    differing = {script: found for script, found in stated.items() if found != floor}
    listed = {script: low for script, (low, _) in LOWER_SKILL_SCRIPT_FLOORS.items()}
    assert differing == listed, (
        f"Skill scripts whose minimum differs from pyproject.toml ({floor}) must be "
        "exactly the ones in LOWER_SKILL_SCRIPT_FLOORS"
    )
