"""Tests for ZIP backup + restore."""

from __future__ import annotations

import json
import os
import sqlite3
import zipfile
from dataclasses import asdict
from pathlib import Path

import pytest

from garmin_analytics.backup import (
    BackupManifest,
    create_backup,
    list_backups,
    restore_backup,
    rotate_backups,
)
from garmin_analytics.config import load_config


def _make_warehouse(tmp_path: Path) -> Path:
    db_path = tmp_path / "garmin_data.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE activity (id INTEGER PRIMARY KEY, sport TEXT);
        INSERT INTO activity VALUES (1, 'cycling');
        INSERT INTO activity VALUES (2, 'running');
        CREATE TABLE user_profile (user_id INTEGER, max_hr INTEGER);
        INSERT INTO user_profile VALUES (1, 190);
        """
    )
    conn.commit()
    conn.close()
    return db_path


def _make_raw_files(tmp_path: Path) -> Path:
    raw = tmp_path / "garmin_files"
    storage = raw / "storage"
    storage.mkdir(parents=True)
    (storage / "activity_1.fit").write_bytes(b"FIT_BYTES_1")
    (storage / "activity_2.fit").write_bytes(b"FIT_BYTES_2")
    return raw


@pytest.fixture
def warehouse(tmp_path):
    db_path = _make_warehouse(tmp_path)
    raw_dir = _make_raw_files(tmp_path)

    cfg_path = tmp_path / "garmin_analytics.toml"
    cfg_path.write_text(
        f"""
[user]
timezone = "UTC"

[units]
distance = "km"
elevation = "m"
temperature = "C"
weight = "kg"
pace = "min/km"

[paths]
db_path = "{db_path.as_posix()}"
raw_files_dir = "{raw_dir.as_posix()}"
backup_dest = "{(tmp_path / "backups").as_posix()}"
log_dir = "{(tmp_path / "logs").as_posix()}"

[logging]
level = "INFO"
keep_days = 14
toast_on_failure = false

[sync]
retention_downsample_older_than = "12m"
retention_downsample_grain = "60s"
retention_prune_older_than = "12m"

[weather]
enabled = false
provider = "open-meteo"
backfill_on_sync = false

[dashboard]
default_rolling_window_samples = 5
default_intraday_grain = "auto"
map_color_metric = "speed"

[mcp]
max_rows_per_query = 10000
max_points_per_series = 500
query_timeout_sec = 30

[backup]
keep_last = 10
include_tokens = false
schedule = "weekly"
""",
        encoding="utf-8",
    )
    return load_config(cfg_path)


class TestCreateBackup:
    def test_writes_zip_with_db_and_raw_files(self, warehouse, tmp_path):
        dest = tmp_path / "out"
        result = create_backup(warehouse, dest)
        assert result.path.exists()
        assert result.path.suffix == ".zip"
        with zipfile.ZipFile(result.path) as zf:
            names = zf.namelist()
            assert "garmin_data.db" in names
            assert "BACKUP_MANIFEST.json" in names
            raw_entries = [n for n in names if n.startswith("garmin_files/")]
            assert len(raw_entries) == 2

    def test_manifest_round_trips_via_restore(self, warehouse, tmp_path):
        dest = tmp_path / "out"
        result = create_backup(warehouse, dest)
        target = tmp_path / "restored"
        manifest = restore_backup(result.path, destination=target)
        assert isinstance(manifest, BackupManifest)
        assert manifest.db_sha256 == result.manifest.db_sha256
        restored_db = target / "garmin_data.db"
        assert restored_db.exists()
        # confirm tables made it across
        conn = sqlite3.connect(restored_db)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM activity").fetchone()
            assert rows[0] == 2
        finally:
            conn.close()

    def test_db_only_skips_raw_files(self, warehouse, tmp_path):
        dest = tmp_path / "out_db_only"
        result = create_backup(warehouse, dest, db_only=True)
        with zipfile.ZipFile(result.path) as zf:
            names = zf.namelist()
            assert "garmin_data.db" in names
            assert not any(n.startswith("garmin_files/") for n in names)
        assert result.manifest.db_only is True

    def test_does_not_include_tokens_by_default(self, warehouse, tmp_path):
        dest = tmp_path / "out_no_tokens"
        result = create_backup(warehouse, dest)
        with zipfile.ZipFile(result.path) as zf:
            assert not any("garmin_tokens" in n for n in zf.namelist())
        assert result.manifest.include_tokens is False

    def test_manifest_contains_row_counts(self, warehouse, tmp_path):
        dest = tmp_path / "rc"
        result = create_backup(warehouse, dest)
        assert result.manifest.row_counts.get("activity") == 2
        assert result.manifest.row_counts.get("user_profile") == 1

    def test_temp_file_is_renamed_on_success(self, warehouse, tmp_path):
        dest = tmp_path / "atomic"
        result = create_backup(warehouse, dest)
        assert not result.path.with_suffix(".zip.tmp").exists()
        assert result.path.exists()


class TestRotation:
    def test_missing_raw_source_never_rotates_last_complete_backup(self, warehouse, tmp_path):
        dest = tmp_path / "archives"
        old = create_backup(warehouse, dest, keep_last=1)
        previous = old.path.rename(dest / "garmin_backup_20000101_000000.zip")
        warehouse.raw_files_dir.rename(tmp_path / "unmounted")
        with pytest.raises(FileNotFoundError, match="raw directory"):
            create_backup(warehouse, dest, keep_last=1)
        assert list_backups(dest) == [previous]
        snapshot = create_backup(warehouse, dest, keep_last=1, db_only=True)
        assert list_backups(dest) == [snapshot.path, previous]

    def test_keeps_only_last_n(self, warehouse, tmp_path, monkeypatch):
        dest = tmp_path / "rot"
        dest.mkdir()
        # Hand-craft 5 fake backup files; oldest first
        for i in range(5):
            (dest / f"garmin_backup_2024010{i}_120000.zip").write_bytes(b"x")
        removed = rotate_backups(dest, keep_last=3)
        remaining = list_backups(dest)
        assert len(remaining) == 3
        assert len(removed) == 2

    def test_zero_keeps_all(self, tmp_path):
        dest = tmp_path / "zero"
        dest.mkdir()
        (dest / "garmin_backup_20240101_120000.zip").write_bytes(b"x")
        removed = rotate_backups(dest, keep_last=0)
        assert len(removed) == 1


class TestRestoreSafety:
    @pytest.mark.parametrize("invalid", ["sha", "counts", "traversal"])
    def test_bad_archive_never_replaces_existing_data(self, warehouse, tmp_path, invalid):
        original = create_backup(warehouse, tmp_path / "out")
        manifest = asdict(original.manifest)
        if invalid == "sha":
            manifest["db_sha256"] = "0" * 64
        elif invalid == "counts":
            manifest["row_counts"]["activity"] += 1
        bad = tmp_path / "invalid.zip"
        with zipfile.ZipFile(original.path) as source, zipfile.ZipFile(bad, "w") as archive:
            for name in source.namelist():
                if name != "BACKUP_MANIFEST.json":
                    archive.writestr(name, source.read(name))
            archive.writestr("BACKUP_MANIFEST.json", json.dumps(manifest))
            if invalid == "traversal":
                archive.writestr("../outside", b"bad")
        target = tmp_path / "restore"
        target.mkdir()
        db = target / "garmin_data.db"
        db.write_bytes(b"original")
        with pytest.raises(OSError):
            restore_backup(bad, destination=target, force=True)
        assert db.read_bytes() == b"original"
        assert list(target.iterdir()) == [db]
        assert not (tmp_path / "outside").exists()

    def test_old_archive_locks_and_metadata_are_not_installed(self, warehouse, tmp_path):
        result = create_backup(warehouse, tmp_path / "out")
        manifest = asdict(result.manifest)
        manifest["raw_file_count"] += 1
        manifest["raw_total_bytes"] += 4
        legacy = tmp_path / "legacy.zip"
        with zipfile.ZipFile(result.path) as source, zipfile.ZipFile(legacy, "w") as archive:
            for name in source.namelist():
                if name != "BACKUP_MANIFEST.json":
                    archive.writestr(name, source.read(name))
            archive.writestr("BACKUP_MANIFEST.json", json.dumps(manifest))
            archive.writestr("garmin_files/.sync.lock", b"busy")
            archive.writestr("garmin_analytics.toml", b"wrong settings")
        target = tmp_path / "restore"
        target.mkdir()
        config = target / "garmin_analytics.toml"
        config.write_bytes(b"local")
        restore_backup(legacy, destination=target)
        assert config.read_bytes() == b"local"
        assert not (target / "garmin_files/.sync.lock").exists()
        assert not (target / "BACKUP_MANIFEST.json").exists()
        assert len(list((target / "garmin_files/storage").iterdir())) == 2

    def test_failed_db_publication_rolls_back_raw_tree(self, warehouse, tmp_path, monkeypatch):
        result = create_backup(warehouse, tmp_path / "out")
        target = tmp_path / "restore"

        def blocked(*args):
            raise OSError("write failed")

        monkeypatch.setattr(os, "link", blocked)
        with pytest.raises(OSError, match="write failed"):
            restore_backup(result.path, destination=target)
        assert not list(target.iterdir())

    @pytest.mark.parametrize("conflict", ["garmin_files", "garmin_data.db-wal"])
    def test_raw_and_wal_conflicts_are_preserved(self, warehouse, tmp_path, conflict):
        result = create_backup(warehouse, tmp_path / "out")
        target = tmp_path / "restore"
        target.mkdir()
        (target / conflict).touch()
        with pytest.raises(FileExistsError):
            restore_backup(result.path, destination=target, force=True)
        assert (target / conflict).exists()
        assert not (target / "garmin_data.db").exists()

    def test_unmounted_cloud_folder_does_not_create_local_backups(self, warehouse, tmp_path):
        mount = tmp_path / "not-mounted"
        with pytest.raises(OSError, match="active mount"):
            create_backup(warehouse, mount / "backups", require_mount=mount)
        assert not mount.exists()

    def test_refuses_to_overwrite_without_force(self, warehouse, tmp_path):
        dest = tmp_path / "rs"
        result = create_backup(warehouse, dest)
        target = tmp_path / "restored"
        target.mkdir()
        (target / "garmin_data.db").write_bytes(b"existing")
        with pytest.raises(FileExistsError):
            restore_backup(result.path, destination=target)

    def test_force_overwrites(self, warehouse, tmp_path):
        dest = tmp_path / "rs2"
        result = create_backup(warehouse, dest)
        target = tmp_path / "restored2"
        target.mkdir()
        (target / "garmin_data.db").write_bytes(b"existing")
        manifest = restore_backup(result.path, destination=target, force=True)
        assert manifest.db_sha256 == result.manifest.db_sha256


class TestListBackups:
    def test_sorted_newest_first(self, tmp_path):
        dest = tmp_path / "ls"
        dest.mkdir()
        (dest / "garmin_backup_20240101_120000.zip").write_bytes(b"x")
        (dest / "garmin_backup_20240201_120000.zip").write_bytes(b"x")
        (dest / "garmin_backup_20240301_120000.zip").write_bytes(b"x")
        # Junk files must be ignored.
        (dest / "random.zip").write_bytes(b"x")
        result = list_backups(dest)
        assert [p.name for p in result] == [
            "garmin_backup_20240301_120000.zip",
            "garmin_backup_20240201_120000.zip",
            "garmin_backup_20240101_120000.zip",
        ]

    def test_empty_dest_returns_empty(self, tmp_path):
        assert list_backups(tmp_path / "missing") == []
