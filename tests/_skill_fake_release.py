"""Build fake released executables for skill-script subprocess tests."""

from pathlib import Path


def make_fake_release(
    path_dir: Path, bes_commands: str, *, with_worktree_decoys: bool = False
) -> None:
    released = path_dir / "released bin" if with_worktree_decoys else path_dir
    if with_worktree_decoys:
        released.mkdir()
        # uv run can prepend a working-tree virtualenv. It must not supply BES.
        (path_dir / "bes.cmd").write_text("@echo off\necho UNRELEASED\nexit /b 9\n")
        poison = path_dir / "mailattic"
        poison.mkdir()
        (poison / "__init__.py").write_text(
            "raise RuntimeError('working tree imported')"
        )
    (released / "bes.cmd").write_text(f"@echo off\n{bes_commands}", encoding="utf-8")
    (path_dir / "uv.cmd").write_text(f"@echo off\necho {released}\n", encoding="utf-8")
