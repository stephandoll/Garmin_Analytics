"""Tests for src/garmin_analytics/intraday.py."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta

import pytest

from garmin_analytics.intraday import (
    DAY_METRIC_TABLES,
    IntradayUnavailable,
    activity_intraday,
    auto_grain_for_range,
    downsample_series,
    read_daily_metric,
)


def _datetime(d: str):
    from datetime import datetime

    return datetime.fromisoformat(d)


class TestAutoGrain:
    @pytest.mark.parametrize(
        ("span_hours", "expected_seconds"),
        [(0.5, 30), (1.5, 30), (3.0, 60), (8.0, 300), (24.0, 300), (48.0, 900)],
    )
    def test_grain_buckets(self, span_hours, expected_seconds):
        from datetime import datetime, timedelta

        start = datetime(2024, 1, 1, 0, 0)
        end = start + timedelta(hours=span_hours)
        assert auto_grain_for_range(start, end) == expected_seconds


class TestDownsampleSeries:
    def test_hard_cap_is_not_a_rounding_tolerance(self):
        start = datetime(2024, 1, 1)
        rows = [(str(start + timedelta(minutes=2 * i)), i) for i in range(720)]
        result = downsample_series(rows, target_points=500)
        assert result.truncated and len(result.rows) == result.points <= 500
        assert result.rows[-1][1] > 717

    def test_returns_input_when_under_target(self):
        rows = [(f"2024-01-01T00:0{i}:00", i) for i in range(5)]
        result = downsample_series(rows, target_points=10)
        assert result.points == 5
        assert result.truncated is False

    def test_buckets_when_over_target(self):
        rows = [(f"2024-01-01T00:00:{i:02d}", float(i)) for i in range(60)]
        result = downsample_series(rows, target_points=10)
        assert result.points <= 10
        assert result.truncated is True

    def test_rolling_window_smooths(self):
        rows = [(f"2024-01-01T00:00:{i:02d}", float(i)) for i in range(10)]
        smoothed = downsample_series(rows, target_points=10, rolling_window=3)
        # First value unchanged; second is mean of (0,1)=0.5; third is mean (0,1,2)=1.
        assert smoothed.rows[0][1] == 0.0
        assert smoothed.rows[1][1] == 0.5
        assert smoothed.rows[2][1] == 1.0


class TestReadDailyMetric:
    def _make_db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE heart_rate (ts TEXT, heart_rate INTEGER, user_id INTEGER)")
        rows = []
        for h in range(24):
            for m in (0, 30):
                ts = f"2024-06-15T{h:02d}:{m:02d}:00"
                rows.append((ts, 60 + h, 1))
        # Another day to ensure filtering works.
        rows.append(("2024-06-16T01:00:00", 999, 1))
        conn.executemany("INSERT INTO heart_rate VALUES (?, ?, ?)", rows)
        conn.commit()
        return conn

    def test_returns_only_target_day(self):
        conn = self._make_db()
        r = read_daily_metric(conn, "heart_rate", date(2024, 6, 15))
        assert r.metric == "heart_rate"
        assert r.points == 35
        assert r.rows[0][0] == "2024-06-15T07:00:00"
        assert r.rows[-1][0] == "2024-06-16T01:00:00"

    def test_filters_by_user_id(self):
        conn = self._make_db()
        conn.execute("INSERT INTO heart_rate VALUES (?, ?, ?)", ("2024-06-15T00:00:00", 200, 2))
        conn.commit()
        r = read_daily_metric(conn, "heart_rate", date(2024, 6, 15), user_id=1)
        # user 1 has 48 samples; user 2 added 1 — but at ts 00:00:00 user 1 also
        # has a sample, so user_id filter must work.
        user1_samples = [v for _, v in r.rows]
        assert 200 not in user1_samples

    def test_unknown_metric_raises(self):
        conn = self._make_db()
        with pytest.raises(ValueError):
            read_daily_metric(conn, "not_a_real_metric", date(2024, 6, 15))

    def test_missing_table_raises_unavailable(self):
        conn = sqlite3.connect(":memory:")
        with pytest.raises(IntradayUnavailable):
            read_daily_metric(conn, "heart_rate", date(2024, 6, 15))


class TestActivityIntraday:
    def _make_db(self, *, raw=True, down=False):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        if raw:
            conn.execute(
                "CREATE TABLE activity_ts_metric ("
                "activity_id INTEGER, ts TEXT, heart_rate INTEGER, power INTEGER, cadence INTEGER)"
            )
            for sec in range(0, 600, 10):
                ts = f"2024-06-15T08:{sec // 60:02d}:{sec % 60:02d}"
                conn.execute(
                    "INSERT INTO activity_ts_metric VALUES (?, ?, ?, ?, ?)",
                    (1, ts, 140 + sec // 60, 200 + sec, 90),
                )
        if down:
            conn.execute(
                "CREATE TABLE activity_ts_metric_downsampled ("
                "activity_id INTEGER, ts TEXT, heart_rate INTEGER, power INTEGER)"
            )
            for minute in range(10):
                ts = f"2024-06-15T08:{minute:02d}:00"
                conn.execute(
                    "INSERT INTO activity_ts_metric_downsampled VALUES (?, ?, ?, ?)",
                    (1, ts, 145 + minute, 210 + minute),
                )
        conn.commit()
        return conn

    def test_reads_raw_telemetry(self):
        conn = self._make_db()
        result = activity_intraday(conn, 1, ["heart_rate", "power"])
        assert "heart_rate" in result
        assert "power" in result
        assert result["heart_rate"].source == "raw"
        assert result["heart_rate"].points > 0
        assert result["power"].points > 0

    def test_requested_grain_and_retained_aliases(self):
        conn = self._make_db()
        result = activity_intraday(conn, 1, ["heart_rate"], grain_seconds=60)["heart_rate"]
        assert result.grain_seconds == 60 and result.points == 10
        conn.executescript("""
        CREATE TABLE activity_ts_metric_downsampled (
            activity_id INTEGER,bucket_ts TEXT,bucket_seconds INTEGER,name TEXT,value REAL,min_value REAL,max_value REAL);
        INSERT INTO activity_ts_metric_downsampled VALUES
        (2,'2024-06-15 08:00:00',60,'enhanced_speed',6,4,9),
        (2,'2024-06-15 08:00:00',60,'enhanced_altitude',100,90,120);
        """)
        series = activity_intraday(conn, 2, ["speed", "altitude"])
        assert series["speed"].rows == [("2024-06-15 08:00:00", 6, 4, 9)]
        assert series["altitude"].grain_seconds == 60
        assert series["altitude"].source == "downsampled"

    def test_falls_back_to_downsampled(self):
        conn = self._make_db(raw=False, down=True)
        result = activity_intraday(conn, 1, ["heart_rate"])
        assert result["heart_rate"].source == "downsampled"
        assert result["heart_rate"].points == 10

    def test_prefers_raw_by_default(self):
        conn = self._make_db(raw=True, down=True)
        result = activity_intraday(conn, 1, ["heart_rate"])
        assert result["heart_rate"].source == "raw"

    def test_prefer_downsampled_flag(self):
        conn = self._make_db(raw=True, down=True)
        result = activity_intraday(conn, 1, ["heart_rate"], prefer_downsampled=True)
        assert result["heart_rate"].source == "downsampled"

    def test_neither_table_raises(self):
        conn = sqlite3.connect(":memory:")
        with pytest.raises(IntradayUnavailable):
            activity_intraday(conn, 1, ["heart_rate"])


class TestDayMetricTablesConstant:
    def test_includes_expected_metrics(self):
        assert "heart_rate" in DAY_METRIC_TABLES
        assert "stress" in DAY_METRIC_TABLES
        assert "body_battery" in DAY_METRIC_TABLES
        assert "respiration" in DAY_METRIC_TABLES
