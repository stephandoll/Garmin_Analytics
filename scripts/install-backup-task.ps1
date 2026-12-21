<#
.SYNOPSIS
  Schedule private backups to -Dest or refresh an existing task's action.
.DESCRIPTION
  New tasks default to weekly on Sunday. Monthly repeats every 30 days.
  For existing tasks, supply the desired destination, retention and flags
  again. Existing triggers are preserved. Leave -IncludeTokens off.
#>
[CmdletBinding()]
param(
  [string]$TaskName = "Garmin Analytics Weekly Backup",
  [string]$Time     = "03:30",
  [ValidateSet("Daily","Weekly","Monthly")][string]$Schedule = "Weekly",
  [ValidateSet("Sunday","Monday","Tuesday","Wednesday","Thursday","Friday","Saturday")]
  [string]$DayOfWeek = "Sunday",
  [Parameter(Mandatory=$true)][string]$Dest,
  [int]$KeepLast = 10,
  [switch]$DbOnly,
  [switch]$IncludeTokens
)

$ErrorActionPreference = "Stop"
$resolvedScript = Resolve-Path (Join-Path $PSScriptRoot "backup.ps1")
$repoRoot = Split-Path -Parent (Split-Path -Parent $resolvedScript.Path)
$pwshExe = Get-Command pwsh,powershell -CommandType Application -ErrorAction SilentlyContinue |
  Where-Object { Test-Path -LiteralPath $_.Source -PathType Leaf } |
  Select-Object -ExpandProperty Source -First 1
if (-not $pwshExe) {
  throw "Could not find an existing PowerShell executable (pwsh or powershell) on PATH."
}

$args = "-NoProfile -ExecutionPolicy Bypass -File `"$resolvedScript`" -Dest `"$Dest`" -KeepLast $KeepLast"
if ($DbOnly)        { $args += " -DbOnly" }
if ($IncludeTokens) { $args += " -IncludeTokens" }

$action = New-ScheduledTaskAction -Execute $pwshExe -Argument $args -WorkingDirectory $repoRoot

if (Get-ScheduledTask -TaskName $TaskName -TaskPath "\" -ErrorAction SilentlyContinue) {
  Set-ScheduledTask -TaskName $TaskName -TaskPath "\" -Action $action | Out-Null
  Write-Host "Updated action for '$TaskName'; existing schedule, principal, and settings preserved."
  return
}

switch ($Schedule) {
  "Daily"   { $trigger = New-ScheduledTaskTrigger -Daily -At $Time }
  "Weekly"  { $trigger = New-ScheduledTaskTrigger -Weekly -At $Time -DaysOfWeek $DayOfWeek }
  "Monthly" {
    # Task Scheduler repeats this trigger every 30 days, not by calendar month.
    $trigger = New-ScheduledTaskTrigger -Once -At $Time `
      -RepetitionInterval (New-TimeSpan -Days 30) `
      -RepetitionDuration ([TimeSpan]::MaxValue)
  }
}

$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -MultipleInstances IgnoreNew `
  -ExecutionTimeLimit (New-TimeSpan -Hours 8)

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
  -TaskName $TaskName `
  -TaskPath "\" `
  -Description "Backs up the Garmin warehouse to $Dest" `
  -Action $action `
  -Trigger $trigger `
  -Settings $settings `
  -Principal $principal | Out-Null

Write-Host "Registered backup task '$TaskName' ($Schedule at $Time) -> $Dest"
