"""Print the state of the newest hosted-full job on a commit, as JSON.

scripts/release.ps1 reads it before a release. It never waits for CI or starts it.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime

_QUEUED_STATUSES = {"queued", "waiting", "pending", "requested"}


def command(*args: str) -> str:
    return subprocess.run(
        args, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


def api(path: str) -> list:
    pages = json.loads(command("gh", "api", "--paginate", "--slurp", path))
    return pages


def _job_sort_key(job: dict[str, object]) -> tuple[datetime, int]:
    timestamp = (
        job.get("started_at") or job.get("created_at") or job.get("completed_at")
    )
    parsed = (
        datetime.fromisoformat(str(timestamp))
        if timestamp
        else datetime.min.replace(tzinfo=UTC)
    )
    raw_id = job.get("id", 0)
    return (parsed, int(raw_id) if isinstance(raw_id, int) else 0)


def inspect_hosted_full(repo: str, sha: str) -> dict[str, object]:
    """Return the status of the newest hosted-full job on sha."""
    runs = api(
        f"repos/{repo}/actions/workflows/ci.yml/runs?head_sha={sha}&per_page=100"
    )
    candidates: list[tuple[dict[str, object], dict[str, object]]] = []
    for page in runs:
        for run in page["workflow_runs"]:
            for job_page in api(
                f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100&filter=all"
            ):
                for job in job_page["jobs"]:
                    if job.get("name") == "hosted-full":
                        candidates.append((job, run))

    if not candidates:
        return {
            "state": "not_found",
            "conclusion": None,
            "url": None,
            "run_id": None,
            "run_attempt": None,
        }

    newest_job, newest_run = max(candidates, key=lambda item: _job_sort_key(item[0]))
    status = newest_job.get("status")
    conclusion = newest_job.get("conclusion")
    if status in _QUEUED_STATUSES:
        state = "queued"
    elif status == "in_progress":
        state = "in_progress"
    elif status == "completed" and conclusion == "success":
        state = "success"
    elif status == "completed":
        state = "failed"
    else:
        state = "queued"

    return {
        "state": state,
        "conclusion": conclusion,
        "url": newest_run.get("html_url") or newest_job.get("html_url"),
        "run_id": newest_job.get("run_id") or newest_run.get("id"),
        "run_attempt": newest_job.get("run_attempt"),
    }


def _repo_name_with_owner() -> str:
    return json.loads(command("gh", "repo", "view", "--json", "nameWithOwner"))[
        "nameWithOwner"
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", help="commit SHA to inspect; default: HEAD")
    args = parser.parse_args(argv)
    try:
        sha = args.commit or command("git", "rev-parse", "HEAD")
        payload = inspect_hosted_full(_repo_name_with_owner(), sha)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"Cannot read hosted-full status: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
