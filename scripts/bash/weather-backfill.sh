#!/usr/bin/env bash
source "$(dirname -- "${BASH_SOURCE[0]}")/common.bash" || exit 2
run_module garmin_analytics.weather --since-days 30 "$@"
