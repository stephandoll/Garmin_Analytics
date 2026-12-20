"""Tests for the weather backfill module."""

from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest

from garmin_analytics.timeutil import UTC
from garmin_analytics.weather import (
    OpenMeteoFetcher,
    WeatherReading,
    activities_missing_weather,
    backfill_weather,
    ensure_weather_table,
    upsert_weather,
)


def _open_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def _seed_activities(conn):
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
        INSERT INTO activity VALUES (1, 'cycling', 'road',       '2024-05-04T08:00:00+00:00');
        INSERT INTO activity VALUES (2, 'cycling', 'indoor_cycling', '2024-05-05T18:00:00+00:00');
        INSERT INTO activity VALUES (3, 'running', 'trail',      '2024-05-06T07:00:00+00:00');
        INSERT INTO activity VALUES (4, 'running', 'treadmill',  '2024-05-07T19:00:00+00:00');
        INSERT INTO activity VALUES (5, 'cycling', 'gravel',     '2024-05-08T09:00:00+00:00');
        INSERT INTO activity_path VALUES (1, 47.61, -122.33);
        INSERT INTO activity_path VALUES (2, 47.61, -122.33);
        INSERT INTO activity_path VALUES (3, 47.65, -122.30);
        INSERT INTO activity_path VALUES (4, NULL, NULL);
        INSERT INTO activity_path VALUES (5, 47.70, -122.20);
        """
    )
    conn.commit()


class StubFetcher:
    def __init__(self):
        self.calls: list[tuple[float, float, datetime]] = []

    def fetch(self, lat, lon, ts):
        self.calls.append((lat, lon, ts))
        return WeatherReading(
            temp_c=18.0,
            feels_c=17.0,
            humidity_pct=60.0,
            wind_ms=2.5,
            wind_dir_deg=180.0,
            precip_mm=0.0,
            source="stub",
        )


class TestEnsureWeatherTable:
    def test_creates_table(self):
        conn = _open_db()
        ensure_weather_table(conn)
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='activity_weather'"
        ).fetchone()
        assert row is not None

    def test_is_idempotent(self):
        conn = _open_db()
        ensure_weather_table(conn)
        ensure_weather_table(conn)  # no-op


class TestUpsertWeather:
    def test_insert_then_replace(self):
        conn = _open_db()
        ensure_weather_table(conn)
        r1 = WeatherReading(20.0, 19.0, 50.0, 1.0, 90.0, 0.0, "stub")
        upsert_weather(conn, 42, r1)
        r2 = WeatherReading(22.0, 21.0, 55.0, 1.5, 95.0, 0.1, "stub")
        upsert_weather(conn, 42, r2)
        rows = conn.execute("SELECT * FROM activity_weather WHERE activity_id=42").fetchall()
        assert len(rows) == 1
        assert rows[0]["temp_c"] == 22.0
        assert rows[0]["humidity_pct"] == 55.0


class TestActivitiesMissingWeather:
    def test_skips_indoor_and_missing_gps(self):
        conn = _open_db()
        _seed_activities(conn)
        ensure_weather_table(conn)
        missing = activities_missing_weather(conn)
        ids = sorted(int(r["id"]) for r in missing)
        # activity 2 (indoor), 4 (no gps) should be excluded.
        assert ids == [1, 3, 5]

    def test_excludes_already_backfilled(self):
        conn = _open_db()
        _seed_activities(conn)
        ensure_weather_table(conn)
        upsert_weather(
            conn,
            1,
            WeatherReading(18.0, 17.0, 60.0, 2.5, 180.0, 0.0, "stub"),
        )
        ids = sorted(int(r["id"]) for r in activities_missing_weather(conn))
        assert 1 not in ids
        assert ids == [3, 5]

    def test_respects_limit(self):
        conn = _open_db()
        _seed_activities(conn)
        ensure_weather_table(conn)
        rows = activities_missing_weather(conn, limit=2)
        assert len(rows) <= 2


class TestBackfillWeather:
    def test_writes_all_outdoor_rows(self):
        conn = _open_db()
        _seed_activities(conn)
        stub = StubFetcher()
        stats = backfill_weather(conn=conn, fetcher=stub)
        assert stats["candidates"] == 3
        assert stats["fetched"] == 3
        assert stats["written"] == 3
        rows = conn.execute(
            "SELECT activity_id FROM activity_weather ORDER BY activity_id"
        ).fetchall()
        assert [int(r["activity_id"]) for r in rows] == [1, 3, 5]

    def test_records_skip_on_fetcher_failure(self):
        conn = _open_db()
        _seed_activities(conn)

        class FailFetcher:
            def fetch(self, lat, lon, ts):
                return None

        stats = backfill_weather(conn=conn, fetcher=FailFetcher())
        assert stats["candidates"] == 3
        assert stats["fetched"] == 3
        assert stats["written"] == 0
        assert stats["skipped"] == 3
        assert stats["failed"] == 3


class TestOpenMeteoPayloadParse:
    def test_exact_hour_match(self):
        from garmin_analytics.weather import _reading_from_payload

        payload = {
            "hourly": {
                "time": ["2024-05-04T07:00", "2024-05-04T08:00", "2024-05-04T09:00"],
                "temperature_2m": [12.0, 14.0, 16.0],
                "apparent_temperature": [10.0, 12.0, 14.0],
                "relative_humidity_2m": [70, 65, 60],
                "wind_speed_10m": [2.0, 2.5, 3.0],
                "wind_direction_10m": [180, 200, 220],
                "precipitation": [0.0, 0.0, 0.1],
            }
        }
        ts = datetime(2024, 5, 4, 8, 0, tzinfo=UTC)
        r = _reading_from_payload(payload, ts)
        assert r is not None
        assert r.temp_c == 14.0
        assert r.humidity_pct == 65
        assert r.source == "open-meteo"


class TestFetcherSmoke:
    def test_construct(self):
        # Cheap sanity: don't hit the network here.
        f = OpenMeteoFetcher()
        assert f._timeout > 0

    @pytest.mark.needs_network
    def test_live_fetch(self):  # pragma: no cover — only runs when explicitly selected
        f = OpenMeteoFetcher()
        r = f.fetch(47.61, -122.33, datetime(2024, 5, 4, 8, 0, tzinfo=UTC))
        assert r is not None
