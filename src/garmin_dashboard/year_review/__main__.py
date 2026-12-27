"""Build the year-in-review page: ``python -m garmin_dashboard.year_review``."""

from __future__ import annotations

import argparse
import sys
import webbrowser
from collections.abc import Sequence
from datetime import date

from garmin_analytics.config import Config, load_config
from garmin_analytics.db import read_only_connection
from garmin_analytics.logging_setup import read_last_sync_status
from garmin_analytics.timeutil import local_today

from .render import render_page, write_page
from .story import NothingRecorded, build_page_data


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m garmin_dashboard.year_review",
        description="Build one private, offline HTML page about a year of cycling, running, "
        "hiking and walking.",
    )
    parser.add_argument("--year", type=int, help="calendar year (default: this year)")
    parser.add_argument("--open", action="store_true", help="open the page when it is ready")
    args = parser.parse_args(argv)

    config = load_config()
    year = args.year or local_today(config).year
    target = config.resolve(config.paths.year_review_dir) / f"year-in-review-{year}.html"
    try:
        with read_only_connection(config) as conn:
            page_data = build_page_data(
                conn, year, config, today=local_today(config), synced=_last_synced_day(config)
            )
    except (FileNotFoundError, NothingRecorded) as exc:
        print(exc, file=sys.stderr)
        return 1
    write_page(render_page(page_data), target)

    print(f"Wrote {target}")
    print("It contains your exact routes, including where you live. Keep it private.")
    if args.open:
        webbrowser.open(target.as_uri())
    return 0


def _last_synced_day(config: Config) -> date | None:
    latest = (read_last_sync_status(config=config) or {}).get("latest_date")
    return date.fromisoformat(latest[:10]) if latest else None


if __name__ == "__main__":
    raise SystemExit(main())
