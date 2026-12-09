"""Multi-day fitness, training-load, and stress trend MCP tools."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from garmin_analytics.db import sql_dt
from garmin_analytics.metrics import (
    training_load_series,
    weekly_distance_by_sport,
)
from garmin_analytics.timeutil import iter_days, local_day_utc_window_naive, local_today
from garmin_mcp.tools.activity_tools import _annotate_timestamps
from garmin_mcp.tools.recovery_tools import recovery_metrics

__all__ = [
    "fitness_trend",
    "stress_trend",
    "training_load_status",
    "training_recommendation_context",
    "weekly_fitness_summary",
]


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


def fitness_trend(
    conn: sqlite3.Connection,
    *,
    days: int = 180,
    end_date: date | str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return the CTL / ATL / TSB time-series over the last N days.

    Use to answer "is my fitness increasing", "how am I trending",
    "what's my form". CTL is fitness (42-day EWMA of TSS), ATL is
    fatigue (7-day), TSB = yesterday's CTL - yesterday's ATL. Pass
    ``end_date`` (ISO ``YYYY-MM-DD``) to anchor the window for
    historical queries; defaults to today.
    """
    end = _coerce_end(end_date)
    start = end - timedelta(days=days - 1)
    series = training_load_series(conn, start=start, end=end, user_id=user_id)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "days": [d.isoformat() for d in series.dates],
        "ctl": list(series.ctl),
        "atl": list(series.atl),
        "tsb": list(series.tsb),
        "latest": {
            "date": series.dates[-1].isoformat() if series.dates else None,
            "ctl": series.ctl[-1] if series.ctl else None,
            "atl": series.atl[-1] if series.atl else None,
            "tsb": series.tsb[-1] if series.tsb else None,
        },
    }


def weekly_fitness_summary(
    conn: sqlite3.Connection,
    *,
    weeks: int = 12,
    end_date: date | str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return distance + load aggregated per (week, sport) over N weeks.

    Use for "how much have I been training each week", weekly volume
    bar charts, and "is my volume going up week over week". Pass
    ``end_date`` to anchor historical queries; defaults to today. The
    query covers the N Monday-start weeks containing ``end_date`` and
    returns ``covered_end`` for the final Sunday's local date.
    """
    _ = user_id  # weekly_distance_by_sport currently doesn't filter by user
    end = _coerce_end(end_date)
    end_week = end - timedelta(days=end.weekday())
    start = end_week - timedelta(weeks=weeks - 1)
    covered_end = end_week + timedelta(days=6)
    distance_map = weekly_distance_by_sport(conn, start=start, end=covered_end)
    rollup: dict[str, dict[str, Any]] = {}
    for (week, sport), dist in distance_map.items():
        key = week.isoformat()
        rollup.setdefault(key, {"week": key, "by_sport": {}, "total_m": 0.0})
        rollup[key]["by_sport"][sport] = float(dist)
        rollup[key]["total_m"] = float(rollup[key]["total_m"] + dist)
    weeks_sorted = sorted(rollup.values(), key=lambda r: r["week"])
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "covered_end": covered_end.isoformat(),
        "weeks": weeks_sorted,
        "units": {"distance": "m"},
    }


def stress_trend(
    conn: sqlite3.Connection,
    *,
    days: int = 90,
    end_date: date | str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return daily mean stress + zone minutes over the last N days.

    Use to answer "how is my stress level changing week over week" or
    "show me my stress trend". Returns one row per day with the average
    stress score and the rough minutes in each Garmin zone (rest 0-25,
    low 26-50, medium 51-75, high 76-100). Pass ``end_date`` to anchor
    historical queries; defaults to today.
    """
    if not _has_table(conn, "v_intraday_stress"):
        return {"days": [], "rows": []}
    cols = _columns(conn, "v_intraday_stress")
    if "value" not in cols or "ts" not in cols:
        return {"days": [], "rows": []}

    end = _coerce_end(end_date)
    start = end - timedelta(days=days - 1)
    sql = """
        SELECT AVG(value) AS avg_stress,
               SUM(CASE WHEN value >= 0  AND value <= 25 THEN 1 ELSE 0 END) AS rest_n,
               SUM(CASE WHEN value >= 26 AND value <= 50 THEN 1 ELSE 0 END) AS low_n,
               SUM(CASE WHEN value >= 51 AND value <= 75 THEN 1 ELSE 0 END) AS med_n,
               SUM(CASE WHEN value >= 76                  THEN 1 ELSE 0 END) AS high_n,
               COUNT(*) AS samples
        FROM v_intraday_stress
        WHERE datetime(ts) >= datetime(?) AND datetime(ts) < datetime(?)
    """
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"

    rows: list[dict[str, Any]] = []
    for day in iter_days(start, end):
        start_utc, end_utc = local_day_utc_window_naive(day)
        params: list[Any] = [sql_dt(start_utc), sql_dt(end_utc)]
        if user_id is not None and "user_id" in cols:
            params.append(user_id)
        r = conn.execute(sql, params).fetchone()
        if r is None:
            continue
        samples = int(r["samples"] or 0)
        if samples == 0:
            continue
        # Each sample is ~3 minutes per the Garmin stream.
        sample_min = 3.0
        rows.append(
            {
                "date": day.isoformat(),
                "avg_stress": round(float(r["avg_stress"] or 0.0), 1),
                "rest_minutes": round(int(r["rest_n"] or 0) * sample_min, 0),
                "low_minutes": round(int(r["low_n"] or 0) * sample_min, 0),
                "medium_minutes": round(int(r["med_n"] or 0) * sample_min, 0),
                "high_minutes": round(int(r["high_n"] or 0) * sample_min, 0),
                "samples": samples,
            }
        )
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "rows": rows,
    }


def training_load_status(
    conn: sqlite3.Connection,
    *,
    end_date: date | str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return the current training-status / VO2max / ACWR snapshot.

    Use when the LLM is asked about training status, ACWR, or whether
    the user is overreaching / productive / maintaining. Pulls from
    ``training_load`` and ``vo2_max`` tables if present. An optional
    ``end_date`` excludes future records when used in historical evidence.
    """
    out: dict[str, Any] = {"status": None, "vo2max": None, "vo2max_cycling": None, "acwr": None}
    cutoff = _coerce_end(end_date).isoformat() if end_date is not None else None
    if _has_table(conn, "training_load"):
        cols = _columns(conn, "training_load")
        status_col = next((c for c in ("training_status", "status", "label") if c in cols), None)
        acwr_cols = [
            f'"{c}"'
            for c in ("daily_acute_chronic_workload_ratio", "acwr", "load_ratio")
            if c in cols
        ]
        date_col = next((c for c in ("date", "day", "ts") if c in cols), None)
        if date_col:
            pick = [c for c in (status_col, date_col) if c]
            quoted = ", ".join(f'"{c}"' for c in pick)
            if acwr_cols:
                ratio = acwr_cols[0] if len(acwr_cols) == 1 else f"COALESCE({', '.join(acwr_cols)})"
                quoted += f", {ratio} AS acwr"
            sql = f"SELECT {quoted} FROM training_load WHERE 1=1"
            params: list[Any] = []
            if user_id is not None and "user_id" in cols:
                sql += " AND user_id = ?"
                params.append(user_id)
            if cutoff:
                sql += f' AND date("{date_col}") <= ?'
                params.append(cutoff)
            sql += f' ORDER BY "{date_col}" DESC LIMIT 1'
            row = conn.execute(sql, params).fetchone()
            if row is not None:
                if status_col:
                    out["status"] = row[status_col]
                if acwr_cols:
                    out["acwr"] = None if row["acwr"] is None else float(row["acwr"])
                out["as_of"] = row[date_col]

    if _has_table(conn, "vo2_max"):
        cols = _columns(conn, "vo2_max")
        date_col = next((c for c in ("date", "day", "ts") if c in cols), None)
        if date_col:
            for key, candidates in (
                ("vo2max", ("vo2_max_generic", "vo2_max", "vo2max", "value")),
                ("vo2max_cycling", ("vo2_max_cycling",)),
            ):
                out[key] = _vo2max_snapshot(
                    conn, cols, date_col, candidates, cutoff=cutoff, user_id=user_id
                )
    return out


def _vo2max_snapshot(
    conn: sqlite3.Connection,
    cols: set[str],
    date_col: str,
    candidates: tuple[str, ...],
    *,
    cutoff: str | None,
    user_id: int | None,
) -> dict[str, Any] | None:
    val_cols = [f'NULLIF("{c}", 0)' for c in candidates if c in cols]
    if not val_cols:
        return None
    value = val_cols[0] if len(val_cols) == 1 else f"COALESCE({', '.join(val_cols)})"
    sql = f'SELECT {value} AS v, "{date_col}" AS d FROM vo2_max WHERE {value} > 0'
    params: list[Any] = []
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    if cutoff:
        sql += f' AND date("{date_col}") <= ?'
        params.append(cutoff)
    sql += f' ORDER BY "{date_col}" DESC LIMIT 1'
    row = conn.execute(sql, params).fetchone()
    return {"value": float(row["v"]), "as_of": row["d"]} if row is not None else None


def training_recommendation_context(
    conn: sqlite3.Connection,
    *,
    days: int = 14,
    end_date: date | str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return a packaged snapshot the LLM can reason over to suggest training.

    Use when the user asks "what should I train next" or "what should I
    do to build endurance/speed". This tool returns evidence (recent
    load, intensity distribution, recovery indicators) -- the LLM
    produces the recommendation. Pass ``end_date`` to anchor historical
    queries; defaults to today.
    """
    end = _coerce_end(end_date)
    start = end - timedelta(days=days - 1)
    start_utc, _ = local_day_utc_window_naive(start)
    _, end_utc = local_day_utc_window_naive(end)

    # Recent activities by sport with intensity hints
    activities: list[dict[str, Any]] = []
    if _has_table(conn, "v_activity"):
        cols = _columns(conn, "v_activity")
        pick = [
            c
            for c in (
                "start_ts",
                "sport",
                "sub_sport",
                "distance",
                "duration",
                "avg_hr",
                "avg_power",
                "training_load",
                "timezone_offset_hours",
            )
            if c in cols
        ]
        sql = (
            f"SELECT {', '.join(pick)} FROM v_activity "
            "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
        )
        params: list[Any] = [sql_dt(start_utc), sql_dt(end_utc)]
        if user_id is not None and "user_id" in cols:
            sql += " AND user_id = ?"
            params.append(user_id)
        sql += " ORDER BY start_ts DESC"
        activities = [
            _annotate_timestamps({k: row[k] for k in pick}) for row in conn.execute(sql, params)
        ]

    series = training_load_series(conn, start=start, end=end, user_id=user_id)
    latest = {
        "date": series.dates[-1].isoformat() if series.dates else None,
        "ctl": series.ctl[-1] if series.ctl else None,
        "atl": series.atl[-1] if series.atl else None,
        "tsb": series.tsb[-1] if series.tsb else None,
    }

    return {
        "window_days": days,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "training_load_latest": latest,
        "training_status": training_load_status(conn, end_date=end, user_id=user_id),
        "recovery": recovery_metrics(conn, days=days, end_date=end, user_id=user_id),
        "activities": activities,
        "activity_count": len(activities),
    }


def _coerce_end(end_date: date | str | None) -> date:
    if end_date is None:
        return local_today()
    if isinstance(end_date, date):
        return end_date
    return date.fromisoformat(str(end_date))


_ = datetime  # re-exported for tests that monkeypatch utcnow
