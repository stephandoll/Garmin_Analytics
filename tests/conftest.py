"""Shared fixtures for tests that need a synthetic warehouse DB."""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from garmin_analytics import config as config_mod
from garmin_analytics import db as db_mod
from garmin_analytics import schema as schema_mod
from garmin_analytics.timeutil import UTC

FIXTURE_DB = Path(__file__).resolve().parent / "fixtures" / "garmin_sample.db"


def _build_minimal_warehouse(db_path: Path) -> None:
    """Create a tiny SQLite DB that mimics garmin-health-data's surface.

    Only the tables the analytics layer touches in unit tests are
    created. The synthetic generator in `tests/fixtures/build_fixture.py`
    (Phase 1, build-fixture todo) will produce a richer DB; this is the
    minimal seed so db.py / schema.py / queries.py have something to
    introspect now.
    """
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE activity (
                id INTEGER PRIMARY KEY,
                sport TEXT NOT NULL,
                sub_sport TEXT,
                start_ts TEXT NOT NULL,
                duration_sec REAL,
                distance_m REAL,
                elevation_gain_m REAL,
                avg_hr REAL,
                avg_power REAL
            );
            CREATE TABLE heart_rate (
                user_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                bpm INTEGER
            );
            CREATE TABLE stress (
                user_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                score INTEGER
            );
            CREATE TABLE body_battery (
                user_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                value INTEGER
            );
            CREATE TABLE training_load (
                user_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                acute REAL,
                chronic REAL,
                tsb REAL
            );
            CREATE TABLE respiration (
                user_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                rpm REAL
            );
            CREATE TABLE activity_ts_metric (
                activity_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                hr INTEGER,
                power REAL,
                cadence INTEGER,
                speed_mps REAL,
                altitude_m REAL,
                temperature_c REAL
            );
            CREATE TABLE activity_weather (
                activity_id INTEGER PRIMARY KEY,
                temp_c REAL,
                feels_c REAL,
                humidity_pct REAL,
                wind_ms REAL,
                wind_dir_deg REAL,
                precip_mm REAL,
                source TEXT,
                fetched_at TEXT
            );
            """
        )

        base = datetime(2026, 1, 1, 9, 0, 0, tzinfo=UTC)
        activities: list[tuple[Any, ...]] = []
        for idx in range(6):
            sport = "cycling" if idx % 2 == 0 else "running"
            start = base + timedelta(days=idx)
            activities.append(
                (
                    idx + 1,
                    sport,
                    "road",
                    start.isoformat(),
                    3600.0 + idx * 300,
                    25000.0 + idx * 1000,
                    300.0 + idx * 20,
                    140.0 + idx,
                    200.0 if sport == "cycling" else None,
                )
            )
        conn.executemany("INSERT INTO activity VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", activities)
        conn.commit()


@pytest.fixture
def warehouse_db(tmp_path: Path) -> Path:
    """Create a fresh synthetic warehouse for a test and return its path."""
    db_path = tmp_path / "garmin_data.db"
    _build_minimal_warehouse(db_path)
    return db_path


@pytest.fixture
def warehouse_config(
    warehouse_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> config_mod.Config:
    """Build a Config pointing at the synthetic warehouse."""
    cfg_file = tmp_path / "garmin_analytics.toml"
    cfg_file.write_text(
        f'[paths]\ndb_path = "{warehouse_db.as_posix()}"\n'
        f'log_dir = "{(tmp_path / "logs").as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(cfg_file))
    config_mod.load_config.cache_clear()
    db_mod._INITIALIZED.clear()
    schema_mod.invalidate_schema_cache()
    return config_mod.load_config(cfg_file)


@pytest.fixture(autouse=True)
def _reset_module_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Ensure each test starts with a clean lru_cache and DB-init set."""
    config_mod.load_config.cache_clear()
    db_mod._INITIALIZED.clear()
    schema_mod.invalidate_schema_cache()
    monkeypatch.delenv("GARMIN_ANALYTICS_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        config_mod, "default_config_path", lambda: tmp_path / "garmin_analytics.toml"
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    yield


@pytest.fixture(scope="session")
def sample_db_path() -> Path:
    """Absolute path of the committed sample DB. Read-only callers can use it directly."""
    if not FIXTURE_DB.exists():  # pragma: no cover - friendly message
        msg = (
            f"Fixture DB missing at {FIXTURE_DB}. "
            f"Regenerate with: python tests/fixtures/build_fixture.py"
        )
        raise RuntimeError(msg)
    return FIXTURE_DB


@pytest.fixture
def sample_db_copy(tmp_path: Path, sample_db_path: Path) -> Path:
    """Per-test copy of the sample DB so a test can mutate it safely."""
    dst = tmp_path / "garmin_sample.db"
    shutil.copyfile(sample_db_path, dst)
    return dst


@pytest.fixture
def sample_conn(sample_db_copy: Path):
    """Per-test sqlite3 connection backed by a fresh copy of the sample DB."""
    # check_same_thread=False mirrors production (db.open_read_only) so
    # FastMCP tool roundtrip tests, which dispatch tools onto a worker
    # thread, can share the test connection.
    conn = sqlite3.connect(sample_db_copy, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()
