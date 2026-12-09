"""Activity-level MCP tools: recent_activities, get_activity, activity_intraday."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any

from garmin_analytics.intraday import IntradayResult
from garmin_analytics.intraday import activity_intraday as _activity_intraday

__all__ = [
    "activity_intraday",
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


def _to_utc_iso(ts: Any) -> str | None:
    """Normalize a naive UTC timestamp string to ISO-8601 with explicit ``+00:00``.

    The warehouse stores ``activity.start_ts`` / ``end_ts`` as naive UTC
    strings like ``"2026-05-30 22:30:51.000000"``. Returning that to an LLM
    is ambiguous (no offset) and surprisingly easy to display as local
    time. We always emit an unambiguous ISO-8601 UTC string instead.
    Strings that already carry an offset (``Z`` or ``+HH:MM``) are
    returned unchanged.
    """
    if ts is None or not isinstance(ts, str):
        return None
    text = ts.strip()
    if not text:
        return None
    # Already has an explicit offset?
    if text.endswith("Z"):
        return text
    tail = text[-6:]
    if len(tail) == 6 and tail[0] in ("+", "-") and tail[3] == ":":
        return text
    if " " in text:
        text = text.replace(" ", "T", 1)
    return text + "+00:00"


def _shift_to_local_iso(utc_iso: str, offset_hours: float) -> str | None:
    """Render a UTC ISO-8601 string in the user's local time with offset suffix."""
    try:
        dt = datetime.fromisoformat(utc_iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_tz = timezone(timedelta(hours=offset_hours))
    return dt.astimezone(local_tz).isoformat()


def _annotate_timestamps(d: dict[str, Any]) -> dict[str, Any]:
    """Rewrite naive UTC start_ts/end_ts to ISO-8601 and add *_local when tz known.

    Operates in-place on the activity dict; returns the same dict for
    convenience. Adds ``start_ts_local`` / ``end_ts_local`` only when
    ``timezone_offset_hours`` is a real number (so consumers can detect
    whether tz info was available).
    """
    offset = d.get("timezone_offset_hours")
    try:
        offset_f = float(offset) if offset is not None else None
    except (TypeError, ValueError):
        offset_f = None
    for canon in ("start_ts", "end_ts"):
        utc_iso = _to_utc_iso(d.get(canon))
        if utc_iso is None:
            continue
        d[canon] = utc_iso
        if offset_f is not None:
            local_iso = _shift_to_local_iso(utc_iso, offset_f)
            if local_iso is not None:
                d[f"{canon}_local"] = local_iso
    return d


def _activity_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Same as ``_row_to_dict`` but normalizes activity-level timestamps."""
    return _annotate_timestamps(_row_to_dict(row))


def recent_activities(
    conn: sqlite3.Connection,
    *,
    sport: str | None = None,
    n: int = 20,
    user_id: int | None = None,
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
    rows = [_activity_row_to_dict(r) for r in conn.execute(sql, params)]
    return {"activities": rows, "count": len(rows)}


def get_activity(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    include_laps: bool = True,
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
    out: dict[str, Any] = {"activity": _activity_row_to_dict(row), "laps": []}
    if include_laps and _has_table(conn, "activity_lap"):
        lap_cols = _columns(conn, "activity_lap")
        lap_id_col = "activity_id" if "activity_id" in lap_cols else "id"
        lap_rows = conn.execute(
            f'SELECT * FROM activity_lap WHERE "{lap_id_col}" = ? ORDER BY lap_index',
            (activity_id,),
        ).fetchall()
        out["laps"] = [_row_to_dict(r) for r in lap_rows]
    return out


def activity_intraday(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    metrics: list[str] | None = None,
    grain_seconds: int | None = None,
    target_points: int = 500,
    prefer_downsampled: bool = False,
) -> dict[str, Any]:
    """Return per-second telemetry for one activity, capped at ~500 points/metric.

    Use when the user wants charts or numbers from inside an activity
    (HR / power / cadence / speed / altitude). Series are automatically
    downsampled to ``target_points`` so the LLM context budget is safe.
    """
    chosen = metrics or ["heart_rate", "power", "cadence", "speed", "altitude"]
    cap = min(target_points, 500)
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
        series[name] = _intraday_to_payload(r)
    return {
        "activity_id": activity_id,
        "metrics_requested": chosen,
        "metrics_returned": list(series),
        "series": series,
    }


def _intraday_to_payload(r: IntradayResult) -> dict[str, Any]:
    return {
        "metric": r.metric,
        "grain_seconds": r.grain_seconds,
        "source": r.source,
        "points": r.points,
        "truncated": r.truncated,
        "samples": [
            {"ts": row[0], "value": float(row[1]) if row[1] is not None else None} for row in r.rows
        ],
    }


# Suppress unused imports warning for symbols re-exported via __all__.
_ = (date, datetime, timedelta)
