"""Tests for garmin_analytics.units."""

from __future__ import annotations

from pathlib import Path

import pytest

from garmin_analytics import config as config_mod
from garmin_analytics.units import (
    celsius_to,
    distance_to_meters,
    elevation_to_meters,
    format_distance,
    format_elevation,
    format_pace,
    format_speed,
    format_temperature,
    format_weight,
    kg_to,
    labeled,
    meters_to,
    meters_to_elev,
    mps_to_speed,
    seconds_per_distance,
)


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch: pytest.MonkeyPatch):
    config_mod.load_config.cache_clear()
    monkeypatch.delenv("GARMIN_ANALYTICS_CONFIG", raising=False)
    yield


def _imperial_config(tmp_path: Path) -> object:
    cfg = tmp_path / "garmin_analytics.toml"
    cfg.write_text(
        "[units]\n"
        'distance = "mi"\nelevation = "ft"\ntemperature = "F"\n'
        'weight = "lb"\npace = "min/mi"\n',
        encoding="utf-8",
    )
    return config_mod.load_config(cfg)


def _metric_config(tmp_path: Path) -> object:
    cfg = tmp_path / "garmin_analytics.toml"
    cfg.write_text(
        "[units]\n"
        'distance = "km"\nelevation = "m"\ntemperature = "C"\n'
        'weight = "kg"\npace = "min/km"\n',
        encoding="utf-8",
    )
    return config_mod.load_config(cfg)


# ---------------------------------------------------------------------------
# Numeric conversions
# ---------------------------------------------------------------------------


def test_meters_to_miles():
    assert meters_to(1609.344, "mi") == pytest.approx(1.0)


def test_meters_to_km():
    assert meters_to(2500.0, "km") == pytest.approx(2.5)


def test_meters_to_rejects_unknown():
    with pytest.raises(ValueError, match="Unknown distance unit"):
        meters_to(10.0, "yd")  # type: ignore[arg-type]


def test_meters_to_elev_feet():
    assert meters_to_elev(100.0, "ft") == pytest.approx(328.084, rel=1e-4)


def test_meters_to_elev_passthrough():
    assert meters_to_elev(100.0, "m") == 100.0


def test_dashboard_filter_inputs_return_to_si():
    assert distance_to_meters(2.5, "mi") == pytest.approx(4023.36)
    assert distance_to_meters(2.5, "km") == pytest.approx(2500)
    assert elevation_to_meters(100, "ft") == pytest.approx(30.48)
    assert elevation_to_meters(100, "m") == pytest.approx(100)


def test_celsius_to_f():
    assert celsius_to(0.0, "F") == 32.0
    assert celsius_to(100.0, "F") == 212.0


def test_celsius_to_c_passthrough():
    assert celsius_to(25.0, "C") == 25.0


def test_kg_to_lb():
    assert kg_to(1.0, "lb") == pytest.approx(2.2046226, rel=1e-5)


def test_kg_to_kg_passthrough():
    assert kg_to(80.5, "kg") == 80.5


def test_mps_to_mph():
    # 5 m/s ≈ 11.1847 mph
    assert mps_to_speed(5.0, "mi") == pytest.approx(11.1847, rel=1e-3)


def test_mps_to_kmh():
    assert mps_to_speed(10.0, "km") == 36.0


def test_seconds_per_distance_mile_at_4_mps():
    # 4 m/s ≈ 6:42 / mi
    sec = seconds_per_distance(4.0, "min/mi")
    assert sec == pytest.approx(1609.344 / 4.0)


def test_seconds_per_distance_zero_speed_returns_inf():
    assert seconds_per_distance(0.0, "min/mi") == float("inf")
    assert seconds_per_distance(-1.0, "min/km") == float("inf")


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------


def test_format_distance_imperial(tmp_path: Path):
    cfg = _imperial_config(tmp_path)
    assert format_distance(5000.0, cfg) == "3.11 mi"


def test_format_distance_metric(tmp_path: Path):
    cfg = _metric_config(tmp_path)
    assert format_distance(5000.0, cfg) == "5.00 km"


def test_format_elevation_imperial(tmp_path: Path):
    cfg = _imperial_config(tmp_path)
    assert format_elevation(100.0, cfg) == "328 ft"


def test_format_elevation_metric(tmp_path: Path):
    cfg = _metric_config(tmp_path)
    assert format_elevation(100.0, cfg) == "100 m"


def test_format_temperature_f(tmp_path: Path):
    cfg = _imperial_config(tmp_path)
    assert format_temperature(0.0, cfg) == "32.0°F"


def test_format_temperature_c(tmp_path: Path):
    cfg = _metric_config(tmp_path)
    assert format_temperature(25.5, cfg) == "25.5°C"


def test_format_weight_lb(tmp_path: Path):
    cfg = _imperial_config(tmp_path)
    assert format_weight(80.0, cfg) == "176.4 lb"


def test_format_weight_kg(tmp_path: Path):
    cfg = _metric_config(tmp_path)
    assert format_weight(80.0, cfg) == "80.0 kg"


def test_format_speed_mph(tmp_path: Path):
    cfg = _imperial_config(tmp_path)
    assert format_speed(5.0, cfg) == "11.2 mph"


def test_format_speed_kmh(tmp_path: Path):
    cfg = _metric_config(tmp_path)
    assert format_speed(10.0, cfg) == "36.0 km/h"


def test_format_pace_minutes_seconds(tmp_path: Path):
    cfg = _imperial_config(tmp_path)
    # 4.0 m/s → 1609.344 / 4 = 402.336 sec → 6:42 / mi
    assert format_pace(4.0, cfg) == "6:42 min/mi"


def test_format_pace_metric(tmp_path: Path):
    cfg = _metric_config(tmp_path)
    # 4.0 m/s → 250 sec → 4:10 / km
    assert format_pace(4.0, cfg) == "4:10 min/km"


def test_format_pace_zero_speed(tmp_path: Path):
    cfg = _imperial_config(tmp_path)
    assert format_pace(0.0, cfg) == "— min/mi"


def test_labeled_returns_value_and_unit():
    payload = labeled(3.14159, "mi", places=3)
    assert payload == {"value": 3.142, "unit": "mi"}
