"""Meta / housekeeping MCP tools (ping, version, zones, last-sync status).

These are the cheap, no-DB-side-effect tools that ``scripts/doctor.ps1``
calls to verify the server is responsive, and that the LLM can use to
ground its other queries with context like "when was the warehouse last
synced" or "what HR zones are in effect".
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from garmin_analytics import db as db_mod
from garmin_analytics.config import Config, load_config
from garmin_analytics.logging_setup import read_last_sync_status
from garmin_analytics.timeutil import localize_fields, user_tz
from garmin_analytics.units import kg_to, labeled
from garmin_analytics.zones import HRZones, default_hr_zones

__all__ = [
    "garmin_ping",
    "garmin_version",
    "get_current_zones",
    "last_sync_status",
]


def garmin_ping(*, config: Config | None = None) -> dict[str, Any]:
    """Return ``{ok: True, ts: <ISO local now>}`` for liveness checks.

    Use when verifying the MCP server is reachable (e.g. ``doctor.ps1``).
    Do NOT use for any data analysis.
    """
    return {"ok": True, "ts": datetime.now(tz=user_tz(config)).isoformat()}


def garmin_version() -> dict[str, Any]:
    """Return server, schema, and ``garmin-health-data`` version info.

    Use when debugging tool/version mismatches.
    """

    def _safe_ver(pkg: str) -> str | None:
        try:
            return version(pkg)
        except PackageNotFoundError:
            return None

    return {
        "garmin_analytics": _safe_ver("garmin-analytics") or "0.0.0+dev",
        "garmin_health_data": _safe_ver("garmin-health-data"),
        "fastmcp": _safe_ver("fastmcp"),
        "python": _safe_ver("python") or None,
    }


def get_current_zones(
    conn: sqlite3.Connection,
    *,
    config: Config | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Return the user's current HR + power zones with effective dates.

    Use when the LLM is about to interpret zone-based metrics
    (polarization, time-in-zone, IF) and needs to know the thresholds.
    """
    cfg = config or load_config()
    zones: HRZones | None = None
    max_hr: int | None = None
    lthr: int | None = None
    ftp: int | None = None
    weight_kg: float | None = None
    effective_from: str | None = None

    if _has_table(conn, "user_profile"):
        cols = _columns(conn, "user_profile")
        select_cols = [
            c
            for c in (
                "max_hr",
                "lthr",
                "lactate_threshold_heart_rate",
                "lactate_threshold_hr",
                "ftp_watts",
                "ftp",
                "weight_kg",
            )
            if c in cols
        ]
        if select_cols:
            sql = f"SELECT {', '.join(select_cols)} FROM user_profile"
            params: list = []
            if user_id is not None and "user_id" in cols:
                sql += " WHERE user_id = ?"
                params.append(user_id)
            if "latest" in cols:
                sql += " ORDER BY latest DESC"
            sql += " LIMIT 1"
            row = conn.execute(sql, params).fetchone()
            if row is not None:
                if "max_hr" in select_cols and row["max_hr"] is not None:
                    max_hr = int(row["max_hr"])
                lthr = next(
                    (
                        int(row[k])
                        for k in ("lactate_threshold_heart_rate", "lthr", "lactate_threshold_hr")
                        if k in cols and row[k]
                    ),
                    None,
                )
                ftp = next(
                    (int(row[k]) for k in ("ftp_watts", "ftp") if k in cols and row[k]), None
                )
                if "weight_kg" in select_cols and row["weight_kg"] is not None:
                    weight_kg = float(row["weight_kg"])

    if max_hr and lthr:
        zones = default_hr_zones(max_hr=max_hr, lthr=lthr)
        effective_from = "user_profile (current)"

    out: dict[str, Any] = {
        "max_hr": max_hr,
        "lthr": lthr,
        "ftp_watts": ftp,
        "weight_kg": weight_kg,
        "weight": labeled(kg_to(weight_kg, cfg.units.weight), cfg.units.weight)
        if weight_kg is not None
        else None,
        "units": {"weight_kg": "kg", "ftp_watts": "W", "lthr": "bpm", "max_hr": "bpm"},
        "effective_from": effective_from,
        "hr_zones": None,
        "power_zones": None,
    }
    if zones is not None:
        zone_names = ("Z1 Recovery", "Z2 Endurance", "Z3 Tempo", "Z4 Threshold", "Z5 VO2max")
        hr_zone_payload: list[dict[str, Any]] = []
        prev = zones.resting_hr
        for i, upper in enumerate(zones.bounds):
            hr_zone_payload.append(
                {
                    "zone": i + 1,
                    "name": zone_names[i],
                    "low_bpm": int(prev),
                    "high_bpm": int(upper),
                }
            )
            prev = upper + 1
        out["hr_zones"] = hr_zone_payload
    if ftp:
        out["power_zones"] = _coggan_power_zones(ftp)
    return out


def last_sync_status(*, config: Config | None = None) -> dict[str, Any]:
    """Return the contents of ``<data_dir>/last_sync.json`` or a "missing" stub.

    Use when answering questions about freshness of the data. The MCP
    server SHOULD call this and warn the user if data is more than 24h
    old when they ask about "recent" or "this week" trends.
    """
    payload = read_last_sync_status(config=config)
    if payload is None:
        return {"present": False, "status": "missing", "ts": None}
    payload = dict(payload)
    payload["present"] = True
    return localize_fields(payload, config, "ts")


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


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


def _coggan_power_zones(ftp: int) -> list[dict[str, Any]]:
    """Standard 7-zone Coggan power zones as percentages of FTP."""
    bands = [
        ("Z1 Active Recovery", 0.00, 0.55),
        ("Z2 Endurance", 0.55, 0.75),
        ("Z3 Tempo", 0.75, 0.90),
        ("Z4 Lactate Threshold", 0.90, 1.05),
        ("Z5 VO2max", 1.05, 1.20),
        ("Z6 Anaerobic Capacity", 1.20, 1.50),
        ("Z7 Neuromuscular", 1.50, 99.0),
    ]
    return [
        {
            "zone": i + 1,
            "name": name,
            "low_watts": round(ftp * lo),
            "high_watts": round(ftp * hi) if hi < 99 else None,
            "pct_ftp_low": round(lo * 100),
            "pct_ftp_high": round(hi * 100) if hi < 99 else None,
        }
        for i, (name, lo, hi) in enumerate(bands)
    ]


# Re-export db_mod so the server module can stitch helpers cleanly.
_ = db_mod
