"""Personal records MCP tool."""

from __future__ import annotations

import sqlite3
from typing import Any

from garmin_analytics.config import Config, load_config
from garmin_analytics.timeutil import localize_fields

from .activity_tools import display_measurement

__all__ = ["list_personal_records"]


def list_personal_records(
    conn: sqlite3.Connection,
    *,
    sport: str | None = None,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Return all-time bests from the ``v_personal_record`` view.

    Use when the user asks "what are my PRs", "list my personal records",
    or "what's my best 5k". Optionally filter by ``sport``.
    """
    if not _has_table(conn, "v_personal_record"):
        return {"records": [], "count": 0, "by_sport": {}}
    sql = (
        "SELECT record_id, user_id, sport, category, value, unit, "
        "activity_id, achieved_ts, type_id, latest FROM v_personal_record"
    )
    where: list[str] = []
    params: list[Any] = []
    if sport:
        where.append("LOWER(sport) = ?")
        params.append(sport.lower())
    if user_id is not None:
        where.append("user_id = ?")
        params.append(user_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY achieved_ts DESC"
    rows = [{k: r[k] for k in r.keys()} for r in conn.execute(sql, params)]  # noqa: SIM118 -- sqlite3.Row needs keys()
    grouped: dict[str, list[dict[str, Any]]] = {}
    cfg = config or load_config()
    for r in rows:
        localize_fields(r, cfg, "achieved_ts")
        if r.get("unit") == "m" and r["value"] is not None:
            category = (r.get("category") or "").lower()
            metric = (
                "elevation_gain"
                if any(word in category for word in ("ascent", "climb", "elev", "descent"))
                else "distance"
            )
            r["display"] = display_measurement(metric, r["value"], cfg)
        grouped.setdefault(str(r.get("sport") or "unknown"), []).append(r)
    return {"records": rows, "count": len(rows), "by_sport": grouped}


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
