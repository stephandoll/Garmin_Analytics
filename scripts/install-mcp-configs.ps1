#requires -Version 5.1

<#
.SYNOPSIS
    Preview or register MCP configs with the project venv interpreter.

.DESCRIPTION
    Generates MCP client configs with this device's absolute paths and
    merges them into the conventional config locations without touching
    unrelated server entries.

.PARAMETER Client
    Which MCP client to configure. One of: copilot, vscode, claude, all.
    Default: all.

.PARAMETER Write
    Write the merged config to disk. Without -Write, the merged config
    is printed to stdout. Keep previews private; other servers may have secrets.

.PARAMETER Name
    Server entry name. Default: garmin-analytics.

.EXAMPLE
    .\scripts\install-mcp-configs.ps1
    Prints the merged configs for every supported client.

.EXAMPLE
    .\scripts\install-mcp-configs.ps1 -Client copilot -Write
    Writes ~/.copilot/mcp-config.json with the Garmin server merged in.
#>
param(
    [ValidateSet('copilot', 'vscode', 'claude', 'all')]
    [string]$Client = 'all',

    [switch]$Write,

    [string]$Name = 'garmin-analytics'
)

$ErrorActionPreference = 'Stop'

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot '..')
$venvPython = Join-Path $repoRoot '.venv\Scripts\python.exe'

if (-not (Test-Path $venvPython)) {
    Write-Error "Python venv not found at $venvPython. Run scripts\bootstrap.ps1 first."
}

$cmdArgs = @('-m', 'garmin_mcp.configgen', '--client', $Client, '--name', $Name)
if ($Write) {
    $cmdArgs += '--write'
}

Push-Location $repoRoot
try {
    & $venvPython @cmdArgs
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
} finally {
    Pop-Location
}
