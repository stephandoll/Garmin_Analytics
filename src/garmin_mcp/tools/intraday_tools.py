"""Local-day MCP tools. Summaries use raw observations, not the display curve."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from typing import Any, Final

from garmin_analytics.config import Config, load_config
from garmin_analytics.db import sql_dt
from garmin_analytics.db_compat_views import ensure_compat_views
from garmin_analytics.intraday import (
    DAY_METRIC_TABLES,
    IntradayUnavailable,
    downsample_series,
    read_daily_metric,
    stress_zone_minutes,
)
from garmin_analytics.recovery import body_battery_at_wake, readiness_history, resting_hr_trend
from garmin_analytics.timeutil import (
    local_day_utc_window_naive,
    local_iso,
    localize_fields,
    to_local_day,
)
from garmin_mcp.tools.activity_tools import activity_payload

MAX_POINTS_PER_SERIES: Final[int] = 500
_UNITS = {"heart_rate": "bpm", "stress": "0-100", "body_battery": "0-100", "respiration": "brpm"}


def _coerce_day(day: str | date, config: Config | None = None) -> date:
    if isinstance(day, datetime):
        return to_local_day(day, config)
    if isinstance(day, date):
        return day
    if isinstance(day, str):
        return date.fromisoformat(day)
    raise TypeError("day must be a date or YYYY-MM-DD string")


def _raw(
    conn: sqlite3.Connection, metric: str, day: date, cfg: Config, user_id: int | None
) -> list[tuple]:
    rows = read_daily_metric(
        conn, metric, day, config=cfg, user_id=user_id, target_points=None
    ).rows
    if metric in {"stress", "body_battery"}:
        return [(ts, v) for ts, v in rows if 0 <= v <= 100]
    return rows


def _payload(
    rows: list[tuple], metric: str, cfg: Config, target_points: int, rolling_window: int
) -> dict[str, Any]:
    cap = min(target_points, MAX_POINTS_PER_SERIES, cfg.mcp.max_points_per_series)
    result = downsample_series(
        rows, metric=metric, target_points=cap, rolling_window=rolling_window
    )
    return {
        "metric": metric,
        "units": _UNITS[metric],
        "grain_seconds": result.grain_seconds,
        "source": result.source,
        "points": result.points,
        "truncated": result.truncated,
        "samples": [{"ts": local_iso(ts, cfg), "value": float(v)} for ts, v in result.rows],
    }


def daily_heart_rate(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    rolling_window: int = 3,
    config: Config | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    rows = _raw(conn, "heart_rate", _coerce_day(day, cfg), cfg, user_id)
    return _payload(rows, "heart_rate", cfg, target_points, rolling_window)


def daily_respiration(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    rolling_window: int = 3,
    config: Config | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    rows = _raw(conn, "respiration", _coerce_day(day, cfg), cfg, user_id)
    return _payload(rows, "respiration", cfg, target_points, rolling_window)


def daily_stress(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    rolling_window: int = 1,
    config: Config | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    rows = _raw(conn, "stress", _coerce_day(day, cfg), cfg, user_id)
    return {
        **_payload(rows, "stress", cfg, target_points, rolling_window),
        "zones_minutes": stress_zone_minutes(rows),
    }


def _battery_summary(
    conn: sqlite3.Connection, day: date, rows: list[tuple], cfg: Config, user_id: int | None
) -> dict[str, Any]:
    values = [float(value) for _, value in rows]
    wake = body_battery_at_wake(conn, day, user_id=user_id, config=cfg)
    return {
        "wake_value": wake["wake_level"],
        "wake": wake,
        "lowest_value": min(values, default=None),
        "highest_value": max(values, default=None),
    }


def daily_body_battery(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    rolling_window: int = 1,
    config: Config | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    d = _coerce_day(day, cfg)
    rows = _raw(conn, "body_battery", d, cfg, user_id)
    return {
        **_payload(rows, "body_battery", cfg, target_points, rolling_window),
        **_battery_summary(conn, d, rows, cfg, user_id),
    }


def daily_intraday_overlay(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    metrics: list[str] | None = None,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    config: Config | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    d = _coerce_day(day, cfg)
    series, errors = {}, {}
    for metric in metrics or ["heart_rate", "stress", "body_battery"]:
        if metric not in DAY_METRIC_TABLES:
            errors[metric] = f"unknown metric {metric!r}"
            continue
        try:
            rows = _raw(conn, metric, d, cfg, user_id)
        except IntradayUnavailable as exc:
            errors[metric] = str(exc)
        else:
            series[metric] = _payload(rows, metric, cfg, target_points, 1)
    return {
        "date": d.isoformat(),
        "series": series,
        "errors": errors,
        "units": {key: _UNITS[key] for key in series},
    }


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _sum_day_column(
    conn: sqlite3.Connection,
    table: str,
    candidates: tuple[str, ...],
    day: date,
    cfg: Config,
    *,
    user_id: int | None,
) -> float | None:
    columns = _columns(conn, table)
    col = next((c for c in candidates if c in columns), None)
    ts = next((c for c in ("timestamp", "ts", "date") if c in columns), None)
    if not col or not ts:
        return None
    if ts == "date":
        where = '"date" = ?'
        params: list[Any] = [day.isoformat()]
    else:
        start, end = local_day_utc_window_naive(day, cfg)
        # Native steps and floors are stamped at the END of the interval.
        left, right = (
            (">", "<=") if ts == "timestamp" and table in {"steps", "floors"} else (">=", "<")
        )
        where = f'datetime("{ts}") {left} datetime(?) AND datetime("{ts}") {right} datetime(?)'
        params = [sql_dt(start), sql_dt(end)]
    if user_id is not None and "user_id" in columns:
        where += " AND user_id=?"
        params.append(user_id)
    return conn.execute(f'SELECT SUM("{col}") FROM "{table}" WHERE {where}', params).fetchone()[0]


def daily_steps_and_intensity(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    d = _coerce_day(day, cfg)
    out: dict[str, Any] = {
        "date": d.isoformat(),
        "units": {
            "steps": "count",
            "floors_climbed": "count",
            "intensity_minutes_moderate": "minutes",
            "intensity_minutes_vigorous": "minutes",
        },
    }
    out["steps"] = _sum_day_column(conn, "steps", ("steps", "value"), d, cfg, user_id=user_id)
    out["floors_climbed"] = _sum_day_column(
        conn, "floors", ("floors_climbed", "ascended"), d, cfg, user_id=user_id
    )
    for key in ("moderate", "vigorous"):
        fields = (f"{key}_minutes",)
        total = _sum_day_column(conn, "training_load", fields, d, cfg, user_id=user_id)
        if total is None:
            total = _sum_day_column(conn, "intensity_minutes", fields, d, cfg, user_id=user_id)
        out[f"intensity_minutes_{key}"] = total
    return out


def _sleep(
    conn: sqlite3.Connection, day: date, user_id: int | None, cfg: Config
) -> dict[str, Any] | None:
    columns = _columns(conn, "sleep")
    field = next(
        (col for col in ("calendar_date", "sleep_date", "date", "day") if col in columns), None
    )
    if not field:
        return None
    sql = f'SELECT * FROM sleep WHERE "{field}"=?'
    params: list[Any] = [day.isoformat()]
    if user_id is not None and "user_id" in columns:
        sql += " AND user_id=?"
        params.append(user_id)
    if {"start_ts", "end_ts"} <= columns:
        sql += " ORDER BY julianday(end_ts)-julianday(start_ts) DESC, end_ts DESC"
    cursor = conn.execute(sql + " LIMIT 1", params)
    row = cursor.fetchone()
    if row is None:
        return None
    result = dict(zip((col[0] for col in cursor.description), row, strict=True))
    return localize_fields(result, cfg, "start_ts", "end_ts", "create_ts", "update_ts")


def _last_activity(
    conn: sqlite3.Connection, day: date, user_id: int | None, cfg: Config
) -> dict[str, Any] | None:
    if not _columns(conn, "v_activity"):
        ensure_compat_views(conn)
    if not _columns(conn, "v_activity"):
        return None
    _, end = local_day_utc_window_naive(day, cfg)
    sql = "SELECT * FROM v_activity WHERE datetime(start_ts) < datetime(?)"
    params: list[Any] = [sql_dt(end)]
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)
    cursor = conn.execute(sql + " ORDER BY datetime(start_ts) DESC LIMIT 1", params)
    row = cursor.fetchone()
    if row is None:
        return None
    return activity_payload(
        dict(zip((col[0] for col in cursor.description), row, strict=True)), cfg
    )


def daily_snapshot(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    d = _coerce_day(day, cfg)
    rhr = resting_hr_trend(conn, start=d, end=d, user_id=user_id)
    out = daily_steps_and_intensity(conn, d, user_id=user_id, config=cfg)
    out["units"].update(
        {"resting_hr": "bpm", "heart_rate": "bpm", "body_battery": "0-100", "stress": "0-100"}
    )
    out["sleep"] = _sleep(conn, d, user_id, cfg)
    out["resting_hr"] = rhr[0]["rhr_bpm"] if rhr else None
    out["training_readiness"] = readiness_history(conn, d, d, config=cfg, user_id=user_id).get(d)
    for metric in ("body_battery", "heart_rate", "stress"):
        try:
            rows = _raw(conn, metric, d, cfg, user_id)
        except IntradayUnavailable:
            out[metric] = None
            continue
        values = [float(v) for _, v in rows]
        avg = round(sum(values) / len(values), 1) if values else None
        if metric == "body_battery":
            out[metric] = _battery_summary(conn, d, rows, cfg, user_id)
        elif metric == "stress":
            out[metric] = {
                "avg": avg,
                "peak": max(values, default=None),
                "zones_minutes": stress_zone_minutes(rows),
            }
        else:
            out[metric] = {
                "avg": avg,
                "min": min(values, default=None),
                "max": max(values, default=None),
            }
    out["last_activity"] = _last_activity(conn, d, user_id, cfg)
    return out
