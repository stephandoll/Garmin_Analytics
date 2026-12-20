#!/usr/bin/env bash
# Launch the Garmin Analytics Streamlit dashboard.
#
# Activates the repo's virtualenv (creating it if needed), then runs
# `streamlit run src/garmin_dashboard/Home.py` and opens the dashboard
# in the default browser.
#
# Usage:
#   ./scripts/bash/dashboard.sh [--port 8501] [--no-browser]

source "$(dirname -- "${BASH_SOURCE[0]}")/common.bash" || exit 2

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

HOME_PY="$REPO_ROOT/src/garmin_dashboard/Home.py"

if [[ ! -f "$HOME_PY" ]]; then
    echo "Dashboard entrypoint not found at $HOME_PY" >&2
    exit 1
fi

if [[ ! -x "$VENV_PY" ]]; then
    echo "[dashboard] No virtualenv at $VENV -- creating one now..."
    create_venv
    "$VENV_PY" -m pip install --upgrade pip
    "$VENV_PY" -m pip install -e '.[dashboard]'
else
    check_python "$VENV_PY"
fi

export PYTHONUNBUFFERED=1

ARGS=(
    run "$HOME_PY"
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
run_module garmin_dashboard.launcher "${ARGS[@]}"
