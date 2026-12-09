"""Exercise task installers without registering tasks or running real jobs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
INSTALLERS = ["install-scheduled-task.ps1", "install-backup-task.ps1"]


@pytest.fixture(params=["powershell", "pwsh"])
def shell(request: pytest.FixtureRequest) -> str:
    executable = shutil.which(request.param)
    if not executable:
        pytest.skip(f"{request.param} is not installed")
    return executable


def _ps_quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _run(
    shell: str, root: Path, script: str, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    harness = root / "harness.ps1"
    harness.write_text(script, encoding="utf-8-sig")
    return subprocess.run(
        [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(harness),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
        env=env,
    )


INSTALLER_MOCKS = r"""
$ErrorActionPreference = 'Stop'
$global:Calls = @()
$global:Result = $null
function Get-Command {
  [CmdletBinding()]
  param($Name, $CommandType)
  if ($CommandType -ne 'Application') { throw 'Only applications can be task executables' }
  foreach ($source in $global:CandidateSources) { [pscustomobject]@{Source=$source} }
}
function Get-ScheduledTask {
  [CmdletBinding()]
  param($TaskName, $TaskPath)
  if ($TaskPath -ne '\') { throw 'Expected root task path' }
  if ($global:Existing) { [pscustomobject]@{TaskName=$TaskName; TaskPath=$TaskPath} }
}
function New-ScheduledTaskAction {
  param($Execute, $Argument, $WorkingDirectory)
  [pscustomobject]@{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory}
}
function New-ScheduledTaskTrigger {
  param([switch]$Daily, [switch]$Weekly, [switch]$Once, $At, $DaysOfWeek,
        $RepetitionInterval, $RepetitionDuration)
  $global:Calls += 'trigger'
  [pscustomobject]@{Daily=[bool]$Daily; Weekly=[bool]$Weekly; At=$At; DaysOfWeek=$DaysOfWeek}
}
function New-ScheduledTaskSettingsSet {
  $global:Calls += 'settings'
  [pscustomobject]@{}
}
function New-ScheduledTaskPrincipal {
  $global:Calls += 'principal'
  [pscustomobject]@{}
}
function Set-ScheduledTask {
  [CmdletBinding()]
  param($TaskName, $TaskPath, $Action)
  $global:Calls += 'update'
  $global:Result = [pscustomobject]@{TaskName=$TaskName; TaskPath=$TaskPath; Action=$Action}
}
function Register-ScheduledTask {
  param($TaskName, $TaskPath, $Action, $Description, $Trigger, $Settings, $Principal)
  $global:Calls += 'register'
  $global:Result = [pscustomobject]@{
    TaskName=$TaskName; TaskPath=$TaskPath; Action=$Action; Trigger=$Trigger
  }
}
function Unregister-ScheduledTask { throw 'Must not remove an existing task' }
"""


def _installer_run(
    shell: str, root: Path, installer: str, *, existing: bool, candidates: list[Path]
) -> subprocess.CompletedProcess[str]:
    scripts = root / "repo with spaces" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPTS / installer, scripts / installer)
    (scripts / "sync.ps1").write_text("throw 'Sync must not be launched'", encoding="ascii")
    (scripts / "backup.ps1").write_text("throw 'Backup must not be launched'", encoding="ascii")
    parameters = "-TaskName 'Test task' -Time '04:45'"
    if installer == "install-backup-task.ps1":
        parameters += " -Dest 'D:\\Backup Folder' -KeepLast 7 -DbOnly -IncludeTokens"
    script = (
        INSTALLER_MOCKS
        + f"\n$global:Existing = ${str(existing).lower()}\n"
        + "$global:CandidateSources = @("
        + ",".join(_ps_quote(p) for p in candidates)
        + ")\n"
        + f"& {_ps_quote(scripts / installer)} {parameters}\n"
        + "Write-Output ('RESULT_JSON=' + (@{Calls=@($global:Calls); Result=$global:Result} "
        + "| ConvertTo-Json -Depth 6 -Compress))\n"
    )
    return _run(shell, root, script)


@pytest.mark.parametrize("installer", INSTALLERS)
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("stale_pwsh", [False, True])
def test_installers_resolve_executable_and_preserve_existing_configuration(
    shell: str, tmp_path: Path, installer: str, existing: bool, stale_pwsh: bool
) -> None:
    pwsh = tmp_path / "PowerShell with spaces" / "pwsh.exe"
    pwsh.parent.mkdir()
    if not stale_pwsh:
        pwsh.touch()
    fallback = tmp_path / "powershell.exe"
    fallback.touch()
    result = _installer_run(
        shell, tmp_path, installer, existing=existing, candidates=[pwsh, fallback]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(
        next(
            s.removeprefix("RESULT_JSON=")
            for s in result.stdout.splitlines()
            if s.startswith("RESULT_JSON=")
        )
    )
    assert payload["Calls"] == (
        ["update"] if existing else ["trigger", "settings", "principal", "register"]
    )
    task = payload["Result"]
    assert task["TaskName"] == "Test task"
    assert task["TaskPath"] == "\\"
    action = task["Action"]
    assert action["Execute"] == str(fallback if stale_pwsh else pwsh)
    assert action["WorkingDirectory"] == str(tmp_path / "repo with spaces")
    script_name = "backup.ps1" if installer == "install-backup-task.ps1" else "sync.ps1"
    assert (
        f'-File "{tmp_path / "repo with spaces" / "scripts" / script_name}"' in action["Arguments"]
    )
    if installer == "install-backup-task.ps1":
        assert '-Dest "D:\\Backup Folder" -KeepLast 7 -DbOnly -IncludeTokens' in action["Arguments"]
    if not existing:
        assert task["Trigger"]["At"] == "04:45"
        assert task["Trigger"]["Weekly" if script_name == "backup.ps1" else "Daily"]


@pytest.mark.parametrize("installer", INSTALLERS)
@pytest.mark.parametrize("candidates_exist", [False, True])
def test_installers_reject_missing_executables(
    shell: str, tmp_path: Path, installer: str, candidates_exist: bool
) -> None:
    candidates = [tmp_path / "missing.exe", tmp_path] if candidates_exist else []
    result = _installer_run(shell, tmp_path, installer, existing=True, candidates=candidates)
    assert result.returncode != 0
    assert "Could not find an existing PowerShell executable" in result.stderr
    assert "RESULT_JSON=" not in result.stdout


@pytest.mark.parametrize("exit_code", [0, 7])
def test_backup_launcher_returns_native_exit_code_and_uses_utf8(
    shell: str, tmp_path: Path, exit_code: int
) -> None:
    repo = tmp_path / "fake repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPTS / "backup.ps1", scripts / "backup.ps1")
    package = repo / "garmin_analytics"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="ascii")
    (package / "_backup_cli.py").write_text(
        "import json, os, sys\n"
        "print('BACKUP_JSON=' + json.dumps(dict(args=sys.argv[1:], cwd=os.getcwd(), "
        "utf8=os.environ.get('PYTHONUTF8'), encoding=sys.stdout.encoding)))\n"
        "print(chr(0x2192))\n"
        "sys.exit(int(os.environ['BACKUP_TEST_EXIT']))\n",
        encoding="ascii",
    )
    harness = (
        "$ErrorActionPreference = 'Stop'\n"
        "function Join-Path {\n"
        "  param($Path, $ChildPath)\n"
        "  if ($ChildPath -eq '.venv\\Scripts\\python.exe') {\n"
        f"    return {_ps_quote(sys.executable)}\n"
        "  }\n"
        "  Microsoft.PowerShell.Management\\Join-Path $Path $ChildPath\n"
        "}\n"
        "$Dest = 'D:\\Backup Folder'; $KeepLast = 7; $DbOnly = $true; $IncludeTokens = $true\n"
        "$tokens = $null; $parseErrors = $null\n"
        "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
        f"{_ps_quote(scripts / 'backup.ps1')}, [ref]$tokens, [ref]$parseErrors)\n"
        "if ($parseErrors) { throw $parseErrors[0] }\n"
        # Execute the real body at the -File entry point, not through a nested
        # script whose LASTEXITCODE could hide a missing explicit exit.
        f"$body = '$PSScriptRoot = ' + {_ps_quote(_ps_quote(scripts))} + \"`n\" + "
        '(($ast.EndBlock.Statements | ForEach-Object { $_.Extent.Text }) -join "`n")\n'
        "try { Invoke-Expression $body } finally {\n"
        "  Write-Output ('RESTORED_CWD=' + (Get-Location).Path)\n"
        "  Write-Output ('RESTORED_UTF8=' + $env:PYTHONUTF8)\n"
        "}\n"
        "exit 99\n"
    )
    env = {
        **os.environ,
        "PYTHONUTF8": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "BACKUP_TEST_EXIT": str(exit_code),
    }
    env.pop("PYTHONIOENCODING", None)
    result = _run(shell, scripts, harness, env=env)
    assert result.returncode == exit_code, result.stdout + result.stderr
    payload = json.loads(
        next(
            s.removeprefix("BACKUP_JSON=")
            for s in result.stdout.splitlines()
            if s.startswith("BACKUP_JSON=")
        )
    )
    assert payload["args"] == [
        "--dest",
        "D:\\Backup Folder",
        "--keep-last",
        "7",
        "--db-only",
        "--include-tokens",
    ]
    assert payload["cwd"] == str(repo)
    assert payload["utf8"] == "1"
    assert payload["encoding"].lower() == "utf-8"
    assert f"RESTORED_CWD={scripts}" in result.stdout
    assert "RESTORED_UTF8=0" in result.stdout
