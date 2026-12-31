"""Outside agent skills stay out of version control."""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENT_SKILLS = ".agents/skills"


def _git(*args: str) -> list[str]:
    output = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [line for line in output.splitlines() if line]


def test_no_skills_under_agents_skills_are_tracked() -> None:
    """Outside skills are never vendored into this public repo."""
    tracked = _git("ls-files", "--", AGENT_SKILLS)
    assert tracked == [], f"tracked path(s) under {AGENT_SKILLS}: {tracked}"
