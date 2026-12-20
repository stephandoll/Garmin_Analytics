"""Historical HR + power training zones resolved at a point in time.

Garmin updates a user's zones over time (after a hard test, after a
season layoff, etc.). Polarization, TRIMP, and power-zone distribution
analytics must use the zones that were **actually in effect on the
activity's date**, not whatever zones the user has set today —
otherwise a 6-month-old ride in Z3 might look like Z4 when re-analyzed.

This module resolves "zones at date D" using whatever history is in the
`user_profile` (and, when available, the upstream `training_load` table
which stores threshold history). The selection rule is simple: the most
recent zone snapshot whose effective date is ``<= D``. If no snapshot
exists yet, fall back to the user's current values.

The shape is intentionally small so analytics and MCP have one source
of truth. The MCP tool ``get_current_zones()`` lives in
``garmin_mcp/tools/meta_tools.py`` and just calls :func:`zones_at`.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

from .timeutil import to_local_day

__all__ = [
    "HRZones",
    "PowerZones",
    "Zones",
    "ZonesError",
    "default_hr_zones",
    "default_power_zones",
    "zones_at",
]


class ZonesError(RuntimeError):
    """Raised when zones cannot be resolved from the warehouse."""


# Canonical 5-zone HR boundaries as % of LTHR (lactate threshold HR).
# Garmin uses these defaults; users can override per profile.
_HR_DEFAULT_PCT_LTHR: Final[tuple[float, ...]] = (0.85, 0.89, 0.94, 1.00, 1.05)

# Canonical 7-zone power boundaries as % of FTP (Coggan model).
_POWER_DEFAULT_PCT_FTP: Final[tuple[float, ...]] = (0.55, 0.75, 0.90, 1.05, 1.20, 1.50, 999.0)


@dataclass(frozen=True, slots=True)
class HRZones:
    """5-zone HR model. ``bounds[i]`` is the upper bound of zone i+1."""

    max_hr: int
    resting_hr: int
    lthr: int
    bounds: tuple[int, int, int, int, int]
    effective_date: date | None = None

    def zone_for(self, bpm: float) -> int:
        for i, upper in enumerate(self.bounds):
            if bpm <= upper:
                return i + 1
        return 5


@dataclass(frozen=True, slots=True)
class PowerZones:
    """7-zone Coggan model. ``bounds[i]`` is the upper bound of zone i+1."""

    ftp: int
    bounds: tuple[int, int, int, int, int, int, int]
    effective_date: date | None = None

    def zone_for(self, watts: float) -> int:
        for i, upper in enumerate(self.bounds):
            if watts <= upper:
                return i + 1
        return 7


@dataclass(frozen=True, slots=True)
class Zones:
    hr: HRZones | None
    power: PowerZones | None


def default_hr_zones(max_hr: int, lthr: int, resting_hr: int = 60) -> HRZones:
    """Compute Garmin-style 5-zone HR boundaries from a max + LTHR."""
    bounds = tuple(round(lthr * pct) for pct in _HR_DEFAULT_PCT_LTHR)
    return HRZones(
        max_hr=max_hr,
        resting_hr=resting_hr,
        lthr=lthr,
        bounds=bounds,  # type: ignore[arg-type]
    )


def default_power_zones(ftp: int) -> PowerZones:
    """Compute Coggan 7-zone power boundaries from FTP."""
    bounds_list = [round(ftp * pct) for pct in _POWER_DEFAULT_PCT_FTP]
    # Last bound is the "neuromuscular" ceiling — keep it absurdly high.
    bounds_list[-1] = max(bounds_list[-1], ftp * 4)
    return PowerZones(ftp=ftp, bounds=tuple(bounds_list))  # type: ignore[arg-type]


def zones_at(
    conn: sqlite3.Connection,
    on_date: date | datetime,
    *,
    user_id: int | None = None,
) -> Zones:
    """Return the HR + power zones in effect on ``on_date``.

    Order of preference for each zone type:

    1. A historical row in ``training_load`` (when present) whose date
       is the latest ``<=`` ``on_date``.
    2. The user's current values in ``user_profile``.
    3. ``None`` if neither table is available.
    """
    if isinstance(on_date, datetime):
        on_date = to_local_day(on_date)

    hr = _hr_zones_at(conn, on_date, user_id)
    power = _power_zones_at(conn, on_date, user_id)
    return Zones(hr=hr, power=power)


def _conn_has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _hr_zones_at(
    conn: sqlite3.Connection,
    on_date: date,
    user_id: int | None,
) -> HRZones | None:
    if not _conn_has_table(conn, "user_profile"):
        return None
    row = _fetch_user_profile(conn, user_id)
    if row is None:
        return None
    max_hr = _row_int(row, "max_hr")
    lthr = (
        _row_int(row, "lactate_threshold_heart_rate")
        or _row_int(row, "lthr")
        or _row_int(row, "lactate_threshold_hr")
    )
    rhr = _row_int(row, "resting_hr") or 60
    if max_hr is None or lthr is None:
        return None
    # Historical override from training_load.
    if _conn_has_table(conn, "training_load"):
        hist_lthr = _fetch_history_threshold(conn, "lthr", on_date, user_id)
        if hist_lthr is not None:
            lthr = int(hist_lthr)
    zones = default_hr_zones(max_hr, lthr, rhr)
    return HRZones(
        max_hr=zones.max_hr,
        resting_hr=zones.resting_hr,
        lthr=zones.lthr,
        bounds=zones.bounds,
        effective_date=on_date,
    )


def _power_zones_at(
    conn: sqlite3.Connection,
    on_date: date,
    user_id: int | None,
) -> PowerZones | None:
    if not _conn_has_table(conn, "user_profile"):
        return None
    row = _fetch_user_profile(conn, user_id)
    if row is None:
        return None
    ftp = _row_int(row, "ftp_watts") or _row_int(row, "ftp")
    if ftp is None:
        return None
    if _conn_has_table(conn, "training_load"):
        hist_ftp = _fetch_history_threshold(conn, "ftp", on_date, user_id)
        if hist_ftp is not None:
            ftp = int(hist_ftp)
    zones = default_power_zones(ftp)
    return PowerZones(ftp=zones.ftp, bounds=zones.bounds, effective_date=on_date)


def _fetch_user_profile(conn: sqlite3.Connection, user_id: int | None) -> sqlite3.Row | None:
    order = (
        " ORDER BY latest DESC"
        if any(row[1] == "latest" for row in conn.execute("PRAGMA table_info(user_profile)"))
        else ""
    )
    if user_id is None:
        return conn.execute(f"SELECT * FROM user_profile{order} LIMIT 1").fetchone()
    return conn.execute(
        f"SELECT * FROM user_profile WHERE user_id = ?{order} LIMIT 1", (user_id,)
    ).fetchone()


def _fetch_history_threshold(
    conn: sqlite3.Connection,
    column: str,
    on_date: date,
    user_id: int | None,
) -> float | None:
    info = list(conn.execute("PRAGMA table_info(training_load)"))
    available = {row[1].lower() for row in info}
    if column.lower() not in available:
        return None

    quoted_col = column.replace('"', '""')
    where = [f'"{quoted_col}" IS NOT NULL', '"date" <= ?']
    params: list = [on_date.isoformat()]
    if user_id is not None and "user_id" in available:
        where.append('"user_id" = ?')
        params.append(user_id)
    sql = (
        f'SELECT "{quoted_col}" FROM training_load WHERE '
        + " AND ".join(where)
        + ' ORDER BY "date" DESC LIMIT 1'
    )
    row = conn.execute(sql, params).fetchone()
    return float(row[0]) if row is not None else None


def _row_int(row: sqlite3.Row, key: str) -> int | None:
    try:
        value = row[key]
    except (IndexError, KeyError):
        return None
    if value is None:
        return None
    return int(value)
