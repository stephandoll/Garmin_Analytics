<#
.SYNOPSIS
  Register a daily Garmin sync or refresh an existing task's action.
.DESCRIPTION
  Sign in and check sync, retention and weather settings first. -Time
  applies only to a new task. Existing triggers and settings are preserved.
#>
[CmdletBinding()]
param(
  [string]$TaskName = "Garmin Analytics Daily Sync",
  [string]$Time     = "06:30",
  [string]$ScriptPath = (Join-Path $PSScriptRoot "sync.ps1"),
  [string]$Description = "Runs garmin extract + weather backfill and writes last_sync.json."
)

$ErrorActionPreference = "Stop"

$resolvedScript = Resolve-Path $ScriptPath
$repoRoot = Split-Path -Parent (Split-Path -Parent $resolvedScript.Path)
$pwshExe = Get-Command pwsh,powershell -CommandType Application -ErrorAction SilentlyContinue |
  Where-Object { Test-Path -LiteralPath $_.Source -PathType Leaf } |
  Select-Object -ExpandProperty Source -First 1
if (-not $pwshExe) {
  throw "Could not find an existing PowerShell executable (pwsh or powershell) on PATH."
}

# Pin the working directory to the repo root. Without it the task inherits an
# empty "Start in" and runs from C:\Windows\System32, where garmin-health-data
# cannot create or find the CWD-relative garmin_data.db ("unable to open
# database file").
$action = New-ScheduledTaskAction `
  -Execute $pwshExe `
  -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$resolvedScript`"" `
  -WorkingDirectory $repoRoot

if (Get-ScheduledTask -TaskName $TaskName -TaskPath "\" -ErrorAction SilentlyContinue) {
  Set-ScheduledTask -TaskName $TaskName -TaskPath "\" -Action $action | Out-Null
  Write-Host "Updated action for '$TaskName'; existing schedule, principal, and settings preserved."
  return
}

$trigger = New-ScheduledTaskTrigger -Daily -At $Time

$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable `
  -DontStopOnIdleEnd `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -RunOnlyIfNetworkAvailable `
  -MultipleInstances IgnoreNew `
  -ExecutionTimeLimit (New-TimeSpan -Hours 2)

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
  -TaskName $TaskName `
  -TaskPath "\" `
  -Description $Description `
  -Action $action `
  -Trigger $trigger `
  -Settings $settings `
  -Principal $principal | Out-Null

Write-Host "Registered scheduled task '$TaskName' at $Time daily."
Write-Host "Run on demand with:  Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "Inspect with:        Get-ScheduledTaskInfo -TaskName '$TaskName'"
