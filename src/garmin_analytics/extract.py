"""Project extraction entrypoint with compatibility fixes for garmin-health-data.

Keep these fixes in the application rather than modifying site-packages:
optional sleep objects may be JSON null, and upstream catches per-day database
failures without returning a failing exit code.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import click
from garmin_health_data import cli as upstream_cli
from garmin_health_data.processor import GarminProcessor as UpstreamGarminProcessor
from sqlalchemy.orm import Session

from .accounts import selected_account, tokenstore_path
from .config import ConfigError, load_config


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


def _guard_download(
    original_download: Callable[..., dict[str, Any]],
) -> Callable[..., dict[str, Any]]:
    def checked_download(**kwargs: Any) -> dict[str, Any]:
        accounts = kwargs.get("accounts") or []
        if len(accounts) > 1:
            raise click.ClickException("Use a separate warehouse for each Garmin account.")
        configured = load_config().user.user_id
        if accounts and configured is not None and accounts != [str(configured)]:
            raise click.ClickException("--accounts conflicts with the configured user_id")
        ctx = click.get_current_context()
        try:
            user_id = selected_account(
                Path(ctx.params["db_path"]).expanduser(),
                int(accounts[0]) if accounts else configured,
            )
        except ConfigError as exc:
            raise click.ClickException(str(exc)) from exc
        if user_id is not None:
            if not (tokenstore_path(user_id) / "garmin_tokens.json").is_file():
                raise click.ClickException("Garmin login missing for this warehouse's account")
            kwargs["accounts"] = [str(user_id)]
        result = original_download(**kwargs)
        accounts = result.get("failed_accounts") or []
        errors = result.get("failures") or []
        if accounts or errors:
            partial = result.get("garmin_files") or result.get("activity_files")
            raise click.ClickException(
                f"{'Partial' if partial else 'Failed'} download: {len(accounts)} failed account(s), "
                f"{len(errors)} failed request(s). Staged files kept in ingest; retention skipped."
            )
        return result

    return checked_download


def run_extract(args: list[str] | None = None) -> None:
    failures: list[str] = []
    original_processor = upstream_cli.GarminProcessor
    original_get_session = upstream_cli.get_session
    original_download = upstream_cli.extract_data
    original_downsample = upstream_cli.downsample_activities
    original_prune = upstream_cli.prune_ts_metrics

    def check_batches() -> None:
        if failures:
            raise click.ClickException(
                f"{len(failures)} database batch(es) failed; sync is incomplete. "
                f"Downloaded files remain in quarantine. First failure: {failures[0]}"
            )

    def guard_retention(operation: Callable[..., Any]) -> Callable[..., Any]:
        def guarded(*args: Any, **kwargs: Any) -> Any:
            check_batches()
            return operation(*args, **kwargs)

        return guarded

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
    upstream_cli.extract_data = _guard_download(original_download)
    upstream_cli.downsample_activities = guard_retention(original_downsample)
    upstream_cli.prune_ts_metrics = guard_retention(original_prune)
    try:
        upstream_cli.extract.main(
            args=args, prog_name="python -m garmin_analytics.extract", standalone_mode=False
        )
    finally:
        upstream_cli.GarminProcessor = original_processor
        upstream_cli.get_session = original_get_session
        upstream_cli.extract_data = original_download
        upstream_cli.downsample_activities = original_downsample
        upstream_cli.prune_ts_metrics = original_prune

    check_batches()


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
