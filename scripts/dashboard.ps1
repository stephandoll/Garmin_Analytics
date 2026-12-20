<#
.SYNOPSIS
  Launch the Garmin Analytics Streamlit dashboard.

.DESCRIPTION
  Activates the repo's virtualenv (creating it if needed), then runs the
  Streamlit dashboard through ``garmin_dashboard.launcher`` and opens the
  dashboard in the default browser. The launcher suppresses benign Windows
  Proactor connection-reset callbacks without changing Streamlit shutdown
  behavior.

  The dashboard is read-only against the local warehouse, so this script
  is safe to run alongside ``scripts/sync.ps1`` (WAL mode + ``query_only``
  ensure reads do not block the writer).

.PARAMETER Port
  TCP port for the Streamlit server. Defaults to 8501.

.PARAMETER NoBrowser
  Do not open the dashboard in the default browser after launch.

.PARAMETER Headless
  Force Streamlit's headless mode (suppresses welcome prompts). Defaults
  to true so the script is safe under Task Scheduler / VS Code tasks.

.EXAMPLE
  .\scripts\dashboard.ps1

.EXAMPLE
  .\scripts\dashboard.ps1 -Port 8600 -NoBrowser
#>

[CmdletBinding()]
param(
    [int]$Port = 8501,
    [switch]$NoBrowser,
    [switch]$Headless = $true
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Venv = Join-Path $RepoRoot ".venv"
$VenvActivate = Join-Path $Venv "Scripts\Activate.ps1"
$VenvPython = Join-Path $Venv "Scripts\python.exe"
$HomePy = Join-Path $RepoRoot "src\garmin_dashboard\Home.py"

if (-not (Test-Path $HomePy)) {
    Write-Error "Dashboard entrypoint not found at $HomePy. Did you run scripts\bootstrap.ps1?"
    exit 1
}

$createVenv = -not (Test-Path $VenvPython)
$python = if ($createVenv) { "python" } else { $VenvPython }
& $python -c "import sys; sys.exit(sys.version_info < (3, 11))"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Python 3.11+ required. Move any outdated .venv aside and run scripts\bootstrap.ps1."
    exit 2
}
if ($createVenv) {
    Write-Host "[dashboard] No virtualenv found at $Venv -- creating one now..." -ForegroundColor Yellow
    & $python -m venv $Venv
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Could not create .venv. Run scripts\bootstrap.ps1."
        exit 2
    }
    & $VenvPython -m pip install --upgrade pip
    & $VenvPython -m pip install -e "$RepoRoot[dashboard]"
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Dashboard installation failed. Run scripts\bootstrap.ps1."
        exit 2
    }
}

if (Test-Path $VenvActivate) {
    . $VenvActivate
}

$env:PYTHONUNBUFFERED = "1"

$streamlitArgs = @(
    "-m", "garmin_dashboard.launcher", "run", $HomePy,
    "--server.port", "$Port",
    "--server.address", "127.0.0.1",
    "--browser.gatherUsageStats", "false"
)

if ($Headless) {
    $streamlitArgs += @("--server.headless", "true")
}

$openInBrowser = -not $NoBrowser
if ($openInBrowser) {
    # Streamlit opens its own browser by default in non-headless mode; in
    # headless mode we open the URL ourselves after a short delay so the
    # server is ready to serve.
    $url = "http://127.0.0.1:$Port"
    Start-Job -ScriptBlock {
        param($u)
        Start-Sleep -Seconds 2
        Start-Process $u
    } -ArgumentList $url | Out-Null
}

Write-Host "[dashboard] Launching Streamlit on http://127.0.0.1:$Port" -ForegroundColor Green
Write-Host "[dashboard] Press Ctrl+C to stop." -ForegroundColor Green

Push-Location $RepoRoot
try {
    & $VenvPython @streamlitArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
