"""Parameterized SQL helpers shared across analytics modules.

Two purposes:

1. Centralize the small set of "infrastructure" reads (date ranges,
   activity lookup by id, recent activities) so every consumer talks to
   the warehouse the same way.
2. Provide :func:`run_select` — a single safe-execute wrapper that
   enforces parameter binding and the configured row cap. Analytics
   modules use this instead of calling ``conn.execute`` directly, so
   the MCP `garmin_query` tool can share the same enforcement path.

Domain-specific queries (CTL/ATL/TSB, similarity, intraday) live in
their own modules — they import :func:`run_select` from here.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from .config import Config, load_config
from .db import sql_dt
from .db_compat_views import ensure_compat_views

__all__ = [
    "DEFAULT_RECENT_LIMIT",
    "QueryError",
    "activities_in_range",
    "get_activity_summary",
    "list_recent_activities",
    "run_select",
]

DEFAULT_RECENT_LIMIT = 25
_MAX_LIMIT_FLOOR = 1  # never allow 0; trivial guard.


class QueryError(RuntimeError):
    """Raised for query-level failures (timeouts, row-cap exceeded, malformed SQL)."""


def run_select(
    conn: sqlite3.Connection,
    sql: str,
    params: Sequence[Any] | dict[str, Any] | None = None,
    *,
    max_rows: int | None = None,
    config: Config | None = None,
) -> list[sqlite3.Row]:
    """Execute a SELECT and return rows, enforcing the configured row cap.

    Raises :class:`QueryError` if the query is non-SELECT or if it
    exceeds ``max_rows`` (defaults to ``mcp.max_rows_per_query``).
    """
    sql_stripped = sql.strip().rstrip(";").lstrip()
    if not _is_pure_select(sql_stripped):
        raise QueryError("Only SELECT/WITH statements are permitted via run_select().")

    cfg = config or load_config()
    cap = max_rows if max_rows is not None else cfg.mcp.max_rows_per_query
    cap = max(cap, _MAX_LIMIT_FLOOR)

    try:
        cursor = conn.execute(sql_stripped, params or ())
    except sqlite3.DatabaseError as exc:
        raise QueryError(f"SQL error: {exc}") from exc

    # Fetch one extra to detect overflow without holding the full result.
    rows = cursor.fetchmany(cap + 1)
    if len(rows) > cap:
        raise QueryError(f"Query returned more than {cap} rows; refine the query or raise the cap.")
    return rows


def list_recent_activities(
    conn: sqlite3.Connection,
    *,
    sport: str | None = None,
    limit: int = DEFAULT_RECENT_LIMIT,
    config: Config | None = None,
) -> list[sqlite3.Row]:
    """Return recent activities ordered by start time descending."""
    ensure_compat_views(conn)
    if sport is None:
        sql = "SELECT * FROM v_activity ORDER BY start_ts DESC LIMIT ?"
        params: tuple[Any, ...] = (limit,)
    else:
        sql = "SELECT * FROM v_activity WHERE sport = ? ORDER BY start_ts DESC LIMIT ?"
        params = (sport, limit)
    return run_select(conn, sql, params, max_rows=limit, config=config)


def get_activity_summary(
    conn: sqlite3.Connection,
    activity_id: int | str,
    *,
    config: Config | None = None,
) -> sqlite3.Row | None:
    """Return a single activity row by primary key, or ``None``."""
    ensure_compat_views(conn)
    rows = run_select(
        conn,
        "SELECT * FROM v_activity WHERE activity_id = ? LIMIT 1",
        (activity_id,),
        max_rows=1,
        config=config,
    )
    return rows[0] if rows else None


def activities_in_range(
    conn: sqlite3.Connection,
    *,
    start: datetime,
    end: datetime,
    sports: Iterable[str] | None = None,
    config: Config | None = None,
) -> list[sqlite3.Row]:
    """Return activities whose UTC ``start_ts`` falls in ``[start, end)``."""
    ensure_compat_views(conn)
    params: list[Any] = [sql_dt(start), sql_dt(end)]
    sql = (
        "SELECT * FROM v_activity "
        "WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
    )
    if sports is not None:
        sports_list = list(sports)
        if not sports_list:
            return []
        placeholders = ",".join("?" for _ in sports_list)
        sql += f" AND sport IN ({placeholders})"
        params.extend(sports_list)
    sql += " ORDER BY datetime(start_ts) ASC"
    return run_select(conn, sql, params, config=config)


def _is_pure_select(sql: str) -> bool:
    upper = sql.upper().lstrip()
    if upper.startswith("SELECT") or upper.startswith("WITH"):
        # Defensive: no semicolons mid-statement that could carry a piggyback.
        return ";" not in sql.rstrip(";")
    return False
