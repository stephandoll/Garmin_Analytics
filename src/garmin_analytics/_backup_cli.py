"""CLI entry point for `scripts/backup.ps1` and `scripts/restore.ps1`."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from .backup import (
    DEFAULT_KEEP_LAST,
    create_backup,
    list_backups,
    restore_backup,
)
from .config import load_config
from .logging_setup import configure_logging, log_run_summary, notify_failure


def _cmd_backup(args: argparse.Namespace) -> int:
    start = time.monotonic()
    logger = configure_logging("backup")
    cfg = load_config()
    dest = Path(args.dest)
    try:
        result = create_backup(
            cfg,
            dest,
            db_only=args.db_only,
            include_tokens=args.include_tokens,
            keep_last=args.keep_last,
        )
    except Exception as exc:
        duration = time.monotonic() - start
        log_run_summary(
            logger,
            status="error",
            duration_sec=duration,
            extra={"dest": str(dest), "err": f"{type(exc).__name__}: {exc}"},
        )
        notify_failure("backup", str(exc))
        raise
    duration = time.monotonic() - start
    log_run_summary(
        logger,
        status="ok",
        duration_sec=duration,
        extra={
            "dest": str(dest),
            "path": str(result.path),
            "db_only": args.db_only,
            "raw_file_count": result.manifest.raw_file_count,
            "rotated_count": len(result.rotated),
        },
    )
    print(f"[backup] wrote: {result.path}")
    print(f"[backup] sha256: {result.manifest.db_sha256[:16]}…")
    print(
        f"[backup] tables: {len(result.manifest.row_counts)} "
        f"rows={sum(v for v in result.manifest.row_counts.values() if v > 0)}"
    )
    print(f"[backup] raw_files: {result.manifest.raw_file_count}")
    if result.rotated:
        print(f"[backup] rotated: {len(result.rotated)} older archives")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    manifest = restore_backup(
        Path(args.zip),
        destination=Path(args.destination),
        force=args.force,
    )
    print(f"[restore] extracted backup created {manifest.created_utc} on {manifest.hostname}")
    print(f"[restore] db_sha256={manifest.db_sha256[:16]}…")
    print(f"[restore] tables={len(manifest.row_counts)} raw_files={manifest.raw_file_count}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    for path in list_backups(Path(args.dest)):
        size = path.stat().st_size
        print(f"{path.name}\t{size:>12}\t{path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="garmin_analytics._backup_cli")
    sub = parser.add_subparsers(dest="cmd")

    # Default subcommand is "create" — `backup.ps1 -Dest X` calls this without subcommand.
    parser.add_argument("--dest", help="Destination directory (default subcommand: create).")
    parser.add_argument("--db-only", action="store_true")
    parser.add_argument("--include-tokens", action="store_true")
    parser.add_argument("--keep-last", type=int, default=DEFAULT_KEEP_LAST)

    p_create = sub.add_parser("create", help="Create a new backup ZIP.")
    p_create.add_argument("--dest", required=True)
    p_create.add_argument("--db-only", action="store_true")
    p_create.add_argument("--include-tokens", action="store_true")
    p_create.add_argument("--keep-last", type=int, default=DEFAULT_KEEP_LAST)

    p_restore = sub.add_parser("restore", help="Restore from a backup ZIP.")
    p_restore.add_argument("--zip", required=True)
    p_restore.add_argument("--destination", required=True)
    p_restore.add_argument("--force", action="store_true")

    p_list = sub.add_parser("list", help="List backups in a destination.")
    p_list.add_argument("--dest", required=True)

    args = parser.parse_args(argv)

    if args.cmd == "restore":
        return _cmd_restore(args)
    if args.cmd == "list":
        return _cmd_list(args)
    # create (default)
    if not args.dest:
        parser.error("--dest is required when creating a backup")
    return _cmd_backup(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
