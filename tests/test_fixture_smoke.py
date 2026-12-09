"""Smoke tests: verify the fixture DB is well-formed and queryable by the modules."""

from __future__ import annotations

from datetime import date

from garmin_analytics.intraday import activity_intraday, read_daily_metric
from garmin_analytics.metrics import (
    power_summary,
    training_load_series,
    weekly_distance_by_sport,
)
from garmin_analytics.similarity import find_similar_activities


def test_fixture_under_500kb(sample_db_path):
    size_kb = sample_db_path.stat().st_size / 1024
    assert size_kb < 500, f"fixture too large: {size_kb:.1f} KB"


def test_fixture_has_expected_tables(sample_conn):
    names = {
        row["name"]
        for row in sample_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    expected = {
        "user_profile",
        "heart_rate",
        "stress",
        "body_battery",
        "respiration",
        "training_load",
        "training_readiness",
        "activity",
        "activity_ts_metric",
        "activity_weather",
        "personal_record",
        "sleep",
    }
    missing = expected - names
    assert not missing, f"missing tables: {missing}"


def test_fixture_has_5_activities(sample_conn):
    n = sample_conn.execute("SELECT COUNT(*) FROM activity").fetchone()[0]
    assert n == 5


def test_intraday_reads_fixture(sample_conn):
    r = read_daily_metric(sample_conn, "heart_rate", date(2024, 6, 5))
    assert r.points > 0
    assert r.metric == "heart_rate"


def test_activity_intraday_reads_fixture(sample_conn):
    result = activity_intraday(sample_conn, 3, ["heart_rate", "power"])
    assert result["heart_rate"].points > 0
    assert result["power"].points > 0


def test_training_load_series_reads_fixture(sample_conn):
    s = training_load_series(sample_conn, start=date(2024, 6, 1), end=date(2024, 6, 30))
    assert len(s.dates) == 30


def test_weekly_distance_reads_fixture(sample_conn):
    out = weekly_distance_by_sport(sample_conn, start=date(2024, 6, 1), end=date(2024, 6, 30))
    # 5 activities across 4 weeks; expect at least 2 (sport, week) buckets
    assert len(out) >= 2


def test_similarity_reads_fixture(sample_conn):
    # Activity 1 (10 km run) should match activity 2 (10.2 km run).
    results = find_similar_activities(sample_conn, activity_id=1)
    ids = [r.id for r in results]
    assert 2 in ids


def test_power_summary_reads_fixture(sample_conn):
    rows = sample_conn.execute(
        "SELECT power FROM activity_ts_metric WHERE activity_id = 3 AND power IS NOT NULL ORDER BY ts"
    ).fetchall()
    watts = [r["power"] for r in rows]
    s = power_summary(watts, ftp_watts=250)
    assert s.duration_sec > 0
    assert s.np > 0
    assert s.tss > 0


def test_user_profile_present(sample_conn):
    row = sample_conn.execute(
        "SELECT max_hr, ftp_watts, weight_kg FROM user_profile WHERE user_id = 1"
    ).fetchone()
    assert row is not None
    assert row["max_hr"] == 190
    assert row["ftp_watts"] == 250
