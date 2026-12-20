"""SI ↔ user-preferred unit conversions and display formatting.

The SQLite warehouse stores everything in **SI** (meters, m/s, °C, kg,
kJ, seconds). All analytics and similarity logic operates in SI too.
Conversion happens **only at the display boundary** — Streamlit pages
and MCP tool responses — driven by the ``[units]`` section of
``garmin_analytics.toml``.

Why route everything through this module:

* Every MCP tool response should include the unit string so the LLM
  never has to guess. Build responses with :func:`format_distance`,
  :func:`format_pace`, etc. and the value + unit ship together.
* Conversions are pure functions with no side effects so they're trivial
  to unit-test against the synthetic fixture DB.
* Pace conversions need both speed→pace inversion AND distance-unit
  scaling — historically a source of subtle bugs. Centralizing it here
  ensures the dashboard and MCP responses agree to the second.

Public surface is small on purpose: numeric converters return ``float``,
``format_*`` helpers return formatted strings, and :func:`labeled`
returns ``{"value": ..., "unit": ...}`` for MCP tool payloads.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from .config import Config, UnitsConfig, load_config

__all__ = [
    "DistanceUnit",
    "ElevationUnit",
    "PaceUnit",
    "TemperatureUnit",
    "WeightUnit",
    "distance_to_meters",
    "elevation_to_meters",
    "format_distance",
    "format_elevation",
    "format_pace",
    "format_speed",
    "format_temperature",
    "format_weight",
    "labeled",
    "meters_to",
    "mps_to_speed",
    "seconds_per_distance",
    "user_units",
]


DistanceUnit = Literal["mi", "km"]
ElevationUnit = Literal["ft", "m"]
TemperatureUnit = Literal["F", "C"]
WeightUnit = Literal["lb", "kg"]
PaceUnit = Literal["min/mi", "min/km"]


_METERS_PER_MILE: Final[float] = 1609.344
_METERS_PER_KM: Final[float] = 1000.0
_FEET_PER_METER: Final[float] = 3.28083989501312
_KG_PER_LB: Final[float] = 0.45359237


def user_units(config: Config | None = None) -> UnitsConfig:
    """Return the active :class:`UnitsConfig`."""
    cfg = config or load_config()
    return cfg.units


# ---------------------------------------------------------------------------
# Numeric conversions
# ---------------------------------------------------------------------------


def meters_to(meters: float, unit: DistanceUnit) -> float:
    """Convert meters → miles or kilometers."""
    if unit == "mi":
        return meters / _METERS_PER_MILE
    if unit == "km":
        return meters / _METERS_PER_KM
    raise ValueError(f"Unknown distance unit: {unit!r}")


def meters_to_elev(meters: float, unit: ElevationUnit) -> float:
    """Convert meters → feet or meters (no-op for ``m``)."""
    if unit == "m":
        return float(meters)
    if unit == "ft":
        return meters * _FEET_PER_METER
    raise ValueError(f"Unknown elevation unit: {unit!r}")


def distance_to_meters(value: float, unit: DistanceUnit) -> float:
    """Convert a user-entered distance to the warehouse unit."""
    return value / meters_to(1.0, unit)


def elevation_to_meters(value: float, unit: ElevationUnit) -> float:
    """Convert a user-entered elevation to the warehouse unit."""
    return value / meters_to_elev(1.0, unit)


def celsius_to(celsius: float, unit: TemperatureUnit) -> float:
    """Convert °C → °F or °C (no-op for ``C``)."""
    if unit == "C":
        return float(celsius)
    if unit == "F":
        return celsius * 9.0 / 5.0 + 32.0
    raise ValueError(f"Unknown temperature unit: {unit!r}")


def kg_to(kg: float, unit: WeightUnit) -> float:
    """Convert kilograms → pounds or kilograms."""
    if unit == "kg":
        return float(kg)
    if unit == "lb":
        return kg / _KG_PER_LB
    raise ValueError(f"Unknown weight unit: {unit!r}")


def mps_to_speed(mps: float, distance_unit: DistanceUnit) -> float:
    """Convert meters/second → miles-per-hour or km/h."""
    if distance_unit == "mi":
        return mps * 3600.0 / _METERS_PER_MILE
    if distance_unit == "km":
        return mps * 3.6
    raise ValueError(f"Unknown distance unit: {distance_unit!r}")


def seconds_per_distance(mps: float, pace_unit: PaceUnit) -> float:
    """Convert meters/second → seconds per mile or kilometer.

    Returns ``float('inf')`` when ``mps`` is zero or negative so callers
    can format a "—" pace without dividing by zero.
    """
    if mps <= 0:
        return float("inf")
    meters_per_unit = _METERS_PER_MILE if pace_unit == "min/mi" else _METERS_PER_KM
    return meters_per_unit / mps


# ---------------------------------------------------------------------------
# Display formatters
# ---------------------------------------------------------------------------


def format_distance(meters: float, config: Config | None = None, *, places: int = 2) -> str:
    units = user_units(config)
    value = meters_to(meters, units.distance)
    return f"{value:.{places}f} {units.distance}"


def format_elevation(meters: float, config: Config | None = None, *, places: int = 0) -> str:
    units = user_units(config)
    value = meters_to_elev(meters, units.elevation)
    return f"{value:.{places}f} {units.elevation}"


def format_temperature(celsius: float, config: Config | None = None, *, places: int = 1) -> str:
    units = user_units(config)
    value = celsius_to(celsius, units.temperature)
    return f"{value:.{places}f}°{units.temperature}"


def format_weight(kg: float, config: Config | None = None, *, places: int = 1) -> str:
    units = user_units(config)
    value = kg_to(kg, units.weight)
    return f"{value:.{places}f} {units.weight}"


def format_speed(mps: float, config: Config | None = None, *, places: int = 1) -> str:
    units = user_units(config)
    value = mps_to_speed(mps, units.distance)
    suffix = "mph" if units.distance == "mi" else "km/h"
    return f"{value:.{places}f} {suffix}"


def format_pace(mps: float, config: Config | None = None) -> str:
    units = user_units(config)
    seconds = seconds_per_distance(mps, units.pace)
    if not _isfinite(seconds):
        return f"— {units.pace}"
    minutes, remainder = divmod(round(seconds), 60)
    return f"{minutes}:{remainder:02d} {units.pace}"


def labeled(value: float, unit: str, *, places: int = 2) -> dict[str, Any]:
    """Return ``{value, unit}`` payload for MCP tool responses."""
    return {"value": round(float(value), places), "unit": unit}


def _isfinite(x: float) -> bool:
    return x not in (float("inf"), float("-inf")) and x == x  # noqa: PLR0124
