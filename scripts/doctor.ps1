#requires -Version 5.1
<#
.SYNOPSIS
    Run Garmin Analytics environment health checks.

.DESCRIPTION
    Wraps `python -m garmin_analytics.diagnostics`. Activates the venv,
    runs the diagnostics module, prints a colorized report, and exits
    non-zero on the first FAIL so it can be used in CI or in
    `bootstrap.ps1`'s final verification step.

.PARAMETER SkipMcp
    Skip the MCP server handshake check (useful when iterating on the
    server itself).

.PARAMETER SkipSubprocess
    Skip the subprocess-import check.
#>
param(
    [switch]$SkipMcp,
    [switch]$SkipSubprocess
)

$ErrorActionPreference = 'Stop'

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot '..')
$venvPython = Join-Path $repoRoot '.venv\Scripts\python.exe'

if (-not (Test-Path $venvPython)) {
    Write-Host ""
    Write-Host "FAIL  venv      Python venv not found at $venvPython" -ForegroundColor Red
    Write-Host "                Run scripts\bootstrap.ps1 first." -ForegroundColor Yellow
    Write-Host ""
    exit 2
}

$cmdArgs = @('-m', 'garmin_analytics.diagnostics')
if ($SkipMcp) { $cmdArgs += '--skip-mcp' }
if ($SkipSubprocess) { $cmdArgs += '--skip-subprocess' }

Push-Location $repoRoot
try {
    $output = & $venvPython @cmdArgs
    $rc = $LASTEXITCODE
} finally {
    Pop-Location
}

foreach ($line in $output) {
    if ($line -match '^\s*FAIL') {
        Write-Host $line -ForegroundColor Red
    } elseif ($line -match '^\s*WARN') {
        Write-Host $line -ForegroundColor Yellow
    } elseif ($line -match '^\s*OK') {
        Write-Host $line -ForegroundColor Green
    } else {
        Write-Host $line
    }
}

exit $rc
