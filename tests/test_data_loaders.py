"""Unit tests for the new ``_data.py`` cached accessors."""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from garmin_analytics.sport_taxonomy import classify
from garmin_dashboard import _data
from garmin_dashboard.components.charts import training_zones_recovery_chart


@pytest.fixture
def warehouse_env(
    tmp_path: Path,
    sample_db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Stage a temp dir with a copy of the fixture DB and a config pointing at it."""
    db_target = tmp_path / "garmin_data.db"
    shutil.copy2(sample_db_path, db_target)

    toml = tmp_path / "garmin_analytics.toml"
    toml.write_text(
        f"""
[paths]
db_path       = "{db_target.as_posix()}"
raw_files_dir = "{(tmp_path / "garmin_files").as_posix()}"
backup_dest   = "{(tmp_path / "backups").as_posix()}"
log_dir       = "{(tmp_path / "logs").as_posix()}"

[training_plans]
output_dir = "{(tmp_path / "training_plans").as_posix()}"
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(toml))
    monkeypatch.chdir(tmp_path)
    # Bust any cached config/data from previous test runs in this process.
    _data.get_config.clear()
    _data.load_personal_records.clear()
    _data.load_daily_intraday.clear()
    _data.load_sleep_for_day.clear()
    _data.load_activity_date_bounds.clear()
    _data.load_activity_map.clear()
    _data.load_similar_activities.clear()
    _data.load_sleep_analysis.clear()
    _data.load_daily_health_history.clear()
    _data.load_weekly_zone_recovery.clear()
    _data.load_zone_recovery_activity_days.clear()
    _data.load_weekly_review.clear()
    _data.load_performance_trends.clear()
    _data.load_activity_peak_curve.clear()
    _data.load_peak_power_curve.clear()
    _data.load_training_risk.clear()
    _data.load_yoy_cumulative.clear()
    _data.load_training_plan_calendar_cache.clear()
    _data.load_event_readiness.clear()
    _data.load_tour_training_progress.clear()
    _data.load_route_heatmap_bundle.clear()
    return tmp_path


def test_load_personal_records_returns_fixture_records(warehouse_env: Path):
    mtime = _data.cache_mtime()
    records = _data.load_personal_records(mtime)
    assert len(records) == 3
    sports = {r.sport for r in records}
    assert sports == {"running", "cycling"}
    # Records must be ordered newest-first by achieved_ts when the column exists.
    timestamps = [r.achieved_ts for r in records if r.achieved_ts is not None]
    assert timestamps == sorted(timestamps, reverse=True)


def test_local_dates_and_recovery_agree_across_pages(warehouse_env, monkeypatch):
    day = date(2024, 6, 2)
    monkeypatch.setattr(_data, "local_today", lambda cfg=None: day)
    with sqlite3.connect(warehouse_env / "garmin_data.db") as conn:
        conn.executescript("""
        ALTER TABLE activity ADD COLUMN timezone_offset_hours REAL;
        INSERT INTO activity(id,user_id,sport,start_ts,duration,moving_time,distance,max_hr,timezone_offset_hours)
            VALUES(100,1,'cycling','2024-06-03 01:30:00',3600,3000,1609.344,140,2);
        ALTER TABLE sleep ADD COLUMN end_ts TEXT;
        ALTER TABLE sleep ADD COLUMN resting_heart_rate INTEGER;
        UPDATE sleep SET end_ts='2024-06-02 14:00:00',resting_heart_rate=54 WHERE sleep_date='2024-06-02';
        DELETE FROM body_battery;
        INSERT INTO body_battery VALUES (1,'2024-06-02 14:00:00',90),(1,'2024-06-03 02:00:00',20);
        UPDATE personal_record SET achieved_ts='2024-06-03 01:30:00';
        """)
    key = _data.cache_mtime()
    assert _data.load_personal_records(key)[0].achieved_ts.date() == day
    rollup = _data.load_recent_health_summary(key, days=1)[0]
    assert (rollup.resting_hr, rollup.body_battery_wake) == (54, 90)
    assert _data.load_daily_health_history(key, days=1).at[day, "body_battery_min"] == 20
    weekly = _data.load_weekly_volume(key, weeks=1)
    assert weekly["week"].tolist() == [date(2024, 5, 27)]
    markers = _data.load_zone_recovery_activity_days(key, weeks=1, end_date=day)
    assert markers["day"].tolist() == [day]
    assert _data.load_weekly_review(key, date(2024, 5, 27)).total_duration_s == 3000
    assert _data.load_ctl_atl_tsb(key, days=1).dates == (day,)
    monkeypatch.setattr(_data, "local_today", lambda cfg=None: day + timedelta(days=1))
    assert key != _data.cache_mtime()
    assert _data.load_ctl_atl_tsb(key, days=1).dates == (day + timedelta(days=1),)


def test_repeated_hour_has_distinct_offsets(warehouse_env):
    with sqlite3.connect(warehouse_env / "garmin_data.db") as conn:
        conn.executemany(
            "INSERT INTO heart_rate(user_id,ts,heart_rate) VALUES(1,?,60)",
            [("2024-11-03 08:30:00",), ("2024-11-03 09:30:00",)],
        )
    result = _data.load_daily_intraday_local(_data.cache_mtime(), date(2024, 11, 3), "heart_rate")
    assert [ts for ts, _ in result.rows] == [
        "2024-11-03T01:30:00-07:00",
        "2024-11-03T01:30:00-08:00",
    ]


def test_two_same_day_courses_and_fractional_percentages():
    events = _data._event_day_rows(
        [{"event_date": "2024-06-02", "course_id": key} for key in ("a", "b")]
    )
    details = {
        key: {
            "distance_m": 1000,
            "unpavedPercentage": 0.5,
            "route_points_json": json.dumps([{"lat": 10, "lon": x}, {"lat": 10, "lon": x + 1}]),
            "elevation_profile_json": json.dumps(
                [{"distance_m": 0, "elevation_m": 10}, {"distance_m": 1000, "elevation_m": 20}]
            ),
        }
        for key, x in (("a", 1), ("b", 3))
    }
    rows = _data._attach_course_details(events, details)
    combined = _data.build_combined_course(rows)
    assert combined.gpx_text.count("<trkpt") == 4
    assert combined.profile[-1]["distance_m"] == 2000
    assert rows.iloc[0]["unpaved_distance_m"] == 10
    assert (
        _data._course_surface_metrics({"distance_m": 1000, "unpavedFraction": 0.5})["unpaved_pct"]
        == 50
    )


def test_load_tour_training_progress_uses_manual_targets(warehouse_env: Path):
    mtime = _data.cache_mtime()
    result = _data.load_tour_training_progress(
        mtime,
        event_date=date(2024, 7, 31),
        sport="cycling",
        weeks=4,
        weekly_hours_target=8.0,
        weekly_distance_target_m=160000.0,
        long_ride_hours_target=5.0,
    )

    assert result["plan_source"] == "manual_targets"
    assert "readiness" in result
    weekly = result["weekly"]
    assert not weekly.empty
    assert {"planned_hours", "actual_hours", "long_ride_hours"}.issubset(weekly.columns)


def test_calendar_fallback_sorts_and_counts_only_workouts_in_window(warehouse_env: Path):
    cache = _data.get_config().training_plan_calendar_cache_path
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps(
            {
                "status": "ok",
                "workout_count": 4,
                "planned_workouts": [
                    {"date": "2025-01-31"},
                    {"date": "2024-12-31"},
                    {"date": "2025-02-01"},
                    {"date": "2025-01-01"},
                ],
            }
        ),
        encoding="utf-8",
    )
    calendar = _data.load_training_plan_calendar_cache(
        _data.cache_mtime(), window=(date(2025, 1, 1), date(2025, 1, 31))
    )
    assert calendar["workout_count"] == 2
    assert [w["date"] for w in calendar["planned_workouts"]] == ["2025-01-01", "2025-01-31"]


def test_load_event_readiness_uses_synced_event_tables(warehouse_env: Path):
    db = warehouse_env / "garmin_data.db"
    today = _data.local_today(_data.get_config())
    event_day_1 = today + timedelta(days=30)
    event_day_2 = today + timedelta(days=31)
    workout_day = today + timedelta(days=10)
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE garmin_calendar_event (
                event_uid TEXT PRIMARY KEY,
                source TEXT,
                event_date TEXT,
                title TEXT,
                event_type TEXT,
                sport TEXT,
                distance_m REAL,
                elevation_gain_m REAL,
                course_id TEXT,
                course_name TEXT,
                course_url TEXT,
                event_id TEXT,
                calendar_item_id TEXT,
                raw_json TEXT,
                synced_at TEXT
            );
            CREATE TABLE garmin_planned_workout (
                planned_workout_uid TEXT PRIMARY KEY,
                source TEXT,
                workout_date TEXT,
                sport TEXT,
                title TEXT,
                workout_type TEXT,
                duration_sec REAL,
                distance_m REAL,
                planned_load REAL,
                workout_id TEXT,
                scheduled_workout_id TEXT,
                plan_id TEXT,
                plan_name TEXT,
                calendar_item_id TEXT,
                intensity_target TEXT,
                raw_json TEXT,
                synced_at TEXT
            );
            CREATE TABLE garmin_course_detail (
                source TEXT,
                course_id TEXT,
                course_name TEXT,
                distance_m REAL,
                elevation_gain_m REAL,
                elevation_loss_m REAL,
                route_points_json TEXT,
                elevation_profile_json TEXT,
                raw_json TEXT,
                synced_at TEXT,
                PRIMARY KEY (source, course_id)
            );
            """
        )
        conn.executemany(
            "INSERT INTO garmin_calendar_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "event:activity",
                    "garmin_connect",
                    today.isoformat(),
                    "Seattle Road Cycling",
                    "activity",
                    "cycling",
                    8000000,
                    500,
                    None,
                    None,
                    None,
                    "activity-1",
                    None,
                    '{"itemType": "activity"}',
                    "2024-06-01T00:00:00Z",
                ),
                (
                    "event:1",
                    "garmin_connect",
                    event_day_1.isoformat(),
                    "Tour day 1",
                    "race",
                    "cycling",
                    100000,
                    1500,
                    "c1",
                    "Course 1",
                    "https://connect.garmin.com/modern/course/c1",
                    "e1",
                    None,
                    "{}",
                    "2024-06-01T00:00:00Z",
                ),
                (
                    "event:2",
                    "garmin_connect",
                    event_day_2.isoformat(),
                    "Tour day 2",
                    "race",
                    "cycling",
                    90000,
                    1200,
                    "c2",
                    "Course 2",
                    "https://connect.garmin.com/modern/course/c2",
                    "e2",
                    None,
                    "{}",
                    "2024-06-01T00:00:00Z",
                ),
            ],
        )
        conn.execute(
            "INSERT INTO garmin_planned_workout VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "workout:1",
                "garmin_connect",
                workout_day.isoformat(),
                "cycling",
                "Long ride",
                "endurance",
                7200,
                60000,
                90,
                "w1",
                "s1",
                "p1",
                "Tour plan",
                None,
                "z2",
                "{}",
                "2024-06-01T00:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO garmin_course_detail VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "garmin_connect",
                "c1",
                "Course 1",
                100000,
                1500,
                1200,
                '[{"lat": 47.1, "lon": -122.1}, {"lat": 47.2, "lon": -122.2}]',
                '[{"distance_m": 0, "elevation_m": 10}, {"distance_m": 1000, "elevation_m": 100}]',
                '{"unpavedPercentage": 35}',
                "2024-06-01T00:00:00Z",
            ),
        )
        conn.commit()

    mtime = _data.cache_mtime()
    result = _data.load_event_readiness(
        mtime,
        sport="cycling",
        fallback_event_date=today + timedelta(days=60),
        weeks=4,
    )

    assert result["event_source"] == "garmin_connect"
    assert result["event_summary"]["start_date"] == event_day_1
    assert result["event_summary"]["days"] == 2
    assert result["event_summary"]["total_distance_m"] == 190000
    assert not result["expected_effort"].empty
    assert "projected_ctl" in result["readiness"]
    assert result["confidence"]["label"] in {"Low", "Medium", "High"}
    assert result["readiness"]["confidence"] == result["confidence"]
    first_day = result["event_days"].iloc[0]
    assert bool(first_day["has_route_map"])
    assert bool(first_day["has_elevation_profile"])
    assert first_day["unpaved_pct"] == pytest.approx(35.0)
    assert first_day["surface_adjustment_factor"] == pytest.approx(1.0875)
    assert result["event_summary"]["surface_known_days"] == 1
    assert result["event_summary"]["unpaved_pct"] == pytest.approx(35.0)
    effort_day = result["expected_effort"].iloc[0]
    assert effort_day["estimated_hours"] == pytest.approx(
        effort_day["base_estimated_hours"] * effort_day["surface_adjustment_factor"]
    )
    combined = result["combined_course"]
    assert combined.day_count == 2
    assert combined.has_route  # course c1 has route geometry
    assert combined.mapped_day_count == 1  # only c1 has route_points; c2 has none synced
    assert combined.gpx_text.count("<trkseg>") == 1
    assert combined.gpx_filename.endswith("_combined.gpx")
    exports = _data.build_event_readiness_exports(result, _data.get_config())
    assert "# Event Readiness" in exports["markdown"]
    assert "event_days" in exports["csv"]
    assert "route_points" not in exports["json"]
    assert "raw_json" not in exports["json"]
    assert "course_url" not in exports["json"]
    assert "workout_id" not in exports["json"]
    assert "course_id" not in exports["csv"]["event_days"]


def test_load_event_readiness_respects_event_group_gap_threshold(warehouse_env: Path):
    db = warehouse_env / "garmin_data.db"
    today = _data.local_today(_data.get_config())
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE garmin_calendar_event (
                event_uid TEXT PRIMARY KEY,
                source TEXT,
                event_date TEXT,
                title TEXT,
                event_type TEXT,
                sport TEXT,
                distance_m REAL,
                elevation_gain_m REAL,
                course_id TEXT,
                course_name TEXT,
                course_url TEXT,
                event_id TEXT,
                calendar_item_id TEXT,
                raw_json TEXT,
                synced_at TEXT
            );
            """
        )
        conn.executemany(
            "INSERT INTO garmin_calendar_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "event:gap-1",
                    "garmin_connect",
                    (today + timedelta(days=30)).isoformat(),
                    "Tour day 1",
                    "race",
                    "cycling",
                    100000,
                    1500,
                    "c1",
                    "Course 1",
                    None,
                    "e1",
                    None,
                    "{}",
                    "2024-06-01T00:00:00Z",
                ),
                (
                    "event:gap-2",
                    "garmin_connect",
                    (today + timedelta(days=32)).isoformat(),
                    "Tour day 2",
                    "race",
                    "cycling",
                    90000,
                    1200,
                    "c2",
                    "Course 2",
                    None,
                    "e2",
                    None,
                    "{}",
                    "2024-06-01T00:00:00Z",
                ),
            ],
        )
        conn.commit()

    thresholds = replace(
        _data.event_readiness_thresholds(_data.get_config()), event_group_gap_days=2
    )
    result = _data.load_event_readiness(
        _data.cache_mtime(),
        sport="cycling",
        fallback_event_date=today + timedelta(days=60),
        weeks=4,
        thresholds=thresholds,
    )

    assert result["event_source"] == "garmin_connect"
    assert result["event_summary"]["days"] == 2
    assert result["thresholds"]["event_group_gap_days"] == 2


def test_load_event_readiness_uses_later_same_day_course_geometry(warehouse_env: Path):
    db = warehouse_env / "garmin_data.db"
    today = _data.local_today(_data.get_config())
    event_day = today + timedelta(days=30)
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE garmin_calendar_event (
                event_uid TEXT PRIMARY KEY,
                source TEXT,
                event_date TEXT,
                title TEXT,
                event_type TEXT,
                sport TEXT,
                distance_m REAL,
                elevation_gain_m REAL,
                course_id TEXT,
                course_name TEXT,
                course_url TEXT,
                event_id TEXT,
                calendar_item_id TEXT,
                raw_json TEXT,
                synced_at TEXT
            );
            CREATE TABLE garmin_course_detail (
                source TEXT,
                course_id TEXT,
                course_name TEXT,
                distance_m REAL,
                elevation_gain_m REAL,
                elevation_loss_m REAL,
                route_points_json TEXT,
                elevation_profile_json TEXT,
                raw_json TEXT,
                synced_at TEXT,
                PRIMARY KEY (source, course_id)
            );
            """
        )
        conn.executemany(
            "INSERT INTO garmin_calendar_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "event:empty",
                    "garmin_connect",
                    event_day.isoformat(),
                    "Tour day route A",
                    "race",
                    "cycling",
                    0,
                    0,
                    "empty-course",
                    "Empty course",
                    None,
                    "e-empty",
                    None,
                    "{}",
                    "2024-06-01T00:00:00Z",
                ),
                (
                    "event:rich",
                    "garmin_connect",
                    event_day.isoformat(),
                    "Tour day route B",
                    "race",
                    "cycling",
                    0,
                    0,
                    "rich-course",
                    "Rich course",
                    None,
                    "e-rich",
                    None,
                    "{}",
                    "2024-06-01T00:00:00Z",
                ),
            ],
        )
        conn.execute(
            "INSERT INTO garmin_course_detail VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "garmin_connect",
                "rich-course",
                "Rich course",
                2000,
                20,
                10,
                '[{"lat": 47.1, "lon": -122.1}, {"lat": 47.2, "lon": -122.2}]',
                '[{"distance_m": 0, "elevation_m": 10}, {"distance_m": 1000, "elevation_m": 20}]',
                "{}",
                "2024-06-01T00:00:00Z",
            ),
        )
        conn.commit()

    result = _data.load_event_readiness(
        _data.cache_mtime(),
        sport="cycling",
        fallback_event_date=today + timedelta(days=60),
        weeks=4,
    )

    event_day_row = result["event_days"].iloc[0]
    assert result["event_summary"]["total_distance_m"] == 2000
    assert result["event_summary"]["total_elevation_m"] == 20
    assert bool(event_day_row["has_route_map"])
    assert event_day_row["course_detail_count"] == 1
    assert event_day_row["route_points"][0]["lat"] == 47.1


def test_load_performance_trends_returns_smoothed_points(warehouse_env: Path):
    mtime = _data.cache_mtime()
    result = _data.load_performance_trends(
        mtime,
        sport="cycling",
        start=date(2024, 6, 1),
        end=date(2024, 6, 30),
        smoothing_window=3,
    )

    assert not result.empty
    assert {
        "speed_mps",
        "adjusted_speed_mps",
        "weather_adjusted_speed_mps",
        "smoothed_adjusted_speed_mps",
        "efficiency_factor",
    }.issubset(result.columns)


def test_load_performance_trends_falls_back_from_implausible_moving_time(
    warehouse_env: Path,
):
    db_path = warehouse_env / "garmin_data.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO activity (
                id, user_id, sport, sub_sport, start_ts, duration, moving_time,
                distance, elevation_gain, avg_hr, max_hr, avg_power, np_watts,
                tss, training_load, calories, avg_temperature, start_lat, start_lon
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                999002,
                1,
                "road_biking",
                None,
                "2026-12-16 18:00:00",
                3600.0,
                60.0,
                36000.0,
                0.0,
                140,
                160,
                180,
                190,
                50.0,
                50.0,
                600,
                18.0,
                47.6,
                -122.3,
            ),
        )
        conn.commit()

    _data.load_performance_trends.clear()
    result = _data.load_performance_trends(
        _data.cache_mtime(),
        sport="cycling",
        start=date(2026, 12, 16),
        end=date(2026, 12, 16),
    )
    row = result[result["activity_id"] == 999002].iloc[0]

    assert row["duration_s"] == 3600.0
    assert row["speed_mps"] == pytest.approx(10.0)


def test_load_activity_date_bounds_uses_warehouse_range(warehouse_env: Path):
    mtime = _data.cache_mtime()
    bounds = _data.load_activity_date_bounds(mtime, sport="cycling")

    assert bounds["start"] is not None
    assert bounds["end"] is not None
    assert bounds["start"] <= bounds["end"]


def test_load_activity_date_bounds_treats_road_biking_as_cycling(warehouse_env: Path):
    db_path = warehouse_env / "garmin_data.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO activity (id, sport, start_ts, duration, distance) VALUES (?, ?, ?, ?, ?)",
            (999001, "road_biking", "2026-12-15 18:00:00", 3600.0, 25000.0),
        )
        conn.commit()

    _data.load_activity_date_bounds.clear()
    bounds = _data.load_activity_date_bounds(_data.cache_mtime(), sport="cycling")

    assert bounds["end"] == date(2026, 12, 15)


def test_peak_risk_and_yoy_loaders_return_expected_shapes(warehouse_env: Path):
    mtime = _data.cache_mtime()
    activity_peak = _data.load_activity_peak_curve(mtime, sport="cycling")
    peak = _data.load_peak_power_curve(mtime)
    risk = _data.load_training_risk(mtime, weeks=4)
    yoy = _data.load_yoy_cumulative(mtime, sport="cycling", years=2)

    assert {"window_days", "distance_m", "speed_mps", "activity_id"}.issubset(activity_peak.columns)
    assert {"window_days", "duration_sec", "watts", "activity_id"}.issubset(peak.columns)
    assert {"week", "weekly_load", "ramp_pct", "monotony", "strain"}.issubset(risk.columns)
    assert {"year", "day_of_year", "distance_m", "hours", "elevation_gain_m"}.issubset(yoy.columns)


def test_load_personal_records_filters_by_sport(warehouse_env: Path):
    mtime = _data.cache_mtime()
    only_cycling = _data.load_personal_records(mtime, sport="cycling")
    assert all(r.sport == "cycling" for r in only_cycling)
    assert len(only_cycling) == 2


def test_load_personal_records_returns_empty_when_db_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    toml = tmp_path / "garmin_analytics.toml"
    toml.write_text(
        f"""
[paths]
db_path       = "{(tmp_path / "missing.db").as_posix()}"
raw_files_dir = "{(tmp_path / "garmin_files").as_posix()}"
backup_dest   = "{(tmp_path / "backups").as_posix()}"
log_dir       = "{(tmp_path / "logs").as_posix()}"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(toml))
    monkeypatch.chdir(tmp_path)
    _data.get_config.clear()
    _data.load_personal_records.clear()

    mtime = 0.0  # dummy -- DB doesn't exist
    assert _data.load_personal_records(mtime) == []


def test_load_daily_intraday_returns_series_for_fixture_day(warehouse_env: Path):
    mtime = _data.cache_mtime()
    result = _data.load_daily_intraday(mtime, date(2024, 6, 1), "heart_rate")
    assert result is not None
    assert result.points > 0
    assert len(result.rows) > 0
    # Each row is (ts, value) -- timestamps for 2024-06-01.
    ts, val, *_ = result.rows[0]
    assert ts.startswith("2024-06-01")
    assert isinstance(val, int | float)


def test_load_daily_intraday_returns_none_for_unknown_metric(warehouse_env: Path):
    mtime = _data.cache_mtime()
    assert _data.load_daily_intraday(mtime, date(2024, 6, 1), "bogus") is None


def test_load_sleep_for_day_returns_dict(warehouse_env: Path):
    mtime = _data.cache_mtime()
    row = _data.load_sleep_for_day(mtime, date(2024, 6, 1))
    assert row is not None
    assert "score" in row or "sleep_score" in row
    # Either field name is acceptable per the column-tolerant lookup.


def test_load_sleep_for_day_returns_none_for_missing_day(warehouse_env: Path):
    mtime = _data.cache_mtime()
    # Year 1990 has no fixture data.
    assert _data.load_sleep_for_day(mtime, date(1990, 1, 1)) is None


def test_load_activity_map_returns_start_point_for_fixture_activity(warehouse_env: Path):
    mtime = _data.cache_mtime()
    data = _data.load_activity_map(mtime, activity_id=1)
    # Fixture has no activity_path table, so we expect only the start marker.
    assert not data.has_path
    assert data.start_lat == 47.61
    assert len(data.points) == 1


def test_load_activity_map_returns_empty_for_indoor_activity(warehouse_env: Path):
    mtime = _data.cache_mtime()
    # Activity 5 is the indoor cycling ride with NULL start_lat/start_lon.
    data = _data.load_activity_map(mtime, activity_id=5)
    assert not data.has_path
    assert data.start_lat is None
    assert data.points == ()


def test_load_route_heatmap_bundle_groups_all_history_and_years(warehouse_env: Path):
    mtime = _data.cache_mtime()
    activities = _data.load_activities(mtime, limit=50)
    outdoor_cycling = []
    indoor_cycling = None
    for activity in activities:
        info = classify(activity.sport, activity.sub_sport)
        if info.base_sport == "cycling" and info.is_indoor:
            indoor_cycling = activity
        elif info.base_sport == "cycling":
            outdoor_cycling.append(activity)

    assert len(outdoor_cycling) >= 2, "fixture must include two outdoor rides"
    expected_year = _data.activity_timestamp_local_date(
        outdoor_cycling[0].start_ts, _data.get_config()
    )
    assert expected_year is not None

    db_path = warehouse_env / "garmin_data.db"
    forward = json.dumps([[47.60, -122.30], [47.61, -122.31]])
    reverse = json.dumps([[47.61, -122.31], [47.60, -122.30]])
    rows = [
        (outdoor_cycling[0].activity_id, forward),
        (outdoor_cycling[1].activity_id, reverse),
    ]
    if indoor_cycling is not None:
        rows.append((indoor_cycling.activity_id, forward))

    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE IF EXISTS activity_path")
        conn.execute("CREATE TABLE activity_path (activity_id INTEGER PRIMARY KEY, path_json TEXT)")
        conn.executemany("INSERT INTO activity_path VALUES (?, ?)", rows)
        conn.commit()

    _data.load_route_heatmap_bundle.clear()
    bundle = _data.load_route_heatmap_bundle(
        _data.route_heatmap_cache_key(),
        sport_base="cycling",
    )

    assert bundle.all_history.activity_count == len(outdoor_cycling)
    assert bundle.all_history.gps_activity_count == 2
    assert bundle.all_history.max_frequency == 2
    assert expected_year.year in bundle.available_years
    by_year = {data.year: data for data in bundle.yearly}
    assert by_year[expected_year.year].max_frequency == 2

    # The merged segment carries the enriched metadata: a straight-line length
    # and the most recent contributing activity (largest id) plus its sport.
    top = max(bundle.all_history.segments, key=lambda segment: segment.count)
    assert top.length_m > 0
    assert top.sample_activity_id == max(
        outdoor_cycling[0].activity_id, outdoor_cycling[1].activity_id
    )
    assert classify(top.sample_sport, top.sample_sub_sport).base_sport == "cycling"


# ---------------------------------------------------------------------------
# load_similar_activities
# ---------------------------------------------------------------------------


def test_load_similar_activities_returns_same_family(warehouse_env: Path):
    mtime = _data.cache_mtime()
    # Fixture has 2 runs and 3 rides (2 outdoor + 1 indoor). Pick a run.
    activities = _data.load_activities(mtime, limit=50)
    runs = [a for a in activities if a.sport == "running"]
    assert runs, "fixture must include at least one run"
    similar = _data.load_similar_activities(
        mtime, runs[0].activity_id, max_results=5, distance_pct=0.5, duration_pct=0.5
    )
    # Either zero or one comparable run; must not return rides when family-matching.
    assert all(s.sport == "running" for s in similar)


def test_load_similar_activities_missing_db_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    toml = tmp_path / "garmin_analytics.toml"
    toml.write_text(
        f'[paths]\ndb_path = "{(tmp_path / "missing.db").as_posix()}"\n', encoding="utf-8"
    )
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(toml))
    monkeypatch.chdir(tmp_path)
    _data.get_config.clear()
    _data.load_similar_activities.clear()
    assert _data.load_similar_activities(0.0, 1) == []


# ---------------------------------------------------------------------------
# load_daily_health_history
# ---------------------------------------------------------------------------


def test_load_daily_health_history_returns_dataframe(warehouse_env: Path):
    mtime = _data.cache_mtime()
    df = _data.load_daily_health_history(mtime, days=365)
    assert isinstance(df, pd.DataFrame)
    expected = {
        "avg_stress",
        "body_battery_wake",
        "body_battery_min",
        "resting_hr",
        "sleep_score",
        "sleep_hours",
    }
    assert set(df.columns) == expected


def test_load_daily_health_history_missing_db_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    toml = tmp_path / "garmin_analytics.toml"
    toml.write_text(f'[paths]\ndb_path = "{(tmp_path / "x.db").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(toml))
    monkeypatch.chdir(tmp_path)
    _data.get_config.clear()
    _data.load_daily_health_history.clear()
    df = _data.load_daily_health_history(0.0, days=30)
    assert df.empty
    assert set(df.columns) == {
        "avg_stress",
        "body_battery_wake",
        "body_battery_min",
        "resting_hr",
        "sleep_score",
        "sleep_hours",
    }


# ---------------------------------------------------------------------------
# load_sleep_analysis
# ---------------------------------------------------------------------------


def test_load_sleep_analysis_returns_recovery_sections(warehouse_env: Path):
    mtime = _data.cache_mtime()
    analysis = _data.load_sleep_analysis(mtime, days=30, end_date=date(2024, 6, 30))

    nights = analysis["nights"]
    assert not nights.empty
    assert {
        "sleep_hours",
        "sleep_score",
        "hrv_ms",
        "recovery_index",
        "truly_rested",
        "weekday",
    }.issubset(nights.columns)
    assert not analysis["bucket_summary"].empty
    assert {"current_avg_hours", "best_bucket", "rested_rate_pct"}.issubset(
        analysis["sleep_need"].keys()
    )
    assert "predictors" in analysis
    assert "weekday_summary" in analysis


def test_load_sleep_analysis_missing_db_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    toml = tmp_path / "garmin_analytics.toml"
    toml.write_text(f'[paths]\ndb_path = "{(tmp_path / "x.db").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(toml))
    monkeypatch.chdir(tmp_path)
    _data.get_config.clear()
    _data.load_sleep_analysis.clear()

    analysis = _data.load_sleep_analysis(0.0, days=30)

    assert analysis["nights"].empty
    assert analysis["bucket_summary"].empty


# ---------------------------------------------------------------------------
# load_weekly_zone_recovery
# ---------------------------------------------------------------------------


def test_load_weekly_zone_recovery_uses_telemetry_fallback(warehouse_env: Path):
    mtime = _data.cache_mtime()
    df = _data.load_weekly_zone_recovery(mtime, weeks=5, end_date=date(2024, 6, 30))
    assert isinstance(df, pd.DataFrame)
    assert not df.empty
    expected = {
        "week",
        "activity_count",
        "z1_minutes",
        "z2_minutes",
        "z3_minutes",
        "z4_minutes",
        "z5_minutes",
        "z3_pct",
        "low_pct",
        "high_pct",
        "avg_sleep_score",
        "avg_hrv_ms",
        "tsb",
        "zone_source",
    }
    assert expected.issubset(df.columns)
    assert df["total_zone_minutes"].sum() > 0
    active = df[df["total_zone_minutes"] > 0]
    assert active["z3_pct"].between(0, 100).all()
    assert active["zone_source"].str.contains("telemetry").any()
    assert df["avg_sleep_score"].notna().any()
    assert df["avg_hrv_ms"].notna().any()


def test_load_weekly_zone_recovery_filters_sports(warehouse_env: Path):
    mtime = _data.cache_mtime()
    all_sports = _data.load_weekly_zone_recovery(mtime, weeks=5, end_date=date(2024, 6, 30))
    rides = _data.load_weekly_zone_recovery(
        mtime, weeks=5, sports=("cycling",), end_date=date(2024, 6, 30)
    )
    assert rides["activity_count"].sum() < all_sports["activity_count"].sum()
    assert rides["total_zone_minutes"].sum() > 0


def test_load_zone_recovery_activity_days_returns_daily_markers(warehouse_env: Path):
    mtime = _data.cache_mtime()
    markers = _data.load_zone_recovery_activity_days(mtime, weeks=5, end_date=date(2024, 6, 30))
    assert not markers.empty
    assert {"day", "duration_hours", "label", "hover", "sports"}.issubset(markers.columns)
    assert markers["duration_hours"].sum() > 0
    assert markers["label"].str.contains("h").any()
    assert markers["hover"].str.contains("Total:").any()


def test_training_zones_recovery_chart_accepts_loader_output(warehouse_env: Path):
    mtime = _data.cache_mtime()
    df = _data.load_weekly_zone_recovery(mtime, weeks=5, end_date=date(2024, 6, 30))
    activity_days = _data.load_zone_recovery_activity_days(
        mtime, weeks=5, end_date=date(2024, 6, 30)
    )
    fig = training_zones_recovery_chart(
        df,
        zone_mode="percent",
        recovery_col="avg_sleep_score",
        recovery_label="Avg sleep score",
        activity_days=activity_days,
    )
    assert len(fig.data) >= 6
    assert any(trace.name == "Activities" for trace in fig.data)


def test_training_zones_recovery_chart_hides_dense_activity_text(warehouse_env: Path):
    mtime = _data.cache_mtime()
    df = _data.load_weekly_zone_recovery(mtime, weeks=5, end_date=date(2024, 6, 30))
    activity_days = pd.DataFrame(
        {
            "day": pd.date_range("2024-06-01", periods=20, freq="D").date,
            "duration_hours": [1.0] * 20,
            "hover": ["activity"] * 20,
            "sports": ["cycling"] * 20,
            "label": ["cycling 1.0h"] * 20,
        }
    )
    fig = training_zones_recovery_chart(
        df,
        zone_mode="percent",
        recovery_col="avg_sleep_score",
        recovery_label="Avg sleep score",
        activity_days=activity_days,
    )
    activity_trace = next(trace for trace in fig.data if trace.name == "Activities")
    assert activity_trace.mode == "markers"
    assert activity_trace.text is None


def test_load_weekly_zone_recovery_missing_db_returns_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    toml = tmp_path / "garmin_analytics.toml"
    toml.write_text(f'[paths]\ndb_path = "{(tmp_path / "x.db").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(toml))
    monkeypatch.chdir(tmp_path)
    _data.get_config.clear()
    _data.load_weekly_zone_recovery.clear()
    _data.load_zone_recovery_activity_days.clear()
    df = _data.load_weekly_zone_recovery(0.0, weeks=4, end_date=date(2024, 6, 30))
    markers = _data.load_zone_recovery_activity_days(0.0, weeks=4, end_date=date(2024, 6, 30))
    assert df.empty
    assert "z3_pct" in df.columns
    assert "avg_sleep_score" in df.columns
    assert markers.empty
    assert "duration_hours" in markers.columns


# ---------------------------------------------------------------------------
# load_weekly_review
# ---------------------------------------------------------------------------


def test_load_weekly_review_returns_summary(warehouse_env: Path):
    mtime = _data.cache_mtime()
    # Fixture activities are in 2024-06; pick that week.
    week_start = date(2024, 6, 3)  # Monday
    review = _data.load_weekly_review(mtime, week_start)
    assert review.week_start == week_start
    assert review.week_end == date(2024, 6, 9)
    # Fixture has activities in June 2024; assert plausible counts.
    assert review.activity_count >= 0
    assert review.total_distance_m >= 0.0
    assert isinstance(review.distance_by_sport, dict)
    assert isinstance(review.duration_by_sport, dict)
    # When there are activities, both per-sport dicts share the same sport keys.
    if review.activity_count > 0:
        assert set(review.duration_by_sport.keys()) == set(review.distance_by_sport.keys())
        assert sum(review.duration_by_sport.values()) == pytest.approx(review.total_duration_s)


def test_load_weekly_review_missing_db_returns_empty_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    toml = tmp_path / "garmin_analytics.toml"
    toml.write_text(f'[paths]\ndb_path = "{(tmp_path / "x.db").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(toml))
    monkeypatch.chdir(tmp_path)
    _data.get_config.clear()
    _data.load_weekly_review.clear()
    review = _data.load_weekly_review(0.0, date(2024, 1, 1))
    assert review.activity_count == 0
    assert review.total_distance_m == 0.0
    assert review.ctl_current is None
    assert review.ctl_delta is None
    assert review.distance_by_sport == {}
    assert review.duration_by_sport == {}


def test_weekly_review_ctl_delta_uses_eighth_previous_sample(warehouse_env: Path):
    """When the training-load series spans ≥8 days, ctl_previous is index -8."""
    mtime = _data.cache_mtime()
    week_start = date(2024, 6, 17)  # later week so prev_start has data
    review = _data.load_weekly_review(mtime, week_start)
    # The fixture may or may not have data here; just assert the delta property
    # behaves correctly given the two values it has.
    if review.ctl_current is not None and review.ctl_previous is not None:
        assert review.ctl_delta == pytest.approx(review.ctl_current - review.ctl_previous)
    else:
        assert review.ctl_delta is None


def test_build_combined_course_merges_event_days() -> None:
    event_days = pd.DataFrame(
        [
            {
                "date": date(2026, 7, 2),
                "title": "Stage 2",
                "distance_m": 50000.0,
                "elevation_gain_m": 800.0,
                "course_ids": ["c2"],
                "course_detail_synced_at": "2026-06-01T00:00:00Z",
                "route_points": [
                    {"lat": 47.60, "lon": -122.30, "elevation_m": 10.0},
                    {"lat": 47.62, "lon": -122.32, "elevation_m": 50.0},
                ],
                "elevation_profile": [
                    {"distance_m": 0, "elevation_m": 10},
                    {"distance_m": 50000, "elevation_m": 50},
                ],
            },
            {
                "date": date(2026, 7, 1),
                "title": "Stage 1",
                "distance_m": 20000.0,
                "elevation_gain_m": 300.0,
                "course_ids": ["c1"],
                "course_detail_synced_at": "2026-06-01T00:00:00Z",
                "route_points": [
                    {"lat": 47.50, "lon": -122.20, "elevation_m": 5.0},
                    {"lat": 47.52, "lon": -122.22, "elevation_m": 25.0},
                ],
                "elevation_profile": [
                    {"distance_m": 0, "elevation_m": 5},
                    {"distance_m": 20000, "elevation_m": 25},
                ],
            },
        ]
    )

    combined = _data.build_combined_course(event_days)

    assert combined.day_count == 2
    assert combined.mapped_day_count == 2
    assert combined.profile_day_count == 2
    assert combined.total_distance_m == pytest.approx(70000.0)
    assert combined.total_elevation_gain_m == pytest.approx(1100.0)
    # Rows are sorted by date, so Stage 1 comes first with a distinct color.
    assert combined.segments[0]["label"].endswith("Stage 1")
    assert combined.segments[0]["color"] != combined.segments[1]["color"]
    # The profile is cumulative: starts at 0, ends at the total distance, with a
    # day-boundary marker where Stage 2 begins.
    assert combined.profile[0]["distance_m"] == pytest.approx(0.0)
    assert combined.profile[-1]["distance_m"] == pytest.approx(70000.0)
    assert any(b["distance_m"] == pytest.approx(20000.0) for b in combined.boundaries)
    assert combined.gpx_text.count("<trk>") == 1
    assert combined.gpx_text.count("<trkseg>") == 1
    assert combined.gpx_text.count("<trkpt") == 4  # both days concatenated into one segment
    assert combined.gpx_filename.endswith("_combined.gpx")
    assert combined.has_route and combined.has_profile


def test_combined_course_fingerprint_changes_when_course_changes() -> None:
    base = pd.DataFrame(
        [
            {
                "date": date(2026, 7, 1),
                "title": "Stage 1",
                "distance_m": 20000.0,
                "elevation_gain_m": 300.0,
                "course_ids": ["c1"],
                "course_detail_synced_at": "2026-06-01T00:00:00Z",
                "route_points": [{"lat": 47.5, "lon": -122.2}],
                "elevation_profile": [],
            }
        ]
    )
    fingerprint = _data._combined_course_fingerprint(base)

    resynced = base.copy()
    resynced.loc[0, "course_detail_synced_at"] = "2026-06-09T00:00:00Z"
    assert _data._combined_course_fingerprint(resynced) != fingerprint

    regeometried = base.copy()
    regeometried.at[0, "route_points"] = [
        {"lat": 47.5, "lon": -122.2},
        {"lat": 47.6, "lon": -122.3},
    ]
    assert _data._combined_course_fingerprint(regeometried) != fingerprint
