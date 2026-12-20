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

import math
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby, pairwise
from statistics import median
from typing import Final, Literal

from .config import Config
from .db import sql_dt
from .db_compat_views import EAV_NAME_MAP
from .timeutil import local_day_utc_window_naive, parse_instant, to_local_day, user_tz

__all__ = [
    "DAY_METRIC_TABLES",
    "IntradayResult",
    "IntradayUnavailable",
    "activity_intraday",
    "auto_grain_for_range",
    "downsample_series",
    "metric_days",
    "read_daily_metric",
    "read_metric_window",
    "stress_zone_minutes",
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
    target_points: int | None = 500,
    rolling_window: int = 1,
    config: Config | None = None,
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
    local_date = to_local_day(day, config) if isinstance(day, datetime) else day
    start, end = local_day_utc_window_naive(local_date, config)
    return read_metric_window(
        conn,
        metric,
        start,
        end,
        user_id=user_id,
        target_points=target_points,
        rolling_window=rolling_window,
    )


def read_metric_window(
    conn: sqlite3.Connection,
    metric: str,
    start_utc: datetime,
    end_utc: datetime,
    *,
    user_id: int | None = None,
    target_points: int | None = 500,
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

    # Bare timestamp bounds use the index. The second check also handles legacy
    # ISO timestamps with a T separator and explicit offsets at the edges.
    sql = (
        f'SELECT ts, "{value_col}" FROM "{table}" WHERE ts >= ? AND ts < ? '
        "AND datetime(ts) >= datetime(?) AND datetime(ts) < datetime(?) "
    )
    params: list = [
        (start_utc.date() - timedelta(days=1)).isoformat(),
        (end_utc.date() + timedelta(days=2)).isoformat(),
        sql_dt(start_utc),
        sql_dt(end_utc),
    ]
    info = list(conn.execute(f'PRAGMA table_info("{table}")'))
    columns = {row[1].lower() for row in info}
    if user_id is not None and "user_id" in columns:
        sql += "AND user_id = ? "
        params.append(user_id)
    sql += "ORDER BY ts ASC"

    raw = [(r[0], r[1]) for r in conn.execute(sql, params) if r[1] is not None]
    return _shape_series(
        raw,
        metric=metric,
        target_points=len(raw) if target_points is None else target_points,
        rolling_window=rolling_window,
        source="raw",
    )


def metric_days(
    conn: sqlite3.Connection,
    metric: str,
    start: date,
    end: date,
    *,
    config: Config | None = None,
    user_id: int | None = None,
) -> dict[date, list[tuple]]:
    """Group one indexed range read by local day, without smoothing."""
    start_utc, _ = local_day_utc_window_naive(start, config)
    _, end_utc = local_day_utc_window_naive(end, config)
    try:
        result = read_metric_window(
            conn, metric, start_utc, end_utc, user_id=user_id, target_points=None
        )
    except IntradayUnavailable:
        return {}
    zone = user_tz(config)
    groups: dict[date, list[tuple]] = defaultdict(list)
    for ts, value in result.rows:
        groups[parse_instant(ts).astimezone(zone).date()].append((ts, value))
    return dict(groups)


def stress_zone_minutes(rows: list[tuple]) -> dict[str, float]:
    """Estimate coverage at the observed cadence, without filling recording gaps."""
    bands = {"rest": 0.0, "low": 0.0, "medium": 0.0, "high": 0.0}
    times = [parse_instant(ts) for ts, _ in rows]
    gaps = [(b - a).total_seconds() for a, b in pairwise(times)]
    regular = [gap for gap in gaps if 0 < gap <= 1200]
    cadence = median(regular) if regular else 180.0
    for (_, value), gap in zip(rows, [*gaps, cadence], strict=True):
        if value is None or not 0 <= value <= 100:
            continue
        band = (
            "rest" if value <= 25 else "low" if value <= 50 else "medium" if value <= 75 else "high"
        )
        bands[band] += max(0, min(gap, cadence)) / 60.0
    return {band: round(minutes, 1) for band, minutes in bands.items()}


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
    unknown = set(metrics) - EAV_NAME_MAP.keys()
    if unknown:
        raise ValueError(f"Unknown activity metrics: {sorted(unknown)}")
    if grain_seconds is not None and grain_seconds <= 0:
        raise ValueError("grain_seconds must be positive")

    has_raw_base = _conn_has_table(conn, "activity_ts_metric")
    if has_raw_base:
        _ensure_compat_views(conn)
    has_raw = _conn_has_table(conn, "v_activity_ts_metric")
    has_down = _conn_has_table(conn, "activity_ts_metric_downsampled")
    if not has_raw and not has_down:
        raise IntradayUnavailable(
            "neither activity_ts_metric nor activity_ts_metric_downsampled exists"
        )

    sources = [("activity_ts_metric", has_raw), ("activity_ts_metric_downsampled", has_down)]
    if prefer_downsampled:
        sources.reverse()
    result: dict[str, IntradayResult] = {}
    for table, available in sources:
        if not available:
            continue
        needed = [m for m in metrics if m not in result or not result[m].rows]
        if not needed:
            break
        rows = _read_activity_rows(conn, table, activity_id, needed)
        if rows:
            source = "raw" if table == "activity_ts_metric" else "downsampled"
            result.update(_shape_activity_rows(rows, needed, target_points, source, grain_seconds))
    for metric in metrics:
        result.setdefault(metric, IntradayResult(metric, 0, "raw", 0, False, []))
    return result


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
        if "bucket_seconds" in cols:
            select_metric_exprs.append("MAX(bucket_seconds) AS bucket_seconds")
        for m in metrics:
            names = ", ".join(f"'{name}'" for name in EAV_NAME_MAP[m])
            for column, agg, suffix in (
                ("value", "MAX", ""),
                ("min_value", "MIN", "_min"),
                ("max_value", "MAX", "_max"),
            ):
                if column in cols:
                    select_metric_exprs.append(
                        f'{agg}(CASE WHEN name IN ({names}) THEN {column} END) AS "{m}{suffix}"'
                    )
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
    source: Literal["raw", "downsampled"],
    grain_seconds: int | None = None,
    native_seconds: int | None = None,
) -> IntradayResult:
    target_points = max(1, int(target_points))
    native = native_seconds or _estimate_grain_seconds(raw)
    if not raw or (len(raw) <= target_points and grain_seconds is None):
        rows = _apply_rolling(raw, window=rolling_window)
        return IntradayResult(
            metric=metric,
            grain_seconds=native,
            source=source,
            points=len(rows),
            truncated=False,
            rows=rows,
        )
    first = parse_instant(raw[0][0])
    elapsed = (parse_instant(raw[-1][0]) - first).total_seconds()
    width = max(1, native_seconds or 0, grain_seconds or 0, math.floor(elapsed / target_points) + 1)

    def bucket(row: tuple) -> int:
        return int((parse_instant(row[0]) - first).total_seconds() // width)

    bucketed: list[tuple] = []
    for _, group in groupby(raw, key=bucket):
        chunk = list(group)
        avg = sum(float(r[1]) for r in chunk) / len(chunk)
        ts = chunk[len(chunk) // 2][0]
        if len(chunk[0]) >= 4:
            bucketed.append((ts, avg, min(r[2] for r in chunk), max(r[3] for r in chunk)))
        else:
            bucketed.append((ts, avg))
    bucketed = _apply_rolling(bucketed, window=rolling_window)
    return IntradayResult(
        metric=metric,
        grain_seconds=max(width, native) if len(bucketed) == len(raw) else width,
        source=source,
        points=len(bucketed),
        truncated=len(bucketed) < len(raw),
        rows=bucketed,
    )


def _shape_activity_rows(
    rows: list[sqlite3.Row],
    metrics: list[str],
    target_points: int,
    source: Literal["raw", "downsampled"],
    grain_seconds: int | None,
) -> dict[str, IntradayResult]:
    out: dict[str, IntradayResult] = {}
    keys = set(rows[0].keys())
    native = (
        int(rows[0]["bucket_seconds"])
        if "bucket_seconds" in keys and rows[0]["bucket_seconds"]
        else None
    )
    if grain_seconds is None and source == "raw" and len(rows) > target_points:
        grain_seconds = auto_grain_for_range(parse_instant(rows[0][0]), parse_instant(rows[-1][0]))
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
            if f"{m}_min" in keys and f"{m}_max" in keys:
                lo, hi = r[f"{m}_min"], r[f"{m}_max"]
                series.append(
                    (
                        ts,
                        float(val),
                        float(lo if lo is not None else val),
                        float(hi if hi is not None else val),
                    )
                )
            else:
                series.append((ts, float(val)))
        out[m] = _shape_series(
            series,
            metric=m,
            target_points=target_points,
            rolling_window=1,
            source=source,
            grain_seconds=grain_seconds,
            native_seconds=native,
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
        times = [parse_instant(row[0]) for row in rows[:100]]
        return max(1, int(median((b - a).total_seconds() for a, b in pairwise(times))))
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
