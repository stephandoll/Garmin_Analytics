#!/usr/bin/env bash
source "$(dirname -- "${BASH_SOURCE[0]}")/common.bash" || exit 2

if [[ $# -ne 0 || ! -t 0 || ! -t 1 ]]; then
    echo "Run ./scripts/bash/auth.sh without arguments in an interactive terminal." >&2
    exit 2
fi
if [[ ! -x "$VENV/bin/garmin" ]]; then
    echo "Garmin CLI missing. Run scripts/bash/bootstrap.sh first." >&2
    exit 2
fi
unset GARMIN_EMAIL GARMIN_PASSWORD
run_module garmin_analytics._auth_cli
