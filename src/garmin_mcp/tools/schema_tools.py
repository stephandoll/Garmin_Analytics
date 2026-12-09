"""Schema introspection + safe-SQL MCP tools."""

from __future__ import annotations

import sqlite3
from typing import Any

from garmin_mcp.safety import (
    DEFAULT_MAX_ROWS,
    DEFAULT_TIMEOUT_SEC,
    SafetyError,
    limited_select,
)

__all__ = ["garmin_query", "garmin_schema"]


def garmin_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return tables + columns + row counts for the warehouse.

    Use FIRST when the LLM is unsure which table holds the metric it
    needs, before writing a ``garmin_query``. Do NOT use as a general
    "tell me about the data" -- prefer the targeted analytics tools when
    they exist.
    """
    tables: list[dict[str, Any]] = []
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ):
        cols = [
            {
                "name": row[1],
                "type": row[2] or "",
                "notnull": bool(row[3]),
                "pk": bool(row[5]),
            }
            for row in conn.execute(f'PRAGMA table_info("{name}")')
        ]
        try:
            row_count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        except sqlite3.Error:
            row_count = None
        tables.append({"name": name, "columns": cols, "row_count": row_count})
    return {"tables": tables, "table_count": len(tables)}


def garmin_query(
    conn: sqlite3.Connection,
    sql: str,
    params: list | dict | None = None,
    *,
    max_rows: int = DEFAULT_MAX_ROWS,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Run a read-only SELECT/WITH query and return the rows.

    Use when the analytics tools don't cover the exact slice the LLM
    needs. Do NOT use for routine fetches that have a purpose-built tool
    (use ``recent_activities``, ``daily_heart_rate``, etc. instead).

    SAFETY: only SELECT and WITH statements pass; INSERT/UPDATE/DELETE/
    DROP/ATTACH/PRAGMA/multiple-statements are rejected. Results are
    truncated to ``max_rows`` and the query is killed after
    ``timeout_sec``.
    """
    try:
        rows, truncated = limited_select(
            conn, sql, params, max_rows=max_rows, timeout_sec=timeout_sec
        )
    except SafetyError as exc:
        return {"error": str(exc), "rows": [], "row_count": 0, "truncated": False}

    if not rows:
        return {
            "rows": [],
            "row_count": 0,
            "truncated": False,
            "max_rows": max_rows,
        }

    columns = rows[0].keys() if hasattr(rows[0], "keys") else list(range(len(rows[0])))
    out = [{str(c): r[c] for c in columns} for r in rows]
    return {
        "rows": out,
        "row_count": len(out),
        "truncated": truncated,
        "max_rows": max_rows,
        "columns": list(columns),
    }
