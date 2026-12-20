<#
.SYNOPSIS
  Interactive setup wizard for Garmin Analytics.

.DESCRIPTION
  Bootstraps a new install on Windows from a fresh ``git clone``:

  1. Verifies Python 3.11+ and SQLite >= 3.35.
  2. Creates ``.venv\`` if missing and installs ``garmin-analytics[all]``
     in editable mode.
  3. Hands off to ``python -m garmin_analytics.bootstrap`` (the
     pure-Python wizard) which handles config creation, optional
     backup restore, initial sync, MCP client registration, scheduled
     tasks, and the final doctor verification.

  The script is idempotent: re-run it anytime to pick up missing
  steps or to add a new MCP client.

.PARAMETER NonInteractive
  Accept every default and don't prompt. Useful for headless reinstalls.

.PARAMETER RestoreFrom
  Path to a backup ZIP. When given, the warehouse is restored before
  any sync so a multi-year DB lands intact instead of starting empty.

.PARAMETER InitialMode
  Initial data load: 'full' (multi-year backfill), 'quick30' (last 30
  days, default), or 'skip'.

.PARAMETER Clients
  Comma-separated MCP clients to register. Default: 'copilot,vscode'.
  Valid: copilot, vscode, claude.

.PARAMETER RegisterSync
  Register the daily sync as a Windows scheduled task.

.PARAMETER RegisterBackup
  Register the weekly backup as a Windows scheduled task. Requires
  ``-BackupDest``.

.PARAMETER BackupDest
  Destination folder for the scheduled backup task.

.EXAMPLE
  .\scripts\bootstrap.ps1

.EXAMPLE
  .\scripts\bootstrap.ps1 -NonInteractive -InitialMode quick30 -RegisterSync

.EXAMPLE
  .\scripts\bootstrap.ps1 -RestoreFrom "D:\Backups\Garmin\garmin_backup_2025-01-15_030500.zip"
#>

[CmdletBinding()]
param(
    [switch]$NonInteractive,
    [string]$RestoreFrom,
    [ValidateSet("full", "quick30", "skip")]
    [string]$InitialMode = "quick30",
    [string]$Clients = "copilot,vscode",
    [switch]$RegisterSync,
    [switch]$RegisterBackup,
    [string]$BackupDest
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Venv = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $Venv "Scripts\python.exe"

Write-Host "==> Garmin Analytics bootstrap <==" -ForegroundColor Cyan
Write-Host "Repo root: $RepoRoot"

# ---------------------------------------------------------------------------
# Step 1: ensure a system Python is available.
# ---------------------------------------------------------------------------
$pyExe = $VenvPython
if (-not (Test-Path $VenvPython)) {
    $pyCmd = Get-Command python, py -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $pyCmd) {
        Write-Error "Python 3.11+ not found on PATH. Install from https://python.org/downloads/ and rerun."
        exit 2
    }
    $pyExe = $pyCmd.Source
}
& $pyExe -c "import sys; sys.exit(sys.version_info < (3, 11))"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Python 3.11+ required. Install Python 3.12, move any outdated .venv aside and rerun bootstrap.ps1."
    exit 2
}

# ---------------------------------------------------------------------------
# Step 2: create venv if missing, install package (idempotent).
# ---------------------------------------------------------------------------
if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating virtualenv at $Venv ..." -ForegroundColor Yellow
    & $pyExe -m venv $Venv
    if ($LASTEXITCODE -ne 0) {
        Write-Error "venv creation failed (rc=$LASTEXITCODE)"
        exit $LASTEXITCODE
    }
}

Write-Host "Upgrading pip and installing garmin-analytics[all] ..." -ForegroundColor Yellow
& $VenvPython -m pip install --upgrade pip
& $VenvPython -m pip install -e "$RepoRoot[all]"
if ($LASTEXITCODE -ne 0) {
    Write-Error "pip install failed (rc=$LASTEXITCODE)"
    exit $LASTEXITCODE
}

# ---------------------------------------------------------------------------
# Step 3: hand off to the Python wizard.
# ---------------------------------------------------------------------------
$wizardArgs = @("-m", "garmin_analytics.bootstrap", "--initial-mode", $InitialMode, "--clients", $Clients, "--repo-root", $RepoRoot)
if ($NonInteractive)  { $wizardArgs += "--non-interactive" }
if ($RestoreFrom)     { $wizardArgs += @("--restore-from", $RestoreFrom) }
if ($RegisterSync)    { $wizardArgs += "--register-sync" }
if ($RegisterBackup)  { $wizardArgs += "--register-backup" }
if ($BackupDest)      { $wizardArgs += @("--backup-dest", $BackupDest) }

Write-Host ""
Write-Host "Launching wizard ..." -ForegroundColor Cyan
& $VenvPython @wizardArgs
$rc = $LASTEXITCODE

if ($rc -eq 0) {
    Write-Host ""
    Write-Host "[OK] Bootstrap complete. Next steps:" -ForegroundColor Green
    Write-Host "  - Edit garmin_analytics.toml to match your preferences."
    Write-Host "  - Launch the dashboard:  .\scripts\dashboard.ps1"
    Write-Host "  - Verify the install:    .\scripts\doctor.ps1"
} else {
    Write-Host ""
    Write-Host "[FAIL] Bootstrap stopped with errors. Run .\scripts\doctor.ps1 for diagnostics." -ForegroundColor Red
}

exit $rc
