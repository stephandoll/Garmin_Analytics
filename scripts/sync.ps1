<#
.SYNOPSIS
  Incremental daily sync of Garmin Connect data to the local warehouse.

.DESCRIPTION
  Runs `garmin extract` for the most recent days, then backfills weather
  for any new activities. Writes a structured run-summary to the log
  and updates <data_dir>/last_sync.json so the dashboard banner and
  doctor script know when we last touched the warehouse.

  Designed for unattended execution under Windows Task Scheduler.

  This script does NOT handle authentication. If tokens are missing or
  expired, the first `garmin extract` call will fail with a clear error
  and you'll need to run `garmin auth` manually (see docs/auth.md).

.PARAMETER Days
  Number of recent days to extract. Default 7 (enough to backfill if a
  scheduled run was missed). Daily Task Scheduler runs can leave this
  at the default.

.PARAMETER SkipWeather
  Skip the post-extract weather backfill step. Useful when offline.

.PARAMETER SkipTrainingPlan
  Skip Garmin Connect training plan/calendar pull. Useful when offline or
  when Garmin Connect auth is unavailable.

.PARAMETER SkipRetention
  Skip applying the configured retention policy (downsample + prune of old
  activity_ts_metric rows) during the extract. Use for a quick one-off sync
  when you do not want to touch historical data.

.PARAMETER MinIntervalMinutes
  Skip the run when a successful sync for the configured local date
  completed within this many minutes. Prevents a scheduled task from
  immediately re-running after a manual dashboard sync.

.PARAMETER Force
  Ignore the recent-success guard and run even if today's sync just
  completed.

.PARAMETER MaxExtractAttempts
  How many times to attempt `garmin extract` before giving up. The
  scheduled morning run often fails fast on a transient hiccup (the
  laptop wakes before Wi-Fi/DNS is ready, or Garmin Connect returns a
  one-off 5xx/timeout) and then succeeds minutes later. Retrying turns
  those daily false failures into a quiet success. Default 3.

.PARAMETER RetryBackoffSeconds
  Base backoff between extract attempts, multiplied by the attempt index
  (attempt 2 waits 1x, attempt 3 waits 2x, ...). Default 20.

.EXAMPLE
  .\scripts\sync.ps1

.EXAMPLE
  .\scripts\sync.ps1 -Days 30 -SkipWeather
#>
[CmdletBinding()]
param(
    [int]$Days = 7,
    [switch]$SkipWeather,
    [switch]$SkipTrainingPlan,
    [switch]$SkipRetention,
    [int]$MinIntervalMinutes = 10,
    [switch]$Force,
    [int]$MaxExtractAttempts = 3,
    [int]$RetryBackoffSeconds = 20
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

# garmin-health-data writes emoji via click.echo. When this script runs
# under Task Scheduler (no console) or with stdout redirected to a file,
# Python defaults to cp1252 on Windows and crashes on the emoji. Force
# UTF-8 for any python subprocess the script launches.
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$RepoRoot = Split-Path -Parent $PSScriptRoot

# Anchor the working directory to the repo root. garmin-health-data resolves
# its --db-path default ("garmin_data.db") and the sibling garmin_files\
# lifecycle dir relative to the current directory. Windows Task Scheduler
# launches this script with an empty "Start in" directory, so the CWD defaults
# to C:\Windows\System32; garmin extract then tries to create a brand-new
# garmin_data.db there and dies with "unable to open database file". Setting
# the CWD here makes the scheduled run behave like a manual/dashboard run.
Set-Location -LiteralPath $RepoRoot

$Venv = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Venv)) {
    Write-Error "Python venv not found at $Venv. Run scripts\bootstrap.ps1 first."
    exit 2
}

$rawFilesDir = Join-Path $RepoRoot "garmin_files"
try {
    $resolvedRawFilesDir = & $Venv -c "from garmin_analytics.config import load_config; print(load_config().raw_files_dir)" 2>$null
    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($resolvedRawFilesDir)) {
        $rawFilesDir = $resolvedRawFilesDir.Trim()
    }
} catch {
    # Keep repo-relative fallback.
}

if (-not (Test-Path $rawFilesDir)) {
    New-Item -ItemType Directory -Path $rawFilesDir -Force | Out-Null
}

# Resolve the configured log directory (falls back to <repo>\logs) so the
# captured garmin extract output lands next to sync.log.
$logDir = Join-Path $RepoRoot "logs"
try {
    $resolvedLogDir = & $Venv -c "from garmin_analytics.config import load_config; print(load_config().log_dir)" 2>$null
    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($resolvedLogDir)) {
        $logDir = $resolvedLogDir.Trim()
    }
} catch {
    # Keep repo-relative fallback.
}
if (-not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

$lockPath = Join-Path $rawFilesDir ".sync.lock"
$lockHandle = $null
try {
    $lockHandle = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    $lockBytes = [System.Text.Encoding]::UTF8.GetBytes("pid=$PID ts=$((Get-Date).ToUniversalTime().ToString('o'))")
    $lockHandle.SetLength(0)
    $lockHandle.Write($lockBytes, 0, $lockBytes.Length)
    $lockHandle.Flush()
} catch [System.IO.IOException] {
    Write-Host "[sync] Another sync is already running; leaving last_sync status unchanged." -ForegroundColor Yellow
    exit 0
}

Write-Host "[sync] Starting incremental extract for last $Days days..." -ForegroundColor Cyan
$startTime = Get-Date
$status = "ok"
$err = $null
$planSyncStatus = "skipped"
$planSyncErr = $null
$planWorkoutCount = ""
$planEventCount = ""
$planDbWriteStatus = ""

# garmin extract treats --end-date as EXCLUSIVE (unless start==end as a
# special case). To always include today's date in the window, pass
# tomorrow as the end date. We also intentionally re-extract the last
# $Days days (rather than just today) because Garmin's daily wellness
# files keep being updated for several hours after they are first
# downloaded -- the watch uploads late-evening data overnight, and the
# previous day's HR/stress/body-battery file needs to be re-fetched the
# next morning to backfill the 5-8h tail that was missing at first download.
$configuredToday = ""
try {
    $configuredToday = (& $Venv -c "from garmin_analytics.config import load_config; from garmin_analytics.timeutil import local_today; print(local_today(load_config()).isoformat())" 2>$null | Out-String).Trim()
} catch {
    $configuredToday = ""
}
if ([string]::IsNullOrWhiteSpace($configuredToday)) {
    $todayDate = Get-Date
    $configuredToday = $todayDate.ToString("yyyy-MM-dd")
} else {
    $todayDate = [datetime]::ParseExact($configuredToday, "yyyy-MM-dd", [System.Globalization.CultureInfo]::InvariantCulture)
}
$endDate = $todayDate.AddDays(1).ToString("yyyy-MM-dd")
$startDate = $todayDate.AddDays(-$Days + 1).ToString("yyyy-MM-dd")

if (-not $Force -and $MinIntervalMinutes -gt 0) {
    try {
        $recentSync = (& $Venv -c @"
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta

from garmin_analytics.config import load_config
from garmin_analytics.logging_setup import read_last_sync_status

today = sys.argv[1]
minutes = int(sys.argv[2])
status = read_last_sync_status(config=load_config()) or {}
ts_raw = status.get("ts")
try:
    ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")) if ts_raw else None
except ValueError:
    ts = None
if ts is not None and ts.tzinfo is None:
    ts = ts.replace(tzinfo=UTC)
is_recent = (
    status.get("status") == "ok"
    and status.get("latest_date") == today
    and ts is not None
    and datetime.now(tz=UTC) - ts <= timedelta(minutes=minutes)
)
print("skip" if is_recent else "")
"@ $configuredToday $MinIntervalMinutes 2>$null | Out-String).Trim()
        if ($recentSync -eq "skip") {
            Write-Host "[sync] Recent successful sync for $configuredToday; skipping duplicate run. Use -Force to override." -ForegroundColor Yellow
            if ($lockHandle -ne $null) {
                $lockHandle.Dispose()
            }
            exit 0
        }
    } catch {
        # If the guard cannot read status, continue with the sync.
    }
}

# Apply the configured retention policy as part of the extract. garmin extract
# runs the downsample/prune steps inside its own DB lock before the run ends,
# so the policy lives next to the data load instead of in a second pass. With
# the default garmin_analytics.toml ([sync] retention_*: downsample 12m @ 60s,
# prune 12m) it copies activity intraday older than 12 months into the 60s
# downsampled table and then deletes the full-resolution rows, keeping full
# detail for a year and a coarse copy beyond it. The work is naturally
# incremental: after the first cleanup only the activities that just crossed
# the horizon still have full-resolution rows to process. -SkipRetention turns
# this off for a single run.
$retentionArgs = @()
if (-not $SkipRetention) {
    try {
        $retentionJson = (& $Venv -c @"
import json

from garmin_analytics.config import load_config

s = load_config().sync
print(
    json.dumps(
        {
            "downsample_older_than": (s.retention_downsample_older_than or "").strip(),
            "downsample_grain": (s.retention_downsample_grain or "").strip(),
            "prune_older_than": (s.retention_prune_older_than or "").strip(),
        }
    )
)
"@ 2>$null | Out-String).Trim()
        if (-not [string]::IsNullOrWhiteSpace($retentionJson)) {
            $retention = $retentionJson | ConvertFrom-Json
            # Downsample needs both the horizon and the grain; garmin extract
            # aborts when only one is supplied, so add them as a pair or not at
            # all.
            if ((-not [string]::IsNullOrWhiteSpace($retention.downsample_older_than)) -and (-not [string]::IsNullOrWhiteSpace($retention.downsample_grain))) {
                $retentionArgs += @("--downsample-older-than", $retention.downsample_older_than)
                $retentionArgs += @("--downsample-grain", $retention.downsample_grain)
            }
            if (-not [string]::IsNullOrWhiteSpace($retention.prune_older_than)) {
                $retentionArgs += @("--prune-older-than", $retention.prune_older_than)
            }
        }
    } catch {
        # If the policy cannot be read, extract without retention rather than
        # risk downsampling/deleting rows based on a partial or broken config.
        $retentionArgs = @()
    }
    if ($retentionArgs.Count -gt 0) {
        Write-Host "[sync] Applying retention policy: $($retentionArgs -join ' ')" -ForegroundColor Cyan
    }
}

# garmin extract occasionally fails fast on a transient hiccup -- the
# laptop wakes for the 06:30 scheduled run before Wi-Fi/DNS is ready, or
# Garmin Connect returns a one-off 5xx/timeout for a single data type --
# and a standalone run minutes later then succeeds. Retrying with backoff
# turns those daily false failures into a quiet success. The extract is
# idempotent (it re-fetches and re-processes the whole window), so
# retrying the full command is safe.
#
# Output from every attempt is captured to <log_dir>\sync_extract.log so the
# real cause survives even under Task Scheduler (which discards the console)
# instead of the opaque "exited with code 1" the run summary would otherwise
# record. Capture uses all-stream file redirection (*>) rather than a 2>&1
# pipeline; see the per-attempt comment below for the Windows PowerShell 5.1
# reason.
$extractLog = Join-Path $logDir "sync_extract.log"
try {
    New-Item -ItemType File -Path $extractLog -Force | Out-Null
} catch {
    # Non-fatal: capture is best-effort, the extract still runs below.
}
$attempts = [math]::Max(1, $MaxExtractAttempts)
$extractExit = 1
for ($attempt = 1; $attempt -le $attempts; $attempt++) {
    if ($attempt -gt 1) {
        $backoff = $RetryBackoffSeconds * ($attempt - 1)
        Write-Host "[sync] Transient extract failure; retry $attempt/$attempts in $backoff sec..." -ForegroundColor Yellow
        Add-Content -Path $extractLog -Value "[sync] ---- retry attempt $attempt after $backoff sec ----" -Encoding utf8 -ErrorAction SilentlyContinue
        Start-Sleep -Seconds $backoff
    }
    try {
        # Capture stdout+stderr with all-stream file redirection (*>) instead of
        # a "2>&1 | Tee-Object" pipeline. garmin extract writes to stderr even on
        # a successful (exit 0) run -- e.g. the Windows-only "Concurrency lock
        # unavailable" notice and INFO-level logs. Under Windows PowerShell 5.1 a
        # 2>&1 pipeline promotes that first stderr line to a *terminating* error
        # and corrupts $LASTEXITCODE, so a healthy extract is misreported as a
        # failure and burns every retry. File redirection keeps the exit code
        # honest on both PS 5.1 and pwsh 7. $ErrorActionPreference is relaxed for
        # the call because 'Stop' on its own also throws on native stderr in 5.1.
        $attemptOut = Join-Path $logDir "sync_extract.attempt.tmp"
        $prevErrorAction = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $Venv -m garmin_analytics.extract --start-date $startDate --end-date $endDate @retentionArgs *> $attemptOut
            $extractExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevErrorAction
        }
        if (Test-Path $attemptOut) {
            Get-Content -LiteralPath $attemptOut -ErrorAction SilentlyContinue | ForEach-Object {
                Write-Host $_
                Add-Content -Path $extractLog -Value $_ -Encoding utf8 -ErrorAction SilentlyContinue
            }
            Remove-Item -LiteralPath $attemptOut -ErrorAction SilentlyContinue
        }
    } catch {
        $extractExit = 1
        Add-Content -Path $extractLog -Value "[sync] extract invocation error: $($_.Exception.Message)" -Encoding utf8 -ErrorAction SilentlyContinue
    }
    if ($extractExit -eq 0) {
        break
    }
    Write-Host "[sync] garmin extract exited with code $extractExit (attempt $attempt/$attempts)" -ForegroundColor Yellow
}

if ($extractExit -ne 0) {
    $status = "error"
    $tail = ""
    try {
        $tailLines = Get-Content -Path $extractLog -Tail 12 -ErrorAction SilentlyContinue |
            Where-Object { $_ -and ($_.Trim() -ne "") } |
            Select-Object -Last 6
        if ($tailLines) {
            $tail = ($tailLines -join " | ")
        }
    } catch {
        $tail = ""
    }
    if ([string]::IsNullOrWhiteSpace($tail)) {
        $err = "garmin extract failed after $attempts attempt(s) (exit $extractExit)"
    } else {
        $err = "garmin extract failed after $attempts attempt(s) (exit $extractExit). Last output: $tail"
    }
    Write-Host "[sync] FAILED: $err" -ForegroundColor Red
}

if ($status -eq "ok" -and -not $SkipTrainingPlan) {
    Write-Host "[sync] Pulling training plan calendar..." -ForegroundColor Cyan
    try {
        $planOutput = & $Venv -m garmin_analytics.training_plan_sync 2>&1
        $planExit = $LASTEXITCODE
        $planText = ($planOutput | Out-String).Trim()
        if (-not [string]::IsNullOrWhiteSpace($planText)) {
            try {
                $planPayload = $planText | ConvertFrom-Json
                $planSyncStatus = [string]$planPayload.status
                if ($null -ne $planPayload.workout_count) {
                    $planWorkoutCount = [string]$planPayload.workout_count
                }
                if ($null -ne $planPayload.event_count) {
                    $planEventCount = [string]$planPayload.event_count
                }
                if ($null -ne $planPayload.db_write_status) {
                    $planDbWriteStatus = [string]$planPayload.db_write_status
                }
                if ($planPayload.errors -and $planPayload.errors.Count -gt 0) {
                    $planSyncErr = ($planPayload.errors -join "; ")
                }
            } catch {
                $planSyncStatus = if ($planExit -eq 0) { "ok" } else { "error" }
                $planSyncErr = $planText
            }
        } else {
            $planSyncStatus = if ($planExit -eq 0) { "ok" } else { "error" }
        }
        if ($planExit -ne 0) {
            Write-Host "[sync] Training plan pull exited with code $planExit (non-fatal)" -ForegroundColor Yellow
        }
    } catch {
        $planSyncStatus = "error"
        $planSyncErr = $_.Exception.Message
        Write-Host "[sync] Training plan pull failed: $planSyncErr (non-fatal)" -ForegroundColor Yellow
    }
}

if ($status -eq "ok" -and -not $SkipWeather) {
    Write-Host "[sync] Backfilling weather for new activities..." -ForegroundColor Cyan
    try {
        & $Venv -m garmin_analytics.weather --since-days $Days
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[sync] Weather backfill exited with code $LASTEXITCODE (non-fatal)" -ForegroundColor Yellow
        }
    } catch {
        Write-Host "[sync] Weather backfill failed: $($_.Exception.Message) (non-fatal)" -ForegroundColor Yellow
    }
}

$duration = ((Get-Date) - $startTime).TotalSeconds

# Hand off to Python for structured logging + last_sync.json write so
# the format stays identical to backup.ps1, MCP, and dashboard reads.
$pyScript = @"
import json
import sys

from garmin_analytics.logging_setup import (
    configure_logging,
    log_run_summary,
    notify_failure,
    write_last_sync_status,
)

with open(sys.argv[1], encoding='utf-8-sig') as fh:
    payload = json.load(fh)

status = payload['status']
duration = float(payload['duration_sec'])
latest_date = payload.get('latest_date') or None
err = payload.get('err') or None
plan_status = payload.get('plan_status') or None
plan_err = payload.get('plan_err') or None
plan_workouts = payload.get('plan_workouts') or None
plan_events = payload.get('plan_events') or None
plan_db_write_status = payload.get('plan_db_write_status') or None
plan_extra = {
    'status': plan_status,
    'err': plan_err,
    'workout_count': plan_workouts,
    'event_count': plan_events,
    'db_write_status': plan_db_write_status,
}

logger = configure_logging('sync')
log_run_summary(
    logger,
    status=status,
    duration_sec=duration,
    extra={
        'latest_date': latest_date,
        'err': err,
        'training_plan_sync': plan_extra,
    },
)
write_last_sync_status(
    status=status,
    duration_sec=duration,
    latest_date=latest_date,
    err=err,
    extra={'training_plan_sync': plan_extra},
)

if status != 'ok':
    notify_failure('sync', err or 'sync failed (see logs)')
    sys.exit(1)
"@

$pyScriptFile = New-TemporaryFile
$summaryFile = New-TemporaryFile
try {
    $pyScript | Set-Content -Path $pyScriptFile.FullName -Encoding utf8
    # Report the configured local date as the "latest extracted date" --
    # $endDate is tomorrow because the CLI treats end-date as exclusive.
    $latestDate = $configuredToday
    if ([string]::IsNullOrWhiteSpace($latestDate)) {
        $latestDate = (Get-Date).ToString("yyyy-MM-dd")
    }
    # Marshal the run summary through a JSON file instead of positional argv.
    # Windows PowerShell 5.1 silently drops empty-string arguments to native
    # commands, which shifts the remaining positions and crashes the logger
    # (an empty $err plus $planSyncErr made the previous argv form fail with
    # IndexError). A JSON file is immune to empty/spaced/quoted values on both
    # PS 5.1 and pwsh 7.
    $summary = [ordered]@{
        status               = $status
        duration_sec         = $duration
        latest_date          = $latestDate
        err                  = $err
        plan_status          = $planSyncStatus
        plan_err             = $planSyncErr
        plan_workouts        = $planWorkoutCount
        plan_events          = $planEventCount
        plan_db_write_status = $planDbWriteStatus
    }
    ($summary | ConvertTo-Json -Compress -Depth 4) | Set-Content -Path $summaryFile.FullName -Encoding utf8
    & $Venv $pyScriptFile.FullName $summaryFile.FullName
} finally {
    Remove-Item $pyScriptFile.FullName -ErrorAction SilentlyContinue
    Remove-Item $summaryFile.FullName -ErrorAction SilentlyContinue
}

if ($lockHandle -ne $null) {
    $lockHandle.Dispose()
}

if ($status -eq "ok") {
    Write-Host "[sync] Completed in $([math]::Round($duration, 1)) sec." -ForegroundColor Green
    exit 0
} else {
    exit 1
}
