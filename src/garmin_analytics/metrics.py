"""Fitness, training-load, and effort metrics computed from the warehouse.

Implements the established models the dashboard + MCP rely on:

* **Performance management** -- CTL (Chronic Training Load, 42-day EWMA
  of TSS), ATL (Acute Training Load, 7-day EWMA), TSB (Training Stress
  Balance = yesterday's CTL - yesterday's ATL).
* **TRIMP** -- Banister TRIMP per activity from HR zones.
* **Aerobic decoupling** -- first-half vs second-half EF (HR / pace
  ratio) on steady efforts.
* **Polarization** — share of time in Z1+Z2 vs Z3 vs Z4+Z5 over a
  rolling window.
* **Power metrics** — NP, IF, TSS, peak-best-by-duration (PD curve).

All functions are pure (operate on iterables of dataclasses or
DataFrames) so they are unit-testable without touching SQLite.
The DB-backed helpers compose these primitives on top of
``queries.py``.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .config import Config
from .db import sql_dt
from .timeutil import local_day_utc_window_naive, to_local_day
from .zones import HRZones, default_hr_zones

__all__ = [
    "CTL_ATL_WARMUP_DAYS",
    "DecouplingResult",
    "PowerDurationCurve",
    "PowerSummary",
    "TrainingLoadSeries",
    "aerobic_decoupling",
    "compute_ctl_atl_tsb",
    "normalized_power",
    "polarization_zones",
    "power_duration_curve",
    "power_summary",
    "slice_series_from",
    "training_load_series",
    "trimp_for_activity",
    "tss_from_power",
    "weekly_distance_by_sport",
]


# ---------------------------------------------------------------------------
# Performance management (CTL / ATL / TSB)
# ---------------------------------------------------------------------------

# Days of training-load history used to seed the CTL/ATL EWMAs for the Event
# Readiness *projection*, whose load map mixes actual past load with planned
# future workouts and so cannot simply seed from the earliest activity the
# way ``training_load_series`` does. CTL's 42-day time constant means a cold
# (zero) seed keeps biasing the curve for several time constants; 365 days
# drives that bias below ~0.02 % of steady state, so the projected CTL/TSB
# line up with the warmed-up actual values shown elsewhere.
CTL_ATL_WARMUP_DAYS = 365


@dataclass(frozen=True, slots=True)
class TrainingLoadSeries:
    dates: tuple[date, ...]
    ctl: tuple[float, ...]
    atl: tuple[float, ...]
    tsb: tuple[float, ...]


def compute_ctl_atl_tsb(
    daily_load: dict[date, float],
    *,
    ctl_tau: int = 42,
    atl_tau: int = 7,
    start: date | None = None,
    end: date | None = None,
) -> TrainingLoadSeries:
    """Return the (CTL, ATL, TSB) time-series given a daily training-load map.

    ``daily_load`` is keyed by day; missing days are treated as zero.
    The EWMA uses the standard ``alpha = 1 - exp(-1/tau)`` smoothing.
    """
    if not daily_load and (start is None or end is None):
        return TrainingLoadSeries((), (), (), ())

    days = sorted(daily_load)
    if start is None:
        start = days[0]
    if end is None:
        end = days[-1] if days else start
    if end < start:
        raise ValueError("end must be on/after start")

    alpha_c = 1.0 - math.exp(-1.0 / ctl_tau)
    alpha_a = 1.0 - math.exp(-1.0 / atl_tau)

    out_dates: list[date] = []
    ctl_vals: list[float] = []
    atl_vals: list[float] = []
    tsb_vals: list[float] = []
    ctl = 0.0
    atl = 0.0
    prev_ctl = 0.0
    prev_atl = 0.0

    cur = start
    while cur <= end:
        load = float(daily_load.get(cur, 0.0))
        ctl = alpha_c * load + (1.0 - alpha_c) * ctl
        atl = alpha_a * load + (1.0 - alpha_a) * atl
        out_dates.append(cur)
        ctl_vals.append(ctl)
        atl_vals.append(atl)
        # TSB compares yesterday's CTL to yesterday's ATL (per Coggan).
        tsb_vals.append(prev_ctl - prev_atl)
        prev_ctl, prev_atl = ctl, atl
        cur += timedelta(days=1)

    return TrainingLoadSeries(
        dates=tuple(out_dates),
        ctl=tuple(ctl_vals),
        atl=tuple(atl_vals),
        tsb=tuple(tsb_vals),
    )


def slice_series_from(series: TrainingLoadSeries, start: date) -> TrainingLoadSeries:
    """Return the sub-series limited to dates on/after ``start``.

    Used to drop the warm-up prefix after the EWMAs have been charged so
    callers only see their requested ``[start, end]`` window.
    """
    idx = next((i for i, d in enumerate(series.dates) if d >= start), None)
    if idx is None:
        return TrainingLoadSeries((), (), (), ())
    return TrainingLoadSeries(
        dates=series.dates[idx:],
        ctl=series.ctl[idx:],
        atl=series.atl[idx:],
        tsb=series.tsb[idx:],
    )


def training_load_series(
    conn: sqlite3.Connection,
    *,
    start: date,
    end: date,
    user_id: int | None = None,
    warmup_days: int | None = None,
    config: Config | None = None,
) -> TrainingLoadSeries:
    """Compute (CTL, ATL, TSB) from the warehouse's training-load column.

    The EWMAs are seeded from history *before* ``start`` so the returned
    CTL/ATL/TSB are independent of the requested window length. Without this
    a short window (e.g. a 14-day weekly review) reports a much lower CTL
    than a long window (e.g. a 180-day fitness chart) for the very same day,
    purely because the 42-day EWMA had not finished charging.

    ``warmup_days`` controls the seed origin:

    * ``None`` (default) -- seed from the earliest available activity, so
      CTL/ATL/TSB for any calendar day are a pure function of the data and
      are *identical* across every page/tool regardless of window.
    * an ``int`` -- cap the warm-up to that many days before ``start``
      (``0`` reproduces the raw, cold-seeded series; used in tests).
    """
    _ensure_views(conn)
    if not _conn_has_view(conn, "v_activity"):
        return TrainingLoadSeries((), (), (), ())
    if end < start:
        raise ValueError("end must be on/after start")

    info = list(conn.execute("PRAGMA table_info(v_activity)"))
    cols = {row[1].lower() for row in info}

    _, fetch_end_utc = local_day_utc_window_naive(end, config)
    sql = (
        "SELECT start_ts, COALESCE(training_load, 0) AS load FROM v_activity "
        "WHERE datetime(start_ts) < datetime(?)"
    )
    params: list = [sql_dt(fetch_end_utc)]
    if warmup_days is not None:
        warmup_start = start - timedelta(days=max(0, int(warmup_days)))
        fetch_start_utc, _ = local_day_utc_window_naive(warmup_start, config)
        sql += " AND datetime(start_ts) >= datetime(?)"
        params.append(sql_dt(fetch_start_utc))
    if user_id is not None and "user_id" in cols:
        sql += " AND user_id = ?"
        params.append(user_id)

    daily: dict[date, float] = {}
    for ts_raw, load in conn.execute(sql, params):
        day = _local_day_from_db_ts(ts_raw, config)
        if day is not None:
            daily[day] = daily.get(day, 0.0) + float(load or 0.0)

    # Seed the EWMAs from the earliest day that carries load (or the window
    # start when there is nothing earlier), then drop the warm-up prefix.
    seed_start = start
    if daily:
        seed_start = min(seed_start, min(daily))
    full = compute_ctl_atl_tsb(daily, start=seed_start, end=end)
    return slice_series_from(full, start)


# ---------------------------------------------------------------------------
# TRIMP
# ---------------------------------------------------------------------------


def trimp_for_activity(
    avg_hr: float,
    duration_min: float,
    *,
    rest_hr: int,
    max_hr: int,
    sex: str = "male",
) -> float:
    """Banister TRIMP = duration * HRR * 0.64 * exp(b * HRR).

    ``sex`` selects the Banister exponent: 1.92 (male) or 1.67 (female).
    """
    if max_hr <= rest_hr:
        return 0.0
    hrr = (float(avg_hr) - rest_hr) / (max_hr - rest_hr)
    hrr = max(0.0, min(hrr, 1.0))
    b = 1.92 if sex.lower().startswith("m") else 1.67
    return float(duration_min) * hrr * 0.64 * math.exp(b * hrr)


# ---------------------------------------------------------------------------
# Aerobic decoupling
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DecouplingResult:
    first_half_ef: float
    second_half_ef: float
    decoupling_pct: float


def aerobic_decoupling(
    samples: Sequence[tuple[float, float]],
) -> DecouplingResult:
    """Compute aerobic decoupling from (hr, output) samples.

    ``output`` is power (W) for bike or speed (m/s) for run. EF is
    ``output / hr``. Decoupling is the percent drop in EF from first
    half to second half — values above ~5% indicate aerobic fade.
    """
    cleaned = [(float(h), float(o)) for h, o in samples if h and o and h > 0 and o > 0]
    if len(cleaned) < 4:
        return DecouplingResult(0.0, 0.0, 0.0)
    mid = len(cleaned) // 2
    first = cleaned[:mid]
    second = cleaned[mid:]
    ef1 = sum(o for _, o in first) / sum(h for h, _ in first)
    ef2 = sum(o for _, o in second) / sum(h for h, _ in second)
    if ef1 == 0:
        return DecouplingResult(ef1, ef2, 0.0)
    return DecouplingResult(ef1, ef2, 100.0 * (ef1 - ef2) / ef1)


# ---------------------------------------------------------------------------
# Polarization
# ---------------------------------------------------------------------------


def polarization_zones(
    hr_samples: Iterable[float],
    *,
    zones: HRZones | None = None,
    max_hr: int | None = None,
    lthr: int | None = None,
) -> dict[str, float]:
    """Return time-share in each polarization zone (Z1+Z2, Z3, Z4+Z5).

    Provide either a :class:`HRZones` or ``(max_hr, lthr)`` to derive
    defaults. Returned values sum to 100.
    """
    if zones is None:
        if max_hr is None or lthr is None:
            raise ValueError("provide zones or (max_hr, lthr)")
        zones = default_hr_zones(max_hr=max_hr, lthr=lthr)

    counts = {"low": 0, "mid": 0, "high": 0}
    total = 0
    for bpm in hr_samples:
        if bpm is None or bpm <= 0:
            continue
        z = zones.zone_for(float(bpm))
        if z <= 2:
            counts["low"] += 1
        elif z == 3:
            counts["mid"] += 1
        else:
            counts["high"] += 1
        total += 1
    if total == 0:
        return {"low": 0.0, "mid": 0.0, "high": 0.0}
    return {k: 100.0 * v / total for k, v in counts.items()}


# ---------------------------------------------------------------------------
# Power metrics
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PowerSummary:
    duration_sec: int
    avg_power: float
    np: float
    if_: float
    tss: float
    work_kj: float


@dataclass(frozen=True, slots=True)
class PowerDurationCurve:
    durations_sec: tuple[int, ...]
    watts: tuple[float, ...]


def normalized_power(power_watts: Sequence[float], *, sample_seconds: int = 1) -> float:
    """Coggan Normalized Power = ((rolling_30s_avg_power)^4).mean()^(1/4)."""
    if not power_watts:
        return 0.0
    window = max(1, round(30 / max(1, sample_seconds)))
    cleaned = [max(0.0, float(p)) for p in power_watts if p is not None]
    if not cleaned:
        return 0.0
    if len(cleaned) < window:
        return float(sum(cleaned) / len(cleaned))
    rolled: list[float] = []
    s = sum(cleaned[:window])
    rolled.append(s / window)
    for i in range(window, len(cleaned)):
        s += cleaned[i] - cleaned[i - window]
        rolled.append(s / window)
    fourth_mean = sum(x**4 for x in rolled) / len(rolled)
    return fourth_mean**0.25


def tss_from_power(np_watts: float, duration_sec: float, ftp_watts: float) -> tuple[float, float]:
    """Return ``(IF, TSS)`` for a ride."""
    if ftp_watts <= 0 or duration_sec <= 0:
        return 0.0, 0.0
    intensity = np_watts / ftp_watts
    tss = (duration_sec * np_watts * intensity) / (ftp_watts * 3600.0) * 100.0
    return intensity, tss


def power_summary(
    power_watts: Sequence[float],
    *,
    ftp_watts: int,
    sample_seconds: int = 1,
) -> PowerSummary:
    if not power_watts:
        return PowerSummary(0, 0.0, 0.0, 0.0, 0.0, 0.0)
    cleaned = [max(0.0, float(p)) for p in power_watts if p is not None]
    duration_sec = len(cleaned) * sample_seconds
    avg = sum(cleaned) / max(1, len(cleaned))
    np_val = normalized_power(cleaned, sample_seconds=sample_seconds)
    intensity, tss = tss_from_power(np_val, duration_sec, ftp_watts)
    work_kj = sum(cleaned) * sample_seconds / 1000.0
    return PowerSummary(
        duration_sec=duration_sec,
        avg_power=avg,
        np=np_val,
        if_=intensity,
        tss=tss,
        work_kj=work_kj,
    )


def power_duration_curve(
    power_watts: Sequence[float],
    *,
    durations_sec: Sequence[int] = (1, 5, 30, 60, 300, 1200, 3600),
    sample_seconds: int = 1,
) -> PowerDurationCurve:
    """Best rolling average power over each requested duration."""
    cleaned = [max(0.0, float(p)) for p in power_watts if p is not None]
    out_watts: list[float] = []
    for dur in durations_sec:
        window = max(1, round(dur / max(1, sample_seconds)))
        if len(cleaned) < window:
            out_watts.append(0.0)
            continue
        best = -1.0
        s = sum(cleaned[:window])
        best = max(best, s / window)
        for i in range(window, len(cleaned)):
            s += cleaned[i] - cleaned[i - window]
            best = max(best, s / window)
        out_watts.append(max(0.0, best))
    return PowerDurationCurve(durations_sec=tuple(durations_sec), watts=tuple(out_watts))


# ---------------------------------------------------------------------------
# Weekly rollups
# ---------------------------------------------------------------------------


def weekly_distance_by_sport(
    conn: sqlite3.Connection,
    *,
    start: date,
    end: date,
    user_id: int | None = None,
    config: Config | None = None,
) -> dict[tuple[date, str], float]:
    """Return weekly distance totals keyed by ``(week_start_monday, sport)``."""
    _ensure_views(conn)
    if not _conn_has_view(conn, "v_activity"):
        return {}
    start_utc, _ = local_day_utc_window_naive(start, config)
    _, end_utc = local_day_utc_window_naive(end, config)
    sql = (
        "SELECT start_ts, sport, COALESCE(distance, 0) AS dist "
        "FROM v_activity WHERE datetime(start_ts) >= datetime(?) AND datetime(start_ts) < datetime(?)"
    )
    out: dict[tuple[date, str], float] = {}
    params: list[str | int] = [sql_dt(start_utc), sql_dt(end_utc)]
    if user_id is not None:
        sql += " AND user_id = ?"
        params.append(user_id)
    for ts_raw, sport, dist in conn.execute(sql, params):
        d = _local_day_from_db_ts(ts_raw, config)
        if d is None:
            continue
        monday = d - timedelta(days=d.weekday())
        key = (monday, sport or "unknown")
        out[key] = out.get(key, 0.0) + float(dist or 0.0)
    return out


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _conn_has_view(conn: sqlite3.Connection, name: str) -> bool:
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


def _local_day_from_db_ts(value: object, config: Config | None = None) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return to_local_day(datetime.fromisoformat(value.replace("Z", "+00:00")), config)
    except ValueError:
        return None
