"""What the wheel carries: the `bes --version` label and the `mailattic` skill."""

from __future__ import annotations

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from mailattic import cli
from tests._pwsh_support import (
    git_env_without_auto_maintenance,
    ps_quote,
    run_pwsh_command,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
TAG = "bes-v2026.07.18.1"


def _version_output(capsys: pytest.CaptureFixture[str]) -> str:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--version"])
    assert exit_info.value.code == 0
    return capsys.readouterr().out.strip()


def _install_label(monkeypatch: pytest.MonkeyPatch, package: Path, label: str) -> None:
    (package / "build_label.txt").write_text(f"{label}\n", encoding="utf-8")
    monkeypatch.setattr(cli, "__file__", str(package / "cli.py"))


def test_version_prints_the_release_of_the_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_label(monkeypatch, tmp_path, TAG)

    assert _version_output(capsys) == TAG


def test_version_without_a_build_record_says_it_is_not_a_release(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _version_output(capsys) == "unreleased (no build record)"


def test_version_runs_in_read_only_mode_without_config_or_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MAILATTIC_READONLY", "1")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.delenv("MAILATTIC_DB", raising=False)

    assert _version_output(capsys) == "unreleased (no build record)"
    assert list(tmp_path.iterdir()) == []


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=git_env_without_auto_maintenance(),
    ).stdout.strip()


def _script_label(repo: Path, extra: str = "") -> str:
    result = run_pwsh_command(
        f". {ps_quote(REPO_ROOT / 'scripts' / 'build-label.ps1')}; "
        f"Get-BesBuildLabel -RepoRoot {ps_quote(repo)} {extra}",
        env=git_env_without_auto_maintenance(),
        bypass_execution_policy=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_install_script_label_follows_the_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Label Test")
    _git(repo, "config", "user.email", "label-test@example.invalid")
    (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "one")
    commit = _git(repo, "rev-parse", "--short=12", "HEAD")

    assert _script_label(repo) == f"unreleased (commit {commit})"
    assert _script_label(repo, f"-Tag {TAG}") == TAG

    _git(repo, "tag", TAG)
    assert _script_label(repo) == TAG

    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")
    assert _script_label(repo) == f"unreleased (commit {commit}, uncommitted changes)"


def _source_copy(target: Path) -> Path:
    """The files a build reads, without the repository around them."""
    target.mkdir()
    for name in ("pyproject.toml", "hatch_build.py", "README.md", ".gitignore"):
        shutil.copy2(REPO_ROOT / name, target / name)
    ignore = shutil.ignore_patterns("__pycache__")
    for name in ("src", "skills"):
        shutil.copytree(REPO_ROOT / name, target / name, ignore=ignore)
    return target


def _build_wheel(source: Path, out: Path, label: str | None) -> zipfile.ZipFile:
    env = {k: v for k, v in os.environ.items() if k != "MAILATTIC_BUILD_LABEL"}
    if label:
        env["MAILATTIC_BUILD_LABEL"] = label
    # Plain `uv build`: sdist first, then the wheel from the sdist.
    subprocess.run(
        ["uv", "build", "--out-dir", str(out)],
        cwd=source,
        env=env,
        check=True,
        capture_output=True,
    )
    (wheel,) = out.glob("*.whl")
    return zipfile.ZipFile(wheel)


@pytest.mark.release
@pytest.mark.slow
def test_built_wheel_carries_the_label_and_the_skill_and_leaves_no_file_behind(
    tmp_path: Path,
) -> None:
    source = _source_copy(tmp_path / "source")
    skill = source / "skills" / "mailattic"
    released = {
        f"mailattic/skills/mailattic/{path.relative_to(skill).as_posix()}": (
            path.read_bytes()
        )
        for path in skill.rglob("*")
        if path.is_file()
    }
    # Local files git ignores must stay out of the wheel.
    (skill / ".env").write_text("SECRET=1\n", encoding="utf-8")
    cache = skill / "scripts" / "__pycache__"
    cache.mkdir()
    (cache / "ball-in-court.cpython-313.pyc").write_bytes(b"cache")
    before = sorted(source.rglob("*"))

    with _build_wheel(source, tmp_path / "labelled", TAG) as wheel:
        assert wheel.read("mailattic/build_label.txt").decode().strip() == TAG
        packaged = {
            name: wheel.read(name)
            for name in wheel.namelist()
            if name.startswith("mailattic/skills/")
        }
        assert packaged == released
    with _build_wheel(source, tmp_path / "plain", None) as wheel:
        assert "mailattic/build_label.txt" not in wheel.namelist()
    assert sorted(source.rglob("*")) == before
