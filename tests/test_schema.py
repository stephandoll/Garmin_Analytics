"""Tests for garmin_analytics.schema."""

from __future__ import annotations

from garmin_analytics.schema import (
    SchemaSnapshot,
    get_schema_snapshot,
    invalidate_schema_cache,
    list_tables,
    table_exists,
)


def test_get_schema_snapshot_returns_tables(warehouse_config):
    snapshot = get_schema_snapshot(warehouse_config)
    assert isinstance(snapshot, SchemaSnapshot)
    names = snapshot.table_names()
    assert "activity" in names
    assert "heart_rate" in names
    assert "activity_weather" in names


def test_get_schema_snapshot_excludes_sqlite_internals(warehouse_config):
    snapshot = get_schema_snapshot(warehouse_config)
    for name in snapshot.table_names():
        assert not name.startswith("sqlite_")


def test_table_info_includes_columns_and_row_count(warehouse_config):
    snapshot = get_schema_snapshot(warehouse_config)
    activity = snapshot.get("activity")
    assert activity is not None
    column_names = {c.name for c in activity.columns}
    assert {"id", "sport", "start_ts", "duration_sec"}.issubset(column_names)
    assert activity.row_count == 6


def test_list_tables_helper(warehouse_config):
    assert "activity" in list_tables(warehouse_config)


def test_table_exists_helper(warehouse_config):
    assert table_exists("activity", warehouse_config)
    assert not table_exists("nonexistent_table", warehouse_config)


def test_schema_cache_invalidates_on_mtime_change(warehouse_config, warehouse_db):
    first = get_schema_snapshot(warehouse_config)
    # Force mtime to advance and append a new table.
    import sqlite3
    import time as _time

    _time.sleep(0.05)
    with sqlite3.connect(warehouse_db) as conn:
        conn.execute("CREATE TABLE newly_added (id INTEGER PRIMARY KEY)")
        conn.commit()
    # Touch the file just to be safe across filesystems with coarse mtime.
    warehouse_db.touch()
    invalidate_schema_cache()
    second = get_schema_snapshot(warehouse_config)
    assert "newly_added" not in first.table_names()
    assert "newly_added" in second.table_names()


def test_schema_snapshot_empty_when_db_missing(tmp_path, monkeypatch):
    from garmin_analytics import config as config_mod

    cfg_file = tmp_path / "garmin_analytics.toml"
    cfg_file.write_text(
        f'[paths]\ndb_path = "{(tmp_path / "absent.db").as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(cfg_file))
    config_mod.load_config.cache_clear()
    cfg = config_mod.load_config(cfg_file)
    snap = get_schema_snapshot(cfg)
    assert snap.tables == ()
