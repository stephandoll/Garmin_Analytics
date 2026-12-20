#!/usr/bin/env bash
# Interactive setup wizard for Garmin Analytics (Linux / macOS).
#
# Usage:
#   ./scripts/bash/bootstrap.sh [--non-interactive] [--restore-from PATH]
#                               [--initial-mode full|quick30|skip]
#                               [--clients copilot,vscode,claude]

source "$(dirname -- "${BASH_SOURCE[0]}")/common.bash" || exit 2

echo "==> Garmin Analytics bootstrap <=="
echo "Repo root: $REPO_ROOT"

if [[ ! -x "$VENV_PY" ]]; then
    echo "Creating virtualenv at $VENV ..."
    create_venv
else
    check_python "$VENV_PY"
fi

echo "Upgrading pip and installing garmin-analytics[all] ..."
"$VENV_PY" -m pip install --upgrade pip
"$VENV_PY" -m pip install -e '.[all]'
if [[ ! -x "$VENV/bin/garmin" ]]; then
    echo "garmin-health-data did not install the Garmin CLI in $VENV/bin." >&2
    exit 2
fi

echo
echo "Launching wizard ..."
run_module garmin_analytics.bootstrap --repo-root "$REPO_ROOT" "$@"
