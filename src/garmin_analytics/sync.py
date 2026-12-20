"""Incremental sync and resumable backfill for the Bash launchers."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from dateutil.relativedelta import relativedelta

from .config import Config, load_config
from .diagnostics import check_oauth_tokens
from .logging_setup import (
    configure_logging,
    log_run_summary,
    read_last_sync_status,
    write_last_sync_status,
)
from .sync_lock import sync_lock
from .timeutil import local_today

_DAY = timedelta(days=1)


def _recent_success(cfg: Config, today: date, minutes: int) -> bool:
    status = read_last_sync_status(config=cfg)
    if not status or status.get("status") != "ok" or status.get("latest_date") != today.isoformat():
        return False
    try:
        ts = datetime.fromisoformat(str(status.get("ts")).replace("Z", "+00:00"))
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return timedelta(0) <= datetime.now(UTC) - ts < timedelta(minutes=minutes)


def _retention_args(cfg: Config) -> list[str]:
    age = cfg.sync.retention_downsample_older_than.strip()
    grain = cfg.sync.retention_downsample_grain.strip()
    prune = cfg.sync.retention_prune_older_than.strip()
    if bool(age) != bool(grain):
        raise ValueError(
            "configure both retention_downsample_older_than and retention_downsample_grain"
        )
    flags = ["--downsample-older-than", age, "--downsample-grain", grain] if age else []
    if prune:
        flags.extend(["--prune-older-than", prune])
    return flags


def _extract(
    cfg: Config,
    start: date,
    end: date,
    log: TextIO,
    *,
    attempts: int,
    backoff: int,
    retention: list[str] | None = None,
) -> int:
    # Sidecars and user-facing ranges are inclusive. Only the CLI end is exclusive.
    cmd = [
        sys.executable,
        "-m",
        "garmin_analytics.extract",
        "--db-path",
        str(cfg.db_path),
        "--start-date",
        start.isoformat(),
        "--end-date",
        (end + _DAY).isoformat(),
        *(retention or []),
    ]
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            time.sleep(backoff * (attempt - 1))
        print(f"{start} through {end} (attempt {attempt}/{attempts})", file=log, flush=True)
        result = subprocess.run(
            cmd,
            cwd=cfg.repo_root,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
        if result.returncode == 0:
            return 0
        print(f"Extraction failed (exit {result.returncode}); see {log.name}", file=sys.stderr)
        if result.returncode == 2:
            break
    return result.returncode


def _calendar_summary() -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-m", "garmin_analytics.training_plan_sync"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"status": "error", "err": f"Invalid calendar response (exit {result.returncode})"}
    if not isinstance(data, dict) or "status" not in data:
        return {"status": "error", "err": "Missing calendar status"}
    summary = {
        k: data.get(k) for k in ("status", "workout_count", "event_count", "db_write_status")
    }
    if result.returncode:
        summary["status"] = "error"
    if data.get("errors"):
        summary["err"] = "; ".join(data["errors"])
    return summary


def _sync(cfg: Config, args: argparse.Namespace) -> int:
    today = local_today(cfg)
    if not args.force and _recent_success(cfg, today, args.min_interval_minutes):
        print(f"Recent successful sync for {today}; skipping duplicate. Use --force to override.")
        return 0
    logger = configure_logging("sync", config=cfg)
    started = time.monotonic()
    extract_log = cfg.log_dir / "sync_extract.log"
    with extract_log.open("w", encoding="utf-8") as log:
        rc = _extract(
            cfg,
            today - (args.days - 1) * _DAY,
            today,
            log,
            attempts=args.max_extract_attempts,
            backoff=args.retry_backoff_seconds,
            retention=[] if args.skip_retention else _retention_args(cfg),
        )

    plan: dict[str, Any] = {"status": "skipped"}
    weather = "skipped"
    if not rc and not args.skip_training_plan and cfg.training_plans.calendar_sync_enabled:
        plan = _calendar_summary()
        if plan["status"] not in {"ok", "disabled"}:
            logger.warning("Calendar pull: %s (%s)", plan["status"], plan.get("err", "see cache"))
    if not rc and not args.skip_weather and cfg.weather.enabled and cfg.weather.backfill_on_sync:
        result = subprocess.run(
            [sys.executable, "-m", "garmin_analytics.weather", "--since-days", str(args.days)],
            stdin=subprocess.DEVNULL,
            check=False,
        )
        weather = "error" if result.returncode else "ok"
        if result.returncode:
            logger.warning("Weather backfill failed (exit %s)", result.returncode)

    status = "error" if rc else "ok"
    err = f"Extraction failed (exit {rc}); see {extract_log}" if rc else None
    duration = time.monotonic() - started
    latest = today.isoformat() if not rc else None
    extra = {"training_plan_sync": plan, "weather": weather}
    log_run_summary(
        logger,
        status=status,
        duration_sec=duration,
        extra={"latest_date": latest, "err": err, **extra},
    )
    write_last_sync_status(
        config=cfg, status=status, duration_sec=duration, latest_date=latest, err=err, extra=extra
    )
    print(err or f"Synced through {today}.")
    return rc


def _chunks(args: argparse.Namespace, today: date) -> list[tuple[date, date]]:
    if args.retry_failed:
        data = json.loads(args.retry_failed.expanduser().read_text(encoding="utf-8-sig"))
        entries = data.get("failed_chunks") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError("expected failed_chunks in the backfill retry file")
        try:
            chunks = [
                (date.fromisoformat(c["start"]), date.fromisoformat(c["end"])) for c in entries
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid backfill retry range") from exc
        if any(end < start for start, end in chunks):
            raise ValueError("backfill retry range ends before it starts")
        return chunks

    end_year = args.end_year if args.end_year is not None else today.year
    if not 1 <= args.start_year <= end_year <= today.year:
        raise ValueError("expected start year <= end year <= current year")
    start = date(args.start_year, 1, 1)
    last = min(date(end_year, 12, 31), today)
    chunks = []
    while start <= last:
        stop = min(start + relativedelta(months=args.chunk_months), last + _DAY)
        chunks.append((start, stop - _DAY))
        start = stop
    return chunks


def _backfill(cfg: Config, args: argparse.Namespace) -> int:
    chunks = _chunks(args, local_today(cfg))
    if not chunks:
        print("No failed chunks to retry.")
        return 0
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    failed = []
    with (cfg.log_dir / "backfill_extract.log").open("w", encoding="utf-8") as log:
        for index, (start, end) in enumerate(chunks, 1):
            print(f"Chunk {index}/{len(chunks)}: {start} through {end}", flush=True)
            rc = _extract(cfg, start, end, log, attempts=1 + args.retry_count, backoff=30)
            if rc:
                failed.append(
                    {
                        "index": index,
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "last_error": f"Extraction exited with code {rc}",
                    }
                )
    if not failed:
        return 0
    now = datetime.now(UTC)
    path = cfg.log_dir / f"backfill-failures-{now:%Y%m%dT%H%M%SZ}.json"
    summary = {
        "timestamp_utc": now.isoformat(),
        "total_chunks": len(chunks),
        "succeeded": len(chunks) - len(failed),
        "failed": len(failed),
        "retry_count_per_chunk": args.retry_count,
        "failed_chunks": failed,
    }
    path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(
        f'Failed chunks: {len(failed)}. Retry: ./scripts/bash/backfill.sh --retry-failed "{path}"',
        file=sys.stderr,
    )
    return 1 if len(failed) == len(chunks) else 3


def _non_negative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return number


def _positive(value: str) -> int:
    number = _non_negative(value)
    if number == 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync", help="Download recent days including today.")
    sync.add_argument("--days", type=_positive, default=7)
    sync.add_argument("--skip-weather", action="store_true")
    sync.add_argument("--skip-training-plan", action="store_true")
    sync.add_argument("--skip-retention", action="store_true")
    sync.add_argument("--min-interval-minutes", type=_non_negative, default=10)
    sync.add_argument("--force", action="store_true", help="Ignore the recent-success guard.")
    sync.add_argument("--max-extract-attempts", type=_positive, default=3)
    sync.add_argument("--retry-backoff-seconds", type=_non_negative, default=20)
    backfill = sub.add_parser("backfill", help="Download history or retry failed ranges.")
    mode = backfill.add_mutually_exclusive_group(required=True)
    mode.add_argument("--start-year", type=int)
    mode.add_argument("--retry-failed", type=Path, metavar="JSON")
    backfill.add_argument("--end-year", type=int)
    backfill.add_argument("--chunk-months", type=_positive, default=6)
    backfill.add_argument("--retry-count", type=_non_negative, default=1)
    args = parser.parse_args(argv)

    try:
        cfg = load_config()
        cfg.validate_extraction_paths()
        if check_oauth_tokens().status != "ok":
            raise ValueError("Garmin login required. Run ./scripts/bash/auth.sh in a terminal.")
        with sync_lock(cfg.raw_files_dir / ".sync.lock") as acquired:
            if not acquired:
                print("Another sync or backup is running; status unchanged.", file=sys.stderr)
                return 0 if args.command == "sync" else 2
            return _sync(cfg, args) if args.command == "sync" else _backfill(cfg, args)
    except (OSError, ValueError, OverflowError) as exc:
        print(f"[{args.command}] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
