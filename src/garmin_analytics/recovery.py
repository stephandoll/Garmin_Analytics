"""Recorded recovery and sleep-end-aligned measurements shared by MCP and Streamlit."""

from __future__ import annotations

import sqlite3
from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from .config import Config
from .db import sql_dt
from .timeutil import (
    iter_days,
    local_day_utc_window_naive,
    local_iso,
    local_today,
    localize_fields,
    parse_instant,
)

__all__ = [
    "body_battery_at_wake",
    "body_battery_wakes",
    "readiness_history",
    "recovery_metrics",
    "resting_hr_trend",
    "sleep_summary",
]

_DATE_COLUMNS = ("calendar_date", "sleep_date", "date", "day")
_RHR_COLUMNS = ("resting_heart_rate", "resting_hr", "rhr")


def sleep_summary(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
    end_date: date | str | None = None,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return nightly sleep summaries (duration, stages, score, HRV, SpO2) for N days.

    Use when the user asks about sleep quality, sleep trends, or how
    they've been sleeping. Pass ``end_date`` to anchor historical
    queries; defaults to today.
    """
    if not _has_table(conn, "sleep"):
        return {"nights": [], "count": 0}
    cols = _columns(conn, "sleep")
    date_col = _pick(cols, ("calendar_date", "sleep_date", "date", "day"))
    if date_col is None:
        return {"nights": [], "count": 0}

    end = _coerce_end(end_date, config)
    start = end - timedelta(days=days - 1)
    pick_cols = [
        c
        for c in (
            date_col,
            "total_sleep_seconds",
            "sleep_time_seconds",
            "total_seconds",
            "duration_sec",
            "duration",
            "deep_seconds",
            "deep_sleep_seconds",
            "light_seconds",
            "light_sleep_seconds",
            "rem_seconds",
            "rem_sleep_seconds",
            "awake_seconds",
            "awake_sleep_seconds",
            "score",
            "sleep_score",
            "overall_score",
            "score_overall_value",
            "avg_hrv",
            "avg_overnight_hrv",
            "avg_spo2",
            "average_spo2",
            "average_respiration",
            *_RHR_COLUMNS,
        )
        if c in cols
    ]
    quoted = ", ".join(f'"{c}"' for c in pick_cols)
    sql = f'SELECT {quoted} FROM sleep WHERE "{date_col}" >= ? AND "{date_col}" <= ?'
    params: list[Any] = [start.isoformat(), end.isoformat()]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    sql += f' ORDER BY "{date_col}" DESC'

    nights = [{k: row[k] for k in pick_cols} for row in conn.execute(sql, params)]
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "count": len(nights),
        "nights": nights,
    }


def recovery_metrics(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
    end_date: date | str | None = None,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return HRV trend, resting HR trend, and body-battery wake values for N days.

    Use when the user asks about recovery, "am I recovered", or HRV
    trends. Pass ``end_date`` to anchor historical queries; defaults to
    today.
    """
    out: dict[str, Any] = {
        "days": days,
        "hrv_trend": [],
        "rhr_trend": [],
        "body_battery_wake": [],
    }
    end = _coerce_end(end_date, config)
    start = end - timedelta(days=days - 1)

    # HRV + sleep score from sleep table (per-night).
    if _has_table(conn, "sleep"):
        cols = _columns(conn, "sleep")
        date_col = _pick(cols, ("calendar_date", "sleep_date", "date", "day"))
        hrv_col = _pick(cols, ("avg_hrv", "avg_overnight_hrv", "overnight_hrv", "hrv"))
        if date_col and hrv_col:
            sql = (
                f'SELECT "{date_col}" AS d, "{hrv_col}" AS hrv '
                f'FROM sleep WHERE "{date_col}" >= ? AND "{date_col}" <= ?'
            )
            params: list[Any] = [start.isoformat(), end.isoformat()]
            if user_id is not None and "user_id" in cols:
                sql += " AND user_id = ?"
                params.append(user_id)
            rows = conn.execute(sql + f' ORDER BY "{date_col}"', params).fetchall()
            out["hrv_trend"] = [
                {"date": r["d"], "hrv_ms": float(r["hrv"]) if r["hrv"] is not None else None}
                for r in rows
            ]

    out["rhr_trend"] = resting_hr_trend(conn, start=start, end=end, user_id=user_id)
    wakes = body_battery_wakes(conn, start, end, user_id=user_id, config=config)
    out["body_battery_wake"] = [{"date": day.isoformat(), **wake} for day, wake in wakes.items()]
    return out


def readiness_history(
    conn: sqlite3.Connection,
    start: date,
    end: date,
    *,
    config: Config | None = None,
    user_id: int | None = None,
) -> dict[date, dict[str, Any]]:
    """Pick the last observed readiness in each configured local day."""
    columns = _columns(conn, "training_readiness")
    field = _pick(columns, ("timestamp", "ts", "date", "day"))
    if field is None:
        return {}
    instant = field in {"timestamp", "ts"}
    if instant:
        left, _ = local_day_utc_window_naive(start, config)
        _, right = local_day_utc_window_naive(end, config)
        where = (
            f'"{field}" >= ? AND "{field}" < ? '
            f'AND datetime("{field}") >= datetime(?) AND datetime("{field}") < datetime(?)'
        )
        params: list[Any] = [
            (left.date() - timedelta(days=1)).isoformat(),
            (right.date() + timedelta(days=2)).isoformat(),
            sql_dt(left),
            sql_dt(right),
        ]
    else:
        where = f'"{field}" BETWEEN ? AND ?'
        params = [start.isoformat(), end.isoformat()]
    if user_id is not None and "user_id" in columns:
        where += " AND user_id = ?"
        params.append(user_id)
    cursor = conn.execute(
        f'SELECT * FROM training_readiness WHERE {where} ORDER BY julianday("{field}")', params
    )
    names = [c[0] for c in cursor.description]
    daily = {}
    for row in cursor:
        data = dict(zip(names, row, strict=True))
        if instant:
            localize_fields(data, config, field, "update_ts", "create_ts")
        daily[date.fromisoformat(data[field][:10])] = data
    return daily


def resting_hr_trend(
    conn: sqlite3.Connection,
    *,
    start: date,
    end: date,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    """Read recorded RHR, preferring sleep over legacy readiness values per day."""
    values: dict[str, int | None] = {}
    for table in ("training_readiness", "sleep"):
        cols = _columns(conn, table)
        date_col = _pick(cols, _DATE_COLUMNS)
        rhr_cols = [f'NULLIF("{c}", 0)' for c in _RHR_COLUMNS if c in cols]
        if not date_col or not rhr_cols:
            continue
        value = rhr_cols[0] if len(rhr_cols) == 1 else f"COALESCE({', '.join(rhr_cols)})"
        sql = (
            f'SELECT "{date_col}" AS d, {value} AS rhr FROM "{table}" '
            f'WHERE "{date_col}" >= ? AND "{date_col}" <= ?'
        )
        params: list[Any] = [start.isoformat(), end.isoformat()]
        if user_id is not None and "user_id" in cols:
            sql += " AND user_id = ?"
            params.append(user_id)
        for row in conn.execute(sql + f' ORDER BY "{date_col}"', params):
            values.setdefault(row["d"], None)
            if row["rhr"] is not None and row["rhr"] > 0:
                values[row["d"]] = int(row["rhr"])
    return [{"date": day, "rhr_bpm": values[day]} for day in sorted(values)]


def body_battery_at_wake(
    conn: sqlite3.Connection,
    day: date,
    *,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Find a raw sample within 15 minutes of the longest sleep's end for a local date.

    Sleep and sample timestamps are UTC instants (naive warehouse values are UTC).
    Ties select the earlier sample. Never substitute midnight or a daily average.
    """
    return body_battery_wakes(conn, day, day, user_id=user_id, config=config)[day]


def _sleep_ends(
    conn: sqlite3.Connection, start: date, end: date, user_id: int | None
) -> dict[date, tuple[datetime | None, int | None, str]]:
    cols = _columns(conn, "sleep")
    date_col = _pick(cols, _DATE_COLUMNS)
    missing = "missing_sleep_end" if date_col and "end_ts" not in cols else "missing_sleep"
    ends: dict[date, tuple[datetime | None, int | None, str]] = {
        day: (None, user_id, missing) for day in iter_days(start, end)
    }
    if not date_col or "end_ts" not in cols:
        return ends
    owner = "user_id" if "user_id" in cols else "NULL AS user_id"
    sql = f'SELECT "{date_col}",end_ts, {owner} FROM sleep WHERE "{date_col}" BETWEEN ? AND ?'
    params: list[Any] = [start.isoformat(), end.isoformat()]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    order = "julianday(end_ts) - julianday(start_ts) DESC, " if "start_ts" in cols else ""
    for raw_day, raw_end, sleep_user in conn.execute(
        sql + f" ORDER BY {order}julianday(end_ts) DESC", params
    ):
        day = date.fromisoformat(raw_day)
        sample_user = user_id if user_id is not None else sleep_user
        if ends[day][2] != "missing_sleep":
            if sample_user != ends[day][1]:
                ends[day] = (None, None, "ambiguous_user")
            continue
        if raw_end is None:
            ends[day] = (None, sample_user, "missing_sleep_end")
            continue
        try:
            ends[day] = (parse_instant(raw_end), sample_user, "no_sample_near_wake")
        except ValueError:
            ends[day] = (None, sample_user, "invalid_sleep_end")
    return ends


def _wake_samples(
    conn: sqlite3.Connection, wakes: list[datetime], user_id: int | None
) -> dict[int | None, list[tuple[datetime, int]]] | None:
    table = "body_battery" if _columns(conn, "body_battery") else "v_intraday_body_battery"
    cols = _columns(conn, table)
    ts = _pick(cols, ("timestamp", "ts"))
    level = _pick(cols, ("value", "level"))
    if not ts or not level:
        return None
    owner = "user_id" if "user_id" in cols else "NULL"
    sql = (
        f'SELECT {owner}, "{ts}", "{level}" FROM "{table}" '
        f'WHERE "{ts}" >= ? AND "{ts}" < ? AND "{level}" BETWEEN 0 AND 100'
    )
    params: list[Any] = [
        (min(wakes).date() - timedelta(days=1)).isoformat(),
        (max(wakes).date() + timedelta(days=2)).isoformat(),
    ]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id=?"
        params.append(user_id)
    samples: dict[int | None, list[tuple[datetime, int]]] = defaultdict(list)
    for account, stamp, value in conn.execute(sql, params):
        samples[account].append((parse_instant(stamp), int(value)))
    for series in samples.values():
        series.sort()
    return samples


def body_battery_wakes(
    conn: sqlite3.Connection,
    start: date,
    end: date,
    *,
    config: Config | None = None,
    user_id: int | None = None,
) -> dict[date, dict[str, Any]]:
    """Match sleep ends and battery samples from two range queries, not one query per day."""
    ends = _sleep_ends(conn, start, end, user_id)
    wakes = [wake for wake, _, _ in ends.values() if wake is not None]
    samples = _wake_samples(conn, wakes, user_id) if wakes else None
    out: dict[date, dict[str, Any]] = {}
    for day, (wake, owner, status) in ends.items():
        row: dict[str, Any] = {
            "wake_level": None,
            "sample_ts": None,
            "sample_ts_utc": None,
            "sleep_end_ts": local_iso(wake, config) if wake else None,
            "sleep_end_ts_utc": wake.isoformat() if wake else None,
            "status": status,
        }
        out[day] = row
        if wake is None:
            continue
        if samples is None:
            row["status"] = "missing_body_battery"
            continue
        if owner is None and len(samples) > 1:
            row["status"] = "ambiguous_user"
            continue
        series = (
            next(iter(samples.values()), [])
            if owner is None
            else samples.get(owner, samples.get(None, []))
        )
        if not series:
            continue
        index = bisect_left(series, (wake, -1))
        stamp, value = min(
            series[max(0, index - 1) : index + 1], key=lambda s: (abs(s[0] - wake), s[0])
        )
        if abs(stamp - wake) <= timedelta(minutes=15):
            row.update(
                wake_level=value,
                sample_ts=local_iso(stamp, config),
                sample_ts_utc=stamp.isoformat(),
                status="matched",
            )
    return out


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(_columns(conn, name))


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1].lower() for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _pick(cols: set[str], candidates: tuple[str, ...]) -> str | None:
    for c in candidates:
        if c in cols:
            return c
    return None


def _coerce_end(end_date: date | str | None, config: Config | None) -> date:
    if end_date is None:
        return local_today(config)
    if isinstance(end_date, date):
        return end_date
    return date.fromisoformat(str(end_date))
