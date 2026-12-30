"""`bes skill-path`: where the `mailattic` skill of this bes is."""

from __future__ import annotations

from pathlib import Path

import pytest

from mailattic import cli

REPO_SKILL = Path(__file__).resolve().parent.parent / "skills" / "mailattic"


def _package_with_skill(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    package = root / "site-packages" / "mailattic"
    skill = package / "skills" / "mailattic"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("installed\n", encoding="utf-8")
    monkeypatch.setattr(cli, "__file__", str(package / "cli.py"))
    return skill


def test_an_editable_install_prints_the_checkout_folder_from_any_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MAILATTIC_READONLY", "1")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.delenv("MAILATTIC_DB", raising=False)

    assert cli.main(["skill-path"]) == 0

    assert capsys.readouterr().out == f"{REPO_SKILL}\n"
    assert list(tmp_path.iterdir()) == []


def test_an_installed_bes_prints_the_folder_inside_the_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skill = _package_with_skill(monkeypatch, tmp_path)

    assert cli.main(["skill-path"]) == 0

    assert capsys.readouterr().out == f"{skill.resolve()}\n"


def test_a_missing_skill_folder_fails_with_a_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skill = _package_with_skill(monkeypatch, tmp_path)
    (skill / "SKILL.md").unlink()

    assert cli.main(["skill-path"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "skill folder of this bes is missing" in captured.err
