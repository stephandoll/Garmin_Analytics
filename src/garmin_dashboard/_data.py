"""Cached, read-only data accessors shared by every Streamlit page.

All DB-backed helpers in here use :func:`streamlit.cache_data` keyed on
``(db_mtime, params)`` so cached results invalidate the moment
``garmin extract`` updates the warehouse — per the dashboard caching
convention in plan.md.

Helpers return plain Python primitives (dicts / lists / pandas
DataFrames) rather than ``sqlite3.Row`` so they stay pickle-safe for the
cache and easy to reshape inside pages.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
import streamlit as st

from garmin_analytics import db as db_mod
from garmin_analytics.config import Config, load_config
from garmin_analytics.db import sql_dt
from garmin_analytics.gpx import build_course_gpx
from garmin_analytics.intraday import (
    DAY_METRIC_TABLES,
    IntradayResult,
    IntradayUnavailable,
    read_daily_metric,
    read_metric_window,
)
from garmin_analytics.metrics import (
    CTL_ATL_WARMUP_DAYS,
    TrainingLoadSeries,
    compute_ctl_atl_tsb,
    slice_series_from,
    training_load_series,
    weekly_distance_by_sport,
)
from garmin_analytics.metrics import (
    power_duration_curve as compute_power_duration_curve,
)
from garmin_analytics.performance_trends import activity_performance_points
from garmin_analytics.similarity import SimilarActivity, Tolerance, find_similar_activities
from garmin_analytics.sport_taxonomy import classify
from garmin_analytics.training_plan_sync import (
    load_cached_plan_calendar,
    load_calendar_events_from_db,
    load_course_details_from_db,
    load_planned_workouts_from_db,
)
from garmin_analytics.units import format_distance, format_elevation
from garmin_analytics.zones import default_hr_zones, zones_at
from garmin_dashboard.components.map_view import (
    ROUTE_HEATMAP_AGGREGATION_VERSION,
    ROUTE_HEATMAP_COORD_PRECISION,
    ROUTE_HEATMAP_MAX_POINTS_PER_ACTIVITY,
    MapData,
    RouteActivityPath,
    RouteHeatmapData,
    build_route_heatmap_data,
    load_activity_path,
)

__all__ = [
    "ActivityRow",
    "CombinedCourse",
    "DashboardData",
    "EventReadinessThresholds",
    "HRDriftModel",
    "PersonalRecord",
    "RouteHeatmapBundle",
    "activity_timestamp_local_date",
    "build_combined_course",
    "build_event_readiness_exports",
    "event_readiness_thresholds",
    "get_config",
    "hrr_zone_bounds",
    "load_activities",
    "load_activities_local_day",
    "load_activity_date_bounds",
    "load_activity_map",
    "load_activity_peak_curve",
    "load_ctl_atl_tsb",
    "load_daily_health_history",
    "load_daily_intraday",
    "load_daily_intraday_local",
    "load_event_readiness",
    "load_heat_acclimation",
    "load_hr_distribution",
    "load_hr_drift",
    "load_hr_zone_bounds",
    "load_last_activity",
    "load_peak_power_curve",
    "load_performance_trends",
    "load_personal_records",
    "load_recent_health_summary",
    "load_route_heatmap_bundle",
    "load_similar_activities",
    "load_sleep_analysis",
    "load_sleep_for_day",
    "load_tour_training_progress",
    "load_training_plan_calendar_cache",
    "load_training_risk",
    "load_weekly_review",
    "load_weekly_volume",
    "load_weekly_zone_recovery",
    "load_yoy_cumulative",
    "load_zone_recovery_activity_days",
    "local_day_to_utc_window",
    "local_today",
    "local_tz",
    "route_heatmap_cache_key",
    "selectable_sports",
    "utc_naive_to_local",
]


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@st.cache_resource
def get_config() -> Config:
    """Return the active :class:`Config`. Re-loaded on `st.cache_resource` clear."""
    return load_config()


def _db_path(cfg: Config | None = None) -> Path:
    return (cfg or get_config()).db_path


def _conn_cache_key(cfg: Config | None = None) -> float:
    """Return the cache-key seed for any DB-backed helper.

    Pages call this alongside their parameters so Streamlit invalidates
    when the warehouse changes.
    """
    return db_mod.db_mtime(cfg or get_config())


# ---------------------------------------------------------------------------
# Timezone helpers
# ---------------------------------------------------------------------------
#
# The warehouse stores all timestamps in UTC (naive, space-separated). User
# questions like "show me my 5/29" mean their *local* calendar day, which
# spans a different UTC window. These helpers convert between the two so
# pages can filter by local date and display in local time without having
# to know storage conventions.


def local_tz(cfg: Config | None = None) -> ZoneInfo | timezone:
    """Return the user's configured timezone, falling back to UTC if invalid."""
    name = (cfg or get_config()).user.timezone
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def local_today(cfg: Config | None = None) -> date:
    """Return today's date in the configured local timezone."""
    return datetime.now(tz=local_tz(cfg)).date()


def local_day_to_utc_window(day: date, cfg: Config | None = None) -> tuple[datetime, datetime]:
    """Return the ``[start, end)`` UTC datetimes that cover one local calendar day."""
    tz = local_tz(cfg)
    start_local = datetime.combine(day, datetime.min.time()).replace(tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


def activity_timestamp_local_date(value: Any, cfg: Config | None = None) -> date | None:
    """Return a warehouse activity timestamp's local calendar date."""
    ts = _parse_ts(value)
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(local_tz(cfg)).date()


def utc_naive_to_local(ts: datetime, cfg: Config | None = None) -> datetime:
    """Convert a naive UTC datetime (warehouse storage) to a naive local datetime."""
    tz = local_tz(cfg)
    return ts.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Activities
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ActivityRow:
    activity_id: int
    sport: str
    sub_sport: str | None
    start_ts: datetime
    distance_m: float
    duration_s: float
    avg_hr: float | None
    avg_power: float | None
    training_load: float | None


@dataclass(frozen=True, slots=True)
class DashboardData:
    """Convenience aggregate used by the Home page."""

    last_sync: dict[str, Any] | None
    days_with_data: int
    activity_count: int
    last_activity: ActivityRow | None


@dataclass(frozen=True, slots=True)
class RouteHeatmapBundle:
    sport: str
    all_history: RouteHeatmapData
    yearly: tuple[RouteHeatmapData, ...]
    available_years: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class EventReadinessThresholds:
    event_group_gap_days: int
    active_day_min_distance_m: float
    active_day_min_hours: float
    match_distance_weight: float
    match_elevation_weight: float
    match_days_weight: float
    historical_match_limit: int
    durability_windows_days: tuple[int, ...]
    durability_block_days: tuple[int, ...]
    durability_warning_pct: float
    fatigue_tsb_threshold: float
    very_fresh_tsb_threshold: float
    fresh_status_tsb_threshold: float
    taper_tsb_min: float
    building_ctl_delta: float
    day1_load_spike_ratio: float
    low_sleep_score: float
    high_stress: float
    low_body_battery: float


def event_readiness_thresholds(cfg: Config | None = None) -> EventReadinessThresholds:
    source = (cfg or get_config()).event_readiness
    return EventReadinessThresholds(
        event_group_gap_days=max(1, int(source.event_group_gap_days)),
        active_day_min_distance_m=max(0.0, float(source.active_day_min_distance_m)),
        active_day_min_hours=max(0.0, float(source.active_day_min_hours)),
        match_distance_weight=max(0.0, float(source.match_distance_weight)),
        match_elevation_weight=max(0.0, float(source.match_elevation_weight)),
        match_days_weight=max(0.0, float(source.match_days_weight)),
        historical_match_limit=max(1, int(source.historical_match_limit)),
        durability_windows_days=_parse_positive_ints(
            source.durability_windows_days, (90, 180, 365)
        ),
        durability_block_days=_parse_positive_ints(source.durability_block_days, (2, 3, 4, 7)),
        durability_warning_pct=max(0.0, float(source.durability_warning_pct)),
        fatigue_tsb_threshold=float(source.fatigue_tsb_threshold),
        very_fresh_tsb_threshold=float(source.very_fresh_tsb_threshold),
        fresh_status_tsb_threshold=float(source.fresh_status_tsb_threshold),
        taper_tsb_min=float(source.taper_tsb_min),
        building_ctl_delta=float(source.building_ctl_delta),
        day1_load_spike_ratio=max(1.0, float(source.day1_load_spike_ratio)),
        low_sleep_score=float(source.low_sleep_score),
        high_stress=float(source.high_stress),
        low_body_battery=float(source.low_body_battery),
    )


def _parse_positive_ints(raw: str, fallback: tuple[int, ...]) -> tuple[int, ...]:
    out: list[int] = []
    for part in str(raw).split(","):
        text = part.strip()
        if not text:
            continue
        try:
            value = int(text)
        except ValueError:
            continue
        if value > 0:
            out.append(value)
    return tuple(dict.fromkeys(out)) or fallback


def _activity_columns(conn: sqlite3.Connection) -> set[str]:
    info = list(conn.execute("PRAGMA table_info(v_activity)"))
    return {row[1].lower() for row in info}


def _row_to_activity(row: sqlite3.Row, cols: set[str]) -> ActivityRow:
    def _f(name: str) -> float | None:
        if name not in cols:
            return None
        val = row[name]
        return None if val is None else float(val)

    ts_raw = row["start_ts"]
    if isinstance(ts_raw, str):
        try:
            start_ts = datetime.fromisoformat(ts_raw)
        except ValueError:
            start_ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
    else:
        start_ts = ts_raw

    return ActivityRow(
        activity_id=int(row["activity_id"]),
        sport=str(row["sport"] or "unknown"),
        sub_sport=str(row["sub_sport"]) if "sub_sport" in cols and row["sub_sport"] else None,
        start_ts=start_ts,
        distance_m=float(row["distance"] or 0.0) if "distance" in cols else 0.0,
        duration_s=float(row["duration"] or 0.0) if "duration" in cols else 0.0,
        avg_hr=_f("avg_hr"),
        avg_power=_f("avg_power"),
        training_load=_f("training_load"),
    )


@st.cache_data(show_spinner=False)
def load_activities(
    mtime: float,
    *,
    sports: tuple[str, ...] | None = None,
    start: date | None = None,
    end: date | None = None,
    limit: int = 500,
) -> list[ActivityRow]:
    """Return activities matching optional sport / date filters."""
    cfg = get_config()
    if not _db_path(cfg).exists():
        return []
    with db_mod.read_only_connection(cfg) as conn:
        cols = _activity_columns(conn)
        # Read from the compat view `v_activity` which exposes canonical
        # column names regardless of upstream schema flavour.
        select_cols = [
            "activity_id",
            "sport",
            "start_ts",
        ]
        for opt in ("sub_sport", "distance", "duration", "avg_hr", "avg_power", "training_load"):
            if opt in cols:
                select_cols.append(opt)
        sql = f"SELECT {', '.join(select_cols)} FROM v_activity"
        where: list[str] = []
        params: list[Any] = []
        if sports:
            placeholders = ",".join("?" for _ in sports)
            where.append(f"sport IN ({placeholders})")
            params.extend(sports)
        if start is not None:
            start_utc, _ = local_day_to_utc_window(start, cfg)
            where.append("datetime(start_ts) >= datetime(?)")
            params.append(sql_dt(start_utc))
        if end is not None:
            _, end_utc = local_day_to_utc_window(end, cfg)
            where.append("datetime(start_ts) < datetime(?)")
            params.append(sql_dt(end_utc))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY start_ts DESC LIMIT ?"
        params.append(limit)
        return [_row_to_activity(r, cols) for r in conn.execute(sql, params)]


def load_last_activity(mtime: float) -> ActivityRow | None:
    rows = load_activities(mtime, limit=1)
    return rows[0] if rows else None


@st.cache_data(show_spinner=False)
def load_activity_date_bounds(
    mtime: float,
    *,
    sport: str | None = None,
) -> dict[str, date | None]:
    """Return earliest/latest local activity dates available in the warehouse."""

    cfg = get_config()
    if not _db_path(cfg).exists():
        return {"start": None, "end": None}
    with db_mod.read_only_connection(cfg) as conn:
        cols = _activity_columns(conn)
        if "start_ts" not in cols:
            return {"start": None, "end": None}
        rows = conn.execute(
            "SELECT start_ts, sport FROM v_activity WHERE start_ts IS NOT NULL"
        ).fetchall()

    days: list[date] = []
    for row in rows:
        if sport is not None and not _sport_matches(str(row["sport"] or ""), sport):
            continue
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is not None:
            days.append(day)
    if not days:
        return {"start": None, "end": None}
    return {"start": min(days), "end": max(days)}


# ---------------------------------------------------------------------------
# Training load
# ---------------------------------------------------------------------------


@st.cache_data(show_spinner=False)
def load_ctl_atl_tsb(mtime: float, *, days: int = 180) -> TrainingLoadSeries:
    cfg = get_config()
    end = local_today(cfg)
    start = end - timedelta(days=days - 1)
    if not _db_path(cfg).exists():
        return TrainingLoadSeries((), (), (), ())
    with db_mod.read_only_connection(cfg) as conn:
        return training_load_series(conn, start=start, end=end)


@st.cache_data(show_spinner=False)
def load_weekly_volume(
    mtime: float,
    *,
    weeks: int = 12,
) -> pd.DataFrame:
    cfg = get_config()
    end = local_today(cfg)
    start = end - timedelta(weeks=weeks)
    if not _db_path(cfg).exists():
        return pd.DataFrame(columns=["week", "sport", "distance_m"])
    with db_mod.read_only_connection(cfg) as conn:
        data = weekly_distance_by_sport(conn, start=start, end=end)
    if not data:
        return pd.DataFrame(columns=["week", "sport", "distance_m"])
    return pd.DataFrame(
        [{"week": week, "sport": sport, "distance_m": dist} for (week, sport), dist in data.items()]
    ).sort_values(["week", "sport"])


# ---------------------------------------------------------------------------
# Performance trends
# ---------------------------------------------------------------------------


_PERFORMANCE_COLUMNS = [
    "activity_id",
    "day",
    "sport",
    "sub_sport",
    "distance_m",
    "duration_s",
    "elevation_gain_m",
    "avg_hr",
    "avg_power",
    "training_load",
    "weather_temp_c",
    "weather_wind_ms",
    "weather_humidity_pct",
    "speed_mps",
    "adjusted_speed_mps",
    "weather_adjusted_speed_mps",
    "efficiency_factor",
    "smoothed_speed_mps",
    "smoothed_adjusted_speed_mps",
    "smoothed_weather_adjusted_speed_mps",
    "smoothed_efficiency_factor",
]


@st.cache_data(show_spinner=False)
def load_performance_trends(
    mtime: float,
    *,
    sport: str,
    start: date,
    end: date,
    min_distance_m: float | None = None,
    max_distance_m: float | None = None,
    max_elevation_gain_m: float | None = None,
    smoothing_window: int = 5,
) -> pd.DataFrame:
    """Return sport-specific activity performance trend points."""

    cfg = get_config()
    if not _db_path(cfg).exists():
        return pd.DataFrame(columns=_PERFORMANCE_COLUMNS)
    with db_mod.read_only_connection(cfg) as conn:
        cols = _activity_columns(conn)
        if "start_ts" not in cols or "distance" not in cols:
            return pd.DataFrame(columns=_PERFORMANCE_COLUMNS)
        select_cols = ["activity_id", "sport", "start_ts", "distance"]
        for opt in (
            "sub_sport",
            "duration",
            "moving_time",
            "elevation_gain",
            "avg_hr",
            "avg_power",
            "training_load",
        ):
            if opt in cols:
                select_cols.append(opt)
        has_weather = _has_table(conn, "activity_weather")
        select_exprs = [f"a.{col} AS {col}" for col in select_cols]
        if has_weather:
            select_exprs.extend(
                [
                    "w.temp_c AS weather_temp_c",
                    "w.wind_ms AS weather_wind_ms",
                    "w.humidity_pct AS weather_humidity_pct",
                ]
            )
        start_utc, _ = local_day_to_utc_window(start, cfg)
        _, end_utc = local_day_to_utc_window(end, cfg)
        join = (
            " LEFT JOIN activity_weather w ON w.activity_id = a.activity_id" if has_weather else ""
        )
        sql = (
            f"SELECT {', '.join(select_exprs)} FROM v_activity a{join} "
            "WHERE datetime(a.start_ts) >= datetime(?) AND datetime(a.start_ts) < datetime(?) "
            "ORDER BY datetime(a.start_ts) ASC"
        )
        rows = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc))).fetchall()

    shaped: list[dict[str, Any]] = []
    for row in rows:
        activity_sport = str(row["sport"] or "")
        if not _sport_matches(activity_sport, sport):
            continue
        distance_m = float(row["distance"] or 0.0)
        if min_distance_m is not None and distance_m < min_distance_m:
            continue
        if max_distance_m is not None and distance_m > max_distance_m:
            continue
        elevation_m = (
            0.0
            if "elevation_gain" not in select_cols or row["elevation_gain"] is None
            else float(row["elevation_gain"])
        )
        if max_elevation_gain_m is not None and elevation_m > max_elevation_gain_m:
            continue
        duration = _effective_duration_seconds(
            row, select_cols, sport=activity_sport, distance_m=distance_m
        )
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is None:
            continue
        shaped.append(
            {
                "activity_id": int(row["activity_id"]),
                "day": day,
                "sport": activity_sport,
                "sub_sport": row["sub_sport"] if "sub_sport" in select_cols else None,
                "distance_m": distance_m,
                "duration_s": None if duration is None else float(duration),
                "elevation_gain_m": elevation_m,
                "avg_hr": None
                if "avg_hr" not in select_cols or row["avg_hr"] is None
                else row["avg_hr"],
                "avg_power": (
                    None
                    if "avg_power" not in select_cols or row["avg_power"] is None
                    else row["avg_power"]
                ),
                "training_load": (
                    None
                    if "training_load" not in select_cols or row["training_load"] is None
                    else row["training_load"]
                ),
                "weather_temp_c": row["weather_temp_c"] if has_weather else None,
                "weather_wind_ms": row["weather_wind_ms"] if has_weather else None,
                "weather_humidity_pct": row["weather_humidity_pct"] if has_weather else None,
            }
        )
    points = activity_performance_points(shaped, smoothing_window=smoothing_window)
    if not points:
        return pd.DataFrame(columns=_PERFORMANCE_COLUMNS)
    return pd.DataFrame([asdict(point) for point in points], columns=_PERFORMANCE_COLUMNS)


@st.cache_data(show_spinner=False)
def load_peak_power_curve(
    mtime: float,
    *,
    windows_days: tuple[int, ...] = (30, 90, 365),
    durations_sec: tuple[int, ...] = (5, 30, 60, 300, 1200, 3600),
) -> pd.DataFrame:
    """Return best cycling power for several durations and time windows."""

    columns = ["window_days", "duration_sec", "watts", "activity_id"]
    cfg = get_config()
    if not _db_path(cfg).exists():
        return pd.DataFrame(columns=columns)
    today = local_today(cfg)
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "v_activity") or not _has_table(conn, "v_activity_ts_metric"):
            return pd.DataFrame(columns=columns)
        metric_cols = _table_columns(conn, "v_activity_ts_metric")
        if "power" not in metric_cols:
            return pd.DataFrame(columns=columns)
        activity_cols = _activity_columns(conn)
        if "start_ts" not in activity_cols:
            return pd.DataFrame(columns=columns)
        out: list[dict[str, Any]] = []
        for window in windows_days:
            start = today - timedelta(days=window - 1)
            start_utc, _ = local_day_to_utc_window(start, cfg)
            _, end_utc = local_day_to_utc_window(today, cfg)
            activity_rows = conn.execute(
                """
                SELECT activity_id
                FROM v_activity
                WHERE LOWER(COALESCE(sport, '')) LIKE '%cycl%'
                  AND datetime(start_ts) >= datetime(?)
                  AND datetime(start_ts) < datetime(?)
                """,
                (sql_dt(start_utc), sql_dt(end_utc)),
            ).fetchall()
            bests = [0.0 for _ in durations_sec]
            best_ids: list[int | None] = [None for _ in durations_sec]
            for row in activity_rows:
                aid = int(row["activity_id"])
                samples = [
                    float(r["power"])
                    for r in conn.execute(
                        "SELECT power FROM v_activity_ts_metric "
                        "WHERE activity_id = ? AND power IS NOT NULL ORDER BY ts",
                        (aid,),
                    )
                ]
                if not samples:
                    continue
                curve = compute_power_duration_curve(samples, durations_sec=durations_sec)
                for idx, watts in enumerate(curve.watts):
                    if watts > bests[idx]:
                        bests[idx] = float(watts)
                        best_ids[idx] = aid
            out.extend(
                {
                    "window_days": window,
                    "duration_sec": duration,
                    "watts": round(watts, 1),
                    "activity_id": best_ids[idx],
                }
                for idx, (duration, watts) in enumerate(zip(durations_sec, bests, strict=True))
            )
    return pd.DataFrame(out, columns=columns)


@st.cache_data(show_spinner=False)
def load_activity_peak_curve(
    mtime: float,
    *,
    sport: str,
    windows_days: tuple[int, ...] = (30, 90, 365),
) -> pd.DataFrame:
    """Return best activity-level speed by distance threshold and time window."""

    thresholds = (5000, 10000, 21097) if "run" in sport.lower() else (20000, 40000, 80000, 160000)
    columns = ["window_days", "distance_m", "speed_mps", "activity_id"]
    cfg = get_config()
    if not _db_path(cfg).exists():
        return pd.DataFrame(columns=columns)
    today = local_today(cfg)
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "v_activity"):
            return pd.DataFrame(columns=columns)
        cols = _activity_columns(conn)
        if "start_ts" not in cols or "distance" not in cols:
            return pd.DataFrame(columns=columns)
        pick = ["activity_id", "sport", "start_ts", "distance"]
        for opt in ("moving_time", "duration"):
            if opt in cols:
                pick.append(opt)
        rows_out: list[dict[str, Any]] = []
        for window in windows_days:
            start = today - timedelta(days=window - 1)
            start_utc, _ = local_day_to_utc_window(start, cfg)
            _, end_utc = local_day_to_utc_window(today, cfg)
            rows = conn.execute(
                f"SELECT {', '.join(pick)} FROM v_activity "
                "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)",
                (sql_dt(start_utc), sql_dt(end_utc)),
            ).fetchall()
            candidates: list[tuple[int, float, float]] = []
            for row in rows:
                if not _sport_matches(str(row["sport"] or ""), sport):
                    continue
                distance_m = float(row["distance"] or 0.0)
                duration = _effective_duration_seconds(
                    row, pick, sport=str(row["sport"] or ""), distance_m=distance_m
                )
                if not duration or duration <= 0 or distance_m <= 0:
                    continue
                candidates.append(
                    (int(row["activity_id"]), distance_m, distance_m / float(duration))
                )
            for threshold in thresholds:
                eligible = [item for item in candidates if item[1] >= threshold]
                if not eligible:
                    rows_out.append(
                        {
                            "window_days": window,
                            "distance_m": threshold,
                            "speed_mps": 0.0,
                            "activity_id": None,
                        }
                    )
                    continue
                aid, _, best_speed = max(eligible, key=lambda item: item[2])
                rows_out.append(
                    {
                        "window_days": window,
                        "distance_m": threshold,
                        "speed_mps": best_speed,
                        "activity_id": aid,
                    }
                )
    return pd.DataFrame(rows_out, columns=columns)


@st.cache_data(show_spinner=False)
def load_training_risk(
    mtime: float,
    *,
    weeks: int = 16,
) -> pd.DataFrame:
    """Return weekly load ramp, monotony, and strain metrics."""

    columns = ["week", "weekly_load", "ramp_pct", "monotony", "strain"]
    cfg = get_config()
    if not _db_path(cfg).exists():
        return pd.DataFrame(columns=columns)
    today = local_today(cfg)
    start = _week_start(today) - timedelta(weeks=weeks - 1)
    end = _week_start(today) + timedelta(days=6)
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "v_activity"):
            return pd.DataFrame(columns=columns)
        cols = _activity_columns(conn)
        if "start_ts" not in cols or "training_load" not in cols:
            return pd.DataFrame(columns=columns)
        start_utc, _ = local_day_to_utc_window(start, cfg)
        _, end_utc = local_day_to_utc_window(end, cfg)
        rows = conn.execute(
            """
            SELECT start_ts, COALESCE(training_load, 0) AS load
            FROM v_activity
            WHERE datetime(start_ts) >= datetime(?)
              AND datetime(start_ts) < datetime(?)
            """,
            (sql_dt(start_utc), sql_dt(end_utc)),
        ).fetchall()

    daily: dict[date, float] = {
        start + timedelta(days=i): 0.0 for i in range((end - start).days + 1)
    }
    for row in rows:
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day in daily:
            daily[day] += float(row["load"] or 0.0)

    out: list[dict[str, Any]] = []
    prev_load: float | None = None
    cur = start
    while cur <= end:
        week_days = [cur + timedelta(days=i) for i in range(7)]
        loads = [daily.get(day, 0.0) for day in week_days]
        weekly_load = sum(loads)
        mean_load = weekly_load / 7.0
        variance = sum((value - mean_load) ** 2 for value in loads) / 7.0
        std = variance**0.5
        monotony = mean_load / std if std > 0 else None
        ramp_pct = (
            None
            if not prev_load or prev_load <= 0
            else 100.0 * (weekly_load - prev_load) / prev_load
        )
        out.append(
            {
                "week": cur,
                "weekly_load": weekly_load,
                "ramp_pct": ramp_pct,
                "monotony": monotony,
                "strain": None if monotony is None else weekly_load * monotony,
            }
        )
        prev_load = weekly_load
        cur += timedelta(weeks=1)
    return pd.DataFrame(out, columns=columns)


@st.cache_data(show_spinner=False)
def load_yoy_cumulative(
    mtime: float,
    *,
    sport: str,
    years: int = 4,
) -> pd.DataFrame:
    """Return day-of-year cumulative distance/time/elevation by year."""

    columns = ["year", "day_of_year", "distance_m", "hours", "elevation_gain_m"]
    cfg = get_config()
    if not _db_path(cfg).exists():
        return pd.DataFrame(columns=columns)
    today = local_today(cfg)
    start_year = today.year - max(1, years) + 1
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "v_activity"):
            return pd.DataFrame(columns=columns)
        cols = _activity_columns(conn)
        pick = ["start_ts", "sport"]
        for opt in ("distance", "duration", "moving_time", "elevation_gain"):
            if opt in cols:
                pick.append(opt)
        start_utc, _ = local_day_to_utc_window(date(start_year, 1, 1), cfg)
        _, end_utc = local_day_to_utc_window(today, cfg)
        rows = conn.execute(
            f"SELECT {', '.join(pick)} FROM v_activity "
            "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)",
            (sql_dt(start_utc), sql_dt(end_utc)),
        ).fetchall()

    by_day: dict[tuple[int, int], dict[str, float]] = {}
    for row in rows:
        if not _sport_matches(str(row["sport"] or ""), sport):
            continue
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is None:
            continue
        key = (day.year, int(day.strftime("%j")))
        bucket = by_day.setdefault(key, {"distance_m": 0.0, "hours": 0.0, "elevation_gain_m": 0.0})
        distance_m = float(row["distance"] or 0.0) if "distance" in pick else 0.0
        bucket["distance_m"] += distance_m
        duration = _effective_duration_seconds(
            row, pick, sport=str(row["sport"] or ""), distance_m=distance_m
        )
        bucket["hours"] += 0.0 if duration is None else float(duration) / 3600.0
        bucket["elevation_gain_m"] += (
            0.0
            if "elevation_gain" not in pick or row["elevation_gain"] is None
            else float(row["elevation_gain"])
        )

    out: list[dict[str, Any]] = []
    for year in range(start_year, today.year + 1):
        dist = hours = elev = 0.0
        max_day = 366 if date(year, 12, 31).strftime("%j") == "366" else 365
        for doy in range(1, max_day + 1):
            vals = by_day.get((year, doy))
            if vals:
                dist += vals["distance_m"]
                hours += vals["hours"]
                elev += vals["elevation_gain_m"]
            out.append(
                {
                    "year": year,
                    "day_of_year": doy,
                    "distance_m": dist,
                    "hours": hours,
                    "elevation_gain_m": elev,
                }
            )
    return pd.DataFrame(out, columns=columns)


# ---------------------------------------------------------------------------
# Training zones + recovery overlay
# ---------------------------------------------------------------------------


_ZONE_RECOVERY_COLUMNS = [
    "week",
    "activity_count",
    "z1_minutes",
    "z2_minutes",
    "z3_minutes",
    "z4_minutes",
    "z5_minutes",
    "z1_pct",
    "z2_pct",
    "z3_pct",
    "z4_pct",
    "z5_pct",
    "low_pct",
    "high_pct",
    "total_zone_minutes",
    "total_training_load",
    "avg_sleep_score",
    "avg_sleep_hours",
    "avg_hrv_ms",
    "avg_body_battery_min",
    "avg_resting_hr",
    "avg_stress",
    "avg_training_readiness",
    "ctl",
    "atl",
    "tsb",
    "zone_source",
]

_ACTIVITY_DAY_COLUMNS = [
    "day",
    "week",
    "activity_count",
    "duration_hours",
    "label",
    "hover",
    "sports",
]


def _empty_zone_recovery_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=_ZONE_RECOVERY_COLUMNS)


def _empty_activity_day_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=_ACTIVITY_DAY_COLUMNS)


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _avg_values(values: list[float | None]) -> float | None:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    return sum(clean) / len(clean)


def _sport_icon(sport: str) -> str:
    sport_l = sport.lower()
    if "cycl" in sport_l or "bike" in sport_l or "biking" in sport_l:
        return "🚴"
    if "run" in sport_l:
        return "🏃"
    if "walk" in sport_l or "hike" in sport_l:
        return "🚶"
    if "swim" in sport_l:
        return "🏊"
    if "strength" in sport_l or "training" in sport_l:
        return "🏋"
    return "●"


def _activity_local_date(row: sqlite3.Row, cfg: Config) -> date | None:
    dt = _parse_ts(row["start_ts"])
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        offset = row["timezone_offset_hours"]
    except (IndexError, KeyError):
        offset = None
    if offset is not None:
        try:
            return dt.astimezone(timezone(timedelta(hours=float(offset)))).date()
        except (TypeError, ValueError, OverflowError):
            pass
    return dt.astimezone(local_tz(cfg)).date()


def _garmin_zone_minutes(row: sqlite3.Row) -> tuple[float, float, float, float, float] | None:
    minutes: list[float] = []
    saw_value = False
    for idx in range(1, 6):
        key = f"hr_time_in_zone_{idx}"
        try:
            value = row[key]
        except (IndexError, KeyError):
            return None
        if value is not None:
            saw_value = True
        minutes.append(0.0 if value is None else max(0.0, float(value) / 60.0))
    if not saw_value or sum(minutes) <= 0:
        return None
    return tuple(minutes)  # type: ignore[return-value]


def _telemetry_zone_minutes(
    conn: sqlite3.Connection,
    activity_id: int,
    activity_day: date,
    *,
    user_id: int | None,
) -> tuple[float, float, float, float, float] | None:
    if not _has_table(conn, "v_activity_ts_metric"):
        return None
    cols = _table_columns(conn, "v_activity_ts_metric")
    if "ts" not in cols or "heart_rate" not in cols:
        return None
    zones = zones_at(conn, activity_day, user_id=user_id).hr
    if zones is None:
        return None

    rows = conn.execute(
        "SELECT ts, heart_rate FROM v_activity_ts_metric "
        "WHERE activity_id = ? AND heart_rate IS NOT NULL ORDER BY ts ASC",
        (activity_id,),
    ).fetchall()
    if not rows:
        return None

    parsed: list[tuple[datetime, float]] = []
    for ts_raw, bpm in rows:
        ts = _parse_ts(ts_raw)
        if ts is None or bpm is None:
            continue
        parsed.append((ts, float(bpm)))
    if not parsed:
        return None

    deltas = [
        (parsed[i + 1][0] - parsed[i][0]).total_seconds()
        for i in range(len(parsed) - 1)
        if 0 < (parsed[i + 1][0] - parsed[i][0]).total_seconds() <= 600
    ]
    sample_seconds = sorted(deltas)[len(deltas) // 2] if deltas else 60.0
    out = [0.0, 0.0, 0.0, 0.0, 0.0]
    for idx, (_, bpm) in enumerate(parsed):
        seconds = sample_seconds
        if idx < len(parsed) - 1:
            delta = (parsed[idx + 1][0] - parsed[idx][0]).total_seconds()
            if 0 < delta <= 600:
                seconds = delta
        zone_idx = zones.zone_for(bpm) - 1
        out[zone_idx] += seconds / 60.0
    return tuple(out)  # type: ignore[return-value]


def _load_sleep_recovery_history(
    conn: sqlite3.Connection,
    start: date,
    end: date,
) -> dict[date, dict[str, float | None]]:
    if not _has_table(conn, "sleep"):
        return {}
    cols = _table_columns(conn, "sleep")
    date_col = next(
        (c for c in ("calendar_date", "sleep_date", "date", "day") if c in cols),
        None,
    )
    if date_col is None:
        return {}
    score_col = next(
        (c for c in ("sleep_score", "overall_score", "score", "score_overall_value") if c in cols),
        None,
    )
    dur_col = next(
        (
            c
            for c in (
                "total_sleep_seconds",
                "sleep_time_seconds",
                "total_seconds",
                "duration_sec",
                "duration",
            )
            if c in cols
        ),
        None,
    )
    hrv_col = next(
        (c for c in ("avg_hrv", "avg_overnight_hrv", "overnight_hrv", "hrv") if c in cols),
        None,
    )
    if not any((score_col, dur_col, hrv_col)):
        return {}
    select_cols = [f'"{date_col}"']
    for col in (score_col, dur_col, hrv_col):
        if col:
            select_cols.append(f'"{col}"')
    sql = (
        f'SELECT {", ".join(select_cols)} FROM sleep WHERE "{date_col}" >= ? AND "{date_col}" <= ?'
    )
    out: dict[date, dict[str, float | None]] = {}
    for row in conn.execute(sql, (start.isoformat(), end.isoformat())):
        try:
            day = date.fromisoformat(str(row[0])[:10])
        except (TypeError, ValueError):
            continue
        idx = 1
        score: float | None = None
        hours: float | None = None
        hrv: float | None = None
        if score_col:
            score = None if row[idx] is None else float(row[idx])
            idx += 1
        if dur_col:
            hours = None if row[idx] is None else float(row[idx]) / 3600.0
            idx += 1
        if hrv_col:
            hrv = None if row[idx] is None else float(row[idx])
        out[day] = {"sleep_score": score, "sleep_hours": hours, "hrv_ms": hrv}
    return out


def _load_training_readiness_history(
    conn: sqlite3.Connection,
    start: date,
    end: date,
) -> dict[date, float]:
    if not _has_table(conn, "training_readiness"):
        return {}
    cols = _table_columns(conn, "training_readiness")
    score_col = next(
        (c for c in ("score", "training_readiness", "readiness_score") if c in cols), None
    )
    date_col = next((c for c in ("date", "day", "timestamp", "ts") if c in cols), None)
    if score_col is None or date_col is None:
        return {}
    rows = conn.execute(
        f'SELECT "{date_col}", "{score_col}" FROM training_readiness '
        f'WHERE date("{date_col}") >= ? AND date("{date_col}") <= ?',
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    out: dict[date, float] = {}
    for raw_day, score in rows:
        if score is None:
            continue
        try:
            day = date.fromisoformat(str(raw_day)[:10])
        except (TypeError, ValueError):
            continue
        out[day] = float(score)
    return out


def _init_zone_recovery_buckets(weeks_list: list[date]) -> dict[date, dict[str, Any]]:
    return {
        week: {
            "week": week,
            "activity_count": 0,
            "z1_minutes": 0.0,
            "z2_minutes": 0.0,
            "z3_minutes": 0.0,
            "z4_minutes": 0.0,
            "z5_minutes": 0.0,
            "total_training_load": 0.0,
            "zone_source": set(),
        }
        for week in weeks_list
    }


def _activity_zone_source(
    conn: sqlite3.Connection,
    activity: sqlite3.Row,
    activity_day: date,
    pick: list[str],
) -> tuple[tuple[float, float, float, float, float] | None, str]:
    zone_minutes = _garmin_zone_minutes(activity)
    if zone_minutes is not None:
        return zone_minutes, "garmin"
    user_id = (
        None if "user_id" not in pick or activity["user_id"] is None else int(activity["user_id"])
    )
    zone_minutes = _telemetry_zone_minutes(
        conn,
        int(activity["activity_id"]),
        activity_day,
        user_id=user_id,
    )
    return zone_minutes, "telemetry" if zone_minutes is not None else "none"


def _activity_duration_hours(activity: sqlite3.Row, pick: list[str]) -> float:
    raw = None
    if "moving_time" in pick:
        raw = activity["moving_time"]
    if raw is None and "duration" in pick:
        raw = activity["duration"]
    return 0.0 if raw is None else max(0.0, float(raw) / 3600.0)


def _accumulate_zone_activities(
    conn: sqlite3.Connection,
    cfg: Config,
    activities: list[sqlite3.Row],
    pick: list[str],
    rows_by_week: dict[date, dict[str, Any]],
    sport_filter: set[str] | None,
) -> None:
    for activity in activities:
        sport = str(activity["sport"] or "unknown")
        if sport_filter is not None and sport.lower() not in sport_filter:
            continue
        activity_day = _activity_local_date(activity, cfg)
        if activity_day is None:
            continue
        week = _week_start(activity_day)
        if week not in rows_by_week:
            continue

        zone_minutes, zone_source = _activity_zone_source(conn, activity, activity_day, pick)
        bucket = rows_by_week[week]
        bucket["activity_count"] += 1
        for idx, minutes in enumerate(zone_minutes or (0.0, 0.0, 0.0, 0.0, 0.0), start=1):
            bucket[f"z{idx}_minutes"] += minutes
        if "training_load" in pick and activity["training_load"] is not None:
            bucket["total_training_load"] += float(activity["training_load"])
        bucket["zone_source"].add(zone_source)


def _activity_day_rows(
    cfg: Config,
    activities: list[sqlite3.Row],
    pick: list[str],
    weeks_list: list[date],
    sport_filter: set[str] | None,
) -> pd.DataFrame:
    valid_weeks = set(weeks_list)
    by_day: dict[date, dict[str, Any]] = {}
    for activity in activities:
        sport = str(activity["sport"] or "unknown")
        if sport_filter is not None and sport.lower() not in sport_filter:
            continue
        activity_day = _activity_local_date(activity, cfg)
        if activity_day is None:
            continue
        week = _week_start(activity_day)
        if week not in valid_weeks:
            continue
        duration_h = _activity_duration_hours(activity, pick)
        icon = _sport_icon(sport)
        bucket = by_day.setdefault(
            activity_day,
            {
                "day": activity_day,
                "week": week,
                "activity_count": 0,
                "duration_hours": 0.0,
                "by_icon": {},
                "sports": set(),
                "activities": [],
            },
        )
        bucket["activity_count"] += 1
        bucket["duration_hours"] += duration_h
        bucket["by_icon"][icon] = bucket["by_icon"].get(icon, 0.0) + duration_h
        bucket["sports"].add(sport)
        bucket["activities"].append(f"{icon} {sport}: {duration_h:.1f} h")

    rows: list[dict[str, Any]] = []
    for day, bucket in sorted(by_day.items()):
        label = "  ".join(f"{icon} {hours:.1f}h" for icon, hours in bucket["by_icon"].items())
        total = float(bucket["duration_hours"])
        hover_parts = [day.isoformat(), *bucket["activities"], f"Total: {total:.1f} h"]
        rows.append(
            {
                "day": bucket["day"],
                "week": bucket["week"],
                "activity_count": bucket["activity_count"],
                "duration_hours": total,
                "label": label,
                "hover": "<br>".join(hover_parts),
                "sports": ", ".join(sorted(bucket["sports"])),
            }
        )
    return pd.DataFrame(rows, columns=_ACTIVITY_DAY_COLUMNS)


def _load_zone_recovery_inputs(
    conn: sqlite3.Connection,
    start: date,
    end: date,
) -> dict[str, Any]:
    tls = training_load_series(conn, start=start, end=end)
    return {
        "sleep": _load_sleep_recovery_history(conn, start, end),
        "stress": _bulk_daily_avg(conn, "v_intraday_stress", "value", start, end),
        "body_batt": _bulk_daily_min(conn, "v_intraday_body_battery", "level", start, end),
        "rhr": _bulk_daily_min(conn, "v_intraday_heart_rate", "value", start, end),
        "readiness": _load_training_readiness_history(conn, start, end),
        "load_by_day": {
            d: {"ctl": ctl, "atl": atl, "tsb": tsb}
            for d, ctl, atl, tsb in zip(tls.dates, tls.ctl, tls.atl, tls.tsb, strict=False)
        },
    }


def _shape_zone_recovery_frame(
    rows_by_week: dict[date, dict[str, Any]],
    weeks_list: list[date],
    recovery: dict[str, Any],
) -> pd.DataFrame:
    shaped: list[dict[str, Any]] = []
    for week in weeks_list:
        bucket = rows_by_week[week]
        total_zone = sum(float(bucket[f"z{i}_minutes"]) for i in range(1, 6))
        for idx in range(1, 6):
            bucket[f"z{idx}_pct"] = (
                100.0 * float(bucket[f"z{idx}_minutes"]) / total_zone if total_zone else 0.0
            )
        week_days = [week + timedelta(days=i) for i in range(7)]
        sleep = recovery["sleep"]
        bucket["low_pct"] = bucket["z1_pct"] + bucket["z2_pct"]
        bucket["high_pct"] = bucket["z4_pct"] + bucket["z5_pct"]
        bucket["total_zone_minutes"] = total_zone
        bucket["avg_sleep_score"] = _avg_values(
            [sleep.get(d, {}).get("sleep_score") for d in week_days]
        )
        bucket["avg_sleep_hours"] = _avg_values(
            [sleep.get(d, {}).get("sleep_hours") for d in week_days]
        )
        bucket["avg_hrv_ms"] = _avg_values([sleep.get(d, {}).get("hrv_ms") for d in week_days])
        bucket["avg_body_battery_min"] = _avg_values(
            [recovery["body_batt"].get(d) for d in week_days]
        )
        bucket["avg_resting_hr"] = _avg_values([recovery["rhr"].get(d) for d in week_days])
        bucket["avg_stress"] = _avg_values([recovery["stress"].get(d) for d in week_days])
        bucket["avg_training_readiness"] = _avg_values(
            [recovery["readiness"].get(d) for d in week_days]
        )
        last_load = next(
            (
                recovery["load_by_day"][d]
                for d in reversed(week_days)
                if d in recovery["load_by_day"]
            ),
            {},
        )
        bucket["ctl"] = last_load.get("ctl")
        bucket["atl"] = last_load.get("atl")
        bucket["tsb"] = last_load.get("tsb")
        bucket["zone_source"] = ",".join(sorted(bucket["zone_source"])) or "none"
        shaped.append({col: bucket.get(col) for col in _ZONE_RECOVERY_COLUMNS})
    return pd.DataFrame(shaped, columns=_ZONE_RECOVERY_COLUMNS)


def _zone_recovery_window(
    weeks: int, end_date: date | None, cfg: Config | None = None
) -> tuple[date, date, list[date]]:
    end_day = end_date or local_today(cfg)
    last_week = _week_start(end_day)
    first_week = last_week - timedelta(weeks=max(1, weeks) - 1)
    last_day = last_week + timedelta(days=6)
    weeks_list = [first_week + timedelta(weeks=i) for i in range(max(1, weeks))]
    return first_week, last_day, weeks_list


def _week_list(start_week: date, end_week: date) -> list[date]:
    weeks: list[date] = []
    cur = start_week
    while cur <= end_week:
        weeks.append(cur)
        cur += timedelta(weeks=1)
    return weeks


@st.cache_data(show_spinner=False)
def load_training_plan_calendar_cache(mtime: float) -> dict[str, Any]:
    """Return the last synced Garmin Connect training-plan/calendar cache."""

    cfg = get_config()
    return load_cached_plan_calendar(config=cfg)


def _sport_matches(activity_sport: str, requested: str) -> bool:
    sport = activity_sport.strip().lower()
    req = requested.strip().lower()
    requested_base = classify(req).base_sport
    if req in {"bike", "biking"}:
        requested_base = "cycling"
    if requested_base in {"cycling", "running"}:
        return classify(sport).base_sport == requested_base
    return req in sport


def _plausible_speed_limit_mps(sport: str) -> float:
    base = classify(sport).base_sport
    if base == "running":
        return 10.0  # 22.4 mph
    if base == "cycling":
        return 30.0  # 67.1 mph
    return 35.0


def _effective_duration_seconds(
    row: sqlite3.Row,
    pick: list[str],
    *,
    sport: str,
    distance_m: float,
) -> float | None:
    total = row["duration"] if "duration" in pick and row["duration"] is not None else None
    moving = (
        row["moving_time"] if "moving_time" in pick and row["moving_time"] is not None else None
    )
    if moving is not None and float(moving) > 0:
        moving_speed = distance_m / float(moving) if distance_m > 0 else 0.0
        if moving_speed <= _plausible_speed_limit_mps(sport):
            return float(moving)
    return None if total is None else float(total)


def _planned_workout_week(day: str | None) -> date | None:
    if not day:
        return None
    try:
        return _week_start(date.fromisoformat(str(day)[:10]))
    except ValueError:
        return None


def _planned_duration_hours(workout: dict[str, Any]) -> float:
    value = workout.get("duration_sec")
    return 0.0 if value is None else max(0.0, float(value) / 3600.0)


def _planned_distance_m(workout: dict[str, Any]) -> float:
    value = workout.get("distance_m")
    return 0.0 if value is None else max(0.0, float(value))


def _planned_load(workout: dict[str, Any]) -> float:
    value = workout.get("planned_load")
    return 0.0 if value is None else max(0.0, float(value))


def _planned_workouts_for_window(
    cfg: Config,
    *,
    start: date,
    end: date,
) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    db_rows = load_planned_workouts_from_db(config=cfg, start_date=start, end_date=end)
    if db_rows:
        workouts: list[dict[str, Any]] = []
        for row in db_rows:
            item = dict(row)
            item["date"] = item.get("workout_date")
            workouts.append(item)
        return workouts, {"status": "ok", "planned_workouts": workouts}, "garmin_connect_db"

    cache = load_cached_plan_calendar(config=cfg)
    workouts = [item for item in cache.get("planned_workouts", []) if isinstance(item, dict)]
    return workouts, cache, "garmin_connect_cache"


def _row_date(row: dict[str, Any], key: str) -> date | None:
    value = row.get(key)
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _event_matches_sport(row: dict[str, Any], sport: str) -> bool:
    event_sport = str(row.get("sport") or "").strip().lower()
    if event_sport:
        return _sport_matches(event_sport, sport)
    text = " ".join(
        str(row.get(key) or "").lower()
        for key in ("title", "event_type", "course_name", "raw_json")
    )
    if sport.lower() in {"cycling", "bike", "biking"}:
        return any(token in text for token in ("bike", "bik", "cycl", "ride", "tour"))
    return sport.lower() in text


def _is_readiness_calendar_event(row: dict[str, Any]) -> bool:
    event_type = str(row.get("event_type") or "").strip().lower()
    if event_type in {"activity", "workout", "scheduled_workout", "training"}:
        return False
    if event_type in {"event", "race", "tour"}:
        return True

    text = " ".join(
        str(row.get(key) or "").lower()
        for key in ("title", "course_name", "course_url", "raw_json")
    )
    eventish = any(token in text for token in ("event", "race", "tour"))
    routeish = any(
        row.get(key) not in (None, "", 0, 0.0)
        for key in ("distance_m", "elevation_gain_m", "course_id", "course_url")
    )
    return eventish and routeish


def _future_event_blocks(
    events: list[dict[str, Any]],
    *,
    today: date,
    sport: str,
    thresholds: EventReadinessThresholds,
) -> list[list[dict[str, Any]]]:
    by_day: dict[date, list[dict[str, Any]]] = {}
    for row in events:
        day = _row_date(row, "event_date")
        if day is None or day < today:
            continue
        if not _is_readiness_calendar_event(row):
            continue
        if not _event_matches_sport(row, sport):
            continue
        by_day.setdefault(day, []).append(row)

    blocks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    previous: date | None = None
    for day in sorted(by_day):
        if previous is not None and (day - previous).days > thresholds.event_group_gap_days:
            if current:
                blocks.append(current)
            current = []
        current.extend(sorted(by_day[day], key=lambda r: str(r.get("title") or "")))
        previous = day
    if current:
        blocks.append(current)
    return blocks


def _event_day_rows(events: list[dict[str, Any]]) -> pd.DataFrame:
    by_day: dict[date, dict[str, Any]] = {}
    for row in events:
        day = _row_date(row, "event_date")
        if day is None:
            continue
        bucket = by_day.setdefault(
            day,
            {
                "date": day,
                "titles": [],
                "distance_m": 0.0,
                "elevation_gain_m": 0.0,
                "course_urls": [],
                "course_names": [],
                "course_ids": [],
                "event_count": 0,
            },
        )
        title = row.get("title") or row.get("course_name")
        if title:
            bucket["titles"].append(str(title))
        course_url = row.get("course_url")
        if course_url:
            bucket["course_urls"].append(str(course_url))
        course_name = row.get("course_name")
        if course_name:
            bucket["course_names"].append(str(course_name))
        course_id = row.get("course_id")
        if course_id:
            bucket["course_ids"].append(str(course_id))
        bucket["distance_m"] += _safe_float(row.get("distance_m"))
        bucket["elevation_gain_m"] += _safe_float(row.get("elevation_gain_m"))
        bucket["event_count"] += 1

    rows: list[dict[str, Any]] = []
    for day, bucket in sorted(by_day.items()):
        titles = bucket["titles"] or bucket["course_names"] or ["Event"]
        course_ids = list(dict.fromkeys(bucket["course_ids"]))
        rows.append(
            {
                "date": day,
                "title": " / ".join(dict.fromkeys(titles)),
                "distance_m": bucket["distance_m"],
                "elevation_gain_m": bucket["elevation_gain_m"],
                "course_id": course_ids[0] if course_ids else None,
                "course_ids": course_ids,
                "course_url": bucket["course_urls"][0] if bucket["course_urls"] else None,
                "event_count": bucket["event_count"],
            }
        )
    return pd.DataFrame(
        rows,
        columns=[
            "date",
            "title",
            "distance_m",
            "elevation_gain_m",
            "course_id",
            "course_ids",
            "course_url",
            "event_count",
        ],
    )


def _fallback_event_days(event_name: str, event_date: date) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "date": event_date,
                "title": event_name,
                "distance_m": 0.0,
                "elevation_gain_m": 0.0,
                "course_id": None,
                "course_ids": [],
                "course_url": None,
                "event_count": 1,
            }
        ]
    )


def _event_summary(event_days: pd.DataFrame, *, source: str) -> dict[str, Any]:
    if event_days.empty:
        return {
            "source": source,
            "name": "Event",
            "start_date": None,
            "end_date": None,
            "days": 0,
            "total_distance_m": 0.0,
            "total_elevation_m": 0.0,
            "avg_distance_m": 0.0,
            "avg_elevation_m": 0.0,
            "max_day_distance_m": 0.0,
            "max_day_elevation_m": 0.0,
            "hardest_day": None,
            "elevation_density_m_per_km": None,
        }
    total_distance = float(event_days["distance_m"].fillna(0.0).sum())
    total_elevation = float(event_days["elevation_gain_m"].fillna(0.0).sum())
    surface_pct_values = (
        pd.to_numeric(event_days["unpaved_pct"], errors="coerce")
        if "unpaved_pct" in event_days
        else pd.Series(dtype=float)
    )
    surface_known = surface_pct_values.notna()
    surface_known_days = int(surface_known.sum()) if len(surface_known) else 0
    unpaved_distance_values = (
        pd.to_numeric(event_days["unpaved_distance_m"], errors="coerce")
        if "unpaved_distance_m" in event_days
        else pd.Series(dtype=float)
    )
    unpaved_distance = float(unpaved_distance_values.fillna(0.0).sum())
    surface_distance = (
        float(
            pd.to_numeric(event_days.loc[surface_known, "distance_m"], errors="coerce")
            .fillna(0.0)
            .sum()
        )
        if surface_known_days
        else 0.0
    )
    unpaved_pct = 100.0 * unpaved_distance / surface_distance if surface_distance > 0 else None
    hardest_idx = (
        event_days.assign(
            demand_score=lambda df: (
                df["distance_m"].fillna(0.0) / 1000.0 + df["elevation_gain_m"].fillna(0.0) / 100.0
            )
        )["demand_score"].idxmax()
        if len(event_days)
        else None
    )
    hardest = event_days.loc[hardest_idx].to_dict() if hardest_idx is not None else None
    titles = [str(t) for t in event_days["title"].dropna().head(2)]
    return {
        "source": source,
        "name": " / ".join(titles) if titles else "Event",
        "start_date": event_days["date"].min(),
        "end_date": event_days["date"].max(),
        "days": len(event_days),
        "total_distance_m": total_distance,
        "total_elevation_m": total_elevation,
        "avg_distance_m": total_distance / max(1, len(event_days)),
        "avg_elevation_m": total_elevation / max(1, len(event_days)),
        "max_day_distance_m": float(event_days["distance_m"].fillna(0.0).max()),
        "max_day_elevation_m": float(event_days["elevation_gain_m"].fillna(0.0).max()),
        "hardest_day": hardest,
        "elevation_density_m_per_km": (
            total_elevation / (total_distance / 1000.0) if total_distance > 0 else None
        ),
        "surface_known_days": surface_known_days,
        "unpaved_distance_m": unpaved_distance,
        "unpaved_pct": unpaved_pct,
        "surface_adjustment_factor": _surface_effort_factor(unpaved_pct)
        if unpaved_pct is not None
        else None,
    }


def _attach_course_details(
    event_days: pd.DataFrame,
    course_details: dict[str, dict[str, Any]],
) -> pd.DataFrame:
    if event_days.empty:
        return event_days
    rows: list[dict[str, Any]] = []
    for row in event_days.to_dict("records"):
        course_ids = row.get("course_ids")
        if isinstance(course_ids, str):
            ids = [course_ids]
        elif isinstance(course_ids, Sequence):
            ids = [str(course_id) for course_id in course_ids if course_id]
        else:
            ids = []
        details = [course_details[course_id] for course_id in ids if course_id in course_details]
        detail = next(
            (
                item
                for item in details
                if _json_list(item.get("route_points_json"))
                or _json_list(item.get("elevation_profile_json"))
            ),
            details[0] if details else None,
        )
        route_points = _json_list(detail.get("route_points_json")) if detail else []
        elevation_profile = _json_list(detail.get("elevation_profile_json")) if detail else []
        detail_distance = sum(_safe_float(item.get("distance_m")) for item in details)
        detail_elevation = sum(_safe_float(item.get("elevation_gain_m")) for item in details)
        surface_metrics = _combined_course_surface_metrics(details)
        if _safe_float(row.get("distance_m")) <= 0 and detail_distance > 0:
            row["distance_m"] = detail_distance
        if _safe_float(row.get("elevation_gain_m")) <= 0 and detail_elevation > 0:
            row["elevation_gain_m"] = detail_elevation
        row.update(surface_metrics)
        row["route_points"] = route_points
        row["elevation_profile"] = elevation_profile
        row["course_detail_synced_at"] = detail.get("synced_at") if detail else None
        row["course_detail_count"] = len(details)
        row["has_route_map"] = bool(route_points)
        row["has_elevation_profile"] = bool(elevation_profile)
        rows.append(row)
    return pd.DataFrame(rows)


COMBINED_COURSE_VERSION = 1

_COMBINED_COURSE_COLORS: tuple[tuple[int, int, int], ...] = (
    (37, 99, 235),
    (16, 185, 129),
    (249, 115, 22),
    (139, 92, 246),
    (220, 38, 38),
    (14, 165, 233),
    (217, 70, 239),
    (101, 163, 13),
)


@dataclass(frozen=True, slots=True)
class CombinedCourse:
    """The total course across all consecutive event days."""

    day_count: int
    mapped_day_count: int
    profile_day_count: int
    total_distance_m: float
    total_elevation_gain_m: float
    segments: tuple[dict[str, Any], ...]
    profile: tuple[dict[str, Any], ...]
    boundaries: tuple[dict[str, Any], ...]
    gpx_text: str
    gpx_filename: str
    has_route: bool
    has_profile: bool


def _combined_course_color(index: int) -> list[int]:
    return list(_COMBINED_COURSE_COLORS[index % len(_COMBINED_COURSE_COLORS)])


def _combined_day_label(record: Mapping[str, Any]) -> str:
    title = record.get("title") or "Event"
    day = record.get("date")
    return f"{day} - {title}" if day is not None else str(title)


def _combined_course_records(event_days: Any) -> list[dict[str, Any]]:
    if hasattr(event_days, "to_dict"):
        records = event_days.to_dict("records")
    else:
        records = [dict(row) for row in event_days]
    return sorted(records, key=lambda row: str(row.get("date") or ""))


def _combined_course_fingerprint(event_days: Any) -> tuple[Any, ...]:
    """Hashable signature that changes whenever any event day's course changes.

    Folds course id(s), the course-detail ``synced_at``, distance/elevation, and
    route/elevation point counts per day so callers can tell when the combined
    course (and its cached GPX) must be rebuilt.
    """

    parts: list[tuple[Any, ...]] = []
    for row in _combined_course_records(event_days):
        course_ids = row.get("course_ids") or []
        if isinstance(course_ids, str):
            course_ids = [course_ids]
        parts.append(
            (
                str(row.get("date")),
                tuple(str(cid) for cid in course_ids),
                str(row.get("course_detail_synced_at")),
                round(_safe_float(row.get("distance_m")), 1),
                round(_safe_float(row.get("elevation_gain_m")), 1),
                len(row.get("route_points") or []),
                len(row.get("elevation_profile") or []),
            )
        )
    return (COMBINED_COURSE_VERSION, tuple(parts))


def _within_day_profile(
    profile_points: Sequence[Mapping[str, Any]],
    day_distance_m: float,
) -> list[tuple[float, float]]:
    """Return ``(within_day_distance_m, elevation_m)`` starting at distance 0.

    Uses each point's own ``distance_m`` when every point has one; otherwise
    synthesizes an even distance axis across the day's course distance so the
    day still contributes to the cumulative combined profile.
    """

    cleaned: list[tuple[float | None, float]] = []
    for point in profile_points:
        elevation = _maybe_float(point.get("elevation_m"))
        if elevation is None:
            continue
        cleaned.append((_maybe_float(point.get("distance_m")), elevation))
    if len(cleaned) < 2:
        return []
    if all(distance is not None for distance, _ in cleaned):
        base = cleaned[0][0] or 0.0
        return [((distance or 0.0) - base, elevation) for distance, elevation in cleaned]
    count = len(cleaned)
    span = day_distance_m if day_distance_m > 0 else float(count - 1)
    return [(span * i / (count - 1), elevation) for i, (_, elevation) in enumerate(cleaned)]


def _combined_gpx_filename(name: str, start: Any, end: Any) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(name)).strip("-").lower() or "course"
    parts = [slug]
    if start is not None:
        parts.append(str(start))
    if end is not None and end != start:
        parts.append(str(end))
    return "_".join(parts) + "_combined.gpx"


def build_combined_course(event_days: Any) -> CombinedCourse:
    """Merge per-day course geometry into one total course plus a GPX document.

    Pure transform over the course-attached ``event_days`` rows produced by
    :func:`_attach_course_details`. The combined elevation profile concatenates
    each day by cumulative distance (with day-boundary markers); the GPX writes
    one named track per day so devices render the legs without connecting a
    day's finish to the next day's start. Days are colored from a shared palette
    so the map and profile stay visually consistent.
    """

    records = _combined_course_records(event_days)
    titles: list[str] = []
    for record in records:
        title = record.get("title")
        if title and str(title) not in titles:
            titles.append(str(title))
    name = " / ".join(titles[:2]) if titles else "Event"
    dates = [record.get("date") for record in records if record.get("date") is not None]
    start_date = min(dates) if dates else None
    end_date = max(dates) if dates else None

    segments: list[dict[str, Any]] = []
    profile: list[dict[str, Any]] = []
    boundaries: list[dict[str, Any]] = []
    gpx_segments: list[tuple[str, list[dict[str, Any]]]] = []
    profile_days: set[int] = set()
    total_distance = 0.0
    total_elevation = 0.0
    offset = 0.0

    for day_index, record in enumerate(records):
        color = _combined_course_color(day_index)
        label = _combined_day_label(record)
        distance_m = _safe_float(record.get("distance_m"))
        total_distance += distance_m
        total_elevation += _safe_float(record.get("elevation_gain_m"))

        route_points = record.get("route_points") or []
        map_points = [
            {"lat": float(point["lat"]), "lon": float(point["lon"])}
            for point in route_points
            if isinstance(point, Mapping)
            and point.get("lat") is not None
            and point.get("lon") is not None
        ]
        if len(map_points) >= 2:
            segments.append(
                {
                    "label": label,
                    "color": color,
                    "date": record.get("date"),
                    "title": record.get("title"),
                    "day_index": day_index,
                    "points": map_points,
                }
            )
        if route_points:
            gpx_segments.append(
                (
                    label,
                    [
                        {
                            "lat": point.get("lat"),
                            "lon": point.get("lon"),
                            "elevation_m": point.get("elevation_m"),
                        }
                        for point in route_points
                        if isinstance(point, Mapping)
                    ],
                )
            )

        within = _within_day_profile(record.get("elevation_profile") or [], distance_m)
        if within:
            if profile:
                boundaries.append({"distance_m": offset, "label": label})
            for within_distance, elevation in within:
                profile.append(
                    {
                        "distance_m": offset + within_distance,
                        "elevation_m": elevation,
                        "day_index": day_index,
                        "color": color,
                        "label": label,
                    }
                )
            profile_days.add(day_index)
            offset += max(within[-1][0], distance_m)
        else:
            offset += distance_m

    return CombinedCourse(
        day_count=len(records),
        mapped_day_count=len(segments),
        profile_day_count=len(profile_days),
        total_distance_m=total_distance,
        total_elevation_gain_m=total_elevation,
        segments=tuple(segments),
        profile=tuple(profile),
        boundaries=tuple(boundaries),
        gpx_text=build_course_gpx(name, gpx_segments),
        gpx_filename=_combined_gpx_filename(name, start_date, end_date),
        has_route=bool(segments),
        has_profile=len(profile) >= 2,
    )


_UNPAVED_FULL_COURSE_EFFORT_PENALTY = 0.25
_UNPAVED_PCT_KEYS = {
    "unpavedpercentage",
    "unpavedpercent",
    "unpavedpct",
    "percentunpaved",
    "unpavedratio",
    "unpavedfraction",
}
_PAVED_PCT_KEYS = {
    "pavedpercentage",
    "pavedpercent",
    "pavedpct",
    "percentpaved",
    "pavedratio",
    "pavedfraction",
}
_UNPAVED_DISTANCE_KEYS = {
    "unpaveddistance",
    "unpaveddistancem",
    "unpaveddistancemeter",
    "unpaveddistancemeters",
    "unpaveddistanceinmeters",
}
_PAVED_DISTANCE_KEYS = {
    "paveddistance",
    "paveddistancem",
    "paveddistancemeter",
    "paveddistancemeters",
    "paveddistanceinmeters",
}


def _combined_course_surface_metrics(details: list[dict[str, Any]]) -> dict[str, float | None]:
    metrics = [_course_surface_metrics(detail) for detail in details]
    known = [
        item
        for item in metrics
        if item["unpaved_pct"] is not None or item["unpaved_distance_m"] is not None
    ]
    if not known:
        return {
            "unpaved_pct": None,
            "paved_pct": None,
            "unpaved_distance_m": None,
            "paved_distance_m": None,
            "surface_adjustment_factor": None,
        }

    known_distance = sum(item["distance_m"] or 0.0 for item in known)
    unpaved_distance = sum(item["unpaved_distance_m"] or 0.0 for item in known)
    paved_distance = sum(item["paved_distance_m"] or 0.0 for item in known)
    if known_distance > 0 and unpaved_distance > 0:
        unpaved_pct = 100.0 * unpaved_distance / known_distance
    else:
        pcts = [item["unpaved_pct"] for item in known if item["unpaved_pct"] is not None]
        unpaved_pct = sum(pcts) / len(pcts) if pcts else None
    paved_pct = None if unpaved_pct is None else max(0.0, 100.0 - unpaved_pct)
    if known_distance > 0 and paved_distance <= 0:
        paved_distance = max(0.0, known_distance - unpaved_distance)
    return {
        "unpaved_pct": unpaved_pct,
        "paved_pct": paved_pct,
        "unpaved_distance_m": unpaved_distance if unpaved_distance > 0 else None,
        "paved_distance_m": paved_distance if paved_distance > 0 else None,
        "surface_adjustment_factor": _surface_effort_factor(unpaved_pct)
        if unpaved_pct is not None
        else None,
    }


def _course_surface_metrics(detail: dict[str, Any]) -> dict[str, float | None]:
    raw = _json_dict(detail.get("raw_json"))
    candidates: list[Any] = [detail, raw]
    unpaved_pct = _find_numeric_by_key(candidates, _UNPAVED_PCT_KEYS)
    paved_pct = _find_numeric_by_key(candidates, _PAVED_PCT_KEYS)
    unpaved_distance = _find_numeric_by_key(candidates, _UNPAVED_DISTANCE_KEYS)
    paved_distance = _find_numeric_by_key(candidates, _PAVED_DISTANCE_KEYS)
    distance_m = _safe_float(detail.get("distance_m")) or _find_numeric_by_key(
        candidates,
        {"distancemeter", "distancemeters", "distancem", "distanceinmeters"},
    )

    unpaved_pct = _normalize_pct(unpaved_pct)
    paved_pct = _normalize_pct(paved_pct)
    distance_m = _normalize_distance(distance_m)
    unpaved_distance = _normalize_distance(unpaved_distance)
    paved_distance = _normalize_distance(paved_distance)

    if unpaved_pct is None and paved_pct is not None:
        unpaved_pct = max(0.0, 100.0 - paved_pct)
    if paved_pct is None and unpaved_pct is not None:
        paved_pct = max(0.0, 100.0 - unpaved_pct)
    if unpaved_distance is None and unpaved_pct is not None and distance_m is not None:
        unpaved_distance = distance_m * unpaved_pct / 100.0
    if paved_distance is None and paved_pct is not None and distance_m is not None:
        paved_distance = distance_m * paved_pct / 100.0
    if unpaved_pct is None and unpaved_distance is not None and distance_m:
        unpaved_pct = 100.0 * unpaved_distance / distance_m
    if paved_pct is None and paved_distance is not None and distance_m:
        paved_pct = 100.0 * paved_distance / distance_m

    return {
        "distance_m": distance_m,
        "unpaved_pct": unpaved_pct,
        "paved_pct": paved_pct,
        "unpaved_distance_m": unpaved_distance,
        "paved_distance_m": paved_distance,
    }


def _json_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _find_numeric_by_key(values: list[Any], keys: set[str]) -> float | None:
    for value in values:
        found = _find_numeric_by_key_one(value, keys)
        if found is not None:
            return found
    return None


def _find_numeric_by_key_one(value: Any, keys: set[str]) -> float | None:
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = _normalized_key(str(key))
            if normalized in keys:
                found = _maybe_float(child)
                if found is not None:
                    return found
            found = _find_numeric_by_key_one(child, keys)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_numeric_by_key_one(child, keys)
            if found is not None:
                return found
    return None


def _normalized_key(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


def _normalize_pct(value: float | None) -> float | None:
    if value is None or not 0.0 <= value <= 100.0:
        return None
    if 0.0 < value < 1.0:
        return value * 100.0
    return value


def _normalize_distance(value: float | None) -> float | None:
    if value is None or value < 0.0:
        return None
    return value


def _surface_effort_factor(unpaved_pct: float | None) -> float:
    pct = 0.0 if unpaved_pct is None else max(0.0, min(100.0, unpaved_pct))
    return 1.0 + (pct / 100.0) * _UNPAVED_FULL_COURSE_EFFORT_PENALTY


def _json_list(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _safe_float(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _maybe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _actual_progress_rows(
    conn: sqlite3.Connection,
    cfg: Config,
    start_week: date,
    end_week: date,
    sport: str,
) -> dict[date, dict[str, float]]:
    cols = _activity_columns(conn)
    if "start_ts" not in cols:
        return {}
    pick = ["start_ts", "sport"]
    for opt in ("distance", "duration", "moving_time", "training_load", "elevation_gain"):
        if opt in cols:
            pick.append(opt)
    start_utc, _ = local_day_to_utc_window(start_week, cfg)
    _, end_utc = local_day_to_utc_window(end_week + timedelta(days=6), cfg)
    sql = (
        f"SELECT {', '.join(pick)} FROM v_activity "
        "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
    )
    rows = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc))).fetchall()
    out: dict[date, dict[str, float]] = {}
    for row in rows:
        activity_sport = str(row["sport"] or "")
        if not _sport_matches(activity_sport, sport):
            continue
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is None:
            continue
        week = _week_start(day)
        distance_m = (
            0.0 if "distance" not in pick or row["distance"] is None else float(row["distance"])
        )
        duration = _effective_duration_seconds(
            row, pick, sport=str(row["sport"] or ""), distance_m=distance_m
        )
        hours = 0.0 if duration is None else max(0.0, float(duration) / 3600.0)
        load = (
            0.0
            if "training_load" not in pick or row["training_load"] is None
            else float(row["training_load"])
        )
        elevation_m = (
            0.0
            if "elevation_gain" not in pick or row["elevation_gain"] is None
            else float(row["elevation_gain"])
        )
        bucket = out.setdefault(
            week,
            {
                "actual_hours": 0.0,
                "actual_distance_m": 0.0,
                "actual_load": 0.0,
                "actual_elevation_m": 0.0,
                "activity_count": 0.0,
                "long_ride_hours": 0.0,
                "long_ride_distance_m": 0.0,
            },
        )
        bucket["actual_hours"] += hours
        bucket["actual_distance_m"] += distance_m
        bucket["actual_load"] += load
        bucket["actual_elevation_m"] += elevation_m
        bucket["activity_count"] += 1.0
        bucket["long_ride_hours"] = max(bucket["long_ride_hours"], hours)
        bucket["long_ride_distance_m"] = max(bucket["long_ride_distance_m"], distance_m)
    return out


def _planned_progress_rows(
    planned_workouts: list[dict[str, Any]],
    weeks_list: list[date],
    sport: str,
    *,
    weekly_hours_target: float | None,
    weekly_distance_target_m: float | None,
    long_ride_hours_target: float | None,
) -> tuple[dict[date, dict[str, float]], str]:
    out: dict[date, dict[str, float]] = {}
    valid_weeks = set(weeks_list)
    for workout in planned_workouts:
        workout_sport = str(workout.get("sport") or sport)
        if not _sport_matches(workout_sport, sport):
            continue
        week = _planned_workout_week(workout.get("date") or workout.get("workout_date"))
        if week is None or week not in valid_weeks:
            continue
        hours = _planned_duration_hours(workout)
        distance_m = _planned_distance_m(workout)
        bucket = out.setdefault(
            week,
            {
                "planned_hours": 0.0,
                "planned_distance_m": 0.0,
                "planned_load": 0.0,
                "planned_workouts": 0.0,
                "target_long_ride_hours": 0.0,
            },
        )
        bucket["planned_hours"] += hours
        bucket["planned_distance_m"] += distance_m
        bucket["planned_load"] += _planned_load(workout)
        bucket["planned_workouts"] += 1.0
        bucket["target_long_ride_hours"] = max(bucket["target_long_ride_hours"], hours)
    if out:
        return out, "garmin_connect"

    for week in weeks_list:
        out[week] = {
            "planned_hours": float(weekly_hours_target or 0.0),
            "planned_distance_m": float(weekly_distance_target_m or 0.0),
            "planned_load": 0.0,
            "planned_workouts": 0.0,
            "target_long_ride_hours": float(long_ride_hours_target or 0.0),
        }
    return out, "manual_targets"


def _completion_pct(actual: float, planned: float) -> float | None:
    if planned <= 0:
        return None
    return max(0.0, min(200.0, 100.0 * actual / planned))


def _daily_activity_totals(
    conn: sqlite3.Connection,
    cfg: Config,
    start: date,
    end: date,
    sport: str,
) -> dict[date, dict[str, float]]:
    cols = _activity_columns(conn)
    if "start_ts" not in cols:
        return {}
    pick = ["start_ts", "sport"]
    for opt in (
        "distance",
        "duration",
        "moving_time",
        "training_load",
        "elevation_gain",
        "avg_hr",
    ):
        if opt in cols:
            pick.append(opt)
    start_utc, _ = local_day_to_utc_window(start, cfg)
    _, end_utc = local_day_to_utc_window(end, cfg)
    sql = (
        f"SELECT {', '.join(pick)} FROM v_activity "
        "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
    )
    rows = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc))).fetchall()
    out: dict[date, dict[str, float]] = {}
    for row in rows:
        activity_sport = str(row["sport"] or "")
        if not _sport_matches(activity_sport, sport):
            continue
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is None:
            continue
        distance_m = _safe_float(row["distance"]) if "distance" in pick else 0.0
        duration = _effective_duration_seconds(
            row, pick, sport=activity_sport, distance_m=distance_m
        )
        hours = 0.0 if duration is None else max(0.0, duration / 3600.0)
        load = _safe_float(row["training_load"]) if "training_load" in pick else 0.0
        elevation_m = _safe_float(row["elevation_gain"]) if "elevation_gain" in pick else 0.0
        bucket = out.setdefault(
            day,
            {
                "distance_m": 0.0,
                "elevation_gain_m": 0.0,
                "hours": 0.0,
                "training_load": 0.0,
                "activity_count": 0.0,
                "hr_weighted_sum": 0.0,
                "hr_hours": 0.0,
            },
        )
        bucket["distance_m"] += distance_m
        bucket["elevation_gain_m"] += elevation_m
        bucket["hours"] += hours
        bucket["training_load"] += load
        bucket["activity_count"] += 1.0
        if "avg_hr" in pick and row["avg_hr"] is not None and hours > 0:
            bucket["hr_weighted_sum"] += float(row["avg_hr"]) * hours
            bucket["hr_hours"] += hours

    for bucket in out.values():
        bucket["avg_hr"] = (
            bucket["hr_weighted_sum"] / bucket["hr_hours"] if bucket["hr_hours"] > 0 else 0.0
        )
    return out


def _daily_training_load(
    conn: sqlite3.Connection,
    cfg: Config,
    start: date,
    end: date,
) -> dict[date, float]:
    cols = _activity_columns(conn)
    if "start_ts" not in cols or "training_load" not in cols:
        return {}
    start_utc, _ = local_day_to_utc_window(start, cfg)
    _, end_utc = local_day_to_utc_window(end, cfg)
    rows = conn.execute(
        "SELECT start_ts, COALESCE(training_load, 0) AS training_load FROM v_activity "
        "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)",
        (sql_dt(start_utc), sql_dt(end_utc)),
    ).fetchall()
    out: dict[date, float] = {}
    for row in rows:
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is not None:
            out[day] = out.get(day, 0.0) + float(row["training_load"] or 0.0)
    return out


def _block_metrics(
    days: list[date],
    daily: dict[date, dict[str, float]],
    load_by_day: dict[date, dict[str, float]],
) -> dict[str, Any]:
    total_distance = sum(daily[d]["distance_m"] for d in days)
    total_elevation = sum(daily[d]["elevation_gain_m"] for d in days)
    total_hours = sum(daily[d]["hours"] for d in days)
    total_load = sum(daily[d]["training_load"] for d in days)
    max_day_load = max((daily[d]["training_load"] for d in days), default=0.0)
    max_day_distance = max((daily[d]["distance_m"] for d in days), default=0.0)
    max_day_elevation = max((daily[d]["elevation_gain_m"] for d in days), default=0.0)
    hr_hours = sum(daily[d].get("hr_hours", 0.0) for d in days)
    avg_hr = (
        sum(daily[d].get("hr_weighted_sum", 0.0) for d in days) / hr_hours if hr_hours > 0 else None
    )
    readiness_day = days[0] - timedelta(days=1)
    readiness = load_by_day.get(readiness_day) or load_by_day.get(days[0]) or {}
    return {
        "start_date": days[0],
        "end_date": days[-1],
        "days": len(days),
        "total_distance_m": total_distance,
        "total_elevation_m": total_elevation,
        "total_hours": total_hours,
        "total_load": total_load,
        "max_day_load": max_day_load,
        "max_day_distance_m": max_day_distance,
        "max_day_elevation_m": max_day_elevation,
        "avg_hr": avg_hr,
        "ctl_start": readiness.get("ctl"),
        "atl_start": readiness.get("atl"),
        "tsb_start": readiness.get("tsb"),
    }


def _historical_event_blocks(
    daily: dict[date, dict[str, float]],
    load_by_day: dict[date, dict[str, float]],
    target: dict[str, Any],
    thresholds: EventReadinessThresholds,
) -> pd.DataFrame:
    if not daily:
        return pd.DataFrame()
    target_days = max(1, int(target.get("days") or 1))
    min_days = 2 if target_days > 1 else 1
    active_days = sorted(
        d
        for d, values in daily.items()
        if values["distance_m"] >= thresholds.active_day_min_distance_m
        or values["hours"] >= thresholds.active_day_min_hours
    )
    blocks: list[list[date]] = []
    current: list[date] = []
    previous: date | None = None
    for day in active_days:
        if previous is not None and (day - previous).days > thresholds.event_group_gap_days:
            if len(current) >= min_days:
                blocks.append(current)
            current = []
        current.append(day)
        previous = day
    if len(current) >= min_days:
        blocks.append(current)

    target_distance = float(target.get("total_distance_m") or 0.0)
    target_elevation = float(target.get("total_elevation_m") or 0.0)
    rows: list[dict[str, Any]] = []
    for block in blocks:
        metrics = _block_metrics(block, daily, load_by_day)
        dist_delta = (
            abs(metrics["total_distance_m"] - target_distance) / target_distance
            if target_distance > 0
            else 0.0
        )
        elev_delta = (
            abs(metrics["total_elevation_m"] - target_elevation) / target_elevation
            if target_elevation > 0
            else 0.0
        )
        day_delta = abs(metrics["days"] - target_days) / max(1, target_days)
        metrics["similarity_score"] = (
            thresholds.match_distance_weight * dist_delta
            + thresholds.match_elevation_weight * elev_delta
            + thresholds.match_days_weight * day_delta
        )
        rows.append(metrics)
    if not rows:
        return pd.DataFrame()
    return (
        pd.DataFrame(rows)
        .sort_values("similarity_score")
        .head(thresholds.historical_match_limit)
        .reset_index(drop=True)
    )


def _rolling_durability(
    daily: dict[date, dict[str, float]],
    *,
    end: date,
    target_days: int,
    thresholds: EventReadinessThresholds,
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    windows = list(thresholds.durability_windows_days)
    block_lengths = sorted({*thresholds.durability_block_days, max(1, target_days)})
    for window_days in windows:
        start = end - timedelta(days=window_days - 1)
        calendar_days = [start + timedelta(days=i) for i in range(window_days)]
        for block_len in block_lengths:
            if block_len > len(calendar_days):
                continue
            best: dict[str, Any] | None = None
            for idx in range(0, len(calendar_days) - block_len + 1):
                days = calendar_days[idx : idx + block_len]
                distance_m = sum(daily.get(d, {}).get("distance_m", 0.0) for d in days)
                hours = sum(daily.get(d, {}).get("hours", 0.0) for d in days)
                elevation_m = sum(daily.get(d, {}).get("elevation_gain_m", 0.0) for d in days)
                load = sum(daily.get(d, {}).get("training_load", 0.0) for d in days)
                score = distance_m + elevation_m * 10.0 + hours * 5000.0
                if best is None or score > best["score"]:
                    best = {
                        "window_days": window_days,
                        "block_days": block_len,
                        "start_date": days[0],
                        "end_date": days[-1],
                        "distance_m": distance_m,
                        "hours": hours,
                        "elevation_gain_m": elevation_m,
                        "training_load": load,
                        "score": score,
                    }
            if best is not None:
                rows.append(best)
    return pd.DataFrame(rows)


def _expected_effort(
    event_days: pd.DataFrame,
    daily: dict[date, dict[str, float]],
    *,
    today: date,
) -> pd.DataFrame:
    recent = {
        day: values
        for day, values in daily.items()
        if today - timedelta(days=180) <= day < today
        and values.get("distance_m", 0.0) > 0
        and values.get("hours", 0.0) > 0
    }
    total_distance = sum(v["distance_m"] for v in recent.values())
    total_hours = sum(v["hours"] for v in recent.values())
    total_load = sum(v["training_load"] for v in recent.values())
    speed_mps = total_distance / (total_hours * 3600.0) if total_hours > 0 else 5.0
    load_per_hour = total_load / total_hours if total_hours > 0 and total_load > 0 else 45.0

    rows: list[dict[str, Any]] = []
    for _, row in event_days.iterrows():
        distance_m = float(row.get("distance_m") or 0.0)
        unpaved_pct = _maybe_float(row.get("unpaved_pct"))
        surface_factor = _surface_effort_factor(unpaved_pct)
        base_estimated_hours = distance_m / speed_mps / 3600.0 if distance_m > 0 else 0.0
        estimated_hours = base_estimated_hours * surface_factor
        estimated_load = estimated_hours * load_per_hour
        rows.append(
            {
                "date": row["date"],
                "title": row.get("title"),
                "distance_m": distance_m,
                "elevation_gain_m": float(row.get("elevation_gain_m") or 0.0),
                "unpaved_pct": unpaved_pct,
                "surface_adjustment_factor": surface_factor,
                "base_estimated_hours": base_estimated_hours,
                "estimated_hours": estimated_hours,
                "estimated_load": estimated_load,
            }
        )
    return pd.DataFrame(rows)


def _project_load_series(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    today: date,
    event_start: date,
    planned_workouts: list[dict[str, Any]],
) -> TrainingLoadSeries:
    display_start = min(today - timedelta(days=89), event_start)
    warmup_start = display_start - timedelta(days=CTL_ATL_WARMUP_DAYS)
    daily_load = _daily_training_load(conn, cfg, warmup_start, today)
    for workout in planned_workouts:
        day = _row_date(workout, "date") or _row_date(workout, "workout_date")
        if day is None or day <= today or day >= event_start:
            continue
        load = _planned_load(workout)
        if load <= 0:
            load = _planned_duration_hours(workout) * 42.0
        daily_load[day] = daily_load.get(day, 0.0) + load
    full = compute_ctl_atl_tsb(daily_load, start=warmup_start, end=event_start)
    return slice_series_from(full, display_start)


def _load_map(series: TrainingLoadSeries) -> dict[date, dict[str, float]]:
    return {
        d: {"ctl": ctl, "atl": atl, "tsb": tsb}
        for d, ctl, atl, tsb in zip(series.dates, series.ctl, series.atl, series.tsb, strict=False)
    }


def _readiness_flags(
    *,
    readiness: dict[str, Any],
    event_summary: dict[str, Any],
    durability: pd.DataFrame,
    expected_effort: pd.DataFrame,
    thresholds: EventReadinessThresholds,
) -> list[str]:
    flags: list[str] = []
    projected_tsb = readiness.get("projected_tsb")
    if projected_tsb is not None and projected_tsb < thresholds.fatigue_tsb_threshold:
        flags.append(f"Projected start TSB is fatigue-heavy ({projected_tsb:.1f}).")
    elif projected_tsb is not None and projected_tsb > thresholds.very_fresh_tsb_threshold:
        flags.append(f"Projected start TSB is very fresh ({projected_tsb:.1f}); watch detraining.")
    target_days = int(event_summary.get("days") or 1)
    target_distance = float(event_summary.get("total_distance_m") or 0.0)
    matching = pd.DataFrame()
    if not durability.empty and {"window_days", "block_days", "distance_m"}.issubset(
        durability.columns
    ):
        matching = durability[
            (durability["window_days"] == _primary_durability_window(thresholds))
            & (durability["block_days"] == max(1, target_days))
        ]
    if target_distance > 0 and not matching.empty:
        best = float(matching.iloc[0]["distance_m"])
        pct = 100.0 * target_distance / best if best > 0 else None
        if pct is not None and pct > thresholds.durability_warning_pct:
            flags.append(
                f"Event distance is {pct:.0f}% of your best recent {target_days}-day block."
            )
    if not expected_effort.empty:
        first_load = float(expected_effort.iloc[0]["estimated_load"] or 0.0)
        later_max = (
            float(expected_effort.iloc[1:]["estimated_load"].max())
            if len(expected_effort) > 1
            else first_load
        )
        if later_max > 0 and first_load > later_max * thresholds.day1_load_spike_ratio:
            flags.append("Day 1 looks disproportionately hard; pace conservatively.")
    if not flags:
        flags.append("No major readiness gaps found with the current rule set.")
    return flags


def _primary_durability_window(thresholds: EventReadinessThresholds) -> int:
    if 180 in thresholds.durability_windows_days:
        return 180
    return sorted(thresholds.durability_windows_days)[len(thresholds.durability_windows_days) // 2]


def _projection_confidence(  # noqa: PLR0912, PLR0915
    *,
    event_source: str,
    event_days: pd.DataFrame,
    planned_workouts: list[dict[str, Any]],
    today: date,
    event_start: date,
    latest_ctl: float | None,
    projected_ctl: float | None,
    projected_tsb: float | None,
    sleep_avg: float | None,
    stress_avg: float | None,
    readiness_avg: float | None,
    historical_events: pd.DataFrame,
) -> dict[str, Any]:
    score = 0.0
    reasons: list[str] = []

    if event_source == "garmin_connect":
        score += 20.0
        reasons.append("Synced Garmin event block")
    else:
        score += 5.0
        reasons.append("Using manual fallback event inputs")

    course_days = len(event_days) or 1
    route_days = int(event_days.get("has_route_map", pd.Series(dtype=bool)).fillna(False).sum())
    profile_days = int(
        event_days.get("has_elevation_profile", pd.Series(dtype=bool)).fillna(False).sum()
    )
    course_coverage = min(route_days, profile_days) / course_days
    score += 15.0 * course_coverage
    if course_coverage >= 0.75:
        reasons.append("Course route/profile detail is available")
    elif course_coverage > 0:
        reasons.append("Partial course route/profile detail is available")
    else:
        reasons.append("Course geometry is not available yet")

    future_workouts = [
        workout
        for workout in planned_workouts
        if (day := (_row_date(workout, "date") or _row_date(workout, "workout_date"))) is not None
        and today < day < event_start
    ]
    workouts_with_load = [
        workout
        for workout in future_workouts
        if _planned_load(workout) > 0 or _planned_duration_hours(workout) > 0
    ]
    planned_coverage = len(workouts_with_load) / len(future_workouts) if future_workouts else 0.0
    score += 20.0 * planned_coverage
    if future_workouts and planned_coverage >= 0.75:
        reasons.append("Most planned workouts have load or duration")
    elif future_workouts:
        reasons.append("Some planned workouts are missing load/duration")
    else:
        reasons.append("No future planned workouts before the event")

    horizon_days = max(0, (event_start - today).days)
    if horizon_days <= 90:
        score += 15.0
        reasons.append("Projection horizon is short")
    elif horizon_days <= 180:
        score += 10.0
        reasons.append("Projection horizon is moderate")
    else:
        score += 5.0
        reasons.append("Projection horizon is long")

    if latest_ctl is not None and projected_ctl is not None and projected_tsb is not None:
        score += 15.0
        reasons.append("Current and projected fitness values are available")
    else:
        reasons.append("Fitness/projection values are incomplete")

    recovery_signals = sum(value is not None for value in (sleep_avg, stress_avg, readiness_avg))
    score += 10.0 * recovery_signals / 3.0
    if recovery_signals == 3:
        reasons.append("Recent recovery signals are available")
    elif recovery_signals:
        reasons.append("Some recovery signals are available")
    else:
        reasons.append("Recent recovery signals are missing")

    comparator_count = len(historical_events)
    score += 5.0 if comparator_count >= 3 else 2.5 if comparator_count else 0.0
    if comparator_count >= 3:
        reasons.append("Historical comparators are available")
    elif comparator_count:
        reasons.append("Only limited historical comparators are available")
    else:
        reasons.append("No historical comparators matched")

    score = max(0.0, min(100.0, score))
    label = "High" if score >= 75.0 else "Medium" if score >= 45.0 else "Low"
    return {
        "label": label,
        "score": round(score, 1),
        "reasons": reasons,
        "planned_load_coverage_pct": round(planned_coverage * 100.0, 1),
        "course_detail_coverage_pct": round(course_coverage * 100.0, 1),
        "projection_horizon_days": horizon_days,
        "historical_comparator_count": comparator_count,
    }


@st.cache_data(show_spinner=False)
def load_event_readiness(  # noqa: PLR0912, PLR0915 -- shapes all page sections from one cacheable DB read
    mtime: float,
    *,
    sport: str = "cycling",
    weeks: int = 16,
    fallback_event_name: str = "Bike tour",
    fallback_event_date: date | None = None,
    weekly_hours_target: float | None = None,
    weekly_distance_target_m: float | None = None,
    long_ride_hours_target: float | None = None,
    thresholds: EventReadinessThresholds | None = None,
) -> dict[str, Any]:
    """Return event demand, training schedule, comparison, and readiness projections."""

    cfg = get_config()
    thresholds_used = thresholds or event_readiness_thresholds(cfg)
    today = local_today(cfg)
    fallback_day = fallback_event_date or (today + timedelta(days=180))

    future_events = load_calendar_events_from_db(
        config=cfg,
        start_date=today,
        end_date=today + timedelta(days=365),
    )
    blocks = _future_event_blocks(
        future_events,
        today=today,
        sport=sport,
        thresholds=thresholds_used,
    )
    if blocks:
        event_days = _event_day_rows(blocks[0])
        event_source = "garmin_connect"
    else:
        event_days = _fallback_event_days(fallback_event_name, fallback_day)
        event_source = "manual_fallback"
    course_ids = {
        str(course_id)
        for course_ids_for_day in event_days.get("course_ids", [])
        for course_id in (course_ids_for_day if isinstance(course_ids_for_day, list) else [])
    }
    event_days = _attach_course_details(
        event_days,
        load_course_details_from_db(config=cfg, course_ids=course_ids),
    )
    event_summary = _event_summary(event_days, source=event_source)
    combined_course = build_combined_course(event_days)
    event_start = event_summary.get("start_date") or fallback_day

    start_week = _week_start(today) - timedelta(weeks=max(1, weeks) - 1)
    event_week = _week_start(max(event_start, today))
    weeks_list = _week_list(start_week, event_week)
    planned_workouts, plan_cache, plan_storage = _planned_workouts_for_window(
        cfg,
        start=start_week,
        end=max(event_start, today),
    )

    planned_schedule = pd.DataFrame(planned_workouts)
    if not planned_schedule.empty:
        sort_col = "date" if "date" in planned_schedule.columns else "workout_date"
        planned_schedule = planned_schedule.sort_values(sort_col).reset_index(drop=True)

    if not _db_path(cfg).exists():
        empty = pd.DataFrame()
        confidence = _projection_confidence(
            event_source=event_source,
            event_days=event_days,
            planned_workouts=planned_workouts,
            today=today,
            event_start=event_start,
            latest_ctl=None,
            projected_ctl=None,
            projected_tsb=None,
            sleep_avg=None,
            stress_avg=None,
            readiness_avg=None,
            historical_events=empty,
        )
        return {
            "event_source": event_source,
            "event_summary": event_summary,
            "event_days": event_days,
            "combined_course": combined_course,
            "plan_cache": plan_cache,
            "plan_source": "missing_db",
            "plan_storage": plan_storage,
            "planned_schedule": planned_schedule,
            "weekly": pd.DataFrame(columns=["week"]),
            "projection": empty,
            "expected_effort": empty,
            "historical_events": empty,
            "durability": empty,
            "thresholds": asdict(thresholds_used),
            "confidence": confidence,
            "readiness": {
                "status": "data limited",
                "flags": ["No Garmin warehouse found."],
                "confidence": confidence,
            },
        }

    with db_mod.read_only_connection(cfg) as conn:
        actual_by_week = _actual_progress_rows(conn, cfg, start_week, event_week, sport)
        planned_by_week, plan_source = _planned_progress_rows(
            planned_workouts,
            weeks_list,
            sport,
            weekly_hours_target=weekly_hours_target,
            weekly_distance_target_m=weekly_distance_target_m,
            long_ride_hours_target=long_ride_hours_target,
        )
        actual_series = training_load_series(conn, start=today - timedelta(days=89), end=today)
        projection_series = _project_load_series(
            conn,
            cfg,
            today=today,
            event_start=event_start,
            planned_workouts=planned_workouts,
        )
        historical_start = today - timedelta(days=365 * 3)
        daily = _daily_activity_totals(
            conn, cfg, historical_start, today - timedelta(days=1), sport
        )
        load_series = training_load_series(
            conn,
            start=historical_start - timedelta(days=1),
            end=today,
        )
        load_map = _load_map(load_series)
        historical_events = _historical_event_blocks(
            daily,
            load_map,
            event_summary,
            thresholds_used,
        )
        durability = _rolling_durability(
            daily,
            end=today - timedelta(days=1),
            target_days=int(event_summary.get("days") or 1),
            thresholds=thresholds_used,
        )
        expected_effort = _expected_effort(event_days, daily, today=today)
        sleep = _load_sleep_recovery_history(conn, today - timedelta(days=6), today)
        stress = _bulk_daily_avg(
            conn, "v_intraday_stress", "value", today - timedelta(days=6), today
        )
        body_batt = _bulk_daily_min(
            conn,
            "v_intraday_body_battery",
            "level",
            today - timedelta(days=6),
            today,
        )
        readiness_table = _load_training_readiness_history(conn, today - timedelta(days=6), today)

    rows: list[dict[str, Any]] = []
    for week in weeks_list:
        planned = planned_by_week.get(week, {})
        actual = actual_by_week.get(week, {})
        rows.append(
            {
                "week": week,
                "planned_hours": float(planned.get("planned_hours", 0.0)),
                "actual_hours": float(actual.get("actual_hours", 0.0)),
                "planned_distance_m": float(planned.get("planned_distance_m", 0.0)),
                "actual_distance_m": float(actual.get("actual_distance_m", 0.0)),
                "planned_load": float(planned.get("planned_load", 0.0)),
                "actual_load": float(actual.get("actual_load", 0.0)),
                "planned_workouts": float(planned.get("planned_workouts", 0.0)),
                "activity_count": float(actual.get("activity_count", 0.0)),
                "long_ride_hours": float(actual.get("long_ride_hours", 0.0)),
                "long_ride_distance_m": float(actual.get("long_ride_distance_m", 0.0)),
                "target_long_ride_hours": float(planned.get("target_long_ride_hours", 0.0)),
                "actual_elevation_m": float(actual.get("actual_elevation_m", 0.0)),
                "hours_completion_pct": _completion_pct(
                    float(actual.get("actual_hours", 0.0)),
                    float(planned.get("planned_hours", 0.0)),
                ),
            }
        )
    weekly = pd.DataFrame(rows)

    projection = pd.DataFrame(
        {
            "date": list(projection_series.dates),
            "ctl": list(projection_series.ctl),
            "atl": list(projection_series.atl),
            "tsb": list(projection_series.tsb),
            "projected": [d > today for d in projection_series.dates],
        }
    )

    latest_ctl = actual_series.ctl[-1] if actual_series.ctl else None
    latest_atl = actual_series.atl[-1] if actual_series.atl else None
    latest_tsb = actual_series.tsb[-1] if actual_series.tsb else None
    projected_ctl = projection_series.ctl[-1] if projection_series.ctl else None
    projected_atl = projection_series.atl[-1] if projection_series.atl else None
    projected_tsb = projection_series.tsb[-1] if projection_series.tsb else None
    sleep_avg = _avg_values([v.get("sleep_score") for v in sleep.values()])
    stress_avg = _avg_values(list(stress.values()))
    body_batt_min = min(body_batt.values()) if body_batt else None
    readiness_avg = _avg_values(list(readiness_table.values()))
    readiness: dict[str, Any] = {
        "ctl": latest_ctl,
        "atl": latest_atl,
        "tsb": latest_tsb,
        "projected_ctl": projected_ctl,
        "projected_atl": projected_atl,
        "projected_tsb": projected_tsb,
        "sleep_score_7d": sleep_avg,
        "stress_7d": stress_avg,
        "body_battery_low_7d": body_batt_min,
        "training_readiness_7d": readiness_avg,
    }
    flags = _readiness_flags(
        readiness=readiness,
        event_summary=event_summary,
        durability=durability,
        expected_effort=expected_effort,
        thresholds=thresholds_used,
    )
    if sleep_avg is not None and sleep_avg < thresholds_used.low_sleep_score:
        flags.append(f"Recent sleep score is low ({sleep_avg:.0f}).")
    if stress_avg is not None and stress_avg > thresholds_used.high_stress:
        flags.append(f"Recent stress is elevated ({stress_avg:.0f}).")
    if body_batt_min is not None and body_batt_min < thresholds_used.low_body_battery:
        flags.append(f"Body battery has been dropping low ({body_batt_min:.0f}).")
    readiness["flags"] = flags
    if projected_tsb is None or projected_ctl is None or latest_ctl is None:
        status = "data limited"
    elif projected_tsb < thresholds_used.fatigue_tsb_threshold:
        status = "fatigue risk"
    elif projected_tsb > thresholds_used.fresh_status_tsb_threshold:
        status = "underloaded / very fresh"
    elif projected_ctl >= latest_ctl + thresholds_used.building_ctl_delta:
        status = "building"
    elif (
        event_start <= today + timedelta(days=21) and projected_tsb >= thresholds_used.taper_tsb_min
    ):
        status = "ready / tapering"
    else:
        status = "maintaining"
    readiness["status"] = status
    confidence = _projection_confidence(
        event_source=event_source,
        event_days=event_days,
        planned_workouts=planned_workouts,
        today=today,
        event_start=event_start,
        latest_ctl=latest_ctl,
        projected_ctl=projected_ctl,
        projected_tsb=projected_tsb,
        sleep_avg=sleep_avg,
        stress_avg=stress_avg,
        readiness_avg=readiness_avg,
        historical_events=historical_events,
    )
    readiness["confidence"] = confidence

    return {
        "event_source": event_source,
        "event_summary": event_summary,
        "event_days": event_days,
        "combined_course": combined_course,
        "plan_cache": plan_cache,
        "plan_source": plan_source,
        "plan_storage": plan_storage,
        "planned_schedule": planned_schedule,
        "weekly": weekly,
        "projection": projection,
        "expected_effort": expected_effort,
        "historical_events": historical_events,
        "durability": durability,
        "thresholds": asdict(thresholds_used),
        "confidence": confidence,
        "readiness": readiness,
    }


def build_event_readiness_exports(
    result: dict[str, Any],
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Return local-first Event Readiness export artifacts."""

    config = cfg or get_config()
    frames = {
        "event_days": result.get("event_days"),
        "planned_schedule": result.get("planned_schedule"),
        "historical_events": result.get("historical_events"),
        "weekly_progress": result.get("weekly"),
        "expected_effort": result.get("expected_effort"),
    }
    csv_tables = {
        name: _export_frame(frame).to_csv(index=False)
        for name, frame in frames.items()
        if isinstance(frame, pd.DataFrame) and not frame.empty
    }
    snapshot = {
        "event_source": result.get("event_source"),
        "plan_source": result.get("plan_source"),
        "event_summary": _json_ready(result.get("event_summary")),
        "readiness": _json_ready(result.get("readiness")),
        "confidence": _json_ready(result.get("confidence")),
        "thresholds": _json_ready(result.get("thresholds")),
        "tables": {
            name: _export_frame(frame).to_dict("records")
            for name, frame in frames.items()
            if isinstance(frame, pd.DataFrame) and not frame.empty
        },
    }
    return {
        "markdown": _event_readiness_markdown(result, config),
        "json": json.dumps(snapshot, indent=2, sort_keys=True, default=_json_default),
        "csv": csv_tables,
    }


def _export_frame(frame: pd.DataFrame) -> pd.DataFrame:
    keep = [col for col in frame.columns if not _is_private_export_key(col)]
    return frame[keep].copy()


def _is_private_export_key(key: Any) -> bool:
    text = str(key).lower()
    return (
        text in {"id", "route_points", "elevation_profile", "synced_at"}
        or "raw" in text
        or text.endswith("_id")
        or text.endswith("_ids")
        or text.endswith("_uid")
        or text.endswith("_url")
        or "url" in text
        or text == "course_detail_synced_at"
    )


def _event_readiness_markdown(result: dict[str, Any], cfg: Config) -> str:
    summary = result.get("event_summary") or {}
    readiness = result.get("readiness") or {}
    confidence = result.get("confidence") or readiness.get("confidence") or {}
    lines = [
        "# Event Readiness",
        "",
        f"Event: {summary.get('name') or 'Event'}",
        f"Dates: {summary.get('start_date') or '-'} to {summary.get('end_date') or '-'}",
        f"Days: {summary.get('days') or 0}",
        f"Total distance: {format_distance(float(summary.get('total_distance_m') or 0.0), cfg)}",
        f"Total elevation: {format_elevation(float(summary.get('total_elevation_m') or 0.0), cfg)}",
        "",
        "## Readiness",
        "",
        f"Status: {readiness.get('status', 'data limited')}",
        f"CTL now: {_fmt_export_number(readiness.get('ctl'))}",
        f"Projected CTL: {_fmt_export_number(readiness.get('projected_ctl'))}",
        f"Projected TSB: {_fmt_export_number(readiness.get('projected_tsb'))}",
        f"Projection confidence: {confidence.get('label', 'Unknown')} "
        f"({_fmt_export_number(confidence.get('score'), places=0)}/100)",
        "",
        "## Action flags",
        "",
    ]
    flags = readiness.get("flags") or ["No readiness flags available."]
    lines.extend(f"- {flag}" for flag in flags)
    if confidence.get("reasons"):
        lines.extend(["", "## Confidence reasons", ""])
        lines.extend(f"- {reason}" for reason in confidence["reasons"])
    return "\n".join(lines) + "\n"


def _fmt_export_number(value: Any, *, places: int = 1) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.{places}f}"
    except (TypeError, ValueError):
        return str(value)


def _json_ready(value: Any) -> Any:
    if isinstance(value, pd.DataFrame):
        return _export_frame(value).to_dict("records")
    if isinstance(value, dict):
        return {str(k): _json_ready(v) for k, v in value.items() if not _is_private_export_key(k)}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    if isinstance(value, tuple):
        return [_json_ready(item) for item in value]
    return value


def _json_default(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


@st.cache_data(show_spinner=False)
def load_tour_training_progress(
    mtime: float,
    *,
    event_date: date,
    sport: str = "cycling",
    weeks: int = 16,
    weekly_hours_target: float | None = None,
    weekly_distance_target_m: float | None = None,
    long_ride_hours_target: float | None = None,
) -> dict[str, Any]:
    """Return plan-vs-actual progress and readiness context for the tour tab."""

    cfg = get_config()
    today = local_today(cfg)
    end_day = max(event_date, today)
    event_week = _week_start(end_day)
    start_week = _week_start(today) - timedelta(weeks=max(1, weeks) - 1)
    weeks_list = _week_list(start_week, event_week)
    plan_cache = load_cached_plan_calendar(config=cfg)
    planned_workouts = [
        item for item in plan_cache.get("planned_workouts", []) if isinstance(item, dict)
    ]

    if not _db_path(cfg).exists():
        empty = pd.DataFrame(columns=["week"])
        return {
            "plan_cache": plan_cache,
            "plan_source": "missing_db",
            "weekly": empty,
            "readiness": {"status": "data limited", "flags": ["No Garmin warehouse found."]},
        }

    with db_mod.read_only_connection(cfg) as conn:
        actual_by_week = _actual_progress_rows(conn, cfg, start_week, event_week, sport)
        planned_by_week, plan_source = _planned_progress_rows(
            planned_workouts,
            weeks_list,
            sport,
            weekly_hours_target=weekly_hours_target,
            weekly_distance_target_m=weekly_distance_target_m,
            long_ride_hours_target=long_ride_hours_target,
        )
        tls = training_load_series(conn, start=today - timedelta(days=89), end=today)
        sleep = _load_sleep_recovery_history(conn, today - timedelta(days=6), today)
        stress = _bulk_daily_avg(
            conn, "v_intraday_stress", "value", today - timedelta(days=6), today
        )
        body_batt = _bulk_daily_min(
            conn, "v_intraday_body_battery", "level", today - timedelta(days=6), today
        )
        readiness_table = _load_training_readiness_history(conn, today - timedelta(days=6), today)

    rows: list[dict[str, Any]] = []
    for week in weeks_list:
        planned = planned_by_week.get(week, {})
        actual = actual_by_week.get(week, {})
        rows.append(
            {
                "week": week,
                "planned_hours": float(planned.get("planned_hours", 0.0)),
                "actual_hours": float(actual.get("actual_hours", 0.0)),
                "planned_distance_m": float(planned.get("planned_distance_m", 0.0)),
                "actual_distance_m": float(actual.get("actual_distance_m", 0.0)),
                "planned_load": float(planned.get("planned_load", 0.0)),
                "actual_load": float(actual.get("actual_load", 0.0)),
                "planned_workouts": float(planned.get("planned_workouts", 0.0)),
                "activity_count": float(actual.get("activity_count", 0.0)),
                "long_ride_hours": float(actual.get("long_ride_hours", 0.0)),
                "long_ride_distance_m": float(actual.get("long_ride_distance_m", 0.0)),
                "target_long_ride_hours": float(planned.get("target_long_ride_hours", 0.0)),
                "actual_elevation_m": float(actual.get("actual_elevation_m", 0.0)),
                "hours_completion_pct": _completion_pct(
                    float(actual.get("actual_hours", 0.0)),
                    float(planned.get("planned_hours", 0.0)),
                ),
            }
        )
    weekly = pd.DataFrame(rows)
    latest_ctl = tls.ctl[-1] if tls.ctl else None
    latest_atl = tls.atl[-1] if tls.atl else None
    latest_tsb = tls.tsb[-1] if tls.tsb else None
    sleep_avg = _avg_values([v.get("sleep_score") for v in sleep.values()])
    stress_avg = _avg_values(list(stress.values()))
    body_batt_min = min(body_batt.values()) if body_batt else None
    readiness_avg = _avg_values(list(readiness_table.values()))
    flags: list[str] = []
    if latest_tsb is not None and latest_tsb < -25:
        flags.append(f"TSB is deeply negative ({latest_tsb:.1f}); watch fatigue.")
    if sleep_avg is not None and sleep_avg < 65:
        flags.append(f"Recent sleep score is low ({sleep_avg:.0f}).")
    if stress_avg is not None and stress_avg > 55:
        flags.append(f"Recent stress is elevated ({stress_avg:.0f}).")
    if body_batt_min is not None and body_batt_min < 25:
        flags.append(f"Body battery has been dropping low ({body_batt_min:.0f}).")
    if not flags:
        flags.append("No major readiness flags in the current rule set.")
    status = (
        "recovery needed"
        if latest_tsb is not None and latest_tsb < -25
        else "building"
        if latest_ctl is not None and latest_atl is not None and latest_atl >= latest_ctl
        else "ready / productive"
        if latest_ctl is not None
        else "data limited"
    )
    return {
        "plan_cache": plan_cache,
        "plan_source": plan_source,
        "weekly": weekly,
        "readiness": {
            "status": status,
            "ctl": latest_ctl,
            "atl": latest_atl,
            "tsb": latest_tsb,
            "sleep_score_7d": sleep_avg,
            "stress_7d": stress_avg,
            "body_battery_low_7d": body_batt_min,
            "training_readiness_7d": readiness_avg,
            "flags": flags,
        },
    }


def _load_zone_recovery_activities(
    conn: sqlite3.Connection,
) -> tuple[list[sqlite3.Row], list[str]]:
    if not _has_table(conn, "v_activity"):
        return [], []
    cols = _activity_columns(conn)
    select_cols = [
        "activity_id",
        "sport",
        "sub_sport",
        "start_ts",
        "duration",
        "moving_time",
        "training_load",
        "user_id",
        "timezone_offset_hours",
        "hr_time_in_zone_1",
        "hr_time_in_zone_2",
        "hr_time_in_zone_3",
        "hr_time_in_zone_4",
        "hr_time_in_zone_5",
    ]
    pick = [c for c in select_cols if c in cols]
    rows = conn.execute(
        f"SELECT {', '.join(pick)} FROM v_activity ORDER BY start_ts ASC"
    ).fetchall()
    return rows, pick


@st.cache_data(show_spinner=False)
def load_weekly_zone_recovery(
    mtime: float,
    *,
    weeks: int = 12,
    sports: tuple[str, ...] | None = None,
    end_date: date | None = None,
) -> pd.DataFrame:
    """Return weekly HR-zone minutes with recovery metrics for overlay charts."""
    cfg = get_config()
    if not _db_path(cfg).exists():
        return _empty_zone_recovery_frame()

    first_week, last_day, weeks_list = _zone_recovery_window(weeks, end_date, cfg)
    rows_by_week = _init_zone_recovery_buckets(weeks_list)
    sport_filter = {s.lower() for s in sports} if sports is not None else None

    with db_mod.read_only_connection(cfg) as conn:
        activities, pick = _load_zone_recovery_activities(conn)
        if not activities:
            return _empty_zone_recovery_frame()
        _accumulate_zone_activities(conn, cfg, activities, pick, rows_by_week, sport_filter)
        recovery = _load_zone_recovery_inputs(conn, first_week, last_day)

    return _shape_zone_recovery_frame(rows_by_week, weeks_list, recovery)


@st.cache_data(show_spinner=False)
def load_zone_recovery_activity_days(
    mtime: float,
    *,
    weeks: int = 12,
    sports: tuple[str, ...] | None = None,
    end_date: date | None = None,
) -> pd.DataFrame:
    """Return one marker row per local day with activities in the selected window."""
    cfg = get_config()
    if not _db_path(cfg).exists():
        return _empty_activity_day_frame()

    _, _, weeks_list = _zone_recovery_window(weeks, end_date, cfg)
    sport_filter = {s.lower() for s in sports} if sports is not None else None
    with db_mod.read_only_connection(cfg) as conn:
        activities, pick = _load_zone_recovery_activities(conn)
    if not activities:
        return _empty_activity_day_frame()
    return _activity_day_rows(cfg, activities, pick, weeks_list, sport_filter)


# ---------------------------------------------------------------------------
# HR distribution + acclimation (Training Zones and Recovery page)
# ---------------------------------------------------------------------------

# SQLite's default host-parameter ceiling is 999; stay well under it.
_HR_ID_CHUNK = 400

_HR_DISTRIBUTION_COLUMNS = ["bpm", "minutes", "pct"]

_ACCLIMATION_COLUMNS = [
    "day",
    "heat_pct",
    "altitude_acclimation_m",
    "current_altitude_m",
    "heat_trend",
]


def _empty_hr_distribution_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=_HR_DISTRIBUTION_COLUMNS)


def _hr_window_activities(
    conn: sqlite3.Connection,
    start_day: date,
    end_day: date,
    sport_filter: set[str] | None,
    cfg: Config | None,
) -> dict[int, float]:
    """Return ``{activity_id: seconds}`` for activities inside the local window."""
    cols = _activity_columns(conn)
    if "activity_id" not in cols or "start_ts" not in cols:
        return {}
    dur_col = "moving_time" if "moving_time" in cols else "duration"
    sport_col = "sport" if "sport" in cols else "NULL"
    start_utc, _ = local_day_to_utc_window(start_day, cfg)
    _, end_utc = local_day_to_utc_window(end_day, cfg)
    rows = conn.execute(
        f"SELECT activity_id, {sport_col} AS sport, {dur_col} AS dur FROM v_activity "
        "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)",
        (sql_dt(start_utc), sql_dt(end_utc)),
    ).fetchall()
    out: dict[int, float] = {}
    for row in rows:
        if row["activity_id"] is None:
            continue
        if sport_filter is not None:
            sport = str(row["sport"] or "").lower()
            if sport not in sport_filter:
                continue
        out[int(row["activity_id"])] = float(row["dur"] or 0.0)
    return out


def _hr_sample_counts(
    conn: sqlite3.Connection,
    activity_ids: Sequence[int],
) -> tuple[dict[int, int], dict[int, int]]:
    """Return ``({bpm: samples}, {activity_id: samples})`` for the activities."""
    by_bpm: dict[int, int] = {}
    by_activity: dict[int, int] = {}
    if not activity_ids:
        return by_bpm, by_activity

    raw_cols = _table_columns(conn, "activity_ts_metric")
    if {"name", "value"} <= raw_cols:
        # EAV (real warehouse): hit the base table so the activity_id index is used.
        template = (
            "SELECT activity_id, CAST(value AS INTEGER) AS bpm, COUNT(*) AS n "
            "FROM activity_ts_metric WHERE name = 'heart_rate' AND value IS NOT NULL "
            "AND activity_id IN ({ph}) GROUP BY activity_id, bpm"
        )
    elif _has_table(conn, "v_activity_ts_metric"):
        template = (
            "SELECT activity_id, CAST(heart_rate AS INTEGER) AS bpm, COUNT(*) AS n "
            "FROM v_activity_ts_metric WHERE heart_rate IS NOT NULL "
            "AND activity_id IN ({ph}) GROUP BY activity_id, bpm"
        )
    else:
        return by_bpm, by_activity

    ids = list(activity_ids)
    for offset in range(0, len(ids), _HR_ID_CHUNK):
        chunk = ids[offset : offset + _HR_ID_CHUNK]
        sql = template.format(ph=",".join("?" * len(chunk)))
        for activity_id, bpm, n in conn.execute(sql, tuple(chunk)):
            if bpm is None or activity_id is None:
                continue
            count = int(n)
            by_bpm[int(bpm)] = by_bpm.get(int(bpm), 0) + count
            by_activity[int(activity_id)] = by_activity.get(int(activity_id), 0) + count
    return by_bpm, by_activity


@st.cache_data(show_spinner=False)
def load_hr_distribution(
    mtime: float,
    *,
    weeks: int = 12,
    sports: tuple[str, ...] | None = None,
    end_date: date | None = None,
    min_bpm: int = 60,
) -> pd.DataFrame:
    """Return how much time was spent at each heart rate during activities.

    Unlike the weekly zone-mix chart (which reshapes Garmin's pre-computed
    ``hr_time_in_zone_N`` seconds), this reads the raw per-second activity
    stream, so it is independent of whatever zone boundaries were configured
    on the device. That makes it the right view for spotting HR drift when
    the configured zones are stale or missing.

    Sample counts are converted to minutes using the window's observed
    samples-per-second ratio (Garmin records ~1 Hz), so the total matches
    recorded activity time even if a device sub-samples.

    Returns a DataFrame with ``bpm``, ``minutes`` and ``pct`` columns,
    sorted by ``bpm``. Empty when no HR stream is available.
    """
    cfg = get_config()
    if not _db_path(cfg).exists():
        return _empty_hr_distribution_frame()

    start_day, end_day, _ = _zone_recovery_window(weeks, end_date, cfg)
    sport_filter = {s.lower() for s in sports} if sports is not None else None
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "v_activity"):
            return _empty_hr_distribution_frame()
        durations = _hr_window_activities(conn, start_day, end_day, sport_filter, cfg)
        by_bpm, by_activity = _hr_sample_counts(conn, list(durations))

    total_samples = sum(by_activity.values())
    if not by_bpm or total_samples <= 0:
        return _empty_hr_distribution_frame()

    # Scale samples -> seconds using only the activities that actually
    # contributed a HR stream, then clamp to guard against odd recordings.
    covered_seconds = sum(durations.get(aid, 0.0) for aid in by_activity)
    seconds_per_sample = covered_seconds / total_samples if covered_seconds > 0 else 1.0
    seconds_per_sample = min(10.0, max(0.5, seconds_per_sample))

    total_minutes = total_samples * seconds_per_sample / 60.0
    rows = [
        {
            "bpm": bpm,
            "minutes": samples * seconds_per_sample / 60.0,
            "pct": 100.0 * samples / total_samples,
        }
        for bpm, samples in sorted(by_bpm.items())
        if bpm >= min_bpm
    ]
    if not rows or total_minutes <= 0:
        return _empty_hr_distribution_frame()
    return pd.DataFrame(rows, columns=_HR_DISTRIBUTION_COLUMNS)


@dataclass(frozen=True, slots=True)
class HRDriftModel:
    """Per-ride HR measured against a speed/terrain/duration baseline.

    ``rides`` has one row per activity with ``day``, ``activity_id``,
    ``sport``, ``avg_hr``, ``predicted_hr``, ``residual``, ``minutes`` and a
    time-smoothed ``rolling`` residual.
    """

    rides: pd.DataFrame
    baseline_end: date | None
    baseline_rides: int
    baseline_rms: float | None
    used_full_window: bool


_HR_DRIFT_COLUMNS = [
    "day",
    "activity_id",
    "sport",
    "avg_hr",
    "predicted_hr",
    "residual",
    "minutes",
    "rolling",
]

# The model needs more rides than free parameters before it means anything.
_HR_DRIFT_MIN_RIDES = 8
_HR_DRIFT_ROLLING_DAYS = 10


def _empty_hr_drift() -> HRDriftModel:
    return HRDriftModel(
        rides=pd.DataFrame(columns=_HR_DRIFT_COLUMNS),
        baseline_end=None,
        baseline_rides=0,
        baseline_rms=None,
        used_full_window=True,
    )


def _hr_drift_rows(
    conn: sqlite3.Connection,
    start_day: date,
    end_day: date,
    sport_filter: set[str] | None,
    cfg: Config | None,
    min_seconds: float,
) -> list[dict[str, Any]]:
    """Collect modelable rides: those with HR, distance and a duration."""
    cols = _activity_columns(conn)
    required = {"activity_id", "start_ts", "avg_hr", "distance"}
    if not required <= cols:
        return []
    start_utc, _ = local_day_to_utc_window(start_day, cfg)
    _, end_utc = local_day_to_utc_window(end_day, cfg)
    rows = conn.execute(
        "SELECT activity_id, sport, start_ts, avg_hr, distance, duration, moving_time, "
        "elevation_gain FROM v_activity "
        "WHERE avg_hr IS NOT NULL AND distance IS NOT NULL AND distance > 0 "
        "AND datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)",
        (sql_dt(start_utc), sql_dt(end_utc)),
    ).fetchall()

    out: list[dict[str, Any]] = []
    for row in rows:
        sport = str(row["sport"] or "").lower()
        if sport_filter is not None and sport not in sport_filter:
            continue
        seconds = float(row["moving_time"] or row["duration"] or 0.0)
        distance = float(row["distance"] or 0.0)
        if seconds < min_seconds or distance <= 0:
            continue
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is None:
            continue
        out.append(
            {
                "day": day,
                "activity_id": int(row["activity_id"]),
                "sport": row["sport"],
                "avg_hr": float(row["avg_hr"]),
                "minutes": seconds / 60.0,
                "speed_mps": distance / seconds,
                "climb_m_per_km": 1000.0 * float(row["elevation_gain"] or 0.0) / distance,
            }
        )
    out.sort(key=lambda r: (r["day"], r["activity_id"]))
    return out


@st.cache_data(show_spinner=False)
def load_hr_drift(
    mtime: float,
    *,
    weeks: int = 12,
    sports: tuple[str, ...] | None = None,
    end_date: date | None = None,
    baseline_frac: float = 0.5,
    min_minutes: float = 25.0,
) -> HRDriftModel:
    """Model each ride's average HR from its speed, climbing and duration.

    Without a power meter there is no direct measure of work done, so this
    fits ``avg_hr ~ speed + climb_per_km + duration`` on the earlier part of
    the window and reports how far every ride sits above or below that
    expectation. A rising residual means the same mechanical effort is
    costing more heartbeats -- the signature of heat de-acclimatization,
    accumulated fatigue, illness or dehydration.

    ``baseline_frac`` is the share of the window (by date) used to fit the
    model. A separate model is fitted per sport, because walking and cycling
    have unrelated HR-for-speed curves; sports with too few rides in the
    baseline period are fitted across the whole window instead, and sports
    below the minimum ride count are dropped entirely.
    """
    cfg = get_config()
    if not _db_path(cfg).exists():
        return _empty_hr_drift()

    start_day, end_day, _ = _zone_recovery_window(weeks, end_date, cfg)
    sport_filter = {s.lower() for s in sports} if sports is not None else None
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "v_activity"):
            return _empty_hr_drift()
        rows = _hr_drift_rows(
            conn, start_day, end_day, sport_filter, cfg, max(0.0, min_minutes) * 60.0
        )

    if len(rows) < _HR_DRIFT_MIN_RIDES:
        return _empty_hr_drift()

    import numpy as np

    span_days = max(1, (rows[-1]["day"] - rows[0]["day"]).days)
    cutoff = rows[0]["day"] + timedelta(days=int(span_days * min(max(baseline_frac, 0.1), 1.0)))

    def design(items: list[dict[str, Any]]) -> Any:
        return np.array(
            [[1.0, r["speed_mps"], r["climb_m_per_km"], r["minutes"]] for r in items],
            dtype=float,
        )

    # Fit one model per sport: walking and cycling have completely different
    # HR-for-speed relationships, so pooling them would hide real drift behind
    # the between-sport variance.
    by_sport: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_sport.setdefault(str(row["sport"] or "unknown"), []).append(row)

    modelled: list[dict[str, Any]] = []
    baseline_residuals: list[float] = []
    baseline_rides = 0
    used_full_window = False

    for items in by_sport.values():
        if len(items) < _HR_DRIFT_MIN_RIDES:
            continue
        baseline = [r for r in items if r["day"] <= cutoff]
        if len(baseline) < _HR_DRIFT_MIN_RIDES:
            baseline = items
            used_full_window = True
        observed = np.array([r["avg_hr"] for r in baseline], dtype=float)
        coeffs, *_ = np.linalg.lstsq(design(baseline), observed, rcond=None)
        for row, pred in zip(items, design(items) @ coeffs, strict=True):
            row["predicted_hr"] = float(pred)
            row["residual"] = row["avg_hr"] - float(pred)
        baseline_residuals.extend(observed - design(baseline) @ coeffs)
        baseline_rides += len(baseline)
        modelled.extend(items)

    if not modelled:
        return _empty_hr_drift()

    modelled.sort(key=lambda r: (r["day"], r["activity_id"]))
    baseline_rms = (
        float(np.sqrt(float(np.mean(np.square(baseline_residuals)))))
        if baseline_residuals
        else None
    )

    # Time-based (not ride-based) smoothing so clusters of rides in one week
    # do not pull the trend line harder than a sparse week.
    for row in modelled:
        window = [
            other["residual"]
            for other in modelled
            if 0 <= (row["day"] - other["day"]).days <= _HR_DRIFT_ROLLING_DAYS
        ]
        row["rolling"] = sum(window) / len(window)

    frame = pd.DataFrame(modelled)[_HR_DRIFT_COLUMNS]
    return HRDriftModel(
        rides=frame,
        baseline_end=cutoff,
        baseline_rides=baseline_rides,
        baseline_rms=baseline_rms,
        used_full_window=used_full_window,
    )


def _observed_resting_hr(conn: sqlite3.Connection, on_date: date, *, days: int = 90) -> int | None:
    """Return the typical resting HR: the median of recent daily minima.

    A median rather than the outright minimum, so one artefactual low reading
    does not shift every zone boundary.
    """
    if not _has_table(conn, "v_intraday_heart_rate"):
        return None
    start_utc, _ = local_day_to_utc_window(on_date - timedelta(days=days))
    _, end_utc = local_day_to_utc_window(on_date)
    rows = conn.execute(
        "SELECT MIN(value) AS lo FROM v_intraday_heart_rate "
        "WHERE value IS NOT NULL AND value > 0 "
        "AND datetime(ts) >= datetime(?) AND datetime(ts) < datetime(?) "
        "GROUP BY date(ts)",
        (sql_dt(start_utc), sql_dt(end_utc)),
    ).fetchall()
    values = sorted(float(r[0]) for r in rows if r[0] is not None)
    if not values:
        return None
    mid = len(values) // 2
    median = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0
    return round(median)


def hrr_zone_bounds(max_hr: int, resting_hr: int) -> tuple[int, int, int, int, int]:
    """Return zone upper edges under Garmin's %HRR (Karvonen) model.

    Garmin's default heart-rate-reserve zone floors are 50/60/70/80/90% of
    ``max_hr - resting_hr`` added back onto ``resting_hr``. The upper edge of
    each zone is one beat below the next zone's floor; Z5's ceiling is max HR.
    """
    reserve = max(1, max_hr - resting_hr)
    floors = [round(resting_hr + pct * reserve) for pct in (0.50, 0.60, 0.70, 0.80, 0.90)]
    uppers = [floors[i + 1] - 1 for i in range(4)] + [max_hr]
    return tuple(uppers)  # type: ignore[return-value]


_HR_LTHR_PROFILE_COLUMNS = (
    "lactate_threshold_heart_rate",
    "lthr",
    "lactate_threshold_hr",
)


def _profile_lthr(conn: sqlite3.Connection) -> int | None:
    """Read LTHR from ``user_profile`` under any of its known column names."""
    if not _has_table(conn, "user_profile"):
        return None
    cols = _table_columns(conn, "user_profile")
    match = next((c for c in _HR_LTHR_PROFILE_COLUMNS if c in cols), None)
    if match is None:
        return None
    order = " ORDER BY latest DESC" if "latest" in cols else ""
    row = conn.execute(
        f'SELECT "{match}" FROM user_profile WHERE "{match}" IS NOT NULL{order} LIMIT 1'
    ).fetchone()
    if row is None or row[0] in (None, 0):
        return None
    try:
        value = int(row[0])
    except (TypeError, ValueError):
        return None
    return value or None


def _observed_max_hr(conn: sqlite3.Connection, on_date: date, *, days: int = 365) -> int | None:
    """Return the highest recorded activity max HR in the trailing window."""
    cols = _activity_columns(conn)
    if "max_hr" not in cols or "start_ts" not in cols:
        return None
    start_utc, _ = local_day_to_utc_window(on_date - timedelta(days=days))
    row = conn.execute(
        "SELECT MAX(max_hr) FROM v_activity WHERE max_hr IS NOT NULL "
        "AND datetime(start_ts) >= datetime(?)",
        (sql_dt(start_utc),),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0]) or None


@st.cache_data(show_spinner=False)
def load_hr_zone_bounds(mtime: float, *, on_date: date | None = None) -> dict[str, Any]:
    """Resolve HR zone boundaries for display, reporting where they came from.

    The warehouse does not sync Garmin's configured zone table, so this
    reconstructs the boundaries and is explicit about the model used:

    1. Fully-resolved profile zones from :func:`garmin_analytics.zones.zones_at`.
    2. Garmin's %HRR (Karvonen) model built from the observed max HR and the
       median recent resting HR -- this reproduces Connect's default cycling
       zones exactly when the account is set to "% HRR".
    3. Garmin's %LTHR model, when a threshold HR is configured but no resting
       HR could be observed.

    Returns ``{"bounds", "lthr", "max_hr", "resting_hr", "source"}`` where
    ``bounds`` is the upper edge of Z1..Z5, or ``None`` when unresolvable.
    """
    cfg = get_config()
    empty: dict[str, Any] = {
        "bounds": None,
        "lthr": None,
        "max_hr": None,
        "resting_hr": None,
        "source": "",
    }
    if not _db_path(cfg).exists():
        return empty

    day = on_date or local_today(cfg)
    with db_mod.read_only_connection(cfg) as conn:
        try:
            zones = zones_at(conn, day)
        except Exception:  # zone resolution must never break the page
            zones = None
        if zones is not None and zones.hr is not None:
            return {
                "bounds": tuple(zones.hr.bounds),
                "lthr": zones.hr.lthr,
                "max_hr": zones.hr.max_hr,
                "resting_hr": zones.hr.resting_hr,
                "source": "Garmin profile zones",
            }

        lthr = _profile_lthr(conn)
        max_hr = _observed_max_hr(conn, day)
        resting_hr = _observed_resting_hr(conn, day)

    if max_hr and resting_hr:
        return {
            "bounds": hrr_zone_bounds(max_hr, resting_hr),
            "lthr": lthr,
            "max_hr": max_hr,
            "resting_hr": resting_hr,
            "source": f"%HRR model (max {max_hr}, resting {resting_hr})",
        }

    if lthr is None:
        return empty

    derived = default_hr_zones(max_hr or lthr, lthr)
    return {
        "bounds": tuple(derived.bounds),
        "lthr": lthr,
        "max_hr": max_hr,
        "resting_hr": None,
        "source": "%LTHR model from profile threshold HR",
    }


@st.cache_data(show_spinner=False)
def load_heat_acclimation(
    mtime: float,
    *,
    days: int = 120,
    end_date: date | None = None,
) -> pd.DataFrame:
    """Return the daily heat- and altitude-acclimation trend.

    Garmin models heat acclimation as a 0-100% adaptation level that decays
    within roughly one to two weeks away from heat. Because acclimation
    expands plasma volume, losing it raises heart rate at an unchanged
    workload -- which is why this sits next to the HR distribution.

    Columns: ``day``, ``heat_pct``, ``altitude_acclimation_m``,
    ``current_altitude_m``, ``heat_trend``.
    """
    cfg = get_config()
    if not _db_path(cfg).exists():
        return pd.DataFrame(columns=_ACCLIMATION_COLUMNS)

    end_day = end_date or local_today(cfg)
    start_day = end_day - timedelta(days=max(1, days) - 1)
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "acclimation"):
            return pd.DataFrame(columns=_ACCLIMATION_COLUMNS)
        cols = _table_columns(conn, "acclimation")
        if "date" not in cols:
            return pd.DataFrame(columns=_ACCLIMATION_COLUMNS)

        def pick(name: str) -> str:
            return name if name in cols else "NULL"

        rows = conn.execute(
            f"SELECT date, {pick('heat_acclimation_percentage')} AS heat_pct, "
            f"{pick('altitude_acclimation')} AS alt_acc, "
            f"{pick('current_altitude')} AS cur_alt, "
            f"{pick('heat_trend')} AS heat_trend "
            "FROM acclimation WHERE date >= ? AND date <= ? ORDER BY date",
            (start_day.isoformat(), end_day.isoformat()),
        ).fetchall()

    out = []
    for row in rows:
        try:
            day = date.fromisoformat(str(row["date"])[:10])
        except (TypeError, ValueError):
            continue
        out.append(
            {
                "day": day,
                "heat_pct": None if row["heat_pct"] is None else float(row["heat_pct"]),
                "altitude_acclimation_m": (
                    None if row["alt_acc"] is None else float(row["alt_acc"])
                ),
                "current_altitude_m": None if row["cur_alt"] is None else float(row["cur_alt"]),
                "heat_trend": row["heat_trend"],
            }
        )
    if not out:
        return pd.DataFrame(columns=_ACCLIMATION_COLUMNS)
    return pd.DataFrame(out, columns=_ACCLIMATION_COLUMNS)


# ---------------------------------------------------------------------------
# Recent health rollup (Home page "last 7 days at a glance")
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HealthRollup:
    day: date
    sleep_score: float | None
    sleep_hours: float | None
    avg_stress: float | None
    body_battery_wake: float | None
    resting_hr: float | None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    info = list(conn.execute(f'PRAGMA table_info("{table}")'))
    return {row[1].lower() for row in info}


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


def _safe_avg(
    conn: sqlite3.Connection,
    view: str,
    value_col: str,
    day: date,
) -> float | None:
    if not _has_table(conn, view):
        return None
    cols = _table_columns(conn, view)
    if value_col not in cols:
        return None
    cfg = get_config()
    start_utc, end_utc = local_day_to_utc_window(day, cfg)
    sql = (
        f'SELECT AVG("{value_col}") FROM "{view}" '
        "WHERE datetime(ts) >= datetime(?) AND datetime(ts) < datetime(?)"
    )
    row = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc))).fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0])


@st.cache_data(show_spinner=False)
def load_recent_health_summary(mtime: float, *, days: int = 7) -> list[HealthRollup]:
    cfg = get_config()
    today = local_today(cfg)
    days_list = [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
    if not _db_path(cfg).exists():
        return [HealthRollup(d, None, None, None, None, None) for d in days_list]

    out: list[HealthRollup] = []
    with db_mod.read_only_connection(cfg) as conn:
        sleep_table = _has_table(conn, "sleep")
        sleep_cols = _table_columns(conn, "sleep") if sleep_table else set()
        sleep_score_col = next(
            (
                c
                for c in ("sleep_score", "overall_score", "score", "score_overall_value")
                if c in sleep_cols
            ),
            None,
        )
        sleep_date_col = next(
            (c for c in ("calendar_date", "sleep_date", "date", "day") if c in sleep_cols), None
        )
        sleep_duration_col = next(
            (
                c
                for c in (
                    "total_sleep_seconds",
                    "sleep_time_seconds",
                    "total_seconds",
                    "duration_sec",
                    "duration",
                )
                if c in sleep_cols
            ),
            None,
        )
        for d in days_list:
            sleep_score: float | None = None
            sleep_hours: float | None = None
            if sleep_table and sleep_date_col:
                cols_to_pick: list[str] = []
                if sleep_score_col:
                    cols_to_pick.append(sleep_score_col)
                if sleep_duration_col:
                    cols_to_pick.append(sleep_duration_col)
                if cols_to_pick:
                    quoted_cols = ", ".join(f'"{c}"' for c in cols_to_pick)
                    sql = f'SELECT {quoted_cols} FROM sleep WHERE "{sleep_date_col}" = ? LIMIT 1'
                    row = conn.execute(sql, (d.isoformat(),)).fetchone()
                    if row is not None:
                        if sleep_score_col:
                            v = row[sleep_score_col]
                            sleep_score = None if v is None else float(v)
                        if sleep_duration_col:
                            dv = row[sleep_duration_col]
                            sleep_hours = None if dv is None else float(dv) / 3600.0

            avg_stress = _safe_avg(conn, "v_intraday_stress", "value", d)
            body_battery_wake = _safe_avg(conn, "v_intraday_body_battery", "level", d)
            resting_hr = _safe_avg(conn, "v_intraday_heart_rate", "value", d)
            out.append(
                HealthRollup(
                    day=d,
                    sleep_score=sleep_score,
                    sleep_hours=sleep_hours,
                    avg_stress=avg_stress,
                    body_battery_wake=body_battery_wake,
                    resting_hr=resting_hr,
                )
            )
    return out


def cache_mtime() -> float:
    """Public helper so pages can derive their cache keys uniformly."""
    return _conn_cache_key()


def route_heatmap_cache_key() -> tuple[str, int, int, int]:
    """Return a stable disk-cache key for route heatmap bundles."""
    cfg = get_config()
    path = _db_path(cfg)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (str(path), 0, 0, ROUTE_HEATMAP_AGGREGATION_VERSION)
    return (
        str(path),
        int(stat.st_mtime_ns),
        int(stat.st_size),
        ROUTE_HEATMAP_AGGREGATION_VERSION,
    )


# ---------------------------------------------------------------------------
# Personal records
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PersonalRecord:
    record_id: int
    sport: str
    category: str | None
    value: float | None
    unit: str | None
    activity_id: int | None
    achieved_ts: datetime | None


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


@st.cache_data(show_spinner=False)
def load_personal_records(
    mtime: float,
    *,
    sport: str | None = None,
) -> list[PersonalRecord]:
    """Return all-time bests from ``v_personal_record``, newest first."""
    cfg = get_config()
    if not _db_path(cfg).exists():
        return []
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "v_personal_record"):
            return []
        sql = (
            "SELECT record_id, sport, category, value, unit, activity_id, "
            "achieved_ts FROM v_personal_record"
        )
        params: list[Any] = []
        if sport:
            sql += " WHERE LOWER(sport) = ?"
            params.append(sport.lower())
        sql += " ORDER BY achieved_ts DESC"
        out: list[PersonalRecord] = []
        for row in conn.execute(sql, params):
            out.append(
                PersonalRecord(
                    record_id=int(row["record_id"]),
                    sport=str(row["sport"] or "unknown"),
                    category=(None if row["category"] is None else str(row["category"])),
                    value=(None if row["value"] is None else float(row["value"])),
                    unit=(None if row["unit"] is None else str(row["unit"])),
                    activity_id=(None if row["activity_id"] is None else int(row["activity_id"])),
                    achieved_ts=_parse_ts(row["achieved_ts"]),
                )
            )
    return out


# ---------------------------------------------------------------------------
# Daily intraday (used by the Daily Snapshot page)
# ---------------------------------------------------------------------------


@st.cache_data(show_spinner=False)
def load_daily_intraday(
    mtime: float,
    day: date,
    metric: str,
    *,
    target_points: int = 500,
    rolling_window: int = 1,
) -> IntradayResult | None:
    """Return a single day's intraday metric, or ``None`` when unavailable."""
    if metric not in DAY_METRIC_TABLES:
        return None
    cfg = get_config()
    if not _db_path(cfg).exists():
        return None
    with db_mod.read_only_connection(cfg) as conn:
        try:
            return read_daily_metric(
                conn,
                metric,
                day,
                target_points=target_points,
                rolling_window=rolling_window,
            )
        except IntradayUnavailable:
            return None


@st.cache_data(show_spinner=False)
def load_daily_intraday_local(
    mtime: float,
    day: date,
    metric: str,
    *,
    target_points: int = 500,
    rolling_window: int = 1,
) -> IntradayResult | None:
    """Return one local-day's intraday metric, with timestamps converted to local time.

    Unlike :func:`load_daily_intraday`, which filters by UTC date and
    returns raw (UTC) timestamps, this variant interprets ``day`` as the
    user's *local* calendar day (per ``cfg.user.timezone``), queries the
    UTC window that covers it, and shifts the returned timestamps into
    local time so they plot correctly on a 00:00-24:00 axis.
    """
    if metric not in DAY_METRIC_TABLES:
        return None
    cfg = get_config()
    if not _db_path(cfg).exists():
        return None
    start_utc, end_utc = local_day_to_utc_window(day, cfg)
    with db_mod.read_only_connection(cfg) as conn:
        try:
            result = read_metric_window(
                conn,
                metric,
                start_utc,
                end_utc,
                target_points=target_points,
                rolling_window=rolling_window,
            )
        except IntradayUnavailable:
            return None
    # Shift raw UTC timestamps -> local for display.
    shifted: list[tuple] = []
    for row in result.rows:
        raw_ts = row[0]
        if not isinstance(raw_ts, str):
            shifted.append(row)
            continue
        try:
            dt_utc = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            shifted.append(row)
            continue
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        dt_local = dt_utc.astimezone(local_tz(cfg)).replace(tzinfo=None)
        shifted.append((dt_local.strftime("%Y-%m-%d %H:%M:%S"), *row[1:]))
    return IntradayResult(
        metric=result.metric,
        grain_seconds=result.grain_seconds,
        source=result.source,
        points=result.points,
        truncated=result.truncated,
        rows=shifted,
    )


@st.cache_data(show_spinner=False)
def load_activities_local_day(mtime: float, day: date, *, limit: int = 50) -> list[ActivityRow]:
    """Return activities whose UTC ``start_ts`` falls inside the user's local ``day``.

    Returned rows carry tz-naive *local* start times so the page can
    display them directly (e.g. "01:02 UTC" / "18:02 PDT" → "18:02").
    """
    cfg = get_config()
    if not _db_path(cfg).exists():
        return []
    start_utc, end_utc = local_day_to_utc_window(day, cfg)
    with db_mod.read_only_connection(cfg) as conn:
        cols = _activity_columns(conn)
        select_cols = ["activity_id", "sport", "start_ts"]
        for opt in ("sub_sport", "distance", "duration", "avg_hr", "avg_power", "training_load"):
            if opt in cols:
                select_cols.append(opt)
        sql = (
            f"SELECT {', '.join(select_cols)} FROM v_activity "
            "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?) "
            "ORDER BY datetime(start_ts) ASC LIMIT ?"
        )
        rows = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc), limit)).fetchall()
    out: list[ActivityRow] = []
    tz = local_tz(cfg)
    for r in rows:
        act = _row_to_activity(r, cols)
        if act.start_ts.tzinfo is not None:
            local_start = act.start_ts.astimezone(tz).replace(tzinfo=None)
        else:
            local_start = (
                act.start_ts.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)
            )
        # ActivityRow is frozen+slots — rebuild with the local start_ts.
        out.append(
            ActivityRow(
                activity_id=act.activity_id,
                sport=act.sport,
                start_ts=local_start,
                sub_sport=act.sub_sport,
                distance_m=act.distance_m,
                duration_s=act.duration_s,
                avg_hr=act.avg_hr,
                avg_power=act.avg_power,
                training_load=act.training_load,
            )
        )
    return out


@st.cache_data(show_spinner=False)
def load_sleep_for_day(mtime: float, day: date) -> dict[str, Any] | None:
    """Return the sleep row whose calendar date matches ``day``, if any."""
    cfg = get_config()
    if not _db_path(cfg).exists():
        return None
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "sleep"):
            return None
        cols = _table_columns(conn, "sleep")
        date_col = next(
            (c for c in ("calendar_date", "sleep_date", "date", "day") if c in cols),
            None,
        )
        if date_col is None:
            return None
        row = conn.execute(
            f'SELECT * FROM sleep WHERE "{date_col}" = ? LIMIT 1',
            (day.isoformat(),),
        ).fetchone()
        if row is None:
            return None
        return {k: row[k] for k in row.keys()}  # noqa: SIM118 -- sqlite3.Row needs keys()


# ---------------------------------------------------------------------------
# Route heatmaps
# ---------------------------------------------------------------------------


def _empty_route_heatmap_bundle(sport: str) -> RouteHeatmapBundle:
    return RouteHeatmapBundle(
        sport=sport,
        all_history=build_route_heatmap_data((), sport=sport, period_label="All history"),
        yearly=(),
        available_years=(),
    )


@st.cache_data(show_spinner="Building route heatmap cache...", persist="disk")
def load_route_heatmap_bundle(
    cache_key: tuple[str, int, int, int],
    *,
    sport_base: str,
    precision: int = ROUTE_HEATMAP_COORD_PRECISION,
    max_points_per_activity: int = ROUTE_HEATMAP_MAX_POINTS_PER_ACTIVITY,
) -> RouteHeatmapBundle:
    """Return all-history and yearly route heatmaps for an outdoor sport base."""

    # `cache_key` is hashed by Streamlit so disk-persisted entries invalidate
    # when the DB path, size, mtime, or aggregation version changes.
    _ = cache_key
    sport = sport_base.strip().lower()
    if sport not in {"cycling", "running"}:
        return _empty_route_heatmap_bundle(sport or "unknown")

    cfg = get_config()
    rows: list[sqlite3.Row] = []
    if _db_path(cfg).exists():
        with db_mod.read_only_connection(cfg) as conn:
            if _has_table(conn, "v_activity") and _has_table(conn, "activity_path"):
                path_cols = _table_columns(conn, "activity_path")
                path_col = next(
                    (c for c in ("path_json", "points_json", "points") if c in path_cols),
                    None,
                )
                activity_cols = _activity_columns(conn)
                if (
                    "activity_id" in path_cols
                    and path_col is not None
                    and "start_ts" in activity_cols
                ):
                    sub_sport_expr = "a.sub_sport" if "sub_sport" in activity_cols else "NULL"
                    rows = conn.execute(
                        f"""
                        SELECT
                            a.activity_id,
                            a.sport,
                            {sub_sport_expr} AS sub_sport,
                            a.start_ts,
                            p."{path_col}" AS path_json
                        FROM v_activity a
                        LEFT JOIN activity_path p ON p.activity_id = a.activity_id
                        WHERE a.start_ts IS NOT NULL
                        """
                    ).fetchall()

    all_records: list[RouteActivityPath] = []
    yearly_records: dict[int, list[RouteActivityPath]] = {}
    for row in rows:
        family = classify(row["sport"], row["sub_sport"])
        if family.base_sport != sport or family.is_indoor:
            continue
        try:
            activity_id = int(row["activity_id"])
        except (TypeError, ValueError):
            activity_id = None
        record = RouteActivityPath(
            activity_id=activity_id,
            sport=row["sport"],
            sub_sport=row["sub_sport"],
            path_json=row["path_json"],
        )
        all_records.append(record)
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is not None:
            yearly_records.setdefault(day.year, []).append(record)

    all_history = build_route_heatmap_data(
        all_records,
        sport=sport,
        period_label="All history",
        precision=precision,
        max_points_per_activity=max_points_per_activity,
    )
    yearly = tuple(
        build_route_heatmap_data(
            records,
            sport=sport,
            period_label=str(year),
            year=year,
            precision=precision,
            max_points_per_activity=max_points_per_activity,
        )
        for year, records in sorted(yearly_records.items(), reverse=True)
    )
    return RouteHeatmapBundle(
        sport=sport,
        all_history=all_history,
        yearly=yearly,
        available_years=tuple(data.year for data in yearly if data.year is not None),
    )


# ---------------------------------------------------------------------------
# Activity GPS path (for the Activity Browser detail map)
# ---------------------------------------------------------------------------


@st.cache_data(show_spinner=False)
def load_activity_map(mtime: float, activity_id: int) -> MapData:
    """Return a :class:`MapData` for ``activity_id`` (cached on db mtime)."""
    cfg = get_config()
    if not _db_path(cfg).exists():
        return MapData(points=(), start_lat=None, start_lon=None, has_path=False)
    with db_mod.read_only_connection(cfg) as conn:
        return load_activity_path(conn, activity_id)


def selectable_sports(mtime: float) -> Sequence[str]:
    cfg = get_config()
    if not _db_path(cfg).exists():
        return ()
    with db_mod.read_only_connection(cfg) as conn:
        if not _has_table(conn, "v_activity"):
            return ()
        rows = conn.execute(
            "SELECT DISTINCT sport FROM v_activity WHERE sport IS NOT NULL ORDER BY sport"
        ).fetchall()
    return tuple(r[0] for r in rows)


# ---------------------------------------------------------------------------
# Compare Similar
# ---------------------------------------------------------------------------


@st.cache_data(show_spinner=False)
def load_similar_activities(
    mtime: float,
    activity_id: int,
    *,
    max_results: int = 10,
    match_on_family: bool = True,
    distance_pct: float = 0.10,
    elevation_pct: float = 0.25,
    duration_pct: float = 0.15,
) -> list[SimilarActivity]:
    """Return up to ``max_results`` activities similar to ``activity_id``."""
    cfg = get_config()
    if not _db_path(cfg).exists():
        return []
    tol = Tolerance(
        distance_pct=distance_pct,
        elevation_pct=elevation_pct,
        duration_pct=duration_pct,
    )
    with db_mod.read_only_connection(cfg) as conn:
        return find_similar_activities(
            conn,
            activity_id,
            tolerance=tol,
            max_results=max_results,
            match_on_family=match_on_family,
        )


# ---------------------------------------------------------------------------
# Daily health history (Stress & Recovery)
# ---------------------------------------------------------------------------


def _bulk_daily_avg(
    conn: sqlite3.Connection,
    view: str,
    value_col: str,
    start: date,
    end: date,
) -> dict[date, float]:
    if not _has_table(conn, view):
        return {}
    cols = _table_columns(conn, view)
    if value_col not in cols:
        return {}
    sql = (
        f'SELECT AVG("{value_col}") FROM "{view}" '
        "WHERE datetime(ts) >= datetime(?) AND datetime(ts) < datetime(?)"
    )
    cfg = get_config()
    out: dict[date, float] = {}
    cur = start
    while cur <= end:
        start_utc, end_utc = local_day_to_utc_window(cur, cfg)
        row = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc))).fetchone()
        val = None if row is None else row[0]
        if val is None:
            cur += timedelta(days=1)
            continue
        out[cur] = float(val)
        cur += timedelta(days=1)
    return out


def _bulk_daily_min(
    conn: sqlite3.Connection,
    view: str,
    value_col: str,
    start: date,
    end: date,
) -> dict[date, float]:
    if not _has_table(conn, view):
        return {}
    cols = _table_columns(conn, view)
    if value_col not in cols:
        return {}
    sql = (
        f'SELECT MIN("{value_col}") FROM "{view}" '
        "WHERE datetime(ts) >= datetime(?) AND datetime(ts) < datetime(?)"
    )
    cfg = get_config()
    out: dict[date, float] = {}
    cur = start
    while cur <= end:
        start_utc, end_utc = local_day_to_utc_window(cur, cfg)
        row = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc))).fetchone()
        val = None if row is None else row[0]
        if val is None:
            cur += timedelta(days=1)
            continue
        out[cur] = float(val)
        cur += timedelta(days=1)
    return out


def _load_sleep_history(
    conn: sqlite3.Connection,
    start: date,
    end: date,
) -> dict[date, dict[str, float | None]]:
    """Return {day: {sleep_score, sleep_hours}} for the inclusive window."""
    if not _has_table(conn, "sleep"):
        return {}
    cols = _table_columns(conn, "sleep")
    date_col = next(
        (c for c in ("calendar_date", "sleep_date", "date", "day") if c in cols),
        None,
    )
    if date_col is None:
        return {}
    score_col = next(
        (c for c in ("sleep_score", "overall_score", "score", "score_overall_value") if c in cols),
        None,
    )
    dur_col = next(
        (
            c
            for c in (
                "total_sleep_seconds",
                "sleep_time_seconds",
                "total_seconds",
                "duration_sec",
                "duration",
            )
            if c in cols
        ),
        None,
    )
    if not score_col and not dur_col:
        return {}
    select_cols = [f'"{date_col}"']
    if score_col:
        select_cols.append(f'"{score_col}"')
    if dur_col:
        select_cols.append(f'"{dur_col}"')
    sql = (
        f'SELECT {", ".join(select_cols)} FROM sleep WHERE "{date_col}" >= ? AND "{date_col}" <= ?'
    )
    rows = conn.execute(sql, (start.isoformat(), end.isoformat())).fetchall()
    out: dict[date, dict[str, float | None]] = {}
    for row in rows:
        d_raw = row[0]
        try:
            day = date.fromisoformat(str(d_raw)[:10])
        except (TypeError, ValueError):
            continue
        score: float | None = None
        hours: float | None = None
        idx = 1
        if score_col:
            v = row[idx]
            score = None if v is None else float(v)
            idx += 1
        if dur_col:
            v = row[idx]
            hours = None if v is None else float(v) / 3600.0
        out[day] = {"sleep_score": score, "sleep_hours": hours}
    return out


_SLEEP_ANALYSIS_COLUMNS = [
    "day",
    "sleep_hours",
    "sleep_score",
    "hrv_ms",
    "awake_hours",
    "deep_hours",
    "rem_hours",
    "light_hours",
    "sleep_stress",
    "body_battery_change",
    "resting_hr",
    "sleep_need_hours",
    "next_body_battery_max",
    "next_avg_stress",
    "daily_training_load",
    "training_hours",
    "intensity_minutes",
    "ctl",
    "atl",
    "tsb",
    "acwr",
    "recovery_index",
    "truly_rested",
    "weekday",
]


def _empty_sleep_analysis() -> dict[str, Any]:
    return {
        "nights": pd.DataFrame(columns=_SLEEP_ANALYSIS_COLUMNS),
        "bucket_summary": pd.DataFrame(),
        "predictors": pd.DataFrame(columns=["signal", "correlation"]),
        "training_summary": pd.DataFrame(),
        "weekday_summary": pd.DataFrame(),
        "sleep_need": {},
    }


def _duration_field_hours(value: Any) -> float | None:
    if value is None:
        return None
    raw = float(value)
    if raw <= 0:
        return None
    if raw > 24 * 60:
        return raw / 3600.0
    if raw > 24:
        return raw / 60.0
    return raw


def _sleep_col(cols: set[str], candidates: tuple[str, ...]) -> str | None:
    return next((c for c in candidates if c in cols), None)


def _load_sleep_analysis_rows(
    conn: sqlite3.Connection,
    start: date,
    end: date,
) -> pd.DataFrame:
    if not _has_table(conn, "sleep"):
        return pd.DataFrame(columns=_SLEEP_ANALYSIS_COLUMNS)
    cols = _table_columns(conn, "sleep")
    date_col = _sleep_col(cols, ("calendar_date", "sleep_date", "date", "day"))
    if date_col is None:
        return pd.DataFrame(columns=_SLEEP_ANALYSIS_COLUMNS)

    field_map = {
        "sleep_seconds": _sleep_col(
            cols,
            (
                "total_sleep_seconds",
                "sleep_time_seconds",
                "total_seconds",
                "duration_sec",
                "duration",
            ),
        ),
        "score": _sleep_col(cols, ("sleep_score", "overall_score", "score", "score_overall_value")),
        "hrv": _sleep_col(cols, ("avg_hrv", "avg_overnight_hrv", "overnight_hrv", "hrv")),
        "awake_seconds": _sleep_col(cols, ("awake_seconds", "awake_sleep_seconds")),
        "deep_seconds": _sleep_col(cols, ("deep_seconds", "deep_sleep_seconds")),
        "rem_seconds": _sleep_col(cols, ("rem_seconds", "rem_sleep_seconds")),
        "light_seconds": _sleep_col(cols, ("light_seconds", "light_sleep_seconds")),
        "sleep_stress": _sleep_col(cols, ("avg_sleep_stress", "sleep_stress")),
        "body_battery_change": _sleep_col(cols, ("body_battery_change",)),
        "resting_hr": _sleep_col(cols, ("resting_heart_rate", "resting_hr", "rhr")),
        "sleep_need": _sleep_col(
            cols, ("sleep_need_actual", "next_sleep_need_actual", "sleep_need_baseline")
        ),
    }
    selected = [date_col, *(c for c in field_map.values() if c is not None)]
    selected = list(dict.fromkeys(selected))
    quoted_cols = ", ".join(f'"{c}"' for c in selected)
    sql = f'SELECT {quoted_cols} FROM sleep WHERE "{date_col}" >= ? AND "{date_col}" <= ? ORDER BY "{date_col}"'
    rows = []
    for row in conn.execute(sql, (start.isoformat(), end.isoformat())):
        try:
            day = date.fromisoformat(str(row[date_col])[:10])
        except (TypeError, ValueError):
            continue
        out: dict[str, Any] = {"day": day}
        out["sleep_hours"] = (
            _duration_field_hours(row[field_map["sleep_seconds"]])
            if field_map["sleep_seconds"]
            else None
        )
        out["sleep_score"] = (
            None
            if not field_map["score"] or row[field_map["score"]] is None
            else float(row[field_map["score"]])
        )
        out["hrv_ms"] = (
            None
            if not field_map["hrv"] or row[field_map["hrv"]] is None
            else float(row[field_map["hrv"]])
        )
        for out_col, source_key in (
            ("awake_hours", "awake_seconds"),
            ("deep_hours", "deep_seconds"),
            ("rem_hours", "rem_seconds"),
            ("light_hours", "light_seconds"),
        ):
            source = field_map[source_key]
            out[out_col] = (
                None if source is None or row[source] is None else float(row[source]) / 3600.0
            )
        for out_col, source_key in (
            ("sleep_stress", "sleep_stress"),
            ("body_battery_change", "body_battery_change"),
            ("resting_hr", "resting_hr"),
        ):
            source = field_map[source_key]
            out[out_col] = None if source is None or row[source] is None else float(row[source])
        source = field_map["sleep_need"]
        out["sleep_need_hours"] = None if source is None else _duration_field_hours(row[source])
        rows.append(out)
    if not rows:
        return pd.DataFrame(columns=_SLEEP_ANALYSIS_COLUMNS)
    return pd.DataFrame(rows)


def _bulk_daily_max(
    conn: sqlite3.Connection,
    view: str,
    value_col: str,
    start: date,
    end: date,
) -> dict[date, float]:
    if not _has_table(conn, view):
        return {}
    cols = _table_columns(conn, view)
    if value_col not in cols:
        return {}
    sql = (
        f'SELECT MAX("{value_col}") FROM "{view}" '
        "WHERE datetime(ts) >= datetime(?) AND datetime(ts) < datetime(?)"
    )
    cfg = get_config()
    out: dict[date, float] = {}
    cur = start
    while cur <= end:
        start_utc, end_utc = local_day_to_utc_window(cur, cfg)
        row = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc))).fetchone()
        val = None if row is None else row[0]
        if val is not None:
            out[cur] = float(val)
        cur += timedelta(days=1)
    return out


def _daily_activity_context(
    conn: sqlite3.Connection,
    start: date,
    end: date,
    cfg: Config,
) -> pd.DataFrame:
    columns = ["day", "daily_training_load", "training_hours", "intensity_minutes"]
    if not _has_table(conn, "v_activity"):
        return pd.DataFrame(columns=columns)
    cols = _activity_columns(conn)
    select_cols = ["start_ts"]
    for opt in (
        "duration",
        "moving_time",
        "training_load",
        "moderate_intensity_minutes",
        "vigorous_intensity_minutes",
    ):
        if opt in cols:
            select_cols.append(opt)
    start_utc, _ = local_day_to_utc_window(start, cfg)
    _, end_utc = local_day_to_utc_window(end, cfg)
    sql = (
        f"SELECT {', '.join(select_cols)} FROM v_activity "
        "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
    )
    rows = conn.execute(sql, (sql_dt(start_utc), sql_dt(end_utc))).fetchall()
    by_day: dict[date, dict[str, float]] = {}
    for row in rows:
        day = activity_timestamp_local_date(row["start_ts"], cfg)
        if day is None:
            continue
        bucket = by_day.setdefault(
            day,
            {"daily_training_load": 0.0, "training_hours": 0.0, "intensity_minutes": 0.0},
        )
        load = row["training_load"] if "training_load" in select_cols else None
        duration = (
            row["moving_time"]
            if "moving_time" in select_cols and row["moving_time"] is not None
            else row["duration"]
            if "duration" in select_cols
            else None
        )
        moderate = (
            row["moderate_intensity_minutes"]
            if "moderate_intensity_minutes" in select_cols
            else None
        )
        vigorous = (
            row["vigorous_intensity_minutes"]
            if "vigorous_intensity_minutes" in select_cols
            else None
        )
        bucket["daily_training_load"] += 0.0 if load is None else float(load)
        bucket["training_hours"] += 0.0 if duration is None else float(duration) / 3600.0
        bucket["intensity_minutes"] += (0.0 if moderate is None else float(moderate)) + (
            0.0 if vigorous is None else float(vigorous)
        )
    return pd.DataFrame([{"day": d, **v} for d, v in sorted(by_day.items())], columns=columns)


def _zscore(series: pd.Series) -> pd.Series:
    vals = pd.to_numeric(series, errors="coerce")
    std = vals.std(skipna=True)
    if std is None or pd.isna(std) or std == 0:
        return pd.Series([pd.NA] * len(vals), index=vals.index, dtype="Float64")
    return (vals - vals.mean(skipna=True)) / std


def _sleep_duration_bucket(hours: float | None) -> str | None:
    if hours is None or pd.isna(hours):
        return None
    for upper, label in (
        (6.0, "< 6 h"),
        (7.0, "6 - 7 h"),
        (7.5, "7 - 7.5 h"),
        (8.0, "7.5 - 8.0 h"),
        (8.5, "8.0 - 8.5 h"),
    ):
        if hours < upper:
            return label
    return "8.5+ h"


def _build_sleep_analysis_outputs(df: pd.DataFrame) -> dict[str, Any]:
    if df.empty:
        return _empty_sleep_analysis()
    components = pd.DataFrame(
        {
            "sleep_score": _zscore(df["sleep_score"]),
            "hrv_ms": _zscore(df["hrv_ms"]),
            "next_body_battery_max": _zscore(df["next_body_battery_max"]),
            "next_avg_stress": -_zscore(df["next_avg_stress"]),
        }
    )
    df = df.copy()
    df["recovery_index"] = components.mean(axis=1, skipna=True)
    threshold = df["recovery_index"].quantile(0.66) if df["recovery_index"].notna().any() else None
    df["truly_rested"] = False
    if threshold is not None and not pd.isna(threshold):
        df["truly_rested"] = (
            (df["recovery_index"] >= threshold)
            & (df["sleep_score"] >= 75)
            & (df["next_body_battery_max"] >= 75)
        )
    df["duration_bucket"] = df["sleep_hours"].map(_sleep_duration_bucket)
    df["weekday"] = pd.to_datetime(df["day"].astype(str)).dt.day_name()

    bucket_summary = (
        df.dropna(subset=["duration_bucket"])
        .groupby("duration_bucket", sort=False)
        .agg(
            nights=("day", "count"),
            rested_pct=("truly_rested", lambda s: 100.0 * float(s.mean()) if len(s) else 0.0),
            avg_sleep_score=("sleep_score", "mean"),
            avg_hrv_ms=("hrv_ms", "mean"),
            avg_next_body_battery=("next_body_battery_max", "mean"),
            avg_recovery_index=("recovery_index", "mean"),
        )
        .reset_index()
    )
    order = ["< 6 h", "6 - 7 h", "7 - 7.5 h", "7.5 - 8.0 h", "8.0 - 8.5 h", "8.5+ h"]
    if not bucket_summary.empty:
        bucket_summary["duration_bucket"] = pd.Categorical(
            bucket_summary["duration_bucket"], categories=order, ordered=True
        )
        bucket_summary = bucket_summary.sort_values("duration_bucket")

    signals = {
        "Sleep score": "sleep_score",
        "Overnight HRV": "hrv_ms",
        "Next-day Body Battery": "next_body_battery_max",
        "Next-day stress": "next_avg_stress",
        "Sleep hours": "sleep_hours",
        "Awake hours": "awake_hours",
        "REM hours": "rem_hours",
        "Deep-sleep hours": "deep_hours",
        "In-bed sleep stress": "sleep_stress",
        "Intensity minutes": "intensity_minutes",
        "Training load": "daily_training_load",
        "ATL": "atl",
    }
    predictor_rows = []
    for label, col in signals.items():
        if col not in df:
            continue
        pair = df[["recovery_index", col]].dropna()
        if len(pair) >= 3 and pair[col].nunique() > 1:
            predictor_rows.append(
                {"signal": label, "correlation": pair["recovery_index"].corr(pair[col])}
            )
    predictors = pd.DataFrame(predictor_rows)
    if not predictors.empty:
        predictors = (
            predictors.assign(abs_corr=lambda d: d["correlation"].abs())
            .sort_values("abs_corr", ascending=False)
            .drop(columns=["abs_corr"])
        )

    training_summary = pd.DataFrame()
    if df["atl"].notna().sum() >= 4 and df["atl"].nunique(dropna=True) >= 4:
        working = df.dropna(subset=["atl"]).copy()
        try:
            working["training_quartile"] = pd.qcut(
                working["atl"], q=4, labels=["Q1 light", "Q2 moderate", "Q3 high", "Q4 very hard"]
            )
            training_summary = (
                working.groupby("training_quartile", observed=False)
                .agg(
                    nights=("day", "count"),
                    avg_atl=("atl", "mean"),
                    avg_acwr=("acwr", "mean"),
                    avg_sleep_hours=("sleep_hours", "mean"),
                    avg_sleep_score=("sleep_score", "mean"),
                    avg_hrv_ms=("hrv_ms", "mean"),
                    avg_next_body_battery=("next_body_battery_max", "mean"),
                    avg_recovery_index=("recovery_index", "mean"),
                )
                .reset_index()
            )
        except ValueError:
            training_summary = pd.DataFrame()

    weekday_order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    weekday_summary = (
        df.groupby("weekday")
        .agg(
            nights=("day", "count"),
            avg_sleep_hours=("sleep_hours", "mean"),
            avg_sleep_score=("sleep_score", "mean"),
            avg_hrv_ms=("hrv_ms", "mean"),
            avg_sleep_stress=("sleep_stress", "mean"),
            avg_training_hours=("training_hours", "mean"),
            avg_recovery_index=("recovery_index", "mean"),
        )
        .reindex(weekday_order)
        .dropna(how="all")
        .reset_index()
    )

    best_bucket = None
    if not bucket_summary.empty:
        eligible = bucket_summary[bucket_summary["nights"] >= 3]
        if eligible.empty:
            eligible = bucket_summary
        if not eligible["avg_recovery_index"].dropna().empty:
            best_bucket = eligible.sort_values("avg_recovery_index", ascending=False).iloc[0]
    sleep_need = {
        "current_avg_hours": float(df["sleep_hours"].mean())
        if df["sleep_hours"].notna().any()
        else None,
        "current_median_hours": float(df["sleep_hours"].median())
        if df["sleep_hours"].notna().any()
        else None,
        "rested_rate_pct": 100.0 * float(df["truly_rested"].mean()) if len(df) else None,
        "best_bucket": None if best_bucket is None else str(best_bucket["duration_bucket"]),
        "best_bucket_rested_pct": None if best_bucket is None else float(best_bucket["rested_pct"]),
        "best_bucket_score": None if best_bucket is None else float(best_bucket["avg_sleep_score"]),
        "garmin_sleep_need_avg_hours": (
            float(df["sleep_need_hours"].mean()) if df["sleep_need_hours"].notna().any() else None
        ),
    }
    return {
        "nights": df,
        "bucket_summary": bucket_summary,
        "predictors": predictors,
        "training_summary": training_summary,
        "weekday_summary": weekday_summary,
        "sleep_need": sleep_need,
    }


@st.cache_data(show_spinner=False)
def load_sleep_analysis(
    mtime: float, *, days: int = 93, end_date: date | None = None
) -> dict[str, Any]:
    """Return sleep quality, sleep need, and recovery-driver analysis."""
    cfg = get_config()
    end = end_date or local_today(cfg)
    start = end - timedelta(days=days - 1)
    if not _db_path(cfg).exists():
        return _empty_sleep_analysis()
    with db_mod.read_only_connection(cfg) as conn:
        sleep = _load_sleep_analysis_rows(conn, start, end)
        if sleep.empty:
            return _empty_sleep_analysis()
        next_start = start + timedelta(days=1)
        next_end = end + timedelta(days=1)
        body_batt_max = _bulk_daily_max(
            conn, "v_intraday_body_battery", "level", next_start, next_end
        )
        avg_stress = _bulk_daily_avg(conn, "v_intraday_stress", "value", next_start, next_end)
        activity = _daily_activity_context(conn, start, end, cfg)
        load_series = training_load_series(conn, start=start, end=end)

    sleep["next_body_battery_max"] = sleep["day"].map(
        lambda d: body_batt_max.get(d + timedelta(days=1))
    )
    sleep["next_avg_stress"] = sleep["day"].map(lambda d: avg_stress.get(d + timedelta(days=1)))
    if not activity.empty:
        sleep = sleep.merge(activity, on="day", how="left")
    else:
        sleep["daily_training_load"] = None
        sleep["training_hours"] = None
        sleep["intensity_minutes"] = None
    loads = pd.DataFrame(
        {
            "day": list(load_series.dates),
            "ctl": list(load_series.ctl),
            "atl": list(load_series.atl),
            "tsb": list(load_series.tsb),
        }
    )
    if not loads.empty:
        loads["acwr"] = loads.apply(
            lambda r: None if not r["ctl"] else float(r["atl"]) / float(r["ctl"]), axis=1
        )
        sleep = sleep.merge(loads, on="day", how="left")
    else:
        for col in ("ctl", "atl", "tsb", "acwr"):
            sleep[col] = None
    for col in _SLEEP_ANALYSIS_COLUMNS:
        if col not in sleep:
            sleep[col] = None
    return _build_sleep_analysis_outputs(sleep[_SLEEP_ANALYSIS_COLUMNS])


@st.cache_data(show_spinner=False)
def load_daily_health_history(mtime: float, *, days: int = 90) -> pd.DataFrame:
    """Bulk-load per-day rollups for stress, body battery, RHR, and sleep.

    One SQL query per metric (vs. N for ``load_recent_health_summary``)
    so this scales to a year-at-a-glance view without timing out.

    Returns a DataFrame indexed by ``day`` (date) with columns:
    ``avg_stress``, ``body_battery_wake``, ``resting_hr``,
    ``sleep_score``, ``sleep_hours``. Days with no data are dropped.
    """
    cfg = get_config()
    end = local_today(cfg)
    start = end - timedelta(days=days - 1)
    if not _db_path(cfg).exists():
        return pd.DataFrame(
            columns=["avg_stress", "body_battery_wake", "resting_hr", "sleep_score", "sleep_hours"]
        )
    with db_mod.read_only_connection(cfg) as conn:
        stress = _bulk_daily_avg(conn, "v_intraday_stress", "value", start, end)
        body_batt = _bulk_daily_min(conn, "v_intraday_body_battery", "level", start, end)
        rhr = _bulk_daily_min(conn, "v_intraday_heart_rate", "value", start, end)
        sleep_map = _load_sleep_history(conn, start, end)

    days_list = [start + timedelta(days=i) for i in range(days)]
    rows = []
    for d in days_list:
        sleep_entry = sleep_map.get(d, {})
        rows.append(
            {
                "day": d,
                "avg_stress": stress.get(d),
                "body_battery_wake": body_batt.get(d),
                "resting_hr": rhr.get(d),
                "sleep_score": sleep_entry.get("sleep_score"),
                "sleep_hours": sleep_entry.get("sleep_hours"),
            }
        )
    df = pd.DataFrame(rows).set_index("day")
    return df.dropna(how="all")


# ---------------------------------------------------------------------------
# Weekly Review
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WeeklyReview:
    """Packaged stats for one week vs. the prior week."""

    week_start: date
    week_end: date
    activity_count: int
    total_distance_m: float
    total_duration_s: float
    total_training_load: float
    distance_by_sport: dict[str, float]
    duration_by_sport: dict[str, float]
    avg_sleep_score: float | None
    avg_sleep_hours: float | None
    avg_stress: float | None
    avg_resting_hr: float | None
    ctl_current: float | None
    ctl_previous: float | None
    atl_current: float | None
    tsb_current: float | None

    @property
    def ctl_delta(self) -> float | None:
        if self.ctl_current is None or self.ctl_previous is None:
            return None
        return self.ctl_current - self.ctl_previous


def _last_monday(today: date | None = None) -> date:
    """Return the most recent Monday on or before ``today``."""
    today = today or local_today()
    return today - timedelta(days=today.weekday())


def _week_activity_rollup(
    conn: sqlite3.Connection,
    start: date,
    end: date,
) -> tuple[int, float, float, float, dict[str, float], dict[str, float]]:
    """Return (count, total_dist, total_dur, total_load, dist_by_sport, dur_by_sport)."""
    cols = _activity_columns(conn)
    if "start_ts" not in cols or "sport" not in cols:
        return 0, 0.0, 0.0, 0.0, {}, {}
    select_cols = ["sport"]
    for opt in ("distance", "duration", "training_load"):
        select_cols.append(opt if opt in cols else "NULL")
    sql = (
        f"SELECT {', '.join(select_cols)} FROM v_activity "
        "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
    )
    start_utc, _ = local_day_to_utc_window(start)
    _, end_utc = local_day_to_utc_window(end)
    rows = conn.execute(
        sql,
        (sql_dt(start_utc), sql_dt(end_utc)),
    ).fetchall()
    count = len(rows)
    total_dist = 0.0
    total_dur = 0.0
    total_load = 0.0
    by_sport_dist: dict[str, float] = {}
    by_sport_dur: dict[str, float] = {}
    for row in rows:
        sport = str(row[0] or "unknown")
        dist = float(row[1] or 0.0)
        dur = float(row[2] or 0.0)
        load = float(row[3] or 0.0)
        total_dist += dist
        total_dur += dur
        total_load += load
        by_sport_dist[sport] = by_sport_dist.get(sport, 0.0) + dist
        by_sport_dur[sport] = by_sport_dur.get(sport, 0.0) + dur
    return count, total_dist, total_dur, total_load, by_sport_dist, by_sport_dur


@st.cache_data(show_spinner=False)
def load_weekly_review(mtime: float, week_start: date) -> WeeklyReview:
    """Aggregate the seven-day window starting on ``week_start``."""
    week_end = week_start + timedelta(days=6)
    prev_start = week_start - timedelta(days=7)

    cfg = get_config()
    if not _db_path(cfg).exists():
        return WeeklyReview(
            week_start=week_start,
            week_end=week_end,
            activity_count=0,
            total_distance_m=0.0,
            total_duration_s=0.0,
            total_training_load=0.0,
            distance_by_sport={},
            duration_by_sport={},
            avg_sleep_score=None,
            avg_sleep_hours=None,
            avg_stress=None,
            avg_resting_hr=None,
            ctl_current=None,
            ctl_previous=None,
            atl_current=None,
            tsb_current=None,
        )

    with db_mod.read_only_connection(cfg) as conn:
        count, total_dist, total_dur, total_load, by_sport_dist, by_sport_dur = (
            _week_activity_rollup(conn, week_start, week_end)
        )
        stress_map = _bulk_daily_avg(conn, "v_intraday_stress", "value", week_start, week_end)
        rhr_map = _bulk_daily_min(conn, "v_intraday_heart_rate", "value", week_start, week_end)
        sleep_map = _load_sleep_history(conn, week_start, week_end)

        load_series = training_load_series(
            conn,
            start=prev_start,
            end=week_end,
        )

    sleep_scores = [
        s["sleep_score"] for s in sleep_map.values() if s.get("sleep_score") is not None
    ]
    sleep_hours = [s["sleep_hours"] for s in sleep_map.values() if s.get("sleep_hours") is not None]
    stress_vals = list(stress_map.values())
    rhr_vals = list(rhr_map.values())

    ctl_current = load_series.ctl[-1] if load_series.ctl else None
    atl_current = load_series.atl[-1] if load_series.atl else None
    tsb_current = load_series.tsb[-1] if load_series.tsb else None
    ctl_previous: float | None = None
    if load_series.dates and len(load_series.dates) >= 8:
        ctl_previous = load_series.ctl[-8]

    return WeeklyReview(
        week_start=week_start,
        week_end=week_end,
        activity_count=count,
        total_distance_m=total_dist,
        total_duration_s=total_dur,
        total_training_load=total_load,
        distance_by_sport=by_sport_dist,
        duration_by_sport=by_sport_dur,
        avg_sleep_score=sum(sleep_scores) / len(sleep_scores) if sleep_scores else None,
        avg_sleep_hours=sum(sleep_hours) / len(sleep_hours) if sleep_hours else None,
        avg_stress=sum(stress_vals) / len(stress_vals) if stress_vals else None,
        avg_resting_hr=sum(rhr_vals) / len(rhr_vals) if rhr_vals else None,
        ctl_current=ctl_current,
        ctl_previous=ctl_previous,
        atl_current=atl_current,
        tsb_current=tsb_current,
    )
