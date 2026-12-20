<#
.SYNOPSIS
  Multi-year historical Garmin Connect backfill in resumable chunks.

.DESCRIPTION
  Garmin's Cloudflare WAF tolerates ~30-45s pre-submit delays and short
  bursts; multi-year extracts work but are slow on first run. This
  script chunks the range so progress is visible, transient failures
  don't lose the entire run, and Ctrl-C is safe.

  Re-running the script picks up where the previous run stopped:
  garmin-health-data uses upsert/replace patterns and a per-date
  ingest/process/storage/quarantine lifecycle, so re-extracting a
  successful range is fast and idempotent.

  Each chunk is retried in-process up to -RetryCount additional times
  with an exponential backoff (30s, 60s, ...) before being recorded as
  a failure. A list of failed chunks is written to
  ``logs/backfill-failures-<UTC-timestamp>.json`` so a follow-up run
  can target just those chunks via ``-RetryFailed <path>``.

  Exit codes:
    0  all chunks succeeded
    1  every chunk failed (likely auth/config -- inspect first chunk error)
    2  pre-flight error (missing venv, missing garmin CLI, bad arguments)
    3  partial: at least one chunk succeeded AND at least one failed

.PARAMETER StartYear
  First year to extract (inclusive). Required for a fresh backfill;
  ignored (and not required) when -RetryFailed is supplied.

.PARAMETER EndYear
  Last year to extract (inclusive). Defaults to current year. Ignored
  in -RetryFailed mode.

.PARAMETER ChunkMonths
  Months per chunk. Default 6. Ignored in -RetryFailed mode (chunks
  come from the sidecar file).

.PARAMETER RetryCount
  Extra attempts per chunk on failure. Default 1 (so each chunk gets
  up to 2 attempts total). Set to 0 to disable in-script retries.

.PARAMETER RetryFailed
  Path to a previous run's ``logs/backfill-failures-*.json`` sidecar.
  Re-runs only the chunks listed in that file, skipping all already-
  successful date ranges. Mutually exclusive with -StartYear.

.EXAMPLE
  .\scripts\backfill.ps1 -StartYear 2018
  Fresh backfill 2018 -> current year, 6-month chunks, one retry per chunk.

.EXAMPLE
  .\scripts\backfill.ps1 -RetryFailed logs\backfill-failures-20260531T123045Z.json
  Retry only the chunks that failed in a previous run.
#>
[CmdletBinding(DefaultParameterSetName = "Fresh")]
param(
    [Parameter(Mandatory = $true, ParameterSetName = "Fresh")][int]$StartYear,
    [Parameter(ParameterSetName = "Fresh")][int]$EndYear = (Get-Date).Year,
    [Parameter(ParameterSetName = "Fresh")][int]$ChunkMonths = 6,
    [int]$RetryCount = 1,
    [Parameter(Mandatory = $true, ParameterSetName = "RetryFailed")][string]$RetryFailed
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $Python)) {
    Write-Error "Python venv not found. Run scripts\bootstrap.ps1 first."
    exit 2
}

Set-Location -LiteralPath $RepoRoot
$paths = & $Python -c "import json; from garmin_analytics.config import load_config; c=load_config(); c.validate_extraction_paths(); print(json.dumps([str(c.db_path),str(c.log_dir)]))"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$dbPath, $LogDir = $paths | ConvertFrom-Json
if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

# ---------------------------------------------------------------------------
# Build the chunk plan: either from -RetryFailed sidecar or from -StartYear.
# Each plan entry is a PSCustomObject with Index, Start (yyyy-MM-dd), End.
# ---------------------------------------------------------------------------
$plan = New-Object System.Collections.Generic.List[object]

if ($PSCmdlet.ParameterSetName -eq "RetryFailed") {
    if (-not (Test-Path $RetryFailed)) {
        Write-Error "Sidecar not found: $RetryFailed"
        exit 2
    }
    try {
        $sidecar = Get-Content -Raw -Encoding UTF8 -Path $RetryFailed | ConvertFrom-Json
    } catch {
        Write-Error "Could not parse sidecar JSON ($RetryFailed): $($_.Exception.Message)"
        exit 2
    }
    if (-not $sidecar.failed_chunks -or $sidecar.failed_chunks.Count -eq 0) {
        Write-Host "[backfill] Sidecar lists 0 failed chunks; nothing to do." -ForegroundColor Green
        exit 0
    }
    $idx = 0
    foreach ($entry in $sidecar.failed_chunks) {
        $idx++
        $plan.Add([PSCustomObject]@{
            Index = $idx
            Start = $entry.start
            End   = $entry.end
        })
    }
    Write-Host "[backfill] Retrying $($plan.Count) chunks from $RetryFailed" -ForegroundColor Cyan
} else {
    $cursor = Get-Date -Year $StartYear -Month 1 -Day 1 -Hour 0 -Minute 0 -Second 0
    $end = Get-Date -Year $EndYear -Month 12 -Day 31 -Hour 23 -Minute 59 -Second 59
    $idx = 0
    while ($cursor -le $end) {
        $idx++
        $chunkEnd = $cursor.AddMonths($ChunkMonths).AddDays(-1)
        if ($chunkEnd -gt $end) { $chunkEnd = $end }
        $plan.Add([PSCustomObject]@{
            Index = $idx
            Start = $cursor.ToString("yyyy-MM-dd")
            End   = $chunkEnd.ToString("yyyy-MM-dd")
        })
        $cursor = $chunkEnd.AddDays(1)
    }
}

# ---------------------------------------------------------------------------
# Run each chunk with in-process retry + exponential backoff.
# ---------------------------------------------------------------------------
$succeeded = 0
$failedChunks = New-Object System.Collections.Generic.List[object]

foreach ($chunk in $plan) {
    Write-Host "[backfill] chunk $($chunk.Index) of $($plan.Count) : $($chunk.Start) -> $($chunk.End)" -ForegroundColor Cyan
    $attempts = 1 + [Math]::Max(0, $RetryCount)
    $lastError = ""
    $ok = $false
    for ($attempt = 1; $attempt -le $attempts; $attempt++) {
        try {
            $endExclusive = ([datetime]::ParseExact($chunk.End, "yyyy-MM-dd", $null)).AddDays(1).ToString("yyyy-MM-dd")
            & $Python -m garmin_analytics.extract --db-path $dbPath --start-date $chunk.Start --end-date $endExclusive
            if ($LASTEXITCODE -ne 0) {
                throw "garmin extract exited with code $LASTEXITCODE"
            }
            $ok = $true
            break
        } catch {
            $lastError = $_.Exception.Message
            if ($attempt -lt $attempts) {
                $backoff = 30 * [Math]::Pow(2, $attempt - 1)
                Write-Host "[backfill] chunk $($chunk.Index) attempt $attempt FAILED: $lastError" -ForegroundColor Yellow
                Write-Host "[backfill] retrying in $([int]$backoff)s ($($attempts - $attempt) attempt(s) remaining)..." -ForegroundColor Yellow
                Start-Sleep -Seconds ([int]$backoff)
            }
        }
    }
    if ($ok) {
        $succeeded++
        Write-Host "[backfill] chunk $($chunk.Index) OK" -ForegroundColor Green
    } else {
        $failedChunks.Add([PSCustomObject]@{
            index = $chunk.Index
            start = $chunk.Start
            end   = $chunk.End
            attempts = $attempts
            last_error = $lastError
        })
        Write-Host "[backfill] chunk $($chunk.Index) FAILED after $attempts attempt(s): $lastError" -ForegroundColor Red
        Write-Host "[backfill] Continuing to next chunk; see end-of-run summary for re-run instructions." -ForegroundColor Yellow
    }
}

# ---------------------------------------------------------------------------
# Summary + sidecar.
# ---------------------------------------------------------------------------
$total = $plan.Count
$failedCount = $failedChunks.Count

if ($failedCount -eq 0) {
    Write-Host "[backfill] DONE -- all $total chunks succeeded." -ForegroundColor Green
    exit 0
}

$stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
$sidecarPath = Join-Path $LogDir "backfill-failures-$stamp.json"
$sidecarObj = [ordered]@{
    timestamp_utc = $stamp
    total_chunks = $total
    succeeded = $succeeded
    failed = $failedCount
    retry_count_per_chunk = $RetryCount
    failed_chunks = $failedChunks
}
$sidecarObj | ConvertTo-Json -Depth 5 | Set-Content -Encoding UTF8 -Path $sidecarPath

Write-Host ""
Write-Host "[backfill] ----- FAILED CHUNKS -----" -ForegroundColor Yellow
foreach ($f in $failedChunks) {
    Write-Host ("[backfill]   #{0}  {1} -> {2}   {3}" -f $f.index, $f.start, $f.end, $f.last_error) -ForegroundColor Yellow
}
Write-Host "[backfill] Sidecar: $sidecarPath" -ForegroundColor Yellow
Write-Host "[backfill] To retry just the failures:" -ForegroundColor Yellow
Write-Host "[backfill]   .\scripts\backfill.ps1 -RetryFailed `"$sidecarPath`"" -ForegroundColor Yellow

if ($succeeded -eq 0) {
    Write-Host "[backfill] DONE: every chunk failed ($failedCount of $total). Likely auth/config issue -- inspect the error above." -ForegroundColor Red
    exit 1
} else {
    Write-Host "[backfill] DONE with $failedCount failed chunk(s) out of $total (warehouse is partially populated)." -ForegroundColor Yellow
    exit 3
}
