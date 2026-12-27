"""Tests for garmin_analytics.db."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from garmin_analytics.db import (
    INDEXES_SQL_PATH,
    apply_analytics_indexes,
    db_mtime,
    ensure_warehouse_initialized,
    open_read_only,
    open_writer,
    read_only_connection,
)


def test_indexes_sql_file_exists():
    assert INDEXES_SQL_PATH.exists()
    assert INDEXES_SQL_PATH.read_text(encoding="utf-8").strip().endswith(";")


def test_ensure_warehouse_initialized_sets_wal(warehouse_db: Path):
    ensure_warehouse_initialized(warehouse_db)
    with sqlite3.connect(warehouse_db) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"


def test_open_read_only_rejects_writes(warehouse_db: Path):
    conn = open_read_only(warehouse_db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(
                "INSERT INTO activity VALUES (999, 'cycling', 'road', "
                "'2026-01-01T10:00:00+00:00', 60.0, 1000.0, 0.0, 100.0, NULL)"
            )
    finally:
        conn.close()


def test_read_before_import_does_not_create_a_warehouse(tmp_path):
    path = tmp_path / "incoming" / "data.db"
    with pytest.raises(FileNotFoundError):
        open_read_only(path)
    assert not path.parent.exists()


def test_readers_refresh_views_after_first_import(tmp_path):
    path = tmp_path / "data.db"
    with open_writer(path) as writer:
        writer.execute("CREATE TABLE activity(id INTEGER, sport TEXT, start_ts TEXT)")
        writer.execute("INSERT INTO activity VALUES (42,'running','2025-01-01 12:00:00')")
    reader = open_read_only(path)
    try:
        assert reader.execute("SELECT activity_id FROM v_activity").fetchone()[0] == 42
    finally:
        reader.close()


def test_activity_view_fills_missing_climbing_from_supplemental_metrics(tmp_path):
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE activity(activity_id INTEGER PRIMARY KEY, activity_type_key TEXT);
            CREATE TABLE cycling_agg_metrics(
                activity_id INTEGER PRIMARY KEY, avg_power REAL, elevation_gain REAL
            );
            CREATE TABLE supplemental_activity_metric(
                activity_id INTEGER, metric TEXT, value REAL, PRIMARY KEY(activity_id, metric)
            );
            INSERT INTO activity VALUES (1,'road_biking'),(2,'hiking'),(3,'walking');
            INSERT INTO cycling_agg_metrics VALUES (1,NULL,500);
            INSERT INTO supplemental_activity_metric VALUES
                (1,'elevation_gain',999),
                (2,'elevation_gain',420),(2,'elevation_loss',415),(2,'steps',9000),
                (3,'steps',3000);
            """
        )
    with closing(open_read_only(path)) as reader:
        rows = reader.execute(
            "SELECT activity_id, elevation_gain FROM v_activity ORDER BY activity_id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [(1, 500), (2, 420), (3, None)]


def test_unscoped_readers_reject_a_mixed_warehouse(tmp_path):
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("CREATE TABLE user(user_id INTEGER); INSERT INTO user VALUES(1),(2);")
    with pytest.raises(ValueError, match="Multiple or mismatched"):
        open_read_only(path)


def test_open_read_only_row_factory(warehouse_db: Path):
    conn = open_read_only(warehouse_db)
    try:
        row = conn.execute("SELECT * FROM activity LIMIT 1").fetchone()
        assert row is not None
        # Row supports key access (sqlite3.Row factory).
        assert row["sport"] in ("cycling", "running")
    finally:
        conn.close()


def test_open_writer_allows_writes(warehouse_db: Path):
    conn = open_writer(warehouse_db)
    try:
        conn.execute(
            "INSERT INTO activity VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                100,
                "running",
                "trail",
                "2026-02-01T08:00:00+00:00",
                1800.0,
                5000.0,
                50.0,
                150.0,
                None,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT sport FROM activity WHERE id = 100").fetchone()
        assert row["sport"] == "running"
    finally:
        conn.close()


def test_apply_analytics_indexes_creates_only_existing_target_tables(warehouse_db: Path):
    with sqlite3.connect(warehouse_db) as conn:
        applied = apply_analytics_indexes(conn)
        assert any("activity(sport, start_ts)" in s for s in applied)

        indexes = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
            )
        ]
        # We expect the activity / heart_rate / stress / etc. indexes to land.
        assert "idx_activity_sport_start_ts" in indexes
        assert "idx_heart_rate_user_ts" in indexes


def test_apply_analytics_indexes_skips_missing_tables(tmp_path: Path):
    empty_db = tmp_path / "empty.db"
    with sqlite3.connect(empty_db) as conn:
        # No tables exist — apply should skip every CREATE INDEX gracefully.
        applied = apply_analytics_indexes(conn)
        assert applied == []
        # And the DB should still be openable.
        indexes = list(conn.execute("SELECT name FROM sqlite_master WHERE type='index'"))
        assert indexes == []


def test_db_mtime_returns_zero_for_missing(tmp_path: Path, warehouse_config):
    # warehouse_config sets a real DB; replace with a missing path.
    from garmin_analytics import config as config_mod

    cfg_file = tmp_path / "missing.toml"
    cfg_file.write_text(
        f'[paths]\ndb_path = "{(tmp_path / "nope.db").as_posix()}"\n',
        encoding="utf-8",
    )
    config_mod.load_config.cache_clear()
    cfg = config_mod.load_config(cfg_file)
    assert db_mtime(cfg) == 0.0


def test_db_mtime_reflects_real_file(warehouse_config):
    assert db_mtime(warehouse_config) > 0.0


def test_db_mtime_advances_on_wal_commit_without_checkpoint(warehouse_config):
    """A sync's WAL commit must change the cache seed even without a checkpoint.

    The dashboard derives its Streamlit cache key from ``db_mtime()``. In WAL
    mode a committed write lands in the ``-wal`` sidecar and need not advance
    the main ``.db`` file's mtime until a checkpoint -- which is deferred while
    the running dashboard holds a reader open. The seed must still change so
    cached pages (e.g. Event Readiness) refresh after a Garmin sync.
    """
    cfg = warehouse_config
    ensure_warehouse_initialized(cfg.db_path)

    # Simulate the running dashboard: a reader holding the WAL open so the
    # writer's commit cannot be checkpointed into the main DB file.
    reader = open_read_only(cfg.db_path)
    reader.execute("BEGIN")
    reader.execute("SELECT 1").fetchall()
    try:
        before = db_mtime(cfg)
        main_mtime_before = cfg.db_path.stat().st_mtime
        time.sleep(0.02)

        with open_writer(cfg.db_path) as writer:
            writer.execute("CREATE TABLE IF NOT EXISTS _mtime_probe (k INTEGER PRIMARY KEY)")
            writer.execute("INSERT INTO _mtime_probe (k) VALUES (1)")

        after = db_mtime(cfg)
        main_mtime_after = cfg.db_path.stat().st_mtime
    finally:
        reader.rollback()
        reader.close()

    # The WAL-aware seed advances even though the main file's mtime is the
    # quantity that can lag behind an un-checkpointed WAL.
    assert after != before
    assert main_mtime_after == main_mtime_before


def test_read_only_connection_context_manager(warehouse_config):
    with read_only_connection(warehouse_config) as conn:
        count = conn.execute("SELECT COUNT(*) FROM activity").fetchone()[0]
        assert count == 6


def test_ensure_warehouse_initialized_is_idempotent(warehouse_db: Path):
    # First call sets WAL + applies indexes; second call must be cheap
    # and not error.
    ensure_warehouse_initialized(warehouse_db)
    ensure_warehouse_initialized(warehouse_db)  # should be a no-op
    with sqlite3.connect(warehouse_db) as conn:
        indexes = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
            )
        ]
        assert "idx_activity_start_ts" in indexes
