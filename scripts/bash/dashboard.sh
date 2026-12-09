#!/usr/bin/env bash
# Launch the Garmin Analytics Streamlit dashboard.
#
# Activates the repo's virtualenv (creating it if needed), then runs
# `streamlit run src/garmin_dashboard/Home.py` and opens the dashboard
# in the default browser.
#
# Usage:
#   ./scripts/bash/dashboard.sh [--port 8501] [--no-browser]

set -euo pipefail

PORT=8501
OPEN_BROWSER=1
HEADLESS=1

while [[ $# -gt 0 ]]; do
    case "$1" in
        --port)
            PORT="$2"
            shift 2
            ;;
        --no-browser)
            OPEN_BROWSER=0
            shift
            ;;
        --no-headless)
            HEADLESS=0
            shift
            ;;
        -h|--help)
            sed -n '1,12p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VENV="$REPO_ROOT/.venv"
HOME_PY="$REPO_ROOT/src/garmin_dashboard/Home.py"

if [[ ! -f "$HOME_PY" ]]; then
    echo "Dashboard entrypoint not found at $HOME_PY" >&2
    exit 1
fi

if [[ ! -d "$VENV" ]]; then
    echo "[dashboard] No virtualenv at $VENV -- creating one now..."
    python3 -m venv "$VENV"
    "$VENV/bin/python" -m pip install --upgrade pip
    "$VENV/bin/python" -m pip install -e "$REPO_ROOT[dashboard]"
fi

# shellcheck disable=SC1091
source "$VENV/bin/activate"

export PYTHONUNBUFFERED=1

ARGS=(
    -m streamlit run "$HOME_PY"
    --server.port "$PORT"
    --server.address 127.0.0.1
    --browser.gatherUsageStats false
)
if [[ "$HEADLESS" -eq 1 ]]; then
    ARGS+=(--server.headless true)
fi

if [[ "$OPEN_BROWSER" -eq 1 ]]; then
    URL="http://127.0.0.1:$PORT"
    (
        sleep 2
        if command -v xdg-open >/dev/null 2>&1; then
            xdg-open "$URL" >/dev/null 2>&1 || true
        elif command -v open >/dev/null 2>&1; then
            open "$URL" >/dev/null 2>&1 || true
        fi
    ) &
fi

echo "[dashboard] Launching Streamlit on http://127.0.0.1:$PORT"
echo "[dashboard] Press Ctrl+C to stop."
exec "$VENV/bin/python" "${ARGS[@]}"
