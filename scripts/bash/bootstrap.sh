#!/usr/bin/env bash
# Interactive setup wizard for Garmin Analytics (Linux / macOS).
#
# Mirrors scripts/bootstrap.ps1: verifies prereqs, creates .venv, installs
# the package, then exec's `python -m garmin_analytics.bootstrap`.
#
# Usage:
#   ./scripts/bash/bootstrap.sh [--non-interactive] [--restore-from PATH]
#                               [--initial-mode full|quick30|skip]
#                               [--clients copilot,vscode,claude]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
VENV="$REPO_ROOT/.venv"
VENV_PY="$VENV/bin/python"

echo "==> Garmin Analytics bootstrap <=="
echo "Repo root: $REPO_ROOT"

PY=""
for candidate in python3.12 python3.11 python3.10 python3 python; do
    if command -v "$candidate" >/dev/null 2>&1; then
        PY="$candidate"
        break
    fi
done
if [[ -z "$PY" ]]; then
    echo "Python 3.10+ not found on PATH. Install from https://python.org and rerun." >&2
    exit 2
fi

if [[ ! -x "$VENV_PY" ]]; then
    echo "Creating virtualenv at $VENV ..."
    "$PY" -m venv "$VENV"
fi

echo "Upgrading pip and installing garmin-analytics[all] ..."
"$VENV_PY" -m pip install --upgrade pip
"$VENV_PY" -m pip install -e "$REPO_ROOT[all]"

echo
echo "Launching wizard ..."
exec "$VENV_PY" -m garmin_analytics.bootstrap --repo-root "$REPO_ROOT" "$@"
