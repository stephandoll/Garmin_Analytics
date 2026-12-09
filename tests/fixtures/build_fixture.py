"""Build a deterministic synthetic Garmin warehouse for tests.

Run this script to (re)generate ``tests/fixtures/garmin_sample.db``. The
fixture mirrors the subset of the ``garmin-health-data`` schema that the
analytics + similarity + MCP layers actually read. It is intentionally
small (<500 KB on disk) and seeded so successive runs produce a
bit-identical file -- diffable and stable in git.

The fixture covers 30 days of activity (2024-06-01 through 2024-06-30)
with:

* daily 2-minute heart-rate samples, 3-minute stress samples,
  continuous body-battery, 2-minute respiration
* 5 sample activities (2 outdoor runs, 2 outdoor rides with power,
  1 indoor cycling) with per-second telemetry
* user profile + zones
* training-load daily rollup

This module has no third-party dependencies -- pure stdlib + sqlite3.
"""

from __future__ import annotations

import math
import random
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

FIXTURE_DB = Path(__file__).resolve().parent / "garmin_sample.db"

START_DATE = date(2024, 6, 1)
DAYS = 30
USER_ID = 1
SEED = 20240601


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _create_schema(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.executescript(
        """
        DROP TABLE IF EXISTS user_profile;
        DROP TABLE IF EXISTS heart_rate;
        DROP TABLE IF EXISTS stress;
        DROP TABLE IF EXISTS body_battery;
        DROP TABLE IF EXISTS respiration;
        DROP TABLE IF EXISTS training_load;
        DROP TABLE IF EXISTS training_readiness;
        DROP TABLE IF EXISTS activity;
        DROP TABLE IF EXISTS activity_ts_metric;
        DROP TABLE IF EXISTS activity_weather;
        DROP TABLE IF EXISTS garmin_calendar_event;
        DROP TABLE IF EXISTS garmin_course_detail;
        DROP TABLE IF EXISTS garmin_planned_workout;
        DROP TABLE IF EXISTS personal_record;
        DROP TABLE IF EXISTS sleep;

        CREATE TABLE user_profile (
            user_id INTEGER PRIMARY KEY,
            sex TEXT,
            birth_date TEXT,
            weight_kg REAL,
            height_cm REAL,
            resting_hr INTEGER,
            max_hr INTEGER,
            lthr INTEGER,
            ftp_watts INTEGER,
            timezone TEXT
        );

        CREATE TABLE heart_rate (
            user_id INTEGER,
            ts TEXT,
            heart_rate INTEGER
        );

        CREATE TABLE stress (
            user_id INTEGER,
            ts TEXT,
            stress INTEGER
        );

        CREATE TABLE body_battery (
            user_id INTEGER,
            ts TEXT,
            level INTEGER
        );

        CREATE TABLE respiration (
            user_id INTEGER,
            ts TEXT,
            respiration INTEGER
        );

        CREATE TABLE training_load (
            user_id INTEGER,
            date TEXT,
            acute REAL,
            chronic REAL,
            ramp REAL,
            status TEXT
        );

        CREATE TABLE training_readiness (
            user_id INTEGER,
            date TEXT,
            score INTEGER,
            level TEXT
        );

        CREATE TABLE activity (
            id INTEGER PRIMARY KEY,
            user_id INTEGER,
            sport TEXT,
            sub_sport TEXT,
            start_ts TEXT,
            duration REAL,
            moving_time REAL,
            distance REAL,
            elevation_gain REAL,
            avg_hr INTEGER,
            max_hr INTEGER,
            avg_power INTEGER,
            np_watts INTEGER,
            tss REAL,
            training_load REAL,
            calories INTEGER,
            avg_temperature REAL,
            start_lat REAL,
            start_lon REAL
        );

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
        CREATE INDEX idx_act_sport_ts ON activity(sport, start_ts);
        CREATE INDEX idx_act_ts ON activity(start_ts);

        CREATE TABLE activity_ts_metric (
            activity_id INTEGER,
            ts TEXT,
            heart_rate INTEGER,
            power INTEGER,
            cadence INTEGER,
            speed REAL,
            altitude REAL,
            temperature REAL
        );
        CREATE INDEX idx_atm_aid ON activity_ts_metric(activity_id);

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

        CREATE TABLE personal_record (
            id INTEGER PRIMARY KEY,
            user_id INTEGER,
            sport TEXT,
            category TEXT,
            value REAL,
            unit TEXT,
            activity_id INTEGER,
            achieved_ts TEXT
        );

        CREATE TABLE sleep (
            user_id INTEGER,
            sleep_date TEXT,
            total_seconds INTEGER,
            deep_seconds INTEGER,
            light_seconds INTEGER,
            rem_seconds INTEGER,
            awake_seconds INTEGER,
            score INTEGER,
            avg_hrv REAL,
            avg_spo2 REAL
        );
        """
    )
    conn.commit()


def _insert_user(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO user_profile VALUES (?,?,?,?,?,?,?,?,?,?)",
        (USER_ID, "male", "1985-01-01", 75.0, 180.0, 50, 190, 170, 250, "America/Los_Angeles"),
    )


def _insert_health_timeseries(conn: sqlite3.Connection, rng: random.Random) -> None:
    """Generate 30 days of intraday metrics.

    Cadences are intentionally sparser than real Garmin output to keep the
    fixture under 500 KB while still exercising the downsampling and rolling
    smoothing code paths. Real Garmin cadences (2-min HR, 3-min stress) are
    exercised in the dedicated unit tests for intraday.py.
    """
    HR_CADENCE_MIN = 15
    RESP_CADENCE_MIN = 15
    STRESS_CADENCE_MIN = 20
    BB_CADENCE_MIN = 20
    base_hr = 60
    hr_rows: list[tuple[int, str, int]] = []
    stress_rows: list[tuple[int, str, int]] = []
    bb_rows: list[tuple[int, str, int]] = []
    resp_rows: list[tuple[int, str, int]] = []

    for d in range(DAYS):
        cur_date = START_DATE + timedelta(days=d)
        for minute in range(0, 1440, STRESS_CADENCE_MIN):
            t = datetime.combine(cur_date, datetime.min.time()) + timedelta(minutes=minute)
            hour = t.hour
            stress = int(
                max(
                    0,
                    min(100, 25 + 25 * math.sin((hour - 6) * math.pi / 12) + rng.uniform(-10, 10)),
                )
            )
            stress_rows.append((USER_ID, _iso(t), stress))
        for minute in range(0, 1440, BB_CADENCE_MIN):
            t = datetime.combine(cur_date, datetime.min.time()) + timedelta(minutes=minute)
            hour = t.hour
            bb = int(40 + 40 * math.cos((hour - 8) * math.pi / 12) + rng.uniform(-5, 5))
            bb_rows.append((USER_ID, _iso(t), max(5, min(100, bb))))
        for minute in range(0, 1440, HR_CADENCE_MIN):
            t = datetime.combine(cur_date, datetime.min.time()) + timedelta(minutes=minute)
            hour = t.hour
            hr = int(base_hr + 12 * math.sin((hour - 6) * math.pi / 12) + rng.uniform(-4, 4))
            hr_rows.append((USER_ID, _iso(t), max(45, min(180, hr))))
        for minute in range(0, 1440, RESP_CADENCE_MIN):
            t = datetime.combine(cur_date, datetime.min.time()) + timedelta(minutes=minute)
            hour = t.hour
            resp = int(14 + 2 * math.sin((hour - 6) * math.pi / 12) + rng.uniform(-1, 1))
            resp_rows.append((USER_ID, _iso(t), max(8, min(30, resp))))

    conn.executemany("INSERT INTO heart_rate VALUES (?, ?, ?)", hr_rows)
    conn.executemany("INSERT INTO stress VALUES (?, ?, ?)", stress_rows)
    conn.executemany("INSERT INTO body_battery VALUES (?, ?, ?)", bb_rows)
    conn.executemany("INSERT INTO respiration VALUES (?, ?, ?)", resp_rows)


def _insert_sleep(conn: sqlite3.Connection, rng: random.Random) -> None:
    rows: list[tuple] = []
    for d in range(DAYS):
        cur_date = START_DATE + timedelta(days=d)
        total = 7 * 3600 + rng.randint(-1800, 1800)
        deep = int(total * (0.18 + rng.uniform(-0.03, 0.03)))
        rem = int(total * (0.22 + rng.uniform(-0.03, 0.03)))
        awake = int(total * (0.05 + rng.uniform(-0.01, 0.02)))
        light = total - deep - rem - awake
        rows.append(
            (
                USER_ID,
                cur_date.isoformat(),
                total,
                deep,
                light,
                rem,
                awake,
                70 + rng.randint(-10, 20),
                55 + rng.uniform(-5, 10),
                95 + rng.uniform(-2, 2),
            )
        )
    conn.executemany("INSERT INTO sleep VALUES (?,?,?,?,?,?,?,?,?,?)", rows)


def _insert_training_load(conn: sqlite3.Connection, rng: random.Random) -> None:
    rows = []
    acute = 35.0
    chronic = 30.0
    for d in range(DAYS):
        cur_date = START_DATE + timedelta(days=d)
        load_today = max(0, 30 + rng.uniform(-10, 30) if rng.random() > 0.3 else 0)
        # Simple EWMA decay
        acute = acute + (load_today - acute) * (1 - math.exp(-1 / 7))
        chronic = chronic + (load_today - chronic) * (1 - math.exp(-1 / 42))
        ramp = acute - chronic
        status = "productive" if ramp > 5 else "maintaining" if ramp > -5 else "recovery"
        rows.append(
            (
                USER_ID,
                cur_date.isoformat(),
                round(acute, 1),
                round(chronic, 1),
                round(ramp, 1),
                status,
            )
        )
    conn.executemany("INSERT INTO training_load VALUES (?,?,?,?,?,?)", rows)

    # Training readiness daily
    tr_rows = []
    for d in range(DAYS):
        cur_date = START_DATE + timedelta(days=d)
        score = 50 + rng.randint(-20, 40)
        level = "high" if score > 75 else "moderate" if score > 50 else "low"
        tr_rows.append((USER_ID, cur_date.isoformat(), score, level))
    conn.executemany("INSERT INTO training_readiness VALUES (?,?,?,?)", tr_rows)


def _insert_activities(conn: sqlite3.Connection, rng: random.Random) -> None:
    """5 activities with deterministic shapes for similarity + power tests."""
    activities = [
        # (id, sport, sub_sport, start_offset_days, hour, dist_m, elev_m, mt_sec, avg_hr, avg_pw, lat, lon)
        (1, "running", "street", 2, 7, 10000, 80, 3000, 152, None, 47.61, -122.33),
        (2, "running", "street", 9, 7, 10200, 90, 3050, 154, None, 47.61, -122.33),
        (3, "cycling", "road", 5, 9, 40000, 500, 5400, 138, 200, 47.65, -122.30),
        (4, "cycling", "road", 19, 9, 41000, 520, 5500, 140, 205, 47.65, -122.30),
        (5, "cycling", "indoor_cycling", 14, 18, 30000, 0, 3600, 142, 210, None, None),
    ]
    act_rows = []
    ts_rows = []
    weather_rows = []
    for aid, sport, sub, offset, hour, dist, elev, mt, hr, pw, lat, lon in activities:
        start = datetime.combine(
            START_DATE + timedelta(days=offset), datetime.min.time()
        ) + timedelta(hours=hour)
        duration = mt + rng.randint(60, 180)  # moving_time + stoppage
        avg_speed = dist / mt
        max_hr = hr + rng.randint(15, 25)
        np_w = int(pw * 1.05) if pw else None
        tss = round((mt / 3600.0) * ((np_w / 250.0) ** 2) * 100.0, 1) if np_w else None
        training_load = round(mt / 3600.0 * (hr - 50) * 0.5, 1)
        calories = int(mt / 3600.0 * (8 if sport == "running" else 7) * 75)
        act_rows.append(
            (
                aid,
                USER_ID,
                sport,
                sub,
                _iso(start),
                duration,
                mt,
                dist,
                elev,
                hr,
                max_hr,
                pw,
                np_w,
                tss,
                training_load,
                calories,
                18.5 if lat is not None else 22.0,
                lat,
                lon,
            )
        )
        # Per-second telemetry at 60-second cadence to keep DB small but realistic.
        n_samples = mt // 60
        for i in range(int(n_samples)):
            t = start + timedelta(seconds=i * 60)
            hr_inst = hr + int(8 * math.sin(i / 30)) + rng.randint(-3, 3)
            pw_inst = pw + int(25 * math.sin(i / 20)) + rng.randint(-15, 15) if pw else None
            cadence = (170 if sport == "running" else 88) + rng.randint(-4, 4)
            speed_inst = avg_speed * (1 + 0.05 * math.sin(i / 40))
            alt = 50 + elev * (i / n_samples) * 2 * (1 - i / n_samples) * 2 if elev > 0 else 50
            ts_rows.append(
                (aid, _iso(t), hr_inst, pw_inst, cadence, round(speed_inst, 2), round(alt, 1), 18.0)
            )
        # Weather for outdoor activities only.
        if lat is not None:
            weather_rows.append(
                (
                    aid,
                    18.0 + rng.uniform(-3, 8),
                    18.0 + rng.uniform(-3, 8),
                    60.0 + rng.uniform(-10, 20),
                    3.0 + rng.uniform(-1, 4),
                    180.0 + rng.uniform(-90, 90),
                    0.0 if rng.random() > 0.2 else round(rng.uniform(0.1, 5.0), 1),
                    "open-meteo",
                    _iso(start),
                )
            )

    conn.executemany(
        "INSERT INTO activity VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        act_rows,
    )
    conn.executemany("INSERT INTO activity_ts_metric VALUES (?,?,?,?,?,?,?,?)", ts_rows)
    conn.executemany("INSERT INTO activity_weather VALUES (?,?,?,?,?,?,?,?,?)", weather_rows)


def _insert_personal_records(conn: sqlite3.Connection) -> None:
    rows = [
        (1, USER_ID, "running", "10K", 3000, "sec", 1, _iso(datetime(2024, 6, 3, 7, 0))),
        (2, USER_ID, "cycling", "20-min-power", 230, "watts", 3, _iso(datetime(2024, 6, 6, 9, 0))),
        (3, USER_ID, "cycling", "longest_ride_m", 41000, "m", 4, _iso(datetime(2024, 6, 20, 9, 0))),
    ]
    conn.executemany("INSERT INTO personal_record VALUES (?,?,?,?,?,?,?,?)", rows)


def _insert_calendar(conn: sqlite3.Connection) -> None:
    event_rows = []
    course_rows = []
    workout_rows = []
    for idx in range(3):
        day = START_DATE + timedelta(days=40 + idx)
        route_points = (
            f'[{{"lat": 47.{idx + 1}, "lon": -122.{idx + 1}, "elevation_m": {20 + idx * 10}}}, '
            f'{{"lat": 47.{idx + 2}, "lon": -122.{idx + 2}, "elevation_m": {80 + idx * 10}}}]'
        )
        elevation_profile = (
            f'[{{"distance_m": 0, "elevation_m": {20 + idx * 10}}}, '
            f'{{"distance_m": {80000 + idx * 5000}, "elevation_m": {80 + idx * 10}}}]'
        )
        event_rows.append(
            (
                f"event:{idx}",
                "garmin_connect",
                day.isoformat(),
                f"Fixture tour day {idx + 1}",
                "race",
                "cycling",
                80000 + idx * 5000,
                1200 + idx * 150,
                f"course-{idx}",
                f"Fixture course {idx + 1}",
                f"https://connect.garmin.com/modern/course/course-{idx}",
                f"event-{idx}",
                None,
                "{}",
                "2024-06-01T00:00:00Z",
            )
        )
        course_rows.append(
            (
                "garmin_connect",
                f"course-{idx}",
                f"Fixture course {idx + 1}",
                80000 + idx * 5000,
                1200 + idx * 150,
                1000 + idx * 100,
                route_points,
                elevation_profile,
                "{}",
                "2024-06-01T00:00:00Z",
            )
        )
    for idx in range(2):
        day = START_DATE + timedelta(days=32 + idx * 3)
        workout_rows.append(
            (
                f"workout:{idx}",
                "garmin_connect",
                day.isoformat(),
                "cycling",
                f"Fixture planned ride {idx + 1}",
                "endurance",
                5400 + idx * 1800,
                45000 + idx * 10000,
                70 + idx * 20,
                f"workout-{idx}",
                f"scheduled-{idx}",
                "plan-1",
                "Fixture tour build",
                None,
                "z2",
                "{}",
                "2024-06-01T00:00:00Z",
            )
        )
    conn.executemany(
        "INSERT INTO garmin_calendar_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", event_rows
    )
    conn.executemany("INSERT INTO garmin_course_detail VALUES (?,?,?,?,?,?,?,?,?,?)", course_rows)
    conn.executemany(
        "INSERT INTO garmin_planned_workout VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        workout_rows,
    )


def build_fixture(path: Path = FIXTURE_DB) -> Path:
    """Build the fixture database deterministically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        rng = random.Random(SEED)
        _create_schema(conn)
        _insert_user(conn)
        _insert_health_timeseries(conn, rng)
        _insert_sleep(conn, rng)
        _insert_training_load(conn, rng)
        _insert_activities(conn, rng)
        _insert_personal_records(conn)
        _insert_calendar(conn)
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()
    return path


if __name__ == "__main__":  # pragma: no cover - script entry
    out = build_fixture()
    size_kb = out.stat().st_size / 1024
    print(f"Built {out} ({size_kb:.1f} KB)")
