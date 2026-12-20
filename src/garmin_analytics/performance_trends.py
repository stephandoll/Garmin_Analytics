"""Performance trend helpers for speed/pace, elevation, and efficiency analysis."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from statistics import median
from typing import Any

from .sport_taxonomy import classify

__all__ = [
    "PerformancePoint",
    "activity_performance_points",
    "adjusted_speed_mps",
    "efficiency_factor",
    "rolling_median",
    "speed_mps",
    "weather_adjusted_speed_mps",
]

_CLIMB_ADJUSTMENT_FACTOR = 8.0
_WIND_ADJUSTMENT_FACTOR = 0.015
_HEAT_ADJUSTMENT_FACTOR = 0.006
_HUMIDITY_ADJUSTMENT_FACTOR = 0.0015


@dataclass(frozen=True, slots=True)
class PerformancePoint:
    activity_id: int
    day: date
    sport: str
    sub_sport: str | None
    distance_m: float
    duration_s: float
    elevation_gain_m: float
    avg_hr: float | None
    avg_power: float | None
    training_load: float | None
    weather_temp_c: float | None
    weather_wind_ms: float | None
    weather_humidity_pct: float | None
    speed_mps: float
    adjusted_speed_mps: float
    weather_adjusted_speed_mps: float
    efficiency_factor: float | None
    efficiency_unit: str
    smoothed_speed_mps: float | None = None
    smoothed_adjusted_speed_mps: float | None = None
    smoothed_weather_adjusted_speed_mps: float | None = None
    smoothed_efficiency_factor: float | None = None


def speed_mps(distance_m: float | None, duration_s: float | None) -> float:
    """Return average speed in meters/second, or 0 when inputs are invalid."""

    if distance_m is None or duration_s is None:
        return 0.0
    distance = max(0.0, float(distance_m))
    duration = float(duration_s)
    if duration <= 0:
        return 0.0
    return distance / duration


def adjusted_speed_mps(
    distance_m: float | None,
    duration_s: float | None,
    elevation_gain_m: float | None,
) -> float:
    """Return a simple climb-adjusted speed proxy.

    This is not a physiologic model. It is a conservative normalization that
    gives uphill work some credit so hilly activities are less unfairly
    penalized in trend charts.
    """

    raw_speed = speed_mps(distance_m, duration_s)
    if raw_speed <= 0 or not distance_m or not elevation_gain_m:
        return raw_speed
    climb_ratio = max(0.0, float(elevation_gain_m)) / max(1.0, float(distance_m))
    multiplier = 1.0 + min(0.50, climb_ratio * _CLIMB_ADJUSTMENT_FACTOR)
    return raw_speed * multiplier


def weather_adjusted_speed_mps(
    base_speed_mps: float,
    *,
    temp_c: float | None = None,
    wind_ms: float | None = None,
    humidity_pct: float | None = None,
) -> float:
    """Return a conservative weather-adjusted performance proxy.

    The adjustment gives partial credit for heat, humidity, and wind so
    adverse-condition activities are not treated as pure fitness regressions.
    It is intentionally capped and should be read as a trend proxy, not a
    physiologic model.
    """

    if base_speed_mps <= 0:
        return 0.0
    weather_penalty = 0.0
    if temp_c is not None:
        weather_penalty += max(0.0, float(temp_c) - 18.0) * _HEAT_ADJUSTMENT_FACTOR
    if humidity_pct is not None:
        weather_penalty += max(0.0, float(humidity_pct) - 70.0) * _HUMIDITY_ADJUSTMENT_FACTOR
    if wind_ms is not None:
        weather_penalty += max(0.0, float(wind_ms)) * _WIND_ADJUSTMENT_FACTOR
    return base_speed_mps * (1.0 + min(0.35, weather_penalty))


def efficiency_factor(
    *,
    sport: str,
    speed_mps_value: float,
    avg_hr: float | None,
    avg_power: float | None = None,
) -> float | None:
    """Return output per heartbeat for the activity.

    Cycling prefers power/HR when power is available; otherwise both cycling
    and running fall back to speed/HR.
    """

    if avg_hr is None or avg_hr <= 0:
        return None
    if _is_cycling(sport) and avg_power is not None and avg_power > 0:
        return float(avg_power) / float(avg_hr)
    if speed_mps_value <= 0:
        return None
    return speed_mps_value / float(avg_hr)


def rolling_median(values: list[float | None], window: int) -> list[float | None]:
    """Return trailing rolling medians, ignoring missing values."""

    window = max(1, int(window))
    out: list[float | None] = []
    for idx in range(len(values)):
        segment = [v for v in values[max(0, idx - window + 1) : idx + 1] if v is not None]
        out.append(float(median(segment)) if segment else None)
    return out


def activity_performance_points(
    rows: Iterable[Mapping[str, Any]],
    *,
    smoothing_window: int = 5,
) -> list[PerformancePoint]:
    """Shape activity rows into smoothed performance trend points."""

    points: list[PerformancePoint] = []
    for row in rows:
        day = _coerce_day(row.get("day"))
        activity_id = row.get("activity_id")
        if day is None or activity_id is None:
            continue
        sport = str(row.get("sport") or "unknown")
        distance = _float(row.get("distance_m"))
        duration = _float(row.get("duration_s"))
        elevation = _float(row.get("elevation_gain_m")) or 0.0
        raw_speed = speed_mps(distance, duration)
        if raw_speed <= 0:
            continue
        adjusted = adjusted_speed_mps(distance, duration, elevation)
        avg_hr = _float(row.get("avg_hr"))
        avg_power = _float(row.get("avg_power"))
        temp_c = _float(row.get("weather_temp_c"))
        wind_ms = _float(row.get("weather_wind_ms"))
        humidity_pct = _float(row.get("weather_humidity_pct"))
        weather_adjusted = weather_adjusted_speed_mps(
            adjusted,
            temp_c=temp_c,
            wind_ms=wind_ms,
            humidity_pct=humidity_pct,
        )
        points.append(
            PerformancePoint(
                activity_id=int(activity_id),
                day=day,
                sport=sport,
                sub_sport=None if row.get("sub_sport") is None else str(row.get("sub_sport")),
                distance_m=distance or 0.0,
                duration_s=duration or 0.0,
                elevation_gain_m=elevation,
                avg_hr=avg_hr,
                avg_power=avg_power,
                training_load=_float(row.get("training_load")),
                weather_temp_c=temp_c,
                weather_wind_ms=wind_ms,
                weather_humidity_pct=humidity_pct,
                speed_mps=raw_speed,
                adjusted_speed_mps=adjusted,
                weather_adjusted_speed_mps=weather_adjusted,
                efficiency_factor=efficiency_factor(
                    sport=sport,
                    speed_mps_value=weather_adjusted,
                    avg_hr=avg_hr,
                    avg_power=avg_power,
                ),
                efficiency_unit="W/bpm"
                if _is_cycling(sport) and avg_power and avg_power > 0
                else "(m/s)/bpm",
            )
        )

    points.sort(key=lambda p: (p.day, p.activity_id))
    smooth_speed = rolling_median([p.speed_mps for p in points], smoothing_window)
    smooth_adjusted = rolling_median([p.adjusted_speed_mps for p in points], smoothing_window)
    smooth_weather = rolling_median(
        [p.weather_adjusted_speed_mps for p in points], smoothing_window
    )
    smooth_efficiency: list[float | None] = [None] * len(points)
    for unit in {p.efficiency_unit for p in points}:
        indices = [i for i, point in enumerate(points) if point.efficiency_unit == unit]
        medians = rolling_median([points[i].efficiency_factor for i in indices], smoothing_window)
        for index, value in zip(indices, medians, strict=True):
            smooth_efficiency[index] = value
    return [
        PerformancePoint(
            **{
                **_point_dict(point),
                "smoothed_speed_mps": smooth_speed[idx],
                "smoothed_adjusted_speed_mps": smooth_adjusted[idx],
                "smoothed_weather_adjusted_speed_mps": smooth_weather[idx],
                "smoothed_efficiency_factor": smooth_efficiency[idx],
            }
        )
        for idx, point in enumerate(points)
    ]


def _point_dict(point: PerformancePoint) -> dict[str, Any]:
    return {
        "activity_id": point.activity_id,
        "day": point.day,
        "sport": point.sport,
        "sub_sport": point.sub_sport,
        "distance_m": point.distance_m,
        "duration_s": point.duration_s,
        "elevation_gain_m": point.elevation_gain_m,
        "avg_hr": point.avg_hr,
        "avg_power": point.avg_power,
        "training_load": point.training_load,
        "weather_temp_c": point.weather_temp_c,
        "weather_wind_ms": point.weather_wind_ms,
        "weather_humidity_pct": point.weather_humidity_pct,
        "speed_mps": point.speed_mps,
        "adjusted_speed_mps": point.adjusted_speed_mps,
        "weather_adjusted_speed_mps": point.weather_adjusted_speed_mps,
        "efficiency_factor": point.efficiency_factor,
        "efficiency_unit": point.efficiency_unit,
    }


def _coerce_day(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_cycling(sport: str) -> bool:
    return classify(sport).base_sport == "cycling"
