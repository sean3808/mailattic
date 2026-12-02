"""Contract guards for GitHub Actions workflows."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

_SHA_PIN_LINE = re.compile(
    r"^\s*-?\s*uses:\s*[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[^\s@#]+)?@[0-9a-f]{40}\s+#\s+v\S+"
)
_SHA_PIN_REF = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[^\s@#]+)?@[0-9a-f]{40}$"
)


def test_pr_contract_skips_dependabot_pr_author() -> None:
    """PR Contract structure job skips draft PRs and Dependabot PRs (#148)."""
    workflow = yaml.safe_load(
        (WORKFLOWS_DIR / "pr-contract.yml").read_text(encoding="utf-8")
    )
    condition = workflow["jobs"]["structure"]["if"]
    assert "github.event.pull_request.draft == false" in condition
    assert "github.event.pull_request.user.login != 'dependabot[bot]'" in condition


def test_all_workflow_actions_are_pinned_to_commit_sha() -> None:
    """Every `uses:` in .github/workflows/ pins a 40-hex SHA with `# v...` (#151)."""
    workflow_files = sorted(
        list(WORKFLOWS_DIR.glob("*.yml")) + list(WORKFLOWS_DIR.glob("*.yaml"))
    )
    assert workflow_files, "Expected at least one workflow file"

    for path in workflow_files:
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        jobs = data.get("jobs", {})
        for job_name, job in jobs.items():
            for step in job.get("steps", []):
                uses = step.get("uses")
                if uses is not None:
                    assert _SHA_PIN_REF.match(uses), (
                        f"{path.name} job {job_name!r}: `uses: {uses}` "
                        "must pin a 40-char commit SHA"
                    )

        for lineno, line in enumerate(text.splitlines(), start=1):
            if re.match(r"^\s*-?\s*uses:", line):
                assert _SHA_PIN_LINE.match(line), (
                    f"{path.name}:{lineno}: `{line.strip()}` "
                    "must pin a 40-char SHA with `# v...` comment"
                )
