"""Exercise the status query against fake GitHub responses."""

import json
import subprocess

from scripts import hosted_full_status as status


def _make_multi_run_fake_api(monkeypatch, runs_with_jobs):
    def fake_api(path):
        if "/workflows/" in path:
            return [{"workflow_runs": [run for run, _ in runs_with_jobs]}]
        for run, jobs in runs_with_jobs:
            if f"/runs/{run['id']}/jobs" in path:
                assert "filter=all" in path
                return [{"jobs": jobs}]
        raise AssertionError(path)

    monkeypatch.setattr(status, "api", fake_api)


def test_inspect_hosted_full_newest_run_wins_over_older_run(monkeypatch):
    _make_multi_run_fake_api(
        monkeypatch,
        [
            (
                {"id": 10, "html_url": "https://example.invalid/runs/10"},
                [
                    {
                        "id": 100,
                        "name": "hosted-full",
                        "status": "completed",
                        "conclusion": "failure",
                        "started_at": "2026-11-18T01:00:00Z",
                        "run_id": 10,
                        "run_attempt": 1,
                    }
                ],
            ),
            (
                {"id": 11, "html_url": "https://example.invalid/runs/11"},
                [
                    {
                        "id": 101,
                        "name": "hosted-full",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": "2026-11-18T02:00:00Z",
                        "run_id": 11,
                        "run_attempt": 1,
                    }
                ],
            ),
        ],
    )

    payload = status.inspect_hosted_full("owner/repo", "a" * 40)

    assert payload == {
        "state": "success",
        "conclusion": "success",
        "url": "https://example.invalid/runs/11",
        "run_id": 11,
        "run_attempt": 1,
    }


def test_inspect_hosted_full_failed_attempt_1_then_success_attempt_2(monkeypatch):
    _make_multi_run_fake_api(
        monkeypatch,
        [
            (
                {"id": 20, "html_url": "https://example.invalid/runs/20"},
                [
                    {
                        "id": 201,
                        "name": "hosted-full",
                        "status": "completed",
                        "conclusion": "failure",
                        "started_at": "2026-11-18T01:00:00Z",
                        "run_id": 20,
                        "run_attempt": 1,
                    },
                    {
                        "id": 202,
                        "name": "hosted-full",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": "2026-11-18T02:00:00Z",
                        "run_id": 20,
                        "run_attempt": 2,
                    },
                ],
            )
        ],
    )

    payload = status.inspect_hosted_full("owner/repo", "a" * 40)

    assert payload["state"] == "success"
    assert payload["run_attempt"] == 2
    assert payload["url"] == "https://example.invalid/runs/20"


def test_inspect_hosted_full_success_attempt_1_then_in_progress_attempt_2(
    monkeypatch,
):
    _make_multi_run_fake_api(
        monkeypatch,
        [
            (
                {"id": 30, "html_url": "https://example.invalid/runs/30"},
                [
                    {
                        "id": 301,
                        "name": "hosted-full",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": "2026-11-18T01:00:00Z",
                        "completed_at": "2026-11-18T01:05:00Z",
                        "run_id": 30,
                        "run_attempt": 1,
                    },
                    {
                        "id": 302,
                        "name": "hosted-full",
                        "status": "in_progress",
                        "conclusion": None,
                        "started_at": "2026-11-18T02:00:00Z",
                        "run_id": 30,
                        "run_attempt": 2,
                    },
                ],
            )
        ],
    )

    payload = status.inspect_hosted_full("owner/repo", "a" * 40)
    assert payload["state"] == "in_progress"
    assert payload["run_attempt"] == 2


def test_inspect_hosted_full_ignores_failing_other_jobs(monkeypatch):
    _make_multi_run_fake_api(
        monkeypatch,
        [
            (
                {"id": 40, "html_url": "https://example.invalid/runs/40"},
                [
                    {
                        "id": 401,
                        "name": "static",
                        "status": "completed",
                        "conclusion": "failure",
                        "started_at": "2026-11-18T03:00:00Z",
                        "run_id": 40,
                        "run_attempt": 1,
                    },
                    {
                        "id": 402,
                        "name": "hosted-full",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": "2026-11-18T02:00:00Z",
                        "run_id": 40,
                        "run_attempt": 1,
                    },
                ],
            )
        ],
    )

    payload = status.inspect_hosted_full("owner/repo", "a" * 40)

    assert payload["state"] == "success"


def test_inspect_hosted_full_no_runs_returns_not_found(monkeypatch):
    _make_multi_run_fake_api(monkeypatch, [])

    payload = status.inspect_hosted_full("owner/repo", "a" * 40)

    assert payload == {
        "state": "not_found",
        "conclusion": None,
        "url": None,
        "run_id": None,
        "run_attempt": None,
    }


def test_cli_prints_the_status_and_fails_loud_on_gh_error(monkeypatch, capsys):
    monkeypatch.setattr(status, "_repo_name_with_owner", lambda: "owner/repo")
    _make_multi_run_fake_api(
        monkeypatch,
        [
            (
                {"id": 1, "html_url": "https://example.invalid/runs/1"},
                [
                    {
                        "id": 42,
                        "name": "hosted-full",
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": "2026-11-18T02:00:00Z",
                        "run_id": 1,
                        "run_attempt": 1,
                    }
                ],
            )
        ],
    )

    assert status.main(["--commit", "b" * 40]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "state": "success",
        "conclusion": "success",
        "url": "https://example.invalid/runs/1",
        "run_id": 1,
        "run_attempt": 1,
    }

    def fail_api(_path):
        raise subprocess.CalledProcessError(1, ["gh", "api"])

    monkeypatch.setattr(status, "api", fail_api)
    assert status.main(["--commit", "b" * 40]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Cannot read hosted-full status" in captured.err
