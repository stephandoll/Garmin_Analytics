"""Cycling power MCP tools."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from typing import Any

from garmin_analytics.config import Config
from garmin_analytics.db import sql_dt
from garmin_analytics.metrics import (
    power_summary as _power_summary,
)
from garmin_analytics.power import PowerStream, read_power_stream
from garmin_analytics.sport_taxonomy import classify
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
    Returns a note when no power samples are available.
    """
    ftp = ftp_watts or _user_ftp(conn)
    if not ftp:
        return {
            "activity_id": activity_id,
            "ftp_watts": None,
            "error": "no FTP found in user_profile; pass ftp_watts explicitly",
        }
    stream = (
        read_power_stream(conn, activity_id)
        if _has_table(conn, "v_activity_ts_metric")
        else PowerStream([], 1)
    )
    if not stream.runs:
        return {
            "activity_id": activity_id,
            "ftp_watts": ftp,
            "samples": 0,
            "note": "no power samples found for this activity",
        }
    out = {
        "activity_id": activity_id,
        "ftp_watts": ftp,
        "samples": sum(map(len, stream.runs)),
        "sample_seconds": stream.cadence,
        "units": {
            "avg_power": "W",
            "normalized_power": "W",
            "peaks": "W",
            "work_kj": "kJ",
            "duration_sec": "s",
        },
        "peaks": {
            f"{d}s": round(w, 1) if w is not None else None
            for d, w in zip(
                _DEFAULT_DURATIONS_SEC, stream.peaks(_DEFAULT_DURATIONS_SEC), strict=True
            )
        },
    }
    if len(stream.runs) != 1 or len(stream.runs[0]) < 2 or 30 % stream.cadence:
        return {
            **out,
            "duration_sec": None,
            "work_kj": None,
            "normalized_power": None,
            "tss": None,
            "intensity_factor": None,
            "avg_power": None,
            "note": "Insufficient continuous coverage for ride totals or 30-second normalized power.",
        }
    summary = _power_summary(stream.runs[0], ftp_watts=ftp, sample_seconds=stream.cadence)
    return {
        **out,
        "duration_sec": summary.duration_sec,
        "avg_power": round(summary.avg_power, 1),
        "normalized_power": round(summary.np, 1),
        "intensity_factor": round(summary.if_, 3),
        "tss": round(summary.tss, 1),
        "work_kj": round(summary.work_kj, 1),
    }


def power_duration_curve(
    conn: sqlite3.Connection,
    *,
    days: int = 90,
    durations_sec: list[int] | None = None,
    end_date: date | str | None = None,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return the best rolling power at each duration over the last N days.

    Use when the user asks "what's my best 5-min/20-min power", "show me
    my power curve", or "have I PR'd 1-hour power lately". Returns the
    max across all cycling activities in the window — and the activity
    that produced each best. Pass ``end_date`` to anchor historical
    queries; defaults to today.
    """
    cuts = tuple(durations_sec) if durations_sec else _DEFAULT_DURATIONS_SEC
    end = _coerce_end(end_date, config)
    start = end - timedelta(days=days - 1)
    start_utc, _ = local_day_utc_window_naive(start, config)
    _, end_utc = local_day_utc_window_naive(end, config)

    if not _has_table(conn, "v_activity") or not _has_table(conn, "v_activity_ts_metric"):
        return {
            "window_days": days,
            "durations_sec": list(cuts),
            "watts": [None] * len(cuts),
            "units": "W",
        }

    cols = _columns(conn, "v_activity")
    sql = (
        "SELECT activity_id AS aid,sport,sub_sport FROM v_activity "
        "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
    )
    params: list[Any] = [sql_dt(start_utc), sql_dt(end_utc)]
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)
    activity_ids = [
        row["aid"]
        for row in conn.execute(sql, params)
        if classify(row["sport"], row["sub_sport"]).base_sport == "cycling"
    ]

    bests: list[float | None] = [None] * len(cuts)
    best_aid: list[int | None] = [None] * len(cuts)
    for aid in activity_ids:
        for i, w in enumerate(read_power_stream(conn, aid).peaks(cuts)):
            best = bests[i]
            if w is not None and (best is None or w > best):
                bests[i] = float(w)
                best_aid[i] = int(aid)

    return {
        "window_days": days,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "activity_count": len(activity_ids),
        "durations_sec": list(cuts),
        "watts": [round(w, 1) if w is not None else None for w in bests],
        "units": "W",
        "best_activity_id_by_duration": {
            str(d): aid for d, aid in zip(cuts, best_aid, strict=True)
        },
    }


def _user_ftp(conn: sqlite3.Connection) -> int | None:
    if not _has_table(conn, "user_profile"):
        return None
    cols = _columns(conn, "user_profile")
    field = next((key for key in ("ftp_watts", "ftp") if key in cols), None)
    if field is None:
        return None
    order = " ORDER BY latest DESC" if "latest" in cols else ""
    row = conn.execute(f'SELECT "{field}" AS ftp_watts FROM user_profile{order} LIMIT 1').fetchone()
    if row is None or row["ftp_watts"] is None:
        return None
    return int(row["ftp_watts"])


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


def _coerce_end(end_date: date | str | None, config: Config | None) -> date:
    if end_date is None:
        return local_today(config)
    if isinstance(end_date, date):
        return end_date
    return date.fromisoformat(str(end_date))
