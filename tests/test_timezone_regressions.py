"""Regression tests for timezone and local-window edge cases."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime

import pytest

from garmin_analytics.config import Config, load_config
from garmin_analytics.intraday import read_daily_metric
from garmin_analytics.queries import activities_in_range
from garmin_analytics.timeutil import UTC
from garmin_analytics.weather import activities_missing_weather
from garmin_analytics.zones import zones_at
from garmin_mcp.tools import fitness_tools, power_tools


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


@pytest.fixture
def la_timezone_config(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "garmin_analytics.toml"
    cfg.write_text('[user]\ntimezone = "America/Los_Angeles"\n', encoding="utf-8")
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(cfg))
    load_config.cache_clear()
    yield
    load_config.cache_clear()


def test_activities_in_range_handles_space_separated_warehouse_timestamps() -> None:
    conn = _conn()
    conn.executescript(
        """
        CREATE TABLE activity (
            id INTEGER PRIMARY KEY,
            sport TEXT,
            start_ts TEXT
        );
        INSERT INTO activity VALUES (1, 'cycling', '2026-01-01 09:00:00');
        INSERT INTO activity VALUES (2, 'cycling', '2026-01-02 09:00:00');
        INSERT INTO activity VALUES (3, 'running', '2026-01-04 09:00:00');
        INSERT INTO activity VALUES (4, 'cycling', '2026-01-05 00:00:00');
        """
    )

    rows = activities_in_range(
        conn,
        start=datetime(2026, 1, 2, tzinfo=UTC),
        end=datetime(2026, 1, 5, tzinfo=UTC),
        config=Config(),
    )

    assert [row["activity_id"] for row in rows] == [2, 3]


def test_power_duration_curve_uses_exact_number_of_local_days(la_timezone_config) -> None:
    conn = _conn()
    conn.executescript(
        """
        CREATE TABLE activity (
            id INTEGER PRIMARY KEY,
            sport TEXT,
            start_ts TEXT
        );
        CREATE TABLE activity_ts_metric (
            activity_id INTEGER,
            ts TEXT,
            power REAL
        );
        INSERT INTO activity VALUES (1, 'cycling', '2024-06-01 18:00:00');
        INSERT INTO activity VALUES (2, 'cycling', '2024-06-02 18:00:00');
        INSERT INTO activity_ts_metric VALUES (1, '2024-06-01 18:00:00', 500);
        INSERT INTO activity_ts_metric VALUES (2, '2024-06-02 18:00:00', 200);
        """
    )

    result = power_tools.power_duration_curve(
        conn, days=1, durations_sec=[1], end_date="2024-06-02"
    )

    assert result["start"] == "2024-06-02"
    assert result["activity_count"] == 1
    assert result["watts"] == [200.0]
    assert result["best_activity_id_by_duration"] == {"1": 2}


def test_weekly_fitness_summary_anchors_exact_number_of_weeks(la_timezone_config) -> None:
    conn = _conn()
    conn.executescript(
        """
        CREATE TABLE activity (
            id INTEGER PRIMARY KEY,
            sport TEXT,
            start_ts TEXT,
            distance REAL
        );
        INSERT INTO activity VALUES (1, 'cycling', '2024-05-20 18:00:00', 1000);
        INSERT INTO activity VALUES (2, 'cycling', '2024-05-27 18:00:00', 2000);
        INSERT INTO activity VALUES (3, 'cycling', '2024-06-03 18:00:00', 3000);
        """
    )

    result = fitness_tools.weekly_fitness_summary(conn, weeks=2, end_date="2024-06-05")

    assert result["start"] == "2024-05-27"
    assert result["end"] == "2024-06-05"
    assert result["covered_end"] == "2024-06-09"
    assert [week["week"] for week in result["weeks"]] == ["2024-05-27", "2024-06-03"]


def test_weather_since_uses_configured_local_day_boundary(la_timezone_config) -> None:
    conn = _conn()
    conn.executescript(
        """
        CREATE TABLE activity (
            id INTEGER PRIMARY KEY,
            sport TEXT,
            sub_sport TEXT,
            start_ts TEXT
        );
        CREATE TABLE activity_path (
            activity_id INTEGER PRIMARY KEY,
            start_lat REAL,
            start_lon REAL
        );
        INSERT INTO activity VALUES (1, 'cycling', 'road', '2024-05-04 06:30:00');
        INSERT INTO activity VALUES (2, 'cycling', 'road', '2024-05-04 07:30:00');
        INSERT INTO activity_path VALUES (1, 47.61, -122.33);
        INSERT INTO activity_path VALUES (2, 47.61, -122.33);
        """
    )

    rows = activities_missing_weather(conn, since=date(2024, 5, 4))

    assert [int(row["id"]) for row in rows] == [2]


def test_read_daily_metric_datetime_uses_matching_local_day_window(la_timezone_config) -> None:
    conn = _conn()
    conn.executescript(
        """
        CREATE TABLE heart_rate (
            ts TEXT,
            heart_rate INTEGER,
            user_id INTEGER
        );
        INSERT INTO heart_rate VALUES ('2024-06-15 06:30:00', 99, 1);
        INSERT INTO heart_rate VALUES ('2024-06-15 07:30:00', 60, 1);
        INSERT INTO heart_rate VALUES ('2024-06-16 06:30:00', 61, 1);
        INSERT INTO heart_rate VALUES ('2024-06-16 07:30:00', 100, 1);
        """
    )

    result = read_daily_metric(
        conn,
        "heart_rate",
        datetime(2024, 6, 15, 23, 30, tzinfo=UTC),
    )

    assert [int(row[1]) for row in result.rows] == [60, 61]


def test_zones_at_datetime_uses_configured_local_day(la_timezone_config) -> None:
    conn = _conn()
    conn.executescript(
        """
        CREATE TABLE user_profile (
            user_id INTEGER PRIMARY KEY,
            max_hr INTEGER,
            lthr INTEGER,
            resting_hr INTEGER,
            ftp INTEGER
        );
        CREATE TABLE training_load (
            user_id INTEGER,
            date TEXT,
            lthr INTEGER,
            ftp INTEGER
        );
        INSERT INTO user_profile VALUES (1, 190, 170, 50, 250);
        INSERT INTO training_load VALUES (1, '2024-06-14', 165, 240);
        INSERT INTO training_load VALUES (1, '2024-06-15', 175, 260);
        """
    )

    zones = zones_at(conn, datetime(2024, 6, 15, 6, 30, tzinfo=UTC))

    assert zones.hr is not None
    assert zones.power is not None
    assert zones.hr.lthr == 165
    assert zones.power.ftp == 240
