"""Project extraction entrypoint with compatibility fixes for garmin-health-data.

Keep these fixes in the application rather than modifying site-packages:
optional sleep objects may be JSON null, and upstream catches per-day database
failures without returning a failing exit code.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import click
from garmin_health_data import cli as upstream_cli
from garmin_health_data.processor import GarminProcessor as UpstreamGarminProcessor
from sqlalchemy.orm import Session


def _replace_null_objects(data: dict[str, Any], keys: tuple[str, ...]) -> None:
    for key in keys:
        if key in data and data[key] is None:
            data[key] = {}


class GarminProcessor(UpstreamGarminProcessor):
    def _process_sleep_base(self, sleep_data: dict[str, Any], session: Session) -> int | None:
        _replace_null_objects(sleep_data, ("wellnessSpO2SleepSummaryDTO",))
        daily = sleep_data.get("dailySleepDTO")
        if isinstance(daily, dict):
            _replace_null_objects(daily, ("sleepScores", "sleepNeed", "nextSleepNeed"))
            scores = daily.get("sleepScores")
            if isinstance(scores, dict):
                _replace_null_objects(
                    scores,
                    (
                        "totalDuration",
                        "stress",
                        "awakeCount",
                        "restlessness",
                        "overall",
                        "lightPercentage",
                        "deepPercentage",
                        "remPercentage",
                    ),
                )
        return super()._process_sleep_base(sleep_data, session)


def run_extract(args: list[str] | None = None) -> None:
    failures: list[str] = []
    original_processor = upstream_cli.GarminProcessor
    original_get_session = upstream_cli.get_session

    @contextmanager
    def checked_session(db_path: str) -> Iterator[Session]:
        try:
            with original_get_session(db_path) as session:
                yield session
        except Exception as exc:
            # Record load AND commit failures before upstream quarantines the
            # batch and suppresses the exception. Its rollback remains intact.
            failures.append(f"{type(exc).__name__}: {exc}")
            raise

    upstream_cli.GarminProcessor = GarminProcessor
    upstream_cli.get_session = checked_session
    try:
        upstream_cli.extract.main(
            args=args, prog_name="python -m garmin_analytics.extract", standalone_mode=False
        )
    finally:
        upstream_cli.GarminProcessor = original_processor
        upstream_cli.get_session = original_get_session

    if failures:
        raise click.ClickException(
            f"{len(failures)} database batch(es) failed; sync is incomplete. "
            f"Downloaded files remain in quarantine. First failure: {failures[0]}"
        )


def main(args: list[str] | None = None) -> int:
    try:
        run_extract(args)
    except click.ClickException as exc:
        exc.show()
        return exc.exit_code
    except click.Abort:
        click.echo("Aborted!", err=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
