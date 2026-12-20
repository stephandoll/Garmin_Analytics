"""Local ZIP backups of the Garmin warehouse.

Backups are the user's safety net against:

* a corrupted SQLite file (very rare; SQLite is robust, but power loss
  or a buggy third-party tool can do damage),
* an accidental ``garmin prune`` with too aggressive flags,
* losing a laptop and wanting to restore on a new machine.

Behavior summary
----------------

* Uses SQLite's **online backup API** so the DB can be snapshotted
  while ``garmin extract`` is writing.
* Writes to ``<dest>/garmin_backup_<UTC stamp>.zip.tmp`` first, then
  renames atomically on success — a crashed run leaves a clearly named
  partial file, not a half-written "good" backup.
* Verifies the resulting ZIP via :meth:`zipfile.ZipFile.testzip` and
  re-checks the manifest's SHA-256 of the DB before declaring success.
* Includes raw FIT/TCX/JSON files from ``raw_files_dir`` (skippable
  with ``db_only=True``) so a restore is fully self-contained.
* Excludes Garmin OAuth tokens by default; opt-in with
  ``include_tokens=True``.
* Rotates older backups in the same destination matching
  ``garmin_backup_*.zip`` via ``keep_last`` (default 10).
* Restore stages and validates the data before publishing it. It refuses
  to overwrite an existing DB without ``force=True``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO, Final

from .config import Config
from .timeutil import UTC

__all__ = [
    "DEFAULT_KEEP_LAST",
    "BackupManifest",
    "BackupResult",
    "create_backup",
    "list_backups",
    "restore_backup",
    "rotate_backups",
]

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
DEFAULT_KEEP_LAST: Final[int] = 10
_FILENAME_PREFIX: Final[str] = "garmin_backup_"
_FILENAME_SUFFIX: Final[str] = ".zip"
_MANIFEST_FILENAME: Final[str] = "BACKUP_MANIFEST.json"
_ZIP_COMPRESSION_LEVEL: Final[int] = 1
_TRANSIENT_FILES = {".sync.lock", ".lock"}


@dataclass(frozen=True, slots=True)
class BackupManifest:
    created_utc: str
    hostname: str
    db_sha256: str
    db_size_bytes: int
    raw_file_count: int
    raw_total_bytes: int
    db_only: bool
    include_tokens: bool
    row_counts: dict[str, int]
    python_version: str
    package_versions: dict[str, str]


@dataclass(frozen=True, slots=True)
class BackupResult:
    path: Path
    manifest: BackupManifest
    rotated: list[Path]


def create_backup(
    config: Config,
    dest_dir: Path,
    *,
    db_only: bool = False,
    include_tokens: bool = False,
    keep_last: int = DEFAULT_KEEP_LAST,
    require_mount: Path | None = None,
) -> BackupResult:
    """Write a verified ZIP backup to ``dest_dir`` and return its details.

    The destination directory is created if needed. The function commits
    nothing and opens the source DB in read-only mode via the online
    backup API, so it is safe to run while ``garmin extract`` is active.
    """
    dest_dir = Path(dest_dir)
    if keep_last < 1:
        raise ValueError("keep_last must be at least 1 when creating a backup")
    if not config.db_path.exists():
        raise FileNotFoundError(f"warehouse DB not found at {config.db_path}; run sync first")
    if not db_only and not config.raw_files_dir.is_dir():
        raise FileNotFoundError(
            f"Missing raw directory {config.raw_files_dir}; restore it or explicitly use --db-only"
        )
    check_backup_mount(dest_dir, require_mount)
    dest_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
    final_path = dest_dir / f"{_FILENAME_PREFIX}{stamp}{_FILENAME_SUFFIX}"
    tmp_path = final_path.with_suffix(final_path.suffix + ".tmp")

    with tempfile.TemporaryDirectory(prefix="garmin_backup_") as staging:
        staging_dir = Path(staging)
        snapshot_db = staging_dir / "garmin_data.db"
        _snapshot_sqlite(config.db_path, snapshot_db)

        raw_files: list[Path] = []
        if not db_only:
            raw_files = sorted(
                p
                for p in config.raw_files_dir.rglob("*")
                if p.name not in _TRANSIENT_FILES and not p.is_symlink() and p.is_file()
            )
            if not raw_files:
                raise OSError(
                    "Raw directory contains no data files; use --db-only for a DB snapshot"
                )

        manifest = _build_manifest(
            snapshot_db=snapshot_db,
            raw_files=raw_files,
            config=config,
            db_only=db_only,
            include_tokens=include_tokens,
        )

        manifest_path = staging_dir / _MANIFEST_FILENAME
        manifest_path.write_text(
            json.dumps(asdict(manifest), indent=2, sort_keys=True),
            encoding="utf-8",
        )

        # Build locally: cloud-backed mounts may not support ZIP's header seeks.
        local_zip = staging_dir / final_path.name
        _write_zip(
            local_zip,
            snapshot_db=snapshot_db,
            manifest_path=manifest_path,
            raw_files=raw_files,
            raw_files_root=config.raw_files_dir if raw_files else None,
            include_tokens=include_tokens,
        )
        _verify_zip(local_zip, manifest)
        check_backup_mount(dest_dir, require_mount)
        with local_zip.open("rb") as source, tmp_path.open("xb") as output:
            shutil.copyfileobj(source, output, length=1 << 20)
        if _sha256_file(tmp_path) != _sha256_file(local_zip):
            _move_to_failed(tmp_path)
            raise OSError("destination ZIP did not match the verified local backup")
        os.replace(tmp_path, final_path)
        _LOGGER.info("backup written: %s (%d bytes)", final_path, final_path.stat().st_size)

    check_backup_mount(dest_dir, require_mount)
    rotated = rotate_backups(dest_dir, keep_last=keep_last, preserve_full=db_only)
    return BackupResult(path=final_path, manifest=manifest, rotated=rotated)


def check_backup_mount(dest_dir: Path, mount: Path | None) -> None:
    if mount is None:
        return
    if not mount.is_mount() or not dest_dir.resolve().is_relative_to(mount.resolve()):
        raise OSError(f"backup destination {dest_dir} requires an active mount at {mount}")


def list_backups(dest_dir: Path) -> list[Path]:
    """Return ZIP backups in ``dest_dir`` sorted newest-first."""
    dest_dir = Path(dest_dir)
    if not dest_dir.exists():
        return []
    items = [
        p
        for p in dest_dir.iterdir()
        if p.is_file() and p.name.startswith(_FILENAME_PREFIX) and p.suffix == _FILENAME_SUFFIX
    ]
    items.sort(key=lambda p: p.name, reverse=True)
    return items


def rotate_backups(
    dest_dir: Path, *, keep_last: int = DEFAULT_KEEP_LAST, preserve_full: bool = False
) -> list[Path]:
    """Delete older backups beyond ``keep_last``. Returns the deleted paths."""
    keep_last = max(0, int(keep_last))
    existing = list_backups(dest_dir)
    protected = None
    if preserve_full:
        for path in existing:
            try:
                with zipfile.ZipFile(path) as zf:
                    manifest = _read_manifest(zf)
            except (OSError, zipfile.BadZipFile) as exc:
                _LOGGER.warning("Skipping rotation: cannot confirm backup inventory: %s", exc)
                return []
            if not manifest.db_only and manifest.raw_file_count:
                protected = path
                break
    removed = []
    for path in existing[keep_last:]:
        if path == protected:
            continue
        try:
            path.unlink()
            removed.append(path)
            _LOGGER.info("rotated old backup: %s", path)
        except OSError as exc:
            _LOGGER.warning("could not rotate %s: %s", path, exc)
    return removed


def restore_backup(
    zip_path: Path,
    *,
    destination: Path,
    force: bool = False,
    db_name: str = "garmin_data.db",
) -> BackupManifest:
    """Publish verified warehouse data, never configuration, tokens or lock files.

    ``force`` replaces the DB only. Never merge raw trees or attach existing
    SQLite sidecars to a different snapshot.
    """
    if not db_name or Path(db_name).name != db_name or db_name in {"..", "garmin_files"}:
        raise ValueError("expected a database filename, not a path")
    destination = Path(destination)
    target_db = destination / db_name
    target_raw = destination / "garmin_files"
    if target_db.is_symlink() or (target_db.exists() and not force):
        raise FileExistsError(f"refusing to overwrite existing DB at {target_db}; pass force=True")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = target_db.with_name(db_name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise FileExistsError(f"refusing to restore alongside SQLite sidecar {sidecar}")

    with zipfile.ZipFile(zip_path) as zf:
        manifest = _read_manifest(zf)
        if manifest.raw_file_count and (target_raw.exists() or target_raw.is_symlink()):
            raise FileExistsError(f"refusing to merge into existing raw directory {target_raw}")
        destination.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(destination).free < manifest.db_size_bytes + manifest.raw_total_bytes:
            raise OSError("insufficient disk space to stage the backup")
        with tempfile.TemporaryDirectory(dir=destination, prefix=".garmin-restore-") as tmp:
            stage = Path(tmp)
            _extract_warehouse(zf, stage, manifest)
            staged_raw = stage / "garmin_files"
            has_raw = staged_raw.is_dir()
            if has_raw:
                staged_raw.rename(target_raw)
            try:
                staged_db = stage / "garmin_data.db"
                if force:
                    os.replace(staged_db, target_db)
                else:
                    # Same-filesystem link publishes without clobbering a racing writer.
                    os.link(staged_db, target_db)
            except OSError:
                if has_raw:
                    target_raw.rename(staged_raw)
                raise
    return manifest


def _read_manifest(zf: zipfile.ZipFile) -> BackupManifest:
    try:
        manifest = BackupManifest(**json.loads(zf.read(_MANIFEST_FILENAME)))
        db_info = zf.getinfo("garmin_data.db")
    except (KeyError, TypeError, ValueError) as exc:
        raise OSError(f"missing or invalid {_MANIFEST_FILENAME} or database: {exc}") from exc

    seen: set[Path] = set()
    raw_count = raw_bytes = 0
    for info in zf.infolist():
        name = info.filename
        path = PurePosixPath(name)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or PureWindowsPath(name).drive
            or stat.S_ISLNK(info.external_attr >> 16)
            or Path(name) in seen
        ):
            raise OSError(f"unsafe or duplicate backup member: {name!r}")
        seen.add(Path(name))
        if name.startswith("garmin_files/") and not info.is_dir():
            raw_count += 1
            raw_bytes += info.file_size
    if (
        manifest.db_size_bytes != db_info.file_size
        or manifest.raw_file_count != raw_count
        or manifest.raw_total_bytes != raw_bytes
        or (manifest.db_only and raw_count)
    ):
        raise OSError("backup size or raw file count does not match manifest")
    return manifest


def _extract_warehouse(zf: zipfile.ZipFile, stage: Path, manifest: BackupManifest) -> None:
    for info in zf.infolist():
        if info.is_dir() or info.filename == _MANIFEST_FILENAME:
            continue
        target = stage / info.filename
        with zf.open(info) as source:
            # Read to EOF for ZIP CRC validation, including excluded members.
            if info.filename != "garmin_data.db" and (
                not info.filename.startswith("garmin_files/") or target.name in _TRANSIENT_FILES
            ):
                for _ in iter(lambda: source.read(1 << 20), b""):
                    pass
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                shutil.copyfileobj(source, output, length=1 << 20)

    db = stage / "garmin_data.db"
    if _sha256_file(db) != manifest.db_sha256:
        raise OSError("restored database checksum mismatch")
    # Analytics initialization applies indexes and views, changing the snapshot.
    with contextlib.closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise OSError("restored database failed SQLite quick_check")
    if _row_counts(db) != manifest.row_counts:
        raise OSError("restored database table counts do not match manifest")


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _snapshot_sqlite(source: Path, target: Path) -> None:
    """Snapshot ``source`` to ``target`` using SQLite's online backup API."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _hostname() -> str:
    name = os.environ.get("COMPUTERNAME")
    if name:
        return name
    if hasattr(os, "uname"):
        return os.uname().nodename
    import socket

    return socket.gethostname()


def _build_manifest(
    *,
    snapshot_db: Path,
    raw_files: list[Path],
    config: Config,
    db_only: bool,
    include_tokens: bool,
) -> BackupManifest:
    return BackupManifest(
        created_utc=datetime.now(tz=UTC).isoformat(),
        hostname=_hostname(),
        db_sha256=_sha256_file(snapshot_db),
        db_size_bytes=snapshot_db.stat().st_size,
        raw_file_count=len(raw_files),
        raw_total_bytes=sum(p.stat().st_size for p in raw_files),
        db_only=db_only,
        include_tokens=include_tokens,
        row_counts=_row_counts(snapshot_db),
        python_version=_python_version(),
        package_versions=_package_versions(),
    )


def _write_zip(
    out_path: Path,
    *,
    snapshot_db: Path,
    manifest_path: Path,
    raw_files: Iterable[Path],
    raw_files_root: Path | None,
    include_tokens: bool,
) -> None:
    with zipfile.ZipFile(
        out_path,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=_ZIP_COMPRESSION_LEVEL,
    ) as zf:
        zf.write(snapshot_db, arcname="garmin_data.db")
        zf.write(manifest_path, arcname=_MANIFEST_FILENAME)
        if raw_files_root is not None:
            for p in raw_files:
                arcname = Path("garmin_files") / p.relative_to(raw_files_root)
                zf.write(p, arcname=arcname.as_posix())
        if include_tokens:
            token_dir = Path.home() / ".garminconnect"
            if token_dir.exists():
                for p in token_dir.rglob("*"):
                    if p.is_file():
                        arcname = Path("garmin_tokens") / p.relative_to(token_dir)
                        zf.write(p, arcname=arcname.as_posix())


def _verify_zip(zip_path: Path, manifest: BackupManifest) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            _move_to_failed(zip_path)
            raise OSError(f"zipfile.testzip() reported corruption in {bad}")
        try:
            with zf.open("garmin_data.db") as db:
                sha = _sha256_stream(db)
        except KeyError as exc:
            _move_to_failed(zip_path)
            raise OSError("backup ZIP is missing garmin_data.db") from exc
        if sha != manifest.db_sha256:
            _move_to_failed(zip_path)
            raise OSError(
                f"DB checksum mismatch: manifest={manifest.db_sha256[:12]} actual={sha[:12]}"
            )


def _move_to_failed(zip_path: Path) -> None:
    failed = zip_path.with_suffix(zip_path.suffix + ".failed")
    with contextlib.suppress(OSError):
        shutil.move(str(zip_path), str(failed))


def _sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return _sha256_stream(f)


def _sha256_stream(stream: BinaryIO) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        h.update(chunk)
    return h.hexdigest()


def _row_counts(db_path: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for (name,) in rows:
            quoted = name.replace('"', '""')
            try:
                counts[name] = int(conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0])
            except sqlite3.DatabaseError:
                counts[name] = -1
    finally:
        conn.close()
    return counts


def _python_version() -> str:
    import sys

    return sys.version.split(" ", 1)[0]


def _package_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for pkg in ("garmin-health-data", "streamlit", "fastmcp", "pandas"):
        try:
            from importlib.metadata import PackageNotFoundError, version

            versions[pkg] = version(pkg)
        except (PackageNotFoundError, ImportError):
            versions[pkg] = ""
    return versions
