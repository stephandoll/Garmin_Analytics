<#
.SYNOPSIS
  Verify and restore a Garmin backup from an exact ZIP path.
.DESCRIPTION
  Stop writers first. -Destination defaults to the configured database
  directory. -Force permits replacing the database only, not merging raw
  files or reusing SQLite sidecars. Settings and tokens are not restored.
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory=$true)][string]$ZipPath,
  [string]$Destination,
  [switch]$Force
)

$ErrorActionPreference = "Stop"
$repoRoot  = Resolve-Path (Join-Path $PSScriptRoot "..")
$pythonExe = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $pythonExe)) {
  throw "Could not find $pythonExe -- create the venv first via bootstrap.ps1."
}

$args = @("-m", "garmin_analytics._backup_cli", "restore", "--zip", $ZipPath)
if ($Destination) { $args += @("--destination", $Destination) }
if ($Force) { $args += "--force" }

Push-Location $repoRoot
try {
  & $pythonExe @args
  $rc = $LASTEXITCODE
} finally {
  Pop-Location
}
exit $rc
