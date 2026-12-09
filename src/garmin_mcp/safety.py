"""Defensive SQL safety layer for the MCP `garmin_query` tool.

The MCP server lets an LLM run arbitrary SQL against the warehouse. The
sqlite engine is opened read-only (mode=ro + query_only=ON) but we want
defense in depth so the LLM can never:

* trigger a write (INSERT / UPDATE / DELETE / DROP / VACUUM ...)
* run a statement other than SELECT / WITH ... SELECT,
* piggyback multiple statements with semicolons,
* return a huge result set that blows the LLM's context window,
* hang the server with a runaway scan (Cartesian, unindexed query).

This module is the single place those rules live. The MCP query tool
and the analytics `run_select` helper both call into it.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
import threading
from collections.abc import Sequence
from typing import Any, Final

__all__ = [
    "DEFAULT_MAX_ROWS",
    "DEFAULT_TIMEOUT_SEC",
    "SafetyError",
    "ensure_select_only",
    "limited_select",
    "validate_params",
]


class SafetyError(ValueError):
    """Raised when a candidate query violates safety rules."""


DEFAULT_MAX_ROWS: Final[int] = 10_000
DEFAULT_TIMEOUT_SEC: Final[float] = 30.0

# Forbidden statement keywords as the FIRST significant token.
_ALLOWED_HEAD: Final[frozenset[str]] = frozenset({"select", "with"})

# Strings that should never appear anywhere in a "read-only" query,
# even inside a CTE or subquery. (Comments are stripped before this check.)
_BANNED_KEYWORDS: Final[tuple[str, ...]] = (
    "insert",
    "update",
    "delete",
    "drop",
    "alter",
    "create",
    "replace",
    "truncate",
    "vacuum",
    "attach",
    "detach",
    "reindex",
    "pragma",
    "analyze",
)

_BANNED_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(" + "|".join(_BANNED_KEYWORDS) + r")\b", re.IGNORECASE
)

# Strip /* ... */ and -- line comments before keyword inspection so an
# attacker can't smuggle DROP TABLE inside /* harmless */ DROP TABLE.
_BLOCK_COMMENT_RE: Final[re.Pattern[str]] = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE: Final[re.Pattern[str]] = re.compile(r"--[^\n]*")


def _strip_comments(sql: str) -> str:
    return _LINE_COMMENT_RE.sub(" ", _BLOCK_COMMENT_RE.sub(" ", sql))


def ensure_select_only(sql: str) -> str:
    """Validate ``sql`` and return the cleaned single statement.

    Raises :class:`SafetyError` on any violation.
    """
    if not sql or not sql.strip():
        raise SafetyError("empty SQL")

    cleaned = _strip_comments(sql).strip()

    # Reject piggyback statements — semicolons are only allowed as the
    # single optional terminator at the very end.
    body = cleaned.rstrip(";").strip()
    if ";" in body:
        raise SafetyError("multiple statements are not allowed")

    tokens = body.split()
    if not tokens:
        raise SafetyError("empty SQL after comment-stripping")
    head = tokens[0].lower()
    if head not in _ALLOWED_HEAD:
        raise SafetyError(f"only SELECT/WITH queries are allowed (got '{head.upper()}')")

    if _BANNED_RE.search(body):
        raise SafetyError("query contains a banned keyword (write or DDL)")

    return body


def validate_params(
    params: Sequence[Any] | dict[str, Any] | None,
) -> Sequence[Any] | dict[str, Any]:
    """Reject params with disallowed types so injection vectors stay closed."""
    if params is None:
        return ()
    allowed = (str, int, float, bool, bytes, type(None))
    if isinstance(params, dict):
        for k, v in params.items():
            if not isinstance(k, str):
                raise SafetyError(f"non-string parameter name: {k!r}")
            if not isinstance(v, allowed):
                raise SafetyError(f"unsupported parameter type for {k!r}: {type(v).__name__}")
        return params
    out = list(params)
    for v in out:
        if not isinstance(v, allowed):
            raise SafetyError(f"unsupported parameter type: {type(v).__name__}")
    return out


def limited_select(
    conn: sqlite3.Connection,
    sql: str,
    params: Sequence[Any] | dict[str, Any] | None = None,
    *,
    max_rows: int = DEFAULT_MAX_ROWS,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[list[sqlite3.Row], bool]:
    """Run a vetted SELECT with row cap + watchdog timeout.

    Returns ``(rows, truncated)``. ``truncated`` is True when the query
    produced more than ``max_rows`` rows — we still return ``max_rows``
    of them so the LLM has data, but it can warn the user.
    """
    cleaned = ensure_select_only(sql)
    safe_params = validate_params(params)

    # set_progress_handler runs from another thread when interrupt fires.
    cancelled: dict[str, bool] = {"flag": False}

    def _interrupt() -> None:
        cancelled["flag"] = True
        with contextlib.suppress(sqlite3.Error):
            conn.interrupt()

    timer = threading.Timer(max(0.1, float(timeout_sec)), _interrupt)
    timer.daemon = True
    timer.start()
    try:
        cur = conn.execute(cleaned, safe_params)
        rows = cur.fetchmany(max_rows + 1)
    except sqlite3.OperationalError as exc:
        if cancelled["flag"]:
            raise SafetyError(f"query exceeded {timeout_sec:.1f}s timeout") from exc
        raise
    finally:
        timer.cancel()

    truncated = len(rows) > max_rows
    return rows[:max_rows], truncated
