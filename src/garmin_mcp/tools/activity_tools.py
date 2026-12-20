"""Activity-level MCP tools: recent_activities, get_activity, activity_intraday."""

from __future__ import annotations

import sqlite3
from typing import Any

from garmin_analytics.config import Config, load_config
from garmin_analytics.intraday import IntradayResult
from garmin_analytics.intraday import activity_intraday as _activity_intraday
from garmin_analytics.timeutil import local_iso, localize_fields
from garmin_analytics.units import (
    celsius_to,
    format_pace,
    labeled,
    meters_to,
    meters_to_elev,
    mps_to_speed,
)

__all__ = [
    "activity_intraday",
    "activity_payload",
    "get_activity",
    "recent_activities",
]


_SUMMARY_COLS = (
    "activity_id",
    "sport",
    "sub_sport",
    "start_ts",
    "duration",
    "moving_time",
    "distance",
    "elevation_gain",
    "avg_hr",
    "max_hr",
    "avg_power",
    "training_load",
    "calories",
    "start_lat",
    "start_lon",
    "hr_time_in_zone_1",
    "hr_time_in_zone_2",
    "hr_time_in_zone_3",
    "hr_time_in_zone_4",
    "hr_time_in_zone_5",
    "timezone_offset_hours",
    "time_zone_id",
)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1].lower() for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    found = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=? LIMIT 1",
            (name,),
        ).fetchone()
        is not None
    )
    if not found and name.startswith("v_"):
        try:
            from garmin_analytics.db_compat_views import ensure_compat_views

            ensure_compat_views(conn)
            found = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=? LIMIT 1",
                    (name,),
                ).fetchone()
                is not None
            )
        except Exception:
            pass
    return found


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}  # noqa: SIM118 -- sqlite3.Row needs keys()


def _annotate_timestamps(d: dict[str, Any], config: Config | None = None) -> dict[str, Any]:
    localize_fields(d, config, "start_ts", "end_ts")
    for key in ("start_ts", "end_ts"):
        if d.get(key) is not None:
            d[f"{key}_local"] = d[key]
    return d


_ACTIVITY_UNITS = {
    "distance": "m",
    "duration": "s",
    "moving_time": "s",
    "elevation_gain": "m",
    "avg_hr": "bpm",
    "max_hr": "bpm",
    "avg_power": "W",
    "training_load": "training_load",
    "calories": "kcal",
    "timezone_offset_hours": "h",
    "moderate_intensity_minutes": "min",
    "vigorous_intensity_minutes": "min",
    **{f"hr_time_in_zone_{i}": "s" for i in range(1, 6)},
}


def display_measurement(metric: str, value: float, cfg: Config) -> dict[str, Any]:
    units = cfg.units
    if metric == "distance":
        return labeled(meters_to(value, units.distance), units.distance)
    if metric in {"altitude", "elevation_gain"}:
        return labeled(meters_to_elev(value, units.elevation), units.elevation)
    if metric == "temperature":
        return labeled(celsius_to(value, units.temperature), units.temperature)
    if metric == "speed":
        return labeled(
            mps_to_speed(value, units.distance), "mph" if units.distance == "mi" else "km/h"
        )
    raise ValueError(f"Unknown measurement: {metric}")


def activity_payload(data: dict[str, Any], config: Config | None = None) -> dict[str, Any]:
    """Expose explicit raw units alongside user-facing measurements."""
    cfg = config or load_config()
    _annotate_timestamps(data, cfg)
    if "activity_id" in data:
        data["id"] = data["activity_id"]
    aliases = {
        "distance": "distance_m",
        "duration": "duration_s",
        "moving_time": "moving_time_s",
        "elevation_gain": "elevation_gain_m",
        "avg_power": "avg_power_w",
    }
    for key, alias in aliases.items():
        if key in data:
            data[alias] = data[key]
    data["units"] = {k: v for k, v in _ACTIVITY_UNITS.items() if k in data}
    display = {
        key: display_measurement(key, data[key], cfg)
        for key in ("distance", "elevation_gain")
        if data.get(key) is not None
    }
    seconds = data.get("moving_time") or data.get("duration")
    if seconds and seconds > 0 and data.get("distance"):
        speed = data["distance"] / seconds
        display["speed"] = display_measurement("speed", speed, cfg)
        display["pace"] = format_pace(speed, cfg)
    data["display"] = display
    return data


def recent_activities(
    conn: sqlite3.Connection,
    *,
    sport: str | None = None,
    n: int = 20,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return the N most recent activities as summary cards.

    Use when the LLM needs an at-a-glance list ("show me my last 10
    rides", "what did I do this week"). For per-activity details use
    ``get_activity``; for per-second telemetry use ``activity_intraday``.

    Parameters
    ----------
    sport : str | None
        Filter by Garmin sport (case-insensitive). None returns all.
    n : int, default 20
        Max activities to return (capped at 200).
    """
    if not _has_table(conn, "v_activity"):
        return {"activities": [], "count": 0}
    cols = _columns(conn, "v_activity")
    pick = [c for c in _SUMMARY_COLS if c in cols]
    select_cols = [f'"{c}"' for c in pick]
    sql = f"SELECT {', '.join(select_cols)} FROM v_activity"
    where: list[str] = []
    params: list[Any] = []
    if sport:
        where.append("LOWER(sport) = ?")
        params.append(sport.lower())
    if user_id is not None and "user_id" in cols:
        where.append("user_id = ?")
        params.append(user_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY start_ts DESC LIMIT ?"
    params.append(min(max(1, n), 200))
    rows = [activity_payload(_row_to_dict(r), config) for r in conn.execute(sql, params)]
    return {"activities": rows, "count": len(rows)}


def get_activity(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    include_laps: bool = True,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return a single activity's full summary (and optional laps).

    Use when the user asks about ONE specific activity. Use
    ``activity_intraday`` for the per-second sensor stream.
    """
    if not _has_table(conn, "v_activity"):
        return {"activity": None, "laps": []}
    row = conn.execute("SELECT * FROM v_activity WHERE activity_id = ?", (activity_id,)).fetchone()
    if row is None:
        return {"activity": None, "laps": []}
    out: dict[str, Any] = {"activity": activity_payload(_row_to_dict(row), config), "laps": []}
    if include_laps and _has_table(conn, "activity_lap_metric"):
        laps: dict[int, dict[str, Any]] = {}
        for index, name, value, unit in conn.execute(
            "SELECT lap_idx,name,value,units FROM activity_lap_metric WHERE activity_id = ? ORDER BY lap_idx",
            (activity_id,),
        ):
            lap = laps.setdefault(index, {"lap_index": index, "units": {}})
            lap[name] = value
            lap["units"][name] = unit
        out["laps"] = list(laps.values())
    elif include_laps and _has_table(conn, "activity_lap"):
        lap_cols = _columns(conn, "activity_lap")
        lap_id_col = "activity_id" if "activity_id" in lap_cols else "id"
        lap_rows = conn.execute(
            f'SELECT * FROM activity_lap WHERE "{lap_id_col}" = ? ORDER BY lap_index',
            (activity_id,),
        ).fetchall()
        out["laps"] = [_annotate_timestamps(_row_to_dict(r), config) for r in lap_rows]
    return out


def activity_intraday(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    metrics: list[str] | None = None,
    grain_seconds: int | None = None,
    target_points: int = 500,
    prefer_downsampled: bool = False,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return per-second telemetry for one activity, capped at ~500 points/metric.

    Use when the user wants charts or numbers from inside an activity
    (HR / power / cadence / speed / altitude). Series are automatically
    downsampled to ``target_points`` so the LLM context budget is safe.
    """
    chosen = metrics or ["heart_rate", "power", "cadence", "speed", "altitude"]
    cfg = config or load_config()
    cap = min(target_points, cfg.mcp.max_points_per_series, 500)
    results = _activity_intraday(
        conn,
        activity_id,
        chosen,
        grain_seconds=grain_seconds,
        target_points=cap,
        prefer_downsampled=prefer_downsampled,
    )
    series: dict[str, Any] = {}
    for name, r in results.items():
        series[name] = _intraday_to_payload(r, cfg)
    return {
        "activity_id": activity_id,
        "metrics_requested": chosen,
        "metrics_returned": list(series),
        "series": series,
    }


def _intraday_to_payload(r: IntradayResult, cfg: Config) -> dict[str, Any]:
    units = {
        "speed": "m/s",
        "altitude": "m",
        "distance": "m",
        "temperature": "C",
        "power": "W",
        "cadence": "rpm",
        "heart_rate": "bpm",
        "position_lat": "semicircles",
        "position_long": "semicircles",
    }
    samples = []
    display_unit = units[r.metric]
    for ts, value, *envelope in r.rows:
        sample = {"ts": local_iso(ts, cfg), "value": float(value)}
        if envelope:
            sample["min"], sample["max"] = envelope
        if r.metric in {"distance", "speed", "temperature", "altitude"}:
            display = display_measurement(r.metric, value, cfg)
            sample["display_value"] = display["value"]
            display_unit = display["unit"]
        samples.append(sample)
    return {
        "metric": r.metric,
        "grain_seconds": r.grain_seconds,
        "source": r.source,
        "points": r.points,
        "truncated": r.truncated,
        "units": units[r.metric],
        "display_unit": display_unit,
        "samples": samples,
    }
