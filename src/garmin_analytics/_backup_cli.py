"""Backup and restore entry point for the Bash and PowerShell launchers."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
import zipfile
from contextlib import nullcontext
from pathlib import Path

from .backup import create_backup, list_backups, restore_backup
from .config import load_config
from .logging_setup import configure_logging, log_run_summary, notify_failure
from .sync_lock import sync_lock


def _cmd_backup(args: argparse.Namespace) -> int:
    start = time.monotonic()
    logger = configure_logging("backup")
    cfg = load_config()
    dest = cfg.resolve(args.dest) if args.dest else cfg.backup_dest
    lock = (
        sync_lock(cfg.raw_files_dir / ".sync.lock", wait=True)
        if os.name == "posix" and not args.db_only and cfg.raw_files_dir.is_dir()
        else nullcontext(True)
    )
    try:
        with lock as acquired:
            if not acquired:
                raise OSError("could not lock raw files for backup")
            result = create_backup(
                cfg,
                dest,
                db_only=args.db_only,
                include_tokens=args.include_tokens,
                keep_last=cfg.backup.keep_last if args.keep_last is None else args.keep_last,
                require_mount=cfg.resolve(args.require_mount) if args.require_mount else None,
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
    cfg = load_config()
    if args.destination:
        destination = Path(args.destination).expanduser()
    else:
        cfg.validate_extraction_paths()
        destination = cfg.data_dir
    manifest = restore_backup(
        Path(args.zip).expanduser(),
        destination=destination,
        force=args.force,
        db_name=cfg.db_path.name,
    )
    print(f"[restore] verified backup created {manifest.created_utc}; restored to {destination}")
    print(f"[restore] db_sha256={manifest.db_sha256[:16]}…")
    print(f"[restore] tables={len(manifest.row_counts)} raw_files={manifest.raw_file_count}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    for path in list_backups(Path(args.dest)):
        size = path.stat().st_size
        print(f"{path.name}\t{size:>12}\t{path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    create = argparse.ArgumentParser(add_help=False)
    create.add_argument("--dest", help="Destination directory (default: paths.backup_dest).")
    create.add_argument("--require-mount", help="Refuse to write outside this active mount.")
    create.add_argument("--db-only", action="store_true", help="Omit the entire raw file tree.")
    create.add_argument(
        "--include-tokens",
        action="store_true",
        help="Bundle files from all accounts under ~/.garminconnect (not restored). Off by default.",
    )
    create.add_argument("--keep-last", type=int, help="Override backup.keep_last.")
    parser = argparse.ArgumentParser(prog="garmin_analytics._backup_cli", parents=[create])
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("create", parents=[create], help="Create a new backup ZIP.")

    p_restore = sub.add_parser("restore", help="Restore from a backup ZIP.")
    p_restore.add_argument("--zip", required=True)
    p_restore.add_argument("--destination", help="Override the configured warehouse directory.")
    p_restore.add_argument("--force", action="store_true", help="Replace existing DB only.")

    p_list = sub.add_parser("list", help="List backups in a destination.")
    p_list.add_argument("--dest", required=True)

    args = parser.parse_args(argv)

    try:
        if args.cmd == "restore":
            return _cmd_restore(args)
        if args.cmd == "list":
            return _cmd_list(args)
        return _cmd_backup(args)
    except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile) as exc:
        print(f"[{args.cmd or 'create'}] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
