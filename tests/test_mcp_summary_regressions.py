"""Summary regressions against real warehouse columns, not only legacy fixtures."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import date, datetime, timedelta

import pytest
from fastmcp import Client

from garmin_analytics.config import Config, McpConfig, UnitsConfig, UserConfig, load_config
from garmin_analytics.db_compat_views import apply_compat_views
from garmin_mcp.server import build_server
from garmin_mcp.tools import (
    activity_tools,
    fitness_tools,
    intraday_tools,
    meta_tools,
    power_tools,
    recovery_tools,
    training_plan_tools,
)

DAY = date(2026, 10, 30)


@pytest.fixture
def native_conn(tmp_path, monkeypatch):
    cfg = tmp_path / "garmin_analytics.toml"
    cfg.write_text('[user]\ntimezone = "America/Los_Angeles"\n', encoding="utf-8")
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(cfg))
    load_config.cache_clear()
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE sleep (
            user_id INTEGER, calendar_date TEXT, start_ts TEXT, end_ts TEXT,
            resting_heart_rate INTEGER, avg_overnight_hrv REAL
        );
        CREATE TABLE body_battery (
            user_id INTEGER, timestamp TEXT, value INTEGER,
            PRIMARY KEY (user_id, timestamp)
        );
        CREATE TABLE training_load (
            user_id INTEGER, date TEXT, training_status INTEGER,
            daily_acute_chronic_workload_ratio REAL
        );
        CREATE TABLE vo2_max (
            user_id INTEGER, date TEXT, vo2_max_generic REAL, vo2_max_cycling REAL
        );
        CREATE TABLE activity (
            id INTEGER, user_id INTEGER, sport TEXT, start_ts TEXT, training_load REAL
        );
        INSERT INTO sleep VALUES
            (1, '2026-10-30', '2026-10-30 05:52:00.000000',
             '2026-10-30 14:30:30.000000', 52, 39);
        INSERT INTO body_battery VALUES
            (1, '2026-10-30 07:00:00.000000', 32),
            (1, '2026-10-30 14:30:00.000000', 88),
            (1, '2026-10-30 14:33:00.000000', 86),
            (1, '2026-10-30 23:00:00.000000', 40);
        INSERT INTO training_load VALUES
            (1, '2026-10-30', 7, 1.1),
            (1, '2026-10-31', 4, 0.9);
        INSERT INTO vo2_max VALUES
            (1, '2026-10-28', NULL, 48),
            (1, '2026-10-29', 44, NULL),
            (1, '2026-10-30', NULL, NULL),
            (1, '2026-10-31', 45, 49);
        """
    )
    apply_compat_views(conn)
    try:
        yield conn
    finally:
        conn.close()
        load_config.cache_clear()


def test_native_summary_fields_and_historical_cutoff(native_conn):
    status = fitness_tools.training_load_status(native_conn, end_date=DAY, user_id=1)
    assert status == {
        "status": 7,
        "as_of": "2026-10-30",
        "acwr": 1.1,
        "vo2max": {"value": 44.0, "as_of": "2026-10-29"},
        "vo2max_cycling": {"value": 48.0, "as_of": "2026-10-28"},
    }
    current = fitness_tools.training_load_status(native_conn, user_id=1)
    assert current["acwr"] == 0.9
    assert current["vo2max"]["value"] == 45

    recovery = recovery_tools.recovery_metrics(native_conn, days=1, end_date=DAY, user_id=1)
    assert recovery["rhr_trend"] == [{"date": "2026-10-30", "rhr_bpm": 52}]
    assert recovery["hrv_trend"] == [{"date": "2026-10-30", "hrv_ms": 39.0}]
    sleep = recovery_tools.sleep_summary(native_conn, days=1, end_date=DAY, user_id=1)
    assert sleep["nights"][0]["resting_heart_rate"] == 52


def test_wake_uses_raw_nearest_sample_in_all_summaries(native_conn):
    expected = {
        "wake_level": 88,
        "sleep_end_ts": "2026-10-30T07:30:30-07:00",
        "sample_ts": "2026-10-30T07:30:00-07:00",
        "sleep_end_ts_utc": "2026-10-30T14:30:30+00:00",
        "sample_ts_utc": "2026-10-30T14:30:00+00:00",
        "status": "matched",
    }
    recovery = recovery_tools.recovery_metrics(native_conn, days=1, end_date=DAY)
    assert recovery["body_battery_wake"] == [{"date": "2026-10-30", **expected}]
    daily = intraday_tools.daily_body_battery(native_conn, DAY, target_points=1, rolling_window=3)
    assert daily["wake_value"] == 88
    assert daily["wake"] == expected
    snapshot = intraday_tools.daily_snapshot(native_conn, DAY)
    assert snapshot["body_battery"]["wake_value"] == 88
    assert snapshot["body_battery"]["wake"] == expected
    assert snapshot["resting_hr"] == 52


def test_recommendation_and_plan_evidence_use_corrected_summaries(native_conn):
    evidence = fitness_tools.training_recommendation_context(native_conn, days=7, end_date=DAY)
    assert evidence["training_status"]["acwr"] == 1.1
    assert evidence["training_status"]["vo2max"]["value"] == 44
    assert evidence["recovery"]["rhr_trend"][-1]["rhr_bpm"] == 52
    assert evidence["recovery"]["body_battery_wake"][-1]["wake_level"] == 88
    plan = training_plan_tools.propose_training_plan(
        native_conn,
        config=Config(),
        goal="build endurance",
        sport="running",
        start_date="2026-11-02",
        weeks=1,
        evidence_days=7,
        end_date="2026-10-30",
    )
    assert plan["evidence"]["recovery"] == evidence["recovery"]
    assert plan["evidence"]["training_status"] == evidence["training_status"]


def test_summary_queries_filter_user_and_wake_does_not_cross_users(native_conn):
    native_conn.executescript(
        """
        INSERT INTO sleep VALUES
            (2, '2026-10-30', '2026-10-30 05:00:00', '2026-10-30 15:00:00', 70, 20);
        INSERT INTO body_battery VALUES (2, '2026-10-30 14:30:30', 99);
        INSERT INTO training_load VALUES (2, '2026-11-01', 1, 2.0);
        INSERT INTO vo2_max VALUES (2, '2026-11-01', 60, 65);
        """
    )
    status = fitness_tools.training_load_status(native_conn, user_id=1)
    assert status["as_of"] == "2026-10-31"
    assert status["vo2max"]["value"] == 45
    assert status["vo2max_cycling"]["value"] == 49
    recovery = recovery_tools.recovery_metrics(native_conn, days=1, end_date=DAY, user_id=1)
    assert recovery["rhr_trend"] == [{"date": "2026-10-30", "rhr_bpm": 52}]
    assert recovery["hrv_trend"] == [{"date": "2026-10-30", "hrv_ms": 39.0}]
    assert recovery["body_battery_wake"][0]["wake_level"] == 88
    assert recovery_tools.body_battery_at_wake(native_conn, DAY)["status"] == "ambiguous_user"
    native_conn.execute("DELETE FROM sleep WHERE user_id = 2")
    assert recovery_tools.body_battery_at_wake(native_conn, DAY)["wake_level"] == 88


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        ("DELETE FROM sleep", "missing_sleep"),
        ("UPDATE sleep SET end_ts = NULL", "missing_sleep_end"),
        ("UPDATE sleep SET end_ts = 'invalid'", "invalid_sleep_end"),
        ("DROP TABLE body_battery; DROP VIEW v_intraday_body_battery", "missing_body_battery"),
        ("DELETE FROM body_battery WHERE value != 32", "no_sample_near_wake"),
        ("UPDATE body_battery SET value = NULL", "no_sample_near_wake"),
        ("UPDATE body_battery SET value = -1", "no_sample_near_wake"),
        ("UPDATE body_battery SET value = 101", "no_sample_near_wake"),
    ],
)
def test_unavailable_wake_is_explicit_and_never_uses_midnight(native_conn, statement, reason):
    native_conn.executescript(statement)
    result = recovery_tools.body_battery_at_wake(native_conn, DAY)
    assert result["wake_level"] is None
    assert result["sample_ts"] is None
    assert result["status"] == reason


@pytest.mark.parametrize(
    ("sample_ts", "matched"),
    [
        ("2026-10-30 14:15:30", True),
        ("2026-10-30 14:45:30", True),
        ("2026-10-30 14:15:29", False),
        ("2026-10-30 14:45:31", False),
    ],
)
def test_wake_matching_has_a_bounded_fifteen_minute_window(native_conn, sample_ts, matched):
    native_conn.execute("DELETE FROM body_battery")
    native_conn.execute("INSERT INTO body_battery VALUES (1, ?, 0)", (sample_ts,))
    result = recovery_tools.body_battery_at_wake(native_conn, DAY)
    assert result["wake_level"] == (0 if matched else None)
    assert result["status"] == ("matched" if matched else "no_sample_near_wake")


def test_wake_tie_prefers_earlier_sample_and_long_sleep_over_nap(native_conn):
    native_conn.executescript(
        """
        UPDATE sleep SET end_ts = '2026-10-30 14:31:30';
        INSERT INTO sleep VALUES
            (1, '2026-10-30', '2026-10-30 19:00:00', '2026-10-30 19:30:00', 52, 39);
        """
    )
    assert recovery_tools.body_battery_at_wake(native_conn, DAY)["wake_level"] == 88


@pytest.mark.parametrize(
    ("day", "sleep_end", "sample"),
    [
        ("2026-11-01", "2026-11-01T01:30:00-08:00", "2026-11-01 09:30:00"),
        ("2026-03-08", "2026-03-08T03:01:00-07:00", "2026-03-08T09:59:00Z"),
        ("2026-10-30", "2026-10-30T00:01:00-07:00", "2026-10-30 06:59:00"),
        ("2026-10-30", "2026-10-30 00:01:00", "2026-10-29T23:59:00+00:00"),
    ],
)
def test_wake_matching_handles_dst_offsets_and_crosses_midnight(
    native_conn, day, sleep_end, sample
):
    native_conn.execute(
        "UPDATE sleep SET calendar_date = ?, start_ts = NULL, end_ts = ?", (day, sleep_end)
    )
    native_conn.execute("DELETE FROM body_battery")
    native_conn.execute("INSERT INTO body_battery VALUES (1, ?, 88)", (sample,))
    result = recovery_tools.body_battery_at_wake(native_conn, date.fromisoformat(day))
    assert result["status"] == "matched"
    assert result["wake_level"] == 88


def test_rhr_falls_back_per_day_without_overriding_sleep(native_conn):
    native_conn.executescript(
        """
        CREATE TABLE training_readiness (user_id INTEGER, date TEXT, resting_hr INTEGER);
        INSERT INTO training_readiness VALUES
            (1, '2026-10-28', 51), (1, '2026-10-29', 53), (1, '2026-10-30', 70),
            (2, '2026-10-30', 90);
        INSERT INTO sleep VALUES (1, '2026-10-29', NULL, NULL, NULL, NULL);
        """
    )
    result = recovery_tools.recovery_metrics(native_conn, days=3, end_date=DAY, user_id=1)
    assert result["rhr_trend"] == [
        {"date": "2026-10-28", "rhr_bpm": 51},
        {"date": "2026-10-29", "rhr_bpm": 53},
        {"date": "2026-10-30", "rhr_bpm": 52},
    ]


def test_legacy_columns_and_null_native_aliases_remain_supported(native_conn):
    native_conn.executescript(
        """
        ALTER TABLE sleep ADD COLUMN resting_hr INTEGER;
        UPDATE sleep SET resting_heart_rate = NULL, resting_hr = 54;
        ALTER TABLE training_load ADD COLUMN load_ratio REAL;
        UPDATE training_load SET daily_acute_chronic_workload_ratio = NULL, load_ratio = 1.2;
        ALTER TABLE vo2_max ADD COLUMN vo2max REAL;
        UPDATE vo2_max SET vo2_max_generic = NULL, vo2max = 43;
        """
    )
    status = fitness_tools.training_load_status(native_conn, end_date=DAY)
    assert status["acwr"] == 1.2
    assert status["vo2max"] == {"value": 43.0, "as_of": "2026-10-30"}
    assert recovery_tools.resting_hr_trend(native_conn, start=DAY, end=DAY)[0]["rhr_bpm"] == 54
    native_conn.executescript(
        """
        ALTER TABLE sleep DROP COLUMN resting_heart_rate;
        ALTER TABLE training_load DROP COLUMN daily_acute_chronic_workload_ratio;
        ALTER TABLE vo2_max DROP COLUMN vo2_max_generic;
        ALTER TABLE vo2_max DROP COLUMN vo2_max_cycling;
        """
    )
    status = fitness_tools.training_load_status(native_conn, end_date=DAY)
    assert status["acwr"] == 1.2
    assert status["vo2max"]["value"] == 43
    assert status["vo2max_cycling"] is None


def test_missing_generic_vo2max_is_not_replaced_by_cycling(native_conn):
    native_conn.execute("UPDATE vo2_max SET vo2_max_generic = NULL")
    result = fitness_tools.training_load_status(native_conn, end_date=DAY)
    assert result["vo2max"] is None
    assert result["vo2max_cycling"] == {"value": 48.0, "as_of": "2026-10-28"}


def test_mcp_transport_exposes_corrected_values(native_conn):
    server = build_server(config=Config(), connection_factory=lambda: native_conn)

    async def run():
        async with Client(server) as client:
            status = await client.call_tool("training_load_status", {"end_date": "2026-10-30"})
            recovery = await client.call_tool(
                "recovery_metrics", {"days": 1, "end_date": "2026-10-30"}
            )
            assert status.data["vo2max"]["value"] == 44
            assert status.data["acwr"] == 1.1
            assert recovery.data["rhr_trend"][0]["rhr_bpm"] == 52
            assert recovery.data["body_battery_wake"][0]["wake_level"] == 88

    asyncio.run(run())


def test_production_movement_laps_and_last_local_readiness(native_conn):
    native_conn.executescript("""
    CREATE TABLE steps(user_id INTEGER,timestamp TEXT,value INTEGER);
    INSERT INTO steps VALUES(1,'2026-10-30 07:00:00',111),(1,'2026-10-30 09:00:00',100),
      (1,'2026-10-31 07:00:00',23),(2,'2026-10-30 10:00:00',999);
    CREATE TABLE floors(user_id INTEGER,timestamp TEXT,ascended REAL);
    INSERT INTO floors VALUES(1,'2026-10-31 01:30:00',7);
    ALTER TABLE training_load ADD COLUMN moderate_minutes INTEGER;
    ALTER TABLE training_load ADD COLUMN vigorous_minutes INTEGER;
    UPDATE training_load SET moderate_minutes=22,vigorous_minutes=11;
    CREATE TABLE training_readiness(user_id INTEGER,timestamp TEXT,score INTEGER);
    INSERT INTO training_readiness VALUES(1,'2026-10-30 16:05:00',75),
      (1,'2026-10-31 01:30:00',80),(1,'2026-10-31 07:00:00',30);
    CREATE TABLE user_profile(user_id INTEGER,lactate_threshold_heart_rate INTEGER,latest INTEGER);
    INSERT INTO user_profile VALUES(1,155,0),(1,166,1);
    INSERT INTO activity VALUES(1,1,'road_biking','2026-10-31 01:30:00',90);
    CREATE TABLE activity_lap_metric(activity_id INTEGER,lap_idx INTEGER,name TEXT,value REAL,units TEXT);
    INSERT INTO activity_lap_metric VALUES(1,0,'distance',1000,'m'),(1,0,'total_time',300,'s');
    """)
    data = intraday_tools.daily_snapshot(native_conn, DAY, user_id=1)
    assert (data["steps"], data["floors_climbed"]) == (123, 7)
    assert (data["intensity_minutes_moderate"], data["intensity_minutes_vigorous"]) == (22, 11)
    assert data["training_readiness"]["score"] == 80
    assert data["last_activity"]["start_ts"] == "2026-10-30T18:30:00-07:00"
    assert meta_tools.get_current_zones(native_conn)["lthr"] == 166
    laps = activity_tools.get_activity(native_conn, 1)["laps"]
    assert len(laps) == 1 and laps[0]["distance"] == 1000 and laps[0]["units"]["total_time"] == "s"


def test_server_uses_supplied_zone_units_and_limits(native_conn):
    native_conn.executescript("""
    ALTER TABLE activity ADD COLUMN distance REAL;
    ALTER TABLE activity ADD COLUMN elevation_gain REAL;
    ALTER TABLE activity ADD COLUMN duration REAL;
    ALTER TABLE activity ADD COLUMN timezone_offset_hours REAL;
    INSERT INTO activity VALUES(1,1,'running','2026-10-29 15:00:00',1,1609.344,100,600,-5);
    CREATE TABLE heart_rate(timestamp TEXT,value INTEGER);
    CREATE TABLE activity_ts_metric(activity_id INTEGER,timestamp TEXT,name TEXT,value REAL);
    INSERT INTO activity_ts_metric VALUES(1,'2026-10-29 15:00:00','temperature',20);
    """)
    start = datetime(2026, 10, 29, 15)
    native_conn.executemany(
        "INSERT INTO heart_rate VALUES(?,?)",
        [(str(start + timedelta(minutes=2 * i)), 60 + i) for i in range(40)],
    )
    apply_compat_views(native_conn)
    cfg = Config(
        user=UserConfig(timezone="Asia/Tokyo"),
        mcp=McpConfig(max_points_per_series=10, max_rows_per_query=2),
    )

    async def run():
        async with Client(
            build_server(config=cfg, connection_factory=lambda: native_conn)
        ) as client:
            data = (await client.call_tool("daily_heart_rate", {"date": str(DAY)})).data
            assert 0 < data["points"] <= 10
            assert all(
                row["ts"].startswith("2026-10-30T") and row["ts"].endswith("+09:00")
                for row in data["samples"]
            )
            rows = (
                await client.call_tool("garmin_query", {"sql": "SELECT value FROM heart_rate"})
            ).data
            assert rows["row_count"] == 2 and rows["truncated"]
            card = (await client.call_tool("recent_activities", {})).data["activities"][0]
            assert card["start_ts"] == "2026-10-30T00:00:00+09:00"
            assert card["distance_m"] == 1609.344 and card["units"]["distance"] == "m"
            assert card["display"]["distance"] == {"value": 1.0, "unit": "mi"}
            assert card["display"]["elevation_gain"]["value"] == 328.08
            temp = (
                await client.call_tool(
                    "activity_intraday", {"activity_id": 1, "metrics": ["temperature"]}
                )
            ).data["series"]["temperature"]
            assert temp["units"] == "C" and temp["display_unit"] == "F"
            assert temp["samples"][0]["display_value"] == 68

    asyncio.run(run())
    metric = Config(
        units=UnitsConfig(distance="km", elevation="m", temperature="C", pace="min/km", weight="kg")
    )
    display = activity_tools.recent_activities(native_conn, config=metric)["activities"][0][
        "display"
    ]
    assert display["distance"] == {"value": 1.61, "unit": "km"}
    assert display["elevation_gain"] == {"value": 100, "unit": "m"}


def test_sparse_observations_do_not_fill_gaps(native_conn):
    native_conn.executescript("""
    CREATE TABLE stress(user_id INTEGER,timestamp TEXT,value INTEGER);
    INSERT INTO stress VALUES(1,'2026-10-30 12:00:00',90),(1,'2026-10-30 18:00:00',10);
    INSERT INTO activity VALUES(7,1,'road_biking','2026-10-30 12:00:00',20);
    CREATE TABLE activity_ts_metric(activity_id INTEGER,timestamp TEXT,name TEXT,value REAL);
    INSERT INTO activity_ts_metric VALUES(7,'2026-10-30 12:00:00','power',200),
       (7,'2026-10-30 12:01:00','power',100);
    """)
    apply_compat_views(native_conn)
    daily = intraday_tools.daily_stress(native_conn, DAY, target_points=1)
    trend = fitness_tools.stress_trend(native_conn, end_date=DAY, days=1)["rows"][0]
    assert daily["zones_minutes"]["high"] == trend["high_minutes"] == 3
    assert daily["zones_minutes"]["rest"] == trend["rest_minutes"] == 3
    ride = power_tools.cycling_power_summary(native_conn, 7, ftp_watts=250)
    assert ride["work_kj"] is None and ride["tss"] is None
    curve = power_tools.power_duration_curve(
        native_conn, end_date=DAY, days=1, durations_sec=[1, 2]
    )
    assert curve["watts"] == [200, None]


def test_evidence_and_weekly_totals_keep_owner_and_cutoff(native_conn):
    native_conn.executescript("""
    ALTER TABLE activity ADD COLUMN distance REAL;
    INSERT INTO activity VALUES(1,1,'running','2026-10-30 18:00:00',1,1000),
      (2,1,'running','2026-09-10 18:00:00',1,5000),(3,1,'cycling','2027-01-01 12:00:00',2,20000);
    """)
    apply_compat_views(native_conn)
    plan = training_plan_tools.propose_training_plan(
        native_conn, config=Config(), goal="endurance", weeks=2, evidence_days=60, end_date=str(DAY)
    )
    assert plan["evidence"]["activity_count"] == 2 and plan["evidence"]["window_days"] == 60
    native_conn.execute("INSERT INTO activity VALUES(4,2,'running','2026-10-30 18:00:00',1,3000)")
    amounts = fitness_tools.weekly_fitness_summary(native_conn, weeks=1, end_date=DAY, user_id=1)
    assert amounts["weeks"][0]["total_m"] == 1000
