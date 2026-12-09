"""Sleep & recovery MCP tools."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any

from garmin_analytics.timeutil import ensure_aware, iter_days, local_today

__all__ = ["body_battery_at_wake", "recovery_metrics", "resting_hr_trend", "sleep_summary"]

_DATE_COLUMNS = ("calendar_date", "sleep_date", "date", "day")
_RHR_COLUMNS = ("resting_heart_rate", "resting_hr", "rhr")


def sleep_summary(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
    end_date: date | str | None = None,
    user_id: int | None = None,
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

    end = _coerce_end(end_date)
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
    end = _coerce_end(end_date)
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
    out["body_battery_wake"] = [
        {"date": day.isoformat(), **body_battery_at_wake(conn, day, user_id=user_id)}
        for day in iter_days(start, end)
    ]
    return out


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
) -> dict[str, Any]:
    """Find a raw sample within 15 minutes of the longest sleep's end for a local date.

    Sleep and sample timestamps are UTC instants (naive warehouse values are UTC).
    Ties select the earlier sample. Never substitute midnight or a daily average.
    """
    wake, sample_user, status = _sleep_end_for_day(conn, day, user_id=user_id)
    out: dict[str, Any] = {
        "wake_level": None,
        "sleep_end_ts": wake.isoformat() if wake is not None else None,
        "sample_ts": None,
        "status": status,
    }
    if wake is None:
        return out

    table = "body_battery"
    bb_cols = _columns(conn, table)
    if not bb_cols:
        table = "v_intraday_body_battery"
        bb_cols = _columns(conn, table)
    ts_col = _pick(bb_cols, ("timestamp", "ts"))
    value_col = _pick(bb_cols, ("value", "level"))
    if not ts_col or not value_col:
        out["status"] = "missing_body_battery"
        return out
    # Broad date bounds retain index use for both SQL and ISO timestamps;
    # julianday enforces the exact UTC window, including explicit offsets.
    sql = (
        f'SELECT "{ts_col}" AS ts, "{value_col}" AS level FROM "{table}" '
        f'WHERE "{ts_col}" >= ? AND "{ts_col}" < ? '
        f'AND julianday("{ts_col}") BETWEEN julianday(?) AND julianday(?) '
        f'AND "{value_col}" BETWEEN 0 AND 100'
    )
    params: list[Any] = [
        (wake - timedelta(days=1)).date().isoformat(),
        (wake + timedelta(days=2)).date().isoformat(),
        (wake - timedelta(minutes=15)).isoformat(),
        (wake + timedelta(minutes=15)).isoformat(),
    ]
    if sample_user is not None and "user_id" in bb_cols:
        sql += " AND user_id = ?"
        params.append(sample_user)
    elif "user_id" in bb_cols:
        owners = conn.execute(f'SELECT DISTINCT user_id FROM "{table}" LIMIT 2').fetchall()
        if len(owners) > 1:
            out["status"] = "ambiguous_user"
            return out
    sql += f' ORDER BY ABS(julianday("{ts_col}") - julianday(?)), julianday("{ts_col}") LIMIT 1'
    params.append(wake.isoformat())
    row = conn.execute(sql, params).fetchone()
    if row is None:
        out["status"] = "no_sample_near_wake"
        return out
    sample_ts = ensure_aware(datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00")))
    out.update(
        wake_level=int(row["level"]),
        sample_ts=sample_ts.astimezone(timezone.utc).isoformat(),
        status="matched",
    )
    return out


def _sleep_end_for_day(
    conn: sqlite3.Connection, day: date, *, user_id: int | None
) -> tuple[datetime | None, int | None, str]:
    cols = _columns(conn, "sleep")
    date_col = _pick(cols, _DATE_COLUMNS)
    if not date_col or "end_ts" not in cols:
        return None, user_id, "missing_sleep_end" if date_col else "missing_sleep"
    owner = "user_id" if "user_id" in cols else "NULL AS user_id"
    sql = f'SELECT end_ts, {owner} FROM sleep WHERE "{date_col}" = ?'
    params: list[Any] = [day.isoformat()]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    order = "julianday(end_ts) - julianday(start_ts) DESC, " if "start_ts" in cols else ""
    rows = conn.execute(sql + f" ORDER BY {order}julianday(end_ts) DESC", params).fetchall()
    if not rows:
        return None, user_id, "missing_sleep"
    if user_id is None and len({row["user_id"] for row in rows}) > 1:
        return None, None, "ambiguous_user"
    sleep = rows[0]
    if sleep["end_ts"] is None:
        return None, user_id, "missing_sleep_end"
    try:
        wake = ensure_aware(datetime.fromisoformat(str(sleep["end_ts"]).replace("Z", "+00:00")))
    except ValueError:
        return None, user_id, "invalid_sleep_end"
    sample_user = user_id if user_id is not None else sleep["user_id"]
    return wake.astimezone(timezone.utc), sample_user, "no_sample_near_wake"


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


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1].lower() for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _pick(cols: set[str], candidates: tuple[str, ...]) -> str | None:
    for c in candidates:
        if c in cols:
            return c
    return None


def _coerce_end(end_date: date | str | None) -> date:
    if end_date is None:
        return local_today()
    if isinstance(end_date, date):
        return end_date
    return date.fromisoformat(str(end_date))
