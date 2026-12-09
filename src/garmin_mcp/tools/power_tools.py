"""Cycling power MCP tools."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

from garmin_analytics.db import sql_dt
from garmin_analytics.metrics import (
    power_duration_curve as _pd_curve,
)
from garmin_analytics.metrics import (
    power_summary as _power_summary,
)
from garmin_analytics.timeutil import local_day_utc_window_naive, local_today

__all__ = [
    "cycling_power_summary",
    "power_duration_curve",
]


_DEFAULT_DURATIONS_SEC: tuple[int, ...] = (5, 30, 60, 300, 1200, 3600)


def cycling_power_summary(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    ftp_watts: int | None = None,
) -> dict[str, Any]:
    """Return Coggan power metrics (NP / IF / TSS / work) for one ride.

    Use when the user asks about NP, TSS, IF, or "how hard was that
    ride". Pulls the power series from ``activity_ts_metric`` and the
    user's FTP from ``user_profile`` (override via ``ftp_watts``).
    Returns zeros when the activity has no power data.
    """
    ftp = ftp_watts or _user_ftp(conn)
    if not ftp:
        return {
            "activity_id": activity_id,
            "ftp_watts": None,
            "error": "no FTP found in user_profile; pass ftp_watts explicitly",
        }
    watts = _load_power_series(conn, activity_id)
    if not watts:
        return {
            "activity_id": activity_id,
            "ftp_watts": ftp,
            "samples": 0,
            "note": "no power samples found for this activity",
        }
    summary = _power_summary(watts, ftp_watts=ftp, sample_seconds=1)
    pd = _pd_curve(watts, durations_sec=_DEFAULT_DURATIONS_SEC, sample_seconds=1)
    return {
        "activity_id": activity_id,
        "ftp_watts": ftp,
        "samples": len(watts),
        "duration_sec": summary.duration_sec,
        "avg_power": round(summary.avg_power, 1),
        "normalized_power": round(summary.np, 1),
        "intensity_factor": round(summary.if_, 3),
        "tss": round(summary.tss, 1),
        "work_kj": round(summary.work_kj, 1),
        "peaks": {f"{d}s": round(w, 1) for d, w in zip(pd.durations_sec, pd.watts, strict=True)},
    }


def power_duration_curve(
    conn: sqlite3.Connection,
    *,
    days: int = 90,
    durations_sec: list[int] | None = None,
    end_date: date | str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return the best rolling power at each duration over the last N days.

    Use when the user asks "what's my best 5-min/20-min power", "show me
    my power curve", or "have I PR'd 1-hour power lately". Returns the
    max across all cycling activities in the window — and the activity
    that produced each best. Pass ``end_date`` to anchor historical
    queries; defaults to today.
    """
    cuts = tuple(durations_sec) if durations_sec else _DEFAULT_DURATIONS_SEC
    end = _coerce_end(end_date)
    start = end - timedelta(days=days - 1)
    start_utc, _ = local_day_utc_window_naive(start)
    _, end_utc = local_day_utc_window_naive(end)

    if not _has_table(conn, "v_activity") or not _has_table(conn, "v_activity_ts_metric"):
        return {"window_days": days, "durations_sec": list(cuts), "watts": [0.0] * len(cuts)}

    cols = _columns(conn, "v_activity")
    sql = (
        "SELECT activity_id AS aid FROM v_activity "
        "WHERE LOWER(sport) LIKE 'cycl%' "
        "AND datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
    )
    params: list[Any] = [sql_dt(start_utc), sql_dt(end_utc)]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    activity_ids = [row["aid"] for row in conn.execute(sql, params)]

    bests: list[float] = [0.0] * len(cuts)
    best_aid: list[int | None] = [None] * len(cuts)
    for aid in activity_ids:
        watts = _load_power_series(conn, aid)
        if not watts:
            continue
        pd = _pd_curve(watts, durations_sec=cuts, sample_seconds=1)
        for i, w in enumerate(pd.watts):
            if w > bests[i]:
                bests[i] = float(w)
                best_aid[i] = int(aid)

    return {
        "window_days": days,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "activity_count": len(activity_ids),
        "durations_sec": list(cuts),
        "watts": [round(w, 1) for w in bests],
        "best_activity_id_by_duration": {
            str(d): aid for d, aid in zip(cuts, best_aid, strict=True)
        },
    }


def _user_ftp(conn: sqlite3.Connection) -> int | None:
    if not _has_table(conn, "user_profile"):
        return None
    cols = _columns(conn, "user_profile")
    if "ftp_watts" not in cols:
        return None
    row = conn.execute("SELECT ftp_watts FROM user_profile LIMIT 1").fetchone()
    if row is None or row["ftp_watts"] is None:
        return None
    return int(row["ftp_watts"])


def _load_power_series(conn: sqlite3.Connection, activity_id: int) -> list[float]:
    if not _has_table(conn, "v_activity_ts_metric"):
        return []
    cols = _columns(conn, "v_activity_ts_metric")
    if "power" not in cols:
        return []
    rows = conn.execute(
        "SELECT power FROM v_activity_ts_metric WHERE activity_id = ? ORDER BY ts",
        (activity_id,),
    ).fetchall()
    return [float(r["power"]) for r in rows if r["power"] is not None]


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


def _coerce_end(end_date: date | str | None) -> date:
    if end_date is None:
        return local_today()
    if isinstance(end_date, date):
        return end_date
    return date.fromisoformat(str(end_date))
