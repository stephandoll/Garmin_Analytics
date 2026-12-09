"""MCP tools for intraday (24h) health metrics.

These wrap :mod:`garmin_analytics.intraday` so the LLM can ask for
"my heart rate on a date" or "stress overlay for today" without ever
issuing raw SQL. Every tool returns a JSON-serializable dict, caps point
counts at :data:`MAX_POINTS_PER_SERIES` (so a full 24-hour series cannot
blow the LLM context window), and echoes the actual grain and point
count it used so the LLM can reason about resolution loss.

The tools here are plain functions; the FastMCP server registers them
as MCP tools in :mod:`garmin_mcp.server`. Keeping them as functions lets
unit tests call them directly with a fixture DB and avoids importing
FastMCP at test time.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from typing import Any, Final

from garmin_analytics.db import sql_dt
from garmin_analytics.intraday import (
    DAY_METRIC_TABLES,
    IntradayResult,
    IntradayUnavailable,
    read_metric_window,
)
from garmin_analytics.timeutil import local_day_utc_window_naive
from garmin_mcp.tools.recovery_tools import body_battery_at_wake, resting_hr_trend

__all__ = [
    "MAX_POINTS_PER_SERIES",
    "daily_body_battery",
    "daily_heart_rate",
    "daily_intraday_overlay",
    "daily_respiration",
    "daily_snapshot",
    "daily_steps_and_intensity",
    "daily_stress",
]

MAX_POINTS_PER_SERIES: Final[int] = 500

_DEFAULT_OVERLAY_METRICS: Final[tuple[str, ...]] = (
    "heart_rate",
    "stress",
    "body_battery",
)


def _coerce_day(day: str | date) -> date:
    if isinstance(day, date):
        return day
    if isinstance(day, str):
        return date.fromisoformat(day[:10])
    msg = f"day must be a date or 'YYYY-MM-DD' string, got {type(day).__name__}"
    raise TypeError(msg)


def _result_to_payload(r: IntradayResult, *, units: str | None) -> dict[str, Any]:
    rows = [
        {"ts": row[0], "value": float(row[1]) if row[1] is not None else None} for row in r.rows
    ]
    return {
        "metric": r.metric,
        "grain_seconds": r.grain_seconds,
        "source": r.source,
        "points": r.points,
        "truncated": r.truncated,
        "units": units,
        "samples": rows,
    }


def _read_metric_capped(
    conn: sqlite3.Connection,
    metric: str,
    day: date,
    *,
    user_id: int | None,
    target_points: int,
    rolling_window: int,
) -> IntradayResult:
    cap = min(target_points, MAX_POINTS_PER_SERIES)
    start_utc, end_utc = local_day_utc_window_naive(day)
    return read_metric_window(
        conn,
        metric,
        start_utc,
        end_utc,
        user_id=user_id,
        target_points=cap,
        rolling_window=rolling_window,
    )


# ---------------------------------------------------------------------------
# Per-metric daily tools
# ---------------------------------------------------------------------------


def daily_heart_rate(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    rolling_window: int = 3,
) -> dict[str, Any]:
    """Return the full 24-hour heart-rate series for one calendar day.

    Use when the user asks "what was my heart rate yesterday", "show me
    HR for date X", or for any single-day HR plot.
    Do NOT use when comparing multiple days (use trend tools) or for
    activity-specific HR (use ``activity_intraday``).

    Parameters
    ----------
    day : 'YYYY-MM-DD' string or date
        Calendar day in the user's local timezone.
    target_points : int, default 500
        Soft cap on returned samples; hard-capped at 500.
    rolling_window : int, default 3
        Trailing rolling-mean window applied for visual smoothing.

    Returns a dict with metric, grain_seconds, source, points,
    truncated, units (bpm), and samples (ordered ts/value pairs).
    """
    r = _read_metric_capped(
        conn,
        "heart_rate",
        _coerce_day(day),
        user_id=user_id,
        target_points=target_points,
        rolling_window=rolling_window,
    )
    return _result_to_payload(r, units="bpm")


def daily_stress(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    rolling_window: int = 1,
) -> dict[str, Any]:
    """Return the full 24-hour Garmin stress series (0-100) for one day.

    Use when the user asks about their stress on a specific date or
    wants to see stress curve / zones for a day. Includes the
    Garmin-style zone rollup (rest 0-25, low 26-50, medium 51-75,
    high 76-100) so the LLM can answer "how many hours in high stress".
    """
    r = _read_metric_capped(
        conn,
        "stress",
        _coerce_day(day),
        user_id=user_id,
        target_points=target_points,
        rolling_window=rolling_window,
    )
    payload = _result_to_payload(r, units="0-100")
    payload["zones_minutes"] = _stress_zone_minutes(r)
    return payload


def daily_body_battery(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    rolling_window: int = 1,
) -> dict[str, Any]:
    """Return the full 24-hour Body Battery curve (0-100) for one day.

    Use to answer "how charged was I yesterday", "did I recover
    overnight", or to show drain/charge across the day. Includes
    wake_value (raw sample nearest sleep end, within 15 minutes) and
    lowest_value for quick takeaways. Missing wake data is explicit.
    """
    d = _coerce_day(day)
    r = _read_metric_capped(
        conn,
        "body_battery",
        d,
        user_id=user_id,
        target_points=target_points,
        rolling_window=rolling_window,
    )
    payload = _result_to_payload(r, units="0-100")
    values = [row[1] for row in r.rows if row[1] is not None]
    wake = body_battery_at_wake(conn, d, user_id=user_id)
    payload["wake_value"] = wake["wake_level"]
    payload["wake"] = wake
    payload["lowest_value"] = float(min(values)) if values else None
    payload["highest_value"] = float(max(values)) if values else None
    return payload


def daily_respiration(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
    rolling_window: int = 3,
) -> dict[str, Any]:
    """Return the full 24-hour respiration rate series (breaths/min) for one day.

    Use to answer respiration questions or to inspect respiration
    anomalies. Returns a dict with units 'brpm' (breaths per minute).
    """
    r = _read_metric_capped(
        conn,
        "respiration",
        _coerce_day(day),
        user_id=user_id,
        target_points=target_points,
        rolling_window=rolling_window,
    )
    return _result_to_payload(r, units="brpm")


# ---------------------------------------------------------------------------
# Multi-metric aggregations
# ---------------------------------------------------------------------------


def daily_steps_and_intensity(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return total steps, floors, and intensity minutes for one day.

    Use when the user asks "how many steps did I take" or about activity
    minutes for a date. Returns daily totals (not the 15-min buckets);
    fall back to ``garmin_query`` if buckets are needed.
    """
    d = _coerce_day(day)
    payload: dict[str, Any] = {
        "date": d.isoformat(),
        "units": {
            "steps": "count",
            "floors_climbed": "count",
            "intensity_minutes_moderate": "minutes",
            "intensity_minutes_vigorous": "minutes",
        },
    }
    for metric, (table, col) in [
        ("steps", ("steps", "steps")),
        ("floors_climbed", ("floors", "floors_climbed")),
        ("intensity_minutes_moderate", ("intensity_minutes", "moderate_minutes")),
        ("intensity_minutes_vigorous", ("intensity_minutes", "vigorous_minutes")),
    ]:
        total = _sum_day_column(conn, table, col, d, user_id=user_id)
        payload[metric] = total
    return payload


def daily_snapshot(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return a single-call dashboard for one day.

    Use when the user asks for the "summary" of a date, "how was my day",
    or wants headline numbers before drilling in. Aggregates the rollups
    that the dashboard's Daily Snapshot page renders: sleep summary,
    training readiness, body-battery wake/lowest, daily stress average,
    last activity. NOT for full time-series -- use the per-metric
    tools for that.
    """
    d = _coerce_day(day)
    out: dict[str, Any] = {"date": d.isoformat()}
    out["sleep"] = _read_sleep_for_night(conn, d, user_id=user_id)
    rhr = resting_hr_trend(conn, start=d, end=d, user_id=user_id)
    out["resting_hr"] = rhr[0]["rhr_bpm"] if rhr else None
    out["training_readiness"] = _read_training_readiness(conn, d, user_id=user_id)
    out["body_battery"] = _body_battery_summary(conn, d, user_id=user_id)
    out["stress"] = _stress_summary(conn, d, user_id=user_id)
    out["heart_rate"] = _heart_rate_summary(conn, d, user_id=user_id)
    out["last_activity"] = _last_activity_on_or_before(conn, d, user_id=user_id)
    return out


def daily_intraday_overlay(
    conn: sqlite3.Connection,
    day: str | date,
    *,
    metrics: list[str] | None = None,
    user_id: int | None = None,
    target_points: int = MAX_POINTS_PER_SERIES,
) -> dict[str, Any]:
    """Return aligned 24h series for several metrics on one day.

    Use when the user wants to correlate multiple intraday metrics on
    the same day (e.g. HR vs stress vs body battery). Returns each
    series independently downsampled to fit the point cap; samples are
    NOT time-aligned across series (use shared timestamps in the
    caller).
    """
    d = _coerce_day(day)
    chosen = tuple(metrics) if metrics else _DEFAULT_OVERLAY_METRICS
    series: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for m in chosen:
        if m not in DAY_METRIC_TABLES:
            errors[m] = f"unknown metric '{m}' (allowed: {sorted(DAY_METRIC_TABLES)})"
            continue
        try:
            r = _read_metric_capped(
                conn,
                m,
                d,
                user_id=user_id,
                target_points=target_points,
                rolling_window=1,
            )
        except IntradayUnavailable as exc:
            errors[m] = str(exc)
            continue
        series[m] = _result_to_payload(r, units=None)
    return {"date": d.isoformat(), "series": series, "errors": errors}


# ---------------------------------------------------------------------------
# Internal aggregation helpers
# ---------------------------------------------------------------------------


def _stress_zone_minutes(r: IntradayResult) -> dict[str, float]:
    bands = {"rest": 0.0, "low": 0.0, "medium": 0.0, "high": 0.0}
    if not r.rows:
        return bands
    minutes_per_sample = r.grain_seconds / 60.0
    for row in r.rows:
        v = row[1]
        if v is None:
            continue
        v = float(v)
        if v <= 25:
            bands["rest"] += minutes_per_sample
        elif v <= 50:
            bands["low"] += minutes_per_sample
        elif v <= 75:
            bands["medium"] += minutes_per_sample
        else:
            bands["high"] += minutes_per_sample
    return {k: round(v, 1) for k, v in bands.items()}


def _conn_has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _sum_day_column(
    conn: sqlite3.Connection,
    table: str,
    col: str,
    day: date,
    *,
    user_id: int | None,
) -> float | None:
    if not _conn_has_table(conn, table):
        return None
    info = list(conn.execute(f'PRAGMA table_info("{table}")'))
    cols = {row[1].lower() for row in info}
    if col.lower() not in cols:
        return None
    ts_col = "ts" if "ts" in cols else "date" if "date" in cols else None
    if ts_col is None:
        return None
    if ts_col == "date":
        sql = f'SELECT COALESCE(SUM("{col}"), 0) FROM "{table}" WHERE "{ts_col}" = ?'
        params: list = [day.isoformat()]
    else:
        start_utc, end_utc = local_day_utc_window_naive(day)
        sql = (
            f'SELECT COALESCE(SUM("{col}"), 0) FROM "{table}" '
            f'WHERE datetime("{ts_col}") >= datetime(?) AND datetime("{ts_col}") < datetime(?)'
        )
        params = [sql_dt(start_utc), sql_dt(end_utc)]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    row = conn.execute(sql, params).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def _read_sleep_for_night(
    conn: sqlite3.Connection, day: date, *, user_id: int | None
) -> dict[str, Any] | None:
    if not _conn_has_table(conn, "sleep"):
        return None
    info = list(conn.execute('PRAGMA table_info("sleep")'))
    cols = {row[1].lower() for row in info}
    date_col = (
        "sleep_date"
        if "sleep_date" in cols
        else ("calendar_date" if "calendar_date" in cols else "date")
    )
    if date_col not in cols:
        return None
    sql = f'SELECT * FROM "sleep" WHERE "{date_col}" = ?'
    params: list = [day.isoformat()]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return {info[i][1]: row[i] for i in range(len(info))}


def _read_training_readiness(
    conn: sqlite3.Connection, day: date, *, user_id: int | None
) -> dict[str, Any] | None:
    if not _conn_has_table(conn, "training_readiness"):
        return None
    info = list(conn.execute('PRAGMA table_info("training_readiness")'))
    cols = {row[1].lower() for row in info}
    date_col = "date" if "date" in cols else ("timestamp" if "timestamp" in cols else None)
    if date_col is None:
        return None
    sql = f'SELECT * FROM "training_readiness" WHERE "{date_col}" = ?'
    params: list = [day.isoformat()]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return {info[i][1]: row[i] for i in range(len(info))}


def _body_battery_summary(
    conn: sqlite3.Connection, day: date, *, user_id: int | None
) -> dict[str, Any] | None:
    try:
        r = _read_metric_capped(
            conn,
            "body_battery",
            day,
            user_id=user_id,
            target_points=MAX_POINTS_PER_SERIES,
            rolling_window=1,
        )
    except IntradayUnavailable:
        return None
    vals = [float(row[1]) for row in r.rows if row[1] is not None]
    wake = body_battery_at_wake(conn, day, user_id=user_id)
    return {
        "wake_value": wake["wake_level"],
        "wake": wake,
        "lowest_value": min(vals) if vals else None,
        "highest_value": max(vals) if vals else None,
    }


def _stress_summary(
    conn: sqlite3.Connection, day: date, *, user_id: int | None
) -> dict[str, Any] | None:
    try:
        r = _read_metric_capped(
            conn,
            "stress",
            day,
            user_id=user_id,
            target_points=MAX_POINTS_PER_SERIES,
            rolling_window=1,
        )
    except IntradayUnavailable:
        return None
    vals = [float(row[1]) for row in r.rows if row[1] is not None and float(row[1]) >= 0]
    if not vals:
        return {"avg": None, "peak": None, "zones_minutes": {}}
    return {
        "avg": round(sum(vals) / len(vals), 1),
        "peak": max(vals),
        "zones_minutes": _stress_zone_minutes(r),
    }


def _heart_rate_summary(
    conn: sqlite3.Connection, day: date, *, user_id: int | None
) -> dict[str, Any] | None:
    try:
        r = _read_metric_capped(
            conn,
            "heart_rate",
            day,
            user_id=user_id,
            target_points=MAX_POINTS_PER_SERIES,
            rolling_window=1,
        )
    except IntradayUnavailable:
        return None
    vals = [float(row[1]) for row in r.rows if row[1] is not None]
    if not vals:
        return {"avg": None, "min": None, "max": None}
    return {
        "avg": round(sum(vals) / len(vals), 1),
        "min": min(vals),
        "max": max(vals),
    }


def _last_activity_on_or_before(
    conn: sqlite3.Connection, day: date, *, user_id: int | None
) -> dict[str, Any] | None:
    if not _conn_has_table(conn, "activity"):
        return None
    info = list(conn.execute('PRAGMA table_info("activity")'))
    cols = {row[1].lower(): i for i, row in enumerate(info)}
    if "start_ts" not in cols:
        return None
    _, end_utc = local_day_utc_window_naive(day)
    sql = 'SELECT * FROM "activity" WHERE datetime(start_ts) < datetime(?)'
    params: list = [sql_dt(end_utc)]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    sql += " ORDER BY start_ts DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return {info[i][1]: row[i] for i in range(len(info))}
