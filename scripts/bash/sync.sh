#!/usr/bin/env bash
# Incremental daily sync of Garmin Connect data to the local warehouse.
#
# Mirrors scripts/sync.ps1 for Linux / macOS. Runs `garmin extract` for the
# most recent days, then backfills weather for any new activities. Writes a
# structured run-summary to the log and updates <data_dir>/last_sync.json so
# the dashboard banner and doctor script know when we last touched the
# warehouse.
#
# Designed for unattended execution under cron / launchd / systemd timers.
#
# This script does NOT handle authentication. If tokens are missing or
# expired the first `garmin extract` call will fail with a clear error and
# you'll need to run `garmin auth` manually (see docs/auth.md).
#
# Usage:
#   ./scripts/bash/sync.sh                  # last 7 days, default
#   ./scripts/bash/sync.sh --days 30        # custom window
#   ./scripts/bash/sync.sh --skip-weather   # offline / quick run
#   ./scripts/bash/sync.sh --help

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VENV_PY="$REPO_ROOT/.venv/bin/python"

DAYS=7
SKIP_WEATHER=0

usage() {
    sed -n '2,21p' "$0"
    exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --days)         DAYS="$2"; shift 2 ;;
        --days=*)       DAYS="${1#*=}"; shift ;;
        --skip-weather) SKIP_WEATHER=1; shift ;;
        -h|--help)      usage 0 ;;
        *)              echo "Unknown option: $1" >&2; usage 2 ;;
    esac
done

if [[ ! -x "$VENV_PY" ]]; then
    echo "Python venv not found at $VENV_PY. Run scripts/bash/bootstrap.sh first." >&2
    exit 2
fi

echo "[sync] Starting incremental extract for last $DAYS days..."
START_EPOCH=$(date +%s)
STATUS="ok"
ERR=""

# date math portable across GNU and BSD `date`.
# garmin extract treats --end-date as EXCLUSIVE (unless start==end), so
# use tomorrow as the end date to always include today. We re-extract the
# full $DAYS window because Garmin's daily wellness files keep being
# updated for hours after first download (the watch syncs late-evening
# data overnight), and yesterday's HR/stress/body-battery file needs to
# be re-fetched to backfill that tail.
if date -v -1d >/dev/null 2>&1; then
    END_DATE="$(date -v +1d '+%Y-%m-%d')"                            # BSD / macOS
    START_DATE="$(date -v "-$((DAYS - 1))d" '+%Y-%m-%d')"
else
    END_DATE="$(date -d 'tomorrow' '+%Y-%m-%d')"                     # GNU / Linux
    START_DATE="$(date -d "$((DAYS - 1)) days ago" '+%Y-%m-%d')"
fi

if ! "$VENV_PY" -m garmin_analytics.extract --start-date "$START_DATE" --end-date "$END_DATE"; then
    STATUS="error"
    ERR="garmin extract failed"
    echo "[sync] FAILED: $ERR" >&2
fi

if [[ "$STATUS" == "ok" && "$SKIP_WEATHER" -ne 1 ]]; then
    echo "[sync] Backfilling weather for new activities..."
    if ! "$VENV_PY" -m garmin_analytics.weather --since-days "$DAYS"; then
        echo "[sync] Weather backfill failed (non-fatal)" >&2
    fi
fi

DURATION=$(( $(date +%s) - START_EPOCH ))
TODAY="$(date '+%Y-%m-%d')"

# Hand off to Python for structured logging + last_sync.json write so the
# format stays identical to backup.sh, the dashboard, and the MCP server.
# Pass today (not END_DATE, which is tomorrow because end-date is exclusive).
"$VENV_PY" - "$STATUS" "$DURATION" "$TODAY" "$ERR" <<'PY'
import sys
from garmin_analytics.logging_setup import (
    configure_logging,
    log_run_summary,
    notify_failure,
    write_last_sync_status,
)

status = sys.argv[1]
duration = float(sys.argv[2])
latest_date = sys.argv[3] or None
err = sys.argv[4] or None

logger = configure_logging("sync")
log_run_summary(
    logger,
    status=status,
    duration_sec=duration,
    extra={"latest_date": latest_date, "err": err},
)
write_last_sync_status(
    status=status,
    duration_sec=duration,
    latest_date=latest_date,
    err=err,
)

if status != "ok":
    notify_failure("sync", err or "sync failed (see logs)")
    sys.exit(1)
PY

if [[ "$STATUS" == "ok" ]]; then
    echo "[sync] Completed in ${DURATION}s."
    exit 0
fi
exit 1
