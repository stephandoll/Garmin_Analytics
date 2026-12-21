<#
.SYNOPSIS
  Create a verified, unencrypted ZIP of the local Garmin warehouse.
.DESCRIPTION
  -Dest is required. -DbOnly excludes the raw file tree. -KeepLast defaults
  to 10. Leave -IncludeTokens off: it can include credentials for every
  account in the token directory. Restore never installs those credentials.
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory=$true)][string]$Dest,
  [switch]$DbOnly,
  [int]$KeepLast = 10,
  [switch]$IncludeTokens
)

$ErrorActionPreference = "Stop"
$repoRoot   = Resolve-Path (Join-Path $PSScriptRoot "..")
$pythonExe  = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $pythonExe)) {
  throw "Could not find $pythonExe -- create the venv first via bootstrap.ps1."
}

$args = @("-m", "garmin_analytics._backup_cli", "--dest", $Dest, "--keep-last", $KeepLast)
if ($DbOnly)        { $args += "--db-only" }
if ($IncludeTokens) { $args += "--include-tokens" }

$previousPythonUtf8 = $env:PYTHONUTF8
$env:PYTHONUTF8 = "1"
Push-Location $repoRoot
try {
  & $pythonExe @args
  $exitCode = $LASTEXITCODE
} finally {
  Pop-Location
  $env:PYTHONUTF8 = $previousPythonUtf8
}
exit $exitCode
