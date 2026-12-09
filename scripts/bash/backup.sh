#!/usr/bin/env bash
# Create a ZIP backup of the local Garmin Analytics warehouse.
#
# Mirrors scripts/backup.ps1 for Linux / macOS. Delegates to
# `python -m garmin_analytics._backup_cli` so the actual snapshot logic
# (online SQLite backup, manifest generation, verify, rotation) stays in one
# tested place.
#
# Usage:
#   ./scripts/bash/backup.sh --dest /path/to/backups
#   ./scripts/bash/backup.sh --dest /path/to/backups --db-only
#   ./scripts/bash/backup.sh --dest /path/to/backups --keep-last 30 --include-tokens
#   ./scripts/bash/backup.sh --help
#
# Security: backups may contain sensitive personal data (HR, location,
# cycle tracking). Choose a destination that is local-only or
# end-to-end encrypted.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VENV_PY="$REPO_ROOT/.venv/bin/python"

DEST=""
DB_ONLY=0
INCLUDE_TOKENS=0
KEEP_LAST=10

usage() {
    sed -n '2,16p' "$0"
    exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dest)            DEST="$2"; shift 2 ;;
        --dest=*)          DEST="${1#*=}"; shift ;;
        --keep-last)       KEEP_LAST="$2"; shift 2 ;;
        --keep-last=*)     KEEP_LAST="${1#*=}"; shift ;;
        --db-only)         DB_ONLY=1; shift ;;
        --include-tokens)  INCLUDE_TOKENS=1; shift ;;
        -h|--help)         usage 0 ;;
        *)                 echo "Unknown option: $1" >&2; usage 2 ;;
    esac
done

if [[ -z "$DEST" ]]; then
    echo "ERROR: --dest is required" >&2
    usage 2
fi

if [[ ! -x "$VENV_PY" ]]; then
    echo "Python venv not found at $VENV_PY. Run scripts/bash/bootstrap.sh first." >&2
    exit 2
fi

cli_args=(-m garmin_analytics._backup_cli --dest "$DEST" --keep-last "$KEEP_LAST")
[[ "$DB_ONLY" -eq 1 ]]        && cli_args+=(--db-only)
[[ "$INCLUDE_TOKENS" -eq 1 ]] && cli_args+=(--include-tokens)

cd "$REPO_ROOT"
exec "$VENV_PY" "${cli_args[@]}"
