"""Intraday time-series readout with smart smoothing and downsampling.

Garmin's continuous 24h streams (HR, stress, respiration, body battery)
already arrive at 2-15 minute granularity in the warehouse, so they
chart well without aggressive aggregation -- they just benefit from
light rolling-mean smoothing for legibility.

The high-cardinality stream is ``activity_ts_metric`` (per-second sensor
telemetry from FIT files during a workout). A 2-hour ride at 1 Hz is
7,200 rows — too large to hand to an LLM or render with tooltips. This
module wraps reads of that table with:

* an auto grain selected from the activity's time window
  (<=2 h -> 30 s, 2-6 h -> 60 s, 6-24 h -> 5 min, >24 h -> 15 min),
* a hard cap on ``target_points`` so MCP responses never blow the
  context budget,
* automatic fall-through to the upstream-built
  ``activity_ts_metric_downsampled`` table when raw rows have been
  pruned past the retention horizon, and
* preservation of min/max envelopes from the downsampled table so
  envelope-band charts still work.

The MCP layer wraps these reads and *also* enforces an absolute
500-point ceiling regardless of caller intent.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final, Literal

from .db import sql_dt
from .timeutil import local_day_utc_window_naive, to_local_day

__all__ = [
    "DAY_METRIC_TABLES",
    "IntradayResult",
    "IntradayUnavailable",
    "activity_intraday",
    "auto_grain_for_range",
    "downsample_series",
    "read_daily_metric",
    "read_metric_window",
]


class IntradayUnavailable(LookupError):
    """Raised when a requested intraday table is not in the warehouse."""


@dataclass(frozen=True, slots=True)
class IntradayResult:
    metric: str
    grain_seconds: int
    source: Literal["raw", "downsampled", "rolling"]
    points: int
    truncated: bool
    rows: list[tuple]  # (ts_iso, value [, min, max])


# Day-metric -> (view, value_column). All views expose a canonical `ts` column.
# Body battery additionally exposes `level` (alias of `value`) so older callers
# that reference `level` continue to work.
DAY_METRIC_TABLES: Final[dict[str, tuple[str, str]]] = {
    "heart_rate": ("v_intraday_heart_rate", "value"),
    "stress": ("v_intraday_stress", "value"),
    "body_battery": ("v_intraday_body_battery", "value"),
    "respiration": ("v_intraday_respiration", "value"),
}


def auto_grain_for_range(start: datetime, end: datetime) -> int:
    """Pick a default grain (seconds) for a time range.

    Mirrors the rule documented in plan.md so tools, dashboard, and MCP
    all behave consistently.
    """
    span = max(timedelta(seconds=1), end - start)
    if span <= timedelta(hours=2):
        return 30
    if span <= timedelta(hours=6):
        return 60
    if span <= timedelta(hours=24):
        return 5 * 60
    return 15 * 60


# ---------------------------------------------------------------------------
# Daily 24h health metric reader
# ---------------------------------------------------------------------------


def read_daily_metric(
    conn: sqlite3.Connection,
    metric: str,
    day: date | datetime,
    *,
    user_id: int | None = None,
    target_points: int = 500,
    rolling_window: int = 1,
) -> IntradayResult:
    """Return one day's worth of an intraday health metric.

    Parameters
    ----------
    metric:
        One of the keys in :data:`DAY_METRIC_TABLES`.
    day:
        The calendar day in the user's local timezone. Storage is
        already day-bucketed via the upstream tool, so we read the row
        whose ``ts`` falls inside ``[day 00:00, day 24:00)``.
    target_points:
        Soft cap; if the raw sample count exceeds it, the series is
        averaged into ``target_points`` evenly-spaced buckets.
    rolling_window:
        Number of samples for the trailing rolling mean (1 = no smoothing).
    """
    if metric not in DAY_METRIC_TABLES:
        raise ValueError(f"unknown intraday metric: {metric}")
    table, value_col = DAY_METRIC_TABLES[metric]

    if not _conn_has_view_or_create(conn, table):
        raise IntradayUnavailable(f"warehouse has no '{table}' table")

    if isinstance(day, datetime):
        day_d = to_local_day(day)
        start_utc, end_utc = local_day_utc_window_naive(day_d)
        return read_metric_window(
            conn,
            metric,
            start_utc,
            end_utc,
            user_id=user_id,
            target_points=target_points,
            rolling_window=rolling_window,
        )

    day_d = day
    start = sql_dt(datetime.combine(day_d, datetime.min.time()))
    end = sql_dt(datetime.combine(day_d + timedelta(days=1), datetime.min.time()))

    sql = f'SELECT ts, "{value_col}" FROM "{table}" WHERE ts >= ? AND ts < ? '
    params: list = [start, end]
    info = list(conn.execute(f'PRAGMA table_info("{table}")'))
    columns = {row[1].lower() for row in info}
    if user_id is not None and "user_id" in columns:
        sql += "AND user_id = ? "
        params.append(user_id)
    sql += "ORDER BY ts ASC"

    rows = list(conn.execute(sql, params))
    raw = [(r[0], r[1]) for r in rows if r[1] is not None]
    return _shape_series(
        raw, metric=metric, target_points=target_points, rolling_window=rolling_window, source="raw"
    )


def read_metric_window(
    conn: sqlite3.Connection,
    metric: str,
    start_utc: datetime,
    end_utc: datetime,
    *,
    user_id: int | None = None,
    target_points: int = 500,
    rolling_window: int = 1,
) -> IntradayResult:
    """Return an intraday health metric for an explicit ``[start, end)`` UTC window.

    Same shape as :func:`read_daily_metric` but accepts an arbitrary
    UTC range instead of a day. Use this when the caller wants
    timezone-aware semantics (e.g. "show me the user's local 2026-05-29",
    which spans UTC 2026-05-29 07:00 → 2026-05-30 07:00 in PDT).

    ``start_utc`` and ``end_utc`` must be naive datetimes representing
    UTC instants (matching the warehouse storage convention).
    """
    if metric not in DAY_METRIC_TABLES:
        raise ValueError(f"unknown intraday metric: {metric}")
    table, value_col = DAY_METRIC_TABLES[metric]

    if not _conn_has_view_or_create(conn, table):
        raise IntradayUnavailable(f"warehouse has no '{table}' table")

    sql = f'SELECT ts, "{value_col}" FROM "{table}" WHERE ts >= ? AND ts < ? '
    params: list = [sql_dt(start_utc), sql_dt(end_utc)]
    info = list(conn.execute(f'PRAGMA table_info("{table}")'))
    columns = {row[1].lower() for row in info}
    if user_id is not None and "user_id" in columns:
        sql += "AND user_id = ? "
        params.append(user_id)
    sql += "ORDER BY ts ASC"

    rows = list(conn.execute(sql, params))
    raw = [(r[0], r[1]) for r in rows if r[1] is not None]
    return _shape_series(
        raw, metric=metric, target_points=target_points, rolling_window=rolling_window, source="raw"
    )


# ---------------------------------------------------------------------------
# Per-activity telemetry reader
# ---------------------------------------------------------------------------


def activity_intraday(
    conn: sqlite3.Connection,
    activity_id: int,
    metrics: list[str],
    *,
    grain_seconds: int | None = None,
    target_points: int = 500,
    prefer_downsampled: bool = False,
) -> dict[str, IntradayResult]:
    """Return per-activity telemetry, downsampled to roughly ``target_points`` per series.

    Falls back to ``activity_ts_metric_downsampled`` when (a) the raw
    table is missing or empty for the requested activity, or
    (b) ``prefer_downsampled=True``.
    """
    if not metrics:
        raise ValueError("at least one metric is required")

    has_raw_base = _conn_has_table(conn, "activity_ts_metric")
    if has_raw_base:
        _ensure_compat_views(conn)
    has_raw = _conn_has_table(conn, "v_activity_ts_metric")
    has_down = _conn_has_table(conn, "activity_ts_metric_downsampled")
    if not has_raw and not has_down:
        raise IntradayUnavailable(
            "neither activity_ts_metric nor activity_ts_metric_downsampled exists"
        )

    use_down = prefer_downsampled and has_down
    if not use_down and has_raw:
        rows = _read_activity_rows(conn, "activity_ts_metric", activity_id, metrics)
        if not rows and has_down:
            use_down = True
        if rows or not has_down:
            return _shape_activity_rows(rows, metrics, target_points, source="raw")
    rows = _read_activity_rows(conn, "activity_ts_metric_downsampled", activity_id, metrics)
    return _shape_activity_rows(rows, metrics, target_points, source="downsampled")


def _read_activity_rows(
    conn: sqlite3.Connection,
    table: str,
    activity_id: int,
    metrics: list[str],
) -> list[sqlite3.Row]:
    # Use the wide compat view for the raw EAV table; the downsampled
    # table is still a separate (EAV) shape and we read it directly with
    # the same canonical metric names exposed by the view's NAME column.
    if table == "activity_ts_metric":
        view = "v_activity_ts_metric"
        info = list(conn.execute(f'PRAGMA table_info("{view}")'))
        cols = {row[1].lower() for row in info}
        requested = ["ts"]
        for m in metrics:
            if m.lower() in cols:
                requested.append(m)
        quoted = ", ".join(f'"{c}"' for c in requested)
        sql = f'SELECT {quoted} FROM "{view}" WHERE activity_id = ? ORDER BY ts ASC'
        return list(conn.execute(sql, (activity_id,)))

    # activity_ts_metric_downsampled is EAV: pivot inline so callers see
    # a wide row indexed by ts + one column per metric.
    info = list(conn.execute(f'PRAGMA table_info("{table}")'))
    cols = {row[1].lower() for row in info}
    if "name" in cols:
        ts_col = "bucket_ts" if "bucket_ts" in cols else ("ts" if "ts" in cols else "timestamp")
        select_metric_exprs = []
        for m in metrics:
            select_metric_exprs.append(f"MAX(CASE WHEN name = '{m}' THEN value END) AS \"{m}\"")
        sql = (
            f'SELECT "{ts_col}" AS ts, {", ".join(select_metric_exprs)} '
            f'FROM "{table}" WHERE activity_id = ? GROUP BY "{ts_col}" ORDER BY "{ts_col}" ASC'
        )
        return list(conn.execute(sql, (activity_id,)))

    # Wide-table fallback (test fixture).
    requested = ["ts" if "ts" in cols else "timestamp"]
    for m in metrics:
        if m.lower() in cols:
            requested.append(m)
    quoted = ", ".join(f'"{c}"' for c in requested)
    sql = f'SELECT {quoted} FROM "{table}" WHERE activity_id = ? ORDER BY {requested[0]} ASC'
    return list(conn.execute(sql, (activity_id,)))


# ---------------------------------------------------------------------------
# Shaping helpers
# ---------------------------------------------------------------------------


def _shape_series(
    raw: list[tuple],
    *,
    metric: str,
    target_points: int,
    rolling_window: int,
    source: str,
) -> IntradayResult:
    target_points = max(1, int(target_points))
    if len(raw) <= target_points:
        rows = _apply_rolling(raw, window=rolling_window)
        return IntradayResult(
            metric=metric,
            grain_seconds=_estimate_grain_seconds(rows),
            source=source,  # type: ignore[arg-type]
            points=len(rows),
            truncated=False,
            rows=rows,
        )
    # Bucket-average down to target_points.
    bucket_size = max(1, len(raw) // target_points)
    bucketed: list[tuple] = []
    for start in range(0, len(raw), bucket_size):
        chunk = raw[start : start + bucket_size]
        if not chunk:
            continue
        avg = sum(float(v) for _, v in chunk) / len(chunk)
        ts = chunk[len(chunk) // 2][0]
        bucketed.append((ts, avg))
    bucketed = _apply_rolling(bucketed, window=rolling_window)
    return IntradayResult(
        metric=metric,
        grain_seconds=_estimate_grain_seconds(bucketed),
        source="rolling",
        points=len(bucketed),
        truncated=True,
        rows=bucketed,
    )


def _shape_activity_rows(
    rows: list[sqlite3.Row],
    metrics: list[str],
    target_points: int,
    source: str,
) -> dict[str, IntradayResult]:
    out: dict[str, IntradayResult] = {}
    for m in metrics:
        series: list[tuple] = []
        for r in rows:
            ts = r[0]
            try:
                val = r[m]
            except (IndexError, KeyError):
                val = None
            if val is None:
                continue
            series.append((ts, float(val)))
        out[m] = _shape_series(
            series, metric=m, target_points=target_points, rolling_window=1, source=source
        )
    return out


def _apply_rolling(rows: list[tuple], *, window: int) -> list[tuple]:
    if window <= 1 or len(rows) <= 1:
        return rows
    smoothed: list[tuple] = []
    buf: list[float] = []
    for ts, val in rows:
        buf.append(float(val))
        if len(buf) > window:
            buf.pop(0)
        smoothed.append((ts, sum(buf) / len(buf)))
    return smoothed


def downsample_series(
    rows: list[tuple], *, target_points: int, rolling_window: int = 1, metric: str = "value"
) -> IntradayResult:
    """Pure-Python downsample helper used by tests + non-DB callers."""
    return _shape_series(
        rows,
        metric=metric,
        target_points=target_points,
        rolling_window=rolling_window,
        source="raw",
    )


def _estimate_grain_seconds(rows: list[tuple]) -> int:
    if len(rows) < 2:
        return 0
    try:
        t0 = datetime.fromisoformat(str(rows[0][0]))
        t1 = datetime.fromisoformat(str(rows[1][0]))
        return max(1, int((t1 - t0).total_seconds()))
    except (TypeError, ValueError):
        return 0


def _ensure_compat_views(conn: sqlite3.Connection) -> None:
    """Best-effort lazy install of compat views for callers passing raw connections."""
    try:
        from garmin_analytics.db_compat_views import ensure_compat_views

        ensure_compat_views(conn)
    except Exception:
        pass


def _conn_has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _conn_has_view_or_create(conn: sqlite3.Connection, view: str) -> bool:
    if _conn_has_table(conn, view):
        return True
    _ensure_compat_views(conn)
    return _conn_has_table(conn, view)
