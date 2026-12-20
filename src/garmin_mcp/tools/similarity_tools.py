"""Similarity + comparison MCP tools."""

from __future__ import annotations

import sqlite3
from typing import Any

from garmin_analytics.config import Config, load_config
from garmin_analytics.similarity import (
    DEFAULT_TOLERANCE,
    Tolerance,
)
from garmin_analytics.similarity import (
    find_similar_activities as _find_similar,
)
from garmin_analytics.timeutil import localize_fields
from garmin_mcp.tools.activity_tools import activity_payload, display_measurement

__all__ = [
    "compare_activities",
    "find_similar_activities",
]


def find_similar_activities(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    distance_pct: float = 0.10,
    elevation_pct: float = 0.25,
    duration_pct: float = 0.15,
    max_results: int = 20,
    match_on_family: bool = True,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return activities similar to ``activity_id``, ranked best-first.

    Use to answer "show me similar rides" or "find runs like this one".
    Matching is by sport-family (so a road ride won't be compared to a
    Zwift session) + distance / elevation / duration bands. Loosen the
    bands by passing larger pct values; set ``match_on_family=False`` to
    fall back to bare ``sport`` matching when nothing fits.
    """
    tol = Tolerance(
        distance_pct=distance_pct,
        elevation_pct=elevation_pct,
        duration_pct=duration_pct,
    )
    matches = _find_similar(
        conn,
        activity_id,
        tolerance=tol,
        max_results=max_results,
        match_on_family=match_on_family,
    )
    return {
        "target_activity_id": activity_id,
        "tolerance": {
            "distance_pct": distance_pct,
            "elevation_pct": elevation_pct,
            "duration_pct": duration_pct,
        },
        "match_on_family": match_on_family,
        "count": len(matches),
        "matches": [
            activity_payload(
                {
                    "id": m.id,
                    "sport": m.sport,
                    "sub_sport": m.sub_sport,
                    "family": m.family,
                    "start_ts": m.start_ts,
                    "distance": m.distance_m,
                    "elevation_gain": m.elevation_gain_m,
                    "moving_time": m.moving_time_s,
                    "score": round(m.score, 4),
                },
                config,
            )
            for m in matches
        ],
    }


def compare_activities(
    conn: sqlite3.Connection,
    activity_ids: list[int],
    *,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return side-by-side summaries for a small set of activities.

    Use when the user picks 2-5 activities and wants pace/HR/power
    deltas. Includes ``activity_weather`` row when present so the LLM
    can comment on weather context for outdoor comparisons.
    """
    if not activity_ids:
        return {"activities": [], "deltas": {}}
    if not _has_table(conn, "v_activity"):
        return {"activities": [], "deltas": {}}

    placeholders = ",".join("?" for _ in activity_ids)
    sql = f"SELECT * FROM v_activity WHERE activity_id IN ({placeholders})"
    rows = list(conn.execute(sql, activity_ids))

    cfg = config or load_config()
    weather_map: dict[int, dict[str, Any]] = {}
    if _has_table(conn, "activity_weather"):
        w_rows = conn.execute(
            f"SELECT * FROM activity_weather WHERE activity_id IN ({placeholders})",
            activity_ids,
        ).fetchall()
        for wr in w_rows:
            weather = localize_fields(dict(wr), cfg, "fetched_at")
            weather["display"] = {
                key: display_measurement(metric, weather[key], cfg)
                for key, metric in (
                    ("temp_c", "temperature"),
                    ("feels_c", "temperature"),
                    ("wind_ms", "speed"),
                )
                if weather.get(key) is not None
            }
            weather_map[int(wr["activity_id"])] = weather

    out_acts: list[dict[str, Any]] = []
    for r in rows:
        a = {k: r[k] for k in r.keys()}  # noqa: SIM118 -- sqlite3.Row needs keys()
        activity_payload(a, cfg)
        a_id = int(r["activity_id"])
        a["weather"] = weather_map.get(a_id)
        out_acts.append(a)

    # Sort by start_ts ASC so deltas read chronologically.
    out_acts.sort(key=lambda a: a.get("start_ts_utc") or "")

    deltas: dict[str, Any] = {}
    if len(out_acts) >= 2:
        first, last = out_acts[0], out_acts[-1]
        for key in (
            "distance",
            "duration",
            "moving_time",
            "elevation_gain",
            "avg_hr",
            "avg_power",
            "training_load",
        ):
            first_val = first.get(key)
            last_val = last.get(key)
            if first_val is not None and last_val is not None:
                f_f = float(first_val)
                l_f = float(last_val)
                deltas[key] = {
                    "unit": first["units"][key],
                    "from": f_f,
                    "to": l_f,
                    "absolute": l_f - f_f,
                    "pct": (l_f - f_f) / f_f * 100.0 if f_f else None,
                }
                if key in {"distance", "elevation_gain"}:
                    deltas[key]["display"] = display_measurement(key, l_f - f_f, cfg)
    return {"activities": out_acts, "deltas": deltas}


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


_ = DEFAULT_TOLERANCE  # public re-export for test convenience
