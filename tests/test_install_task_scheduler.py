"""Tests for scripts/install-task-scheduler.ps1: which database the daily task syncs.

The installer runs for real in a ``pwsh`` child whose ``schtasks`` is shadowed by
a function that keeps the XML instead of registering it. No test creates, changes
or deletes a scheduled task.
"""

from __future__ import annotations

import ctypes
import json
import uuid
import xml.etree.ElementTree as ET
from ctypes import wintypes
from pathlib import Path

import pytest

from mailattic import cli
from tests._pwsh_support import ps_quote, run_pwsh_command

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install-task-scheduler.ps1"
_TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

# Functions take precedence over cmdlets and applications, and the script called
# with `&` inherits them. The New-Object shadow answers the elevation check only.
_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$env:PATH = ''
function New-Object {
    param([string]$TypeName, [object[]]$ArgumentList)
    if ($TypeName -eq 'Security.Principal.WindowsPrincipal') {
        $member = @{ MemberType = 'ScriptMethod'; Name = 'IsInRole'; Value = { $true } }
        return [pscustomobject]@{} | Add-Member @member -PassThru
    }
    Microsoft.PowerShell.Utility\New-Object @PSBoundParameters
}
function schtasks {
    $call = @($args)
    $xml = $call[[array]::IndexOf($call, '/xml') + 1]
    Copy-Item -LiteralPath $xml -Destination $xmlOut
    ConvertTo-Json $call | Set-Content -LiteralPath $callOut -Encoding utf8
    $global:LASTEXITCODE = 0
}
Set-Alias -Name schtasks.exe -Value schtasks
if ((Get-Command schtasks).CommandType -ne 'Function') { throw 'not shadowed' }
"""


def _install(tmp_path: Path, db_path: str | None = None) -> tuple[str, str]:
    """Run the installer; return the captured task's (Command, Arguments)."""
    bes = tmp_path / "bes.exe"
    bes.touch()
    xml_out = tmp_path / "task.xml"
    call_out = tmp_path / "schtasks-call.json"
    # Unique names: a failed interception can never overwrite the real task.
    unique = uuid.uuid4().hex
    task_name, task_folder = f"test-task-{unique}", f"test-folder-{unique}"
    command = (
        f"$xmlOut = {ps_quote(xml_out)}; $callOut = {ps_quote(call_out)}\n"
        f"{_HARNESS}"
        f"& {ps_quote(INSTALL_SCRIPT)} -TaskName {task_name} "
        f"-TaskFolder {task_folder} -BesPath {ps_quote(bes)}"
    )
    if db_path is not None:
        command += f" -DbPath {ps_quote(db_path)}"

    result = run_pwsh_command(command, timeout=120, bypass_execution_policy=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert call_out.exists(), "schtasks was not intercepted"
    call = json.loads(call_out.read_text(encoding="utf-8-sig"))
    assert call[0] == "/create"
    assert f"\\{task_folder}\\{task_name}" in call
    exec_node = ET.parse(xml_out).getroot().find("t:Actions/t:Exec", _TASK_NS)
    assert exec_node is not None
    assert exec_node.findtext("t:Command", namespaces=_TASK_NS) == str(bes)
    arguments = exec_node.findtext("t:Arguments", namespaces=_TASK_NS)
    assert arguments is not None
    return str(bes), arguments


def _split_windows_command_line(command: str, arguments: str) -> list[str]:
    """Split the task's Arguments the way the launched process receives them."""
    shell32 = ctypes.windll.shell32
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    count = ctypes.c_int()
    argv = shell32.CommandLineToArgvW(f'"{command}" {arguments}', ctypes.byref(count))
    assert argv
    try:
        return [argv[index] for index in range(1, count.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)


class _SyncReached(Exception):
    pass


def _synced_database(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> Path:
    """Run ``bes`` with the task's argv; return the database the sync receives."""
    received: list[Path] = []

    def _record(*, database_path: Path, **_kwargs: object) -> None:
        received.append(database_path)
        raise _SyncReached

    monkeypatch.setattr(cli, "run_sync_imap", _record)
    with pytest.raises(_SyncReached):
        cli.main(argv)
    return received[0]


def _write_config(path: Path, database: Path) -> Path:
    path.write_text(f"database = {json.dumps(str(database))}\n", encoding="utf-8")
    return path


def test_task_without_db_path_follows_the_config_at_run_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command, arguments = _install(tmp_path)

    assert arguments == "sync-imap"
    argv = _split_windows_command_line(command, arguments)
    config = tmp_path / "config.toml"
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    for name in ("first.db", "second.db"):
        _write_config(config, tmp_path / name)
        assert _synced_database(monkeypatch, argv) == tmp_path / name
    monkeypatch.setenv("MAILATTIC_DB", str(tmp_path / "env.db"))
    assert _synced_database(monkeypatch, argv) == tmp_path / "env.db"


def test_task_with_db_path_stays_pinned_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = str(tmp_path / "My Mail & Archive" / "pinned.db")

    command, arguments = _install(tmp_path, pinned)

    argv = _split_windows_command_line(command, arguments)
    assert argv == ["sync-imap", "--database", pinned]
    config = _write_config(tmp_path / "config.toml", tmp_path / "configured.db")
    monkeypatch.setenv("MAILATTIC_CONFIG", str(config))
    monkeypatch.setenv("MAILATTIC_DB", str(tmp_path / "env.db"))
    assert _synced_database(monkeypatch, argv) == Path(pinned)
