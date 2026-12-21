<#
.SYNOPSIS
  Fill missing activity weather from Open-Meteo (last 30 days by default).
.DESCRIPTION
  Sends rounded start coordinates and UTC dates unless [weather] enabled
  is false. -Limit restricts the number of activities when positive.
#>
[CmdletBinding()]
param(
  [int]$SinceDays = 30,
  [int]$Limit     = 0
)

$ErrorActionPreference = "Stop"
$repoRoot  = Resolve-Path (Join-Path $PSScriptRoot "..")
$pythonExe = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $pythonExe)) {
  throw "Could not find $pythonExe -- create the venv first via bootstrap.ps1."
}

$args = @("-m", "garmin_analytics.weather", "--since-days", $SinceDays)
if ($Limit -gt 0) { $args += @("--limit", $Limit) }

Push-Location $repoRoot
try {
  & $pythonExe @args
  $rc = $LASTEXITCODE
} finally {
  Pop-Location
}
exit $rc
