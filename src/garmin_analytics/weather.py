"""Best-effort weather context for outdoor activities.

Weather is the single biggest confounder in "are my similar rides
trending faster?" — a 28°C ride at 80% humidity will look slow at the
same heart rate as a 12°C ride. To let analytics adjust for that, we
backfill the **start-point weather** for every outdoor activity from
the free, no-key Open-Meteo Historical Forecast API.

Backfill sends the start latitude and longitude rounded to two decimal
places and the UTC date to Open-Meteo. It does not send route traces.

Module surface
--------------

* ``ensure_weather_table(conn)`` — idempotent ``CREATE TABLE IF NOT
  EXISTS activity_weather (...)``.
* ``backfill_weather(conn, since=None, limit=None, fetcher=...)`` — find
  outdoor activities missing weather rows and fill them. Indoor sports
  (treadmill/indoor cycling) are skipped by family.
* ``WeatherFetcher`` — protocol so tests can inject a fake fetcher
  without hitting the network.
* ``OpenMeteoFetcher`` — concrete client using ``urllib``.

The ``scripts/weather-backfill.ps1`` and ``scripts/sync.ps1`` wrappers
both call into ``backfill_weather`` via ``python -m
garmin_analytics.weather``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final, Protocol

from .config import Config, load_config
from .db import open_writer, sql_dt
from .sport_taxonomy import is_indoor
from .timeutil import UTC, local_day_utc_window_naive, local_today

__all__ = [
    "OpenMeteoFetcher",
    "WeatherFetcher",
    "WeatherReading",
    "activities_missing_weather",
    "backfill_weather",
    "ensure_weather_table",
    "upsert_weather",
]

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)
_OPEN_METEO_URL: Final[str] = "https://archive-api.open-meteo.com/v1/archive"


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


_CREATE_TABLE: Final[str] = """
CREATE TABLE IF NOT EXISTS activity_weather (
    activity_id   INTEGER PRIMARY KEY,
    temp_c        REAL,
    feels_c       REAL,
    humidity_pct  REAL,
    wind_ms       REAL,
    wind_dir_deg  REAL,
    precip_mm     REAL,
    source        TEXT NOT NULL,
    fetched_at    TEXT NOT NULL
);
"""


def ensure_weather_table(conn: sqlite3.Connection) -> None:
    """Create ``activity_weather`` if it doesn't yet exist."""
    conn.execute(_CREATE_TABLE)
    conn.commit()


def _conn_has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _ensure_views(conn: sqlite3.Connection) -> None:
    try:
        from .db_compat_views import ensure_compat_views

        ensure_compat_views(conn)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Data classes & protocol
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WeatherReading:
    temp_c: float | None
    feels_c: float | None
    humidity_pct: float | None
    wind_ms: float | None
    wind_dir_deg: float | None
    precip_mm: float | None
    source: str


class WeatherFetcher(Protocol):
    """Pluggable client so tests can substitute a stub."""

    def fetch(self, lat: float, lon: float, ts: datetime) -> WeatherReading | None: ...


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def upsert_weather(conn: sqlite3.Connection, activity_id: int, reading: WeatherReading) -> None:
    """Insert or replace a single ``activity_weather`` row."""
    conn.execute(
        """
        INSERT INTO activity_weather (
            activity_id, temp_c, feels_c, humidity_pct, wind_ms,
            wind_dir_deg, precip_mm, source, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(activity_id) DO UPDATE SET
            temp_c=excluded.temp_c, feels_c=excluded.feels_c,
            humidity_pct=excluded.humidity_pct, wind_ms=excluded.wind_ms,
            wind_dir_deg=excluded.wind_dir_deg, precip_mm=excluded.precip_mm,
            source=excluded.source, fetched_at=excluded.fetched_at
        """,
        (
            activity_id,
            reading.temp_c,
            reading.feels_c,
            reading.humidity_pct,
            reading.wind_ms,
            reading.wind_dir_deg,
            reading.precip_mm,
            reading.source,
            datetime.now(tz=UTC).isoformat(),
        ),
    )
    conn.commit()


def activities_missing_weather(
    conn: sqlite3.Connection,
    *,
    since: date | None = None,
    limit: int | None = None,
) -> list[sqlite3.Row]:
    """Return outdoor activities lacking an `activity_weather` row.

    Uses ``v_activity`` to get canonical ``activity_id`` + ``start_lat`` /
    ``start_lon`` regardless of the underlying schema flavour. Indoor
    activities are filtered out of the result list because their family
    is indoor.
    """
    _ensure_views(conn)
    if not _conn_has_table(conn, "v_activity"):
        return []
    if not _conn_has_table(conn, "activity_weather"):
        # No backfill has ever run; treat all outdoor activities as missing
        # by skipping the LEFT JOIN entirely.
        sql = (
            "SELECT a.activity_id AS id, a.sport, a.sub_sport, a.start_ts, "
            "a.start_lat AS lat, a.start_lon AS lon "
            "FROM v_activity a "
            "WHERE a.start_lat IS NOT NULL AND a.start_lon IS NOT NULL"
        )
    else:
        sql = (
            "SELECT a.activity_id AS id, a.sport, a.sub_sport, a.start_ts, "
            "a.start_lat AS lat, a.start_lon AS lon "
            "FROM v_activity a "
            "LEFT JOIN activity_weather w ON w.activity_id = a.activity_id "
            "WHERE w.activity_id IS NULL "
            "AND a.start_lat IS NOT NULL AND a.start_lon IS NOT NULL"
        )

    params: list[Any] = []
    if since is not None:
        start_utc, _ = local_day_utc_window_naive(since)
        sql += " AND datetime(a.start_ts) >= datetime(?)"
        params.append(sql_dt(start_utc))
    sql += " ORDER BY a.start_ts DESC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)

    rows = list(conn.execute(sql, params))
    return [row for row in rows if not is_indoor(row["sport"], row["sub_sport"])]


# ---------------------------------------------------------------------------
# Fetcher
# ---------------------------------------------------------------------------


class OpenMeteoFetcher:
    """Concrete fetcher for Open-Meteo's free archive endpoint."""

    def __init__(self, *, timeout: float = 10.0) -> None:
        self._timeout = timeout

    def fetch(self, lat: float, lon: float, ts: datetime) -> WeatherReading | None:
        ts = ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=UTC)
        target_day = ts.date().isoformat()
        params: Mapping[str, Any] = {
            "latitude": round(lat, 2),  # privacy: <~1km resolution
            "longitude": round(lon, 2),
            "start_date": target_day,
            "end_date": target_day,
            "hourly": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "relative_humidity_2m",
                    "wind_speed_10m",
                    "wind_direction_10m",
                    "precipitation",
                ]
            ),
            "wind_speed_unit": "ms",
            "timezone": "UTC",
        }
        query = urllib.parse.urlencode(params)
        url = f"{_OPEN_METEO_URL}?{query}"
        try:
            with urllib.request.urlopen(url, timeout=self._timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _LOGGER.warning("Open-Meteo fetch failed for %s: %s", ts, exc)
            return None

        return _reading_from_payload(payload, ts)


def _reading_from_payload(payload: dict[str, Any], ts: datetime) -> WeatherReading | None:
    hourly = payload.get("hourly") or {}
    times: list[str] = hourly.get("time") or []
    if not times:
        return None
    target = ts.strftime("%Y-%m-%dT%H:00")
    idx = None
    for i, t in enumerate(times):
        if t == target:
            idx = i
            break
    if idx is None:
        # Pick the closest hour we did get.
        idx = min(range(len(times)), key=lambda i: abs(_diff_minutes(times[i], target)))

    def pick(key: str) -> float | None:
        values = hourly.get(key) or []
        if 0 <= idx < len(values):
            v = values[idx]
            return float(v) if v is not None else None
        return None

    return WeatherReading(
        temp_c=pick("temperature_2m"),
        feels_c=pick("apparent_temperature"),
        humidity_pct=pick("relative_humidity_2m"),
        wind_ms=pick("wind_speed_10m"),
        wind_dir_deg=pick("wind_direction_10m"),
        precip_mm=pick("precipitation"),
        source="open-meteo",
    )


def _diff_minutes(a: str, b: str) -> int:
    fmt = "%Y-%m-%dT%H:%M"
    try:
        return int(
            abs((datetime.strptime(a, fmt) - datetime.strptime(b, fmt)).total_seconds() / 60)
        )
    except ValueError:
        return 10_000


# ---------------------------------------------------------------------------
# Backfill driver
# ---------------------------------------------------------------------------


def backfill_weather(
    *,
    conn: sqlite3.Connection,
    fetcher: WeatherFetcher | None = None,
    since: date | None = None,
    limit: int | None = None,
) -> dict[str, int]:
    """Fill `activity_weather` for outdoor activities lacking a row.

    Returns ``{candidates, fetched, written, skipped}``.
    """
    ensure_weather_table(conn)
    fetcher = fetcher or OpenMeteoFetcher()

    candidates = activities_missing_weather(conn, since=since, limit=limit)
    fetched = 0
    written = 0
    skipped = 0
    failed = 0

    for row in candidates:
        ts_str = row["start_ts"]
        try:
            ts = datetime.fromisoformat(ts_str)
        except ValueError:
            skipped += 1
            continue
        reading = fetcher.fetch(float(row["lat"]), float(row["lon"]), ts)
        fetched += 1
        if reading is None:
            failed += 1
            skipped += 1
            continue
        upsert_weather(conn, int(row["id"]), reading)
        written += 1

    return {
        "candidates": len(candidates),
        "fetched": fetched,
        "written": written,
        "skipped": skipped,
        "failed": failed,
    }


# ---------------------------------------------------------------------------
# CLI entry — `python -m garmin_analytics.weather`
# ---------------------------------------------------------------------------


def _main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="garmin_analytics.weather",
        description=(
            "Backfill weather from https://open-meteo.com/ using outdoor activity start "
            "coordinates rounded to two decimals and UTC dates. Disable with [weather] enabled=false."
        ),
    )
    parser.add_argument(
        "--since-days",
        type=int,
        default=None,
        help="Only consider activities from the last N days.",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="Maximum activities to backfill in one run."
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    cfg: Config = load_config()
    if not cfg.weather.enabled:
        print("[weather] disabled in config; skipping.")
        return 0

    since = None
    if args.since_days is not None:
        since = local_today(cfg) - timedelta(days=args.since_days)

    conn = open_writer(cfg.db_path)
    try:
        stats = backfill_weather(conn=conn, since=since, limit=args.limit)
    finally:
        conn.close()
    print(
        f"[weather] candidates={stats['candidates']} fetched={stats['fetched']} "
        f"written={stats['written']} skipped={stats['skipped']} failed={stats['failed']}"
    )
    if stats["failed"]:
        return 3 if stats["written"] else 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_main())
