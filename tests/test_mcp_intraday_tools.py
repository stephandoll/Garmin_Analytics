"""Tests for src/garmin_mcp/tools/intraday_tools.py."""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest

from garmin_mcp.tools.intraday_tools import (
    MAX_POINTS_PER_SERIES,
    daily_body_battery,
    daily_heart_rate,
    daily_intraday_overlay,
    daily_respiration,
    daily_snapshot,
    daily_steps_and_intensity,
    daily_stress,
)


class TestDailyHeartRate:
    def test_returns_payload(self, sample_conn):
        out = daily_heart_rate(sample_conn, "2024-06-05")
        assert out["metric"] == "heart_rate"
        assert out["units"] == "bpm"
        assert out["points"] > 0
        assert out["points"] <= MAX_POINTS_PER_SERIES
        assert out["grain_seconds"] > 0
        assert out["source"] in {"raw", "downsampled", "rolling"}
        assert isinstance(out["samples"], list)
        assert all("ts" in s and "value" in s for s in out["samples"])

    def test_accepts_date_object(self, sample_conn):
        out = daily_heart_rate(sample_conn, date(2024, 6, 5))
        assert out["points"] > 0

    def test_cap_enforced(self, sample_conn):
        out = daily_heart_rate(sample_conn, "2024-06-05", target_points=10_000)
        assert out["points"] <= MAX_POINTS_PER_SERIES

    def test_empty_day_returns_empty(self, sample_conn):
        out = daily_heart_rate(sample_conn, "2099-12-31")
        assert out["points"] == 0
        assert out["samples"] == []


class TestDailyStress:
    def test_returns_zone_rollup(self, sample_conn):
        out = daily_stress(sample_conn, "2024-06-05")
        assert "zones_minutes" in out
        zones = out["zones_minutes"]
        assert set(zones.keys()) == {"rest", "low", "medium", "high"}
        assert all(v >= 0 for v in zones.values())

    def test_zones_sum_reasonable(self, sample_conn):
        out = daily_stress(sample_conn, "2024-06-05")
        total_min = sum(out["zones_minutes"].values())
        # Day has 72 samples * 20 min = 1440 minutes
        assert total_min == pytest.approx(1440, abs=20)


class TestDailyBodyBattery:
    def test_returns_summary_stats(self, sample_conn):
        out = daily_body_battery(sample_conn, "2024-06-05")
        assert out["units"] == "0-100"
        # The legacy fixture has no recorded sleep end; midnight is not wake time.
        assert out["wake_value"] is None
        assert out["wake"]["status"] == "missing_sleep_end"
        assert out["lowest_value"] is not None
        assert out["highest_value"] is not None
        assert out["lowest_value"] <= out["highest_value"]


class TestDailyRespiration:
    def test_brpm_units(self, sample_conn):
        out = daily_respiration(sample_conn, "2024-06-05")
        assert out["units"] == "brpm"
        assert out["points"] > 0


class TestDailyStepsAndIntensity:
    def test_returns_keys_even_when_no_data(self, sample_conn):
        # Fixture doesn't have steps/floors/intensity_minutes tables.
        out = daily_steps_and_intensity(sample_conn, "2024-06-05")
        assert "steps" in out
        assert "floors_climbed" in out
        assert "intensity_minutes_moderate" in out
        assert "intensity_minutes_vigorous" in out
        # No table → None values
        assert out["steps"] is None


class TestDailySnapshot:
    def test_includes_all_sections(self, sample_conn):
        out = daily_snapshot(sample_conn, "2024-06-05")
        assert out["date"] == "2024-06-05"
        # Sleep table exists in fixture → expect dict
        assert isinstance(out["sleep"], dict)
        assert isinstance(out["training_readiness"], dict)
        assert isinstance(out["body_battery"], dict)
        assert isinstance(out["stress"], dict)
        assert isinstance(out["heart_rate"], dict)
        # Activity 1 on 2024-06-03 should be the last activity on/before 2024-06-05
        la = out["last_activity"]
        assert la is not None
        assert la["id"] == 1

    def test_finds_most_recent_activity(self, sample_conn):
        # Activity 4 is on 2024-06-20; should be last on/before 2024-06-22
        out = daily_snapshot(sample_conn, "2024-06-22")
        assert out["last_activity"]["id"] == 4


class TestDailyIntradayOverlay:
    def test_default_metrics(self, sample_conn):
        out = daily_intraday_overlay(sample_conn, "2024-06-05")
        assert set(out["series"].keys()) == {"heart_rate", "stress", "body_battery"}
        for s in out["series"].values():
            assert s["points"] > 0
            assert s["points"] <= MAX_POINTS_PER_SERIES

    def test_custom_metrics(self, sample_conn):
        out = daily_intraday_overlay(sample_conn, "2024-06-05", metrics=["heart_rate"])
        assert list(out["series"].keys()) == ["heart_rate"]

    def test_unknown_metric_returns_error(self, sample_conn):
        out = daily_intraday_overlay(sample_conn, "2024-06-05", metrics=["not_a_metric"])
        assert "not_a_metric" in out["errors"]
        assert out["series"] == {}

    def test_missing_table_returns_error(self):
        conn = sqlite3.connect(":memory:")
        out = daily_intraday_overlay(conn, "2024-06-05")
        # Three default metrics all missing → three error entries
        assert len(out["errors"]) == 3
        assert out["series"] == {}


class TestCoerceDay:
    def test_invalid_type_raises(self, sample_conn):
        with pytest.raises(TypeError):
            daily_heart_rate(sample_conn, 12345)  # type: ignore[arg-type]
