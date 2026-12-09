"""Tests for performance trend helpers."""

from __future__ import annotations

from datetime import date

import pytest

from garmin_analytics.performance_trends import (
    activity_performance_points,
    adjusted_speed_mps,
    efficiency_factor,
    rolling_median,
    speed_mps,
    weather_adjusted_speed_mps,
)


def test_speed_mps_handles_invalid_inputs() -> None:
    assert speed_mps(1000, 250) == pytest.approx(4.0)
    assert speed_mps(1000, 0) == 0.0
    assert speed_mps(None, 250) == 0.0


def test_adjusted_speed_credits_elevation_gain() -> None:
    flat = adjusted_speed_mps(10_000, 2_000, 0)
    hilly = adjusted_speed_mps(10_000, 2_000, 250)
    assert flat == pytest.approx(5.0)
    assert hilly > flat


def test_weather_adjusted_speed_credits_adverse_conditions() -> None:
    base = weather_adjusted_speed_mps(5.0, temp_c=12.0, wind_ms=0.0, humidity_pct=50.0)
    adverse = weather_adjusted_speed_mps(5.0, temp_c=30.0, wind_ms=6.0, humidity_pct=85.0)
    assert base == pytest.approx(5.0)
    assert adverse > base


def test_efficiency_factor_prefers_cycling_power_when_available() -> None:
    assert efficiency_factor(sport="cycling", speed_mps_value=8.0, avg_hr=150, avg_power=225) == 1.5
    assert efficiency_factor(sport="running", speed_mps_value=4.0, avg_hr=160) == pytest.approx(
        0.025
    )
    assert efficiency_factor(sport="running", speed_mps_value=4.0, avg_hr=None) is None


def test_rolling_median_ignores_missing_values() -> None:
    assert rolling_median([1.0, None, 9.0, 3.0], 3) == [1.0, 1.0, 5.0, 6.0]


def test_activity_performance_points_sorts_and_smooths() -> None:
    points = activity_performance_points(
        [
            {
                "activity_id": 2,
                "day": date(2024, 6, 2),
                "sport": "cycling",
                "distance_m": 20_000,
                "duration_s": 3_000,
                "elevation_gain_m": 100,
                "avg_hr": 150,
                "avg_power": 200,
            },
            {
                "activity_id": 1,
                "day": date(2024, 6, 1),
                "sport": "cycling",
                "distance_m": 10_000,
                "duration_s": 2_000,
                "elevation_gain_m": 0,
                "avg_hr": 140,
                "avg_power": 180,
            },
        ],
        smoothing_window=2,
    )

    assert [p.activity_id for p in points] == [1, 2]
    assert points[1].smoothed_speed_mps is not None
    assert points[1].efficiency_factor == pytest.approx(200 / 150)
