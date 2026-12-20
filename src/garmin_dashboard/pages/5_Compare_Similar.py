"""Compare Similar page -- pick an activity, see ranked similar past activities."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import streamlit as st

from garmin_analytics.sport_taxonomy import classify
from garmin_analytics.units import format_distance, meters_to, meters_to_elev, user_units
from garmin_dashboard._data import (
    activity_timestamp_local_date,
    cache_mtime,
    get_config,
    load_activities,
    load_similar_activities,
    local_today,
    selectable_sports,
)
from garmin_dashboard.components.filters import date_range_picker, sport_multiselect
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Compare Similar -- Garmin Analytics", page_icon="🔍", layout="wide")
st.title("Compare Similar Activities")

cfg = get_config()
render_sync_banner(cfg)
mtime = cache_mtime()

_RANGE_PRESETS: dict[str, int | None] = {
    "Last 90 days": 90,
    "Last 1 year": 365,
    "Last 3 years": 365 * 3,
    "All time": None,
    "Custom": -1,
}

with st.sidebar:
    st.header("Pick a target activity")
    range_choice = st.selectbox(
        "Date range",
        options=list(_RANGE_PRESETS.keys()),
        index=3,  # default to "All time" so comparisons see the full history
        key="cs_range_preset",
    )
    today = local_today(cfg)
    preset = _RANGE_PRESETS[range_choice]
    if preset == -1:
        start, end = date_range_picker(default_days=90, key="cs_dates", label="Custom range")
    elif preset is None:
        # "All time": pick a far-past date; the warehouse query filters anyway.
        start = date(2000, 1, 1)
        end = today
        st.caption(f"Including activities from {start.isoformat()} to today.")
    else:
        start = today - timedelta(days=preset - 1)
        end = today
        st.caption(f"Including activities from {start.isoformat()} to today.")
    sports = sport_multiselect(selectable_sports(mtime), key="cs_sports")
    st.divider()
    st.header("Tolerance")
    distance_pct = st.slider("Distance ±%", 5, 50, 10, step=5) / 100.0
    duration_pct = st.slider("Duration ±%", 5, 50, 15, step=5) / 100.0
    elevation_pct = st.slider("Elevation gain ±%", 5, 100, 25, step=5) / 100.0
    max_results = st.slider("Max similar", 3, 25, 10, step=1)
    match_family = st.checkbox("Match within sport family", value=True)

# Generous limit so "All time" actually loads the user's full history
# (current DBs hold a few thousand activities at most).
activities = load_activities(mtime, sports=sports or None, start=start, end=end, limit=5000)

if not activities:
    st.info("No activities match the current filters.")
    st.stop()


def _label(act) -> str:
    bits = [_date_label(act.start_ts), act.sport]
    if act.distance_m:
        bits.append(format_distance(act.distance_m, cfg))
    if act.duration_s:
        bits.append(f"{act.duration_s / 60:.0f} min")
    return " · ".join(bits)


def _date_label(ts) -> str:
    day = activity_timestamp_local_date(ts, cfg)
    if day is not None:
        return day.isoformat()
    return ts[:10] if isinstance(ts, str) else str(ts)


options = {f"#{a.activity_id} — {_label(a)}": a for a in activities}
selection = st.selectbox("Target activity", list(options.keys()), index=0)
target = options[selection]
target_seconds = target.moving_time_s or target.duration_s

similar = load_similar_activities(
    mtime,
    target.activity_id,
    max_results=max_results,
    match_on_family=match_family,
    distance_pct=distance_pct,
    elevation_pct=elevation_pct,
    duration_pct=duration_pct,
)

target_cols = st.columns(4)
target_cols[0].metric(
    "Target distance", format_distance(target.distance_m, cfg) if target.distance_m else "—"
)
target_cols[1].metric(
    "Target moving time",
    f"{target_seconds / 60:.0f} min" if target_seconds else "—",
)
target_cols[2].metric(
    "Avg HR",
    "—" if target.avg_hr is None else f"{target.avg_hr:.0f}",
)
target_cols[3].metric(
    "Avg power",
    "—" if target.avg_power is None else f"{target.avg_power:.0f} W",
)

st.subheader(f"{len(similar)} similar activities")
if not similar:
    st.info(
        "No similar activities within the current tolerances. "
        "Widen the bands in the sidebar or uncheck 'Match within sport family'."
    )
    st.stop()


units = user_units(cfg)
# Cycling activities are conventionally reported as speed (mph / km/h),
# everything else as pace (min/mi or min/km). Decide once based on the
# target's sport family so the column header is consistent.
_TARGET_INFO = classify(target.sport, getattr(target, "sub_sport", None))
_USE_SPEED = _TARGET_INFO.base_sport == "cycling"
_SPEED_UNIT = "mph" if units.distance == "mi" else "km/h"
_RATE_LABEL = "Speed" if _USE_SPEED else "Pace"
_RATE_HEADER = f"{_RATE_LABEL} ({_SPEED_UNIT})" if _USE_SPEED else _RATE_LABEL
_RATE_DELTA_HEADER = f"Δ{_RATE_LABEL}"


def _pace_seconds_per_unit(distance_m: float, duration_s: float) -> float | None:
    """Return seconds per the user's preferred pace unit (mi or km)."""
    if not distance_m or not duration_s:
        return None
    distance_units = meters_to(distance_m, "km" if units.pace == "min/km" else "mi")
    if distance_units <= 0:
        return None
    return duration_s / distance_units


def _format_pace_seconds(seconds: float, *, signed: bool = False) -> str:
    sign = "-" if signed and seconds < 0 else "+" if signed else ""
    secs = abs(seconds)
    minutes, rem = divmod(round(secs), 60)
    return f"{sign}{int(minutes)}:{int(rem):02d} {units.pace}"


def _speed_per_unit(distance_m: float, duration_s: float) -> float | None:
    """Return speed in the user's distance units per hour (mph or km/h)."""
    if not distance_m or not duration_s:
        return None
    distance_units = meters_to(distance_m, units.distance)
    hours = duration_s / 3600.0
    if hours <= 0:
        return None
    return distance_units / hours


def _format_speed(value: float | None, *, signed: bool = False) -> str:
    if value is None:
        return "—"
    sign = "+" if signed and value >= 0 else ""
    return f"{sign}{value:.1f} {_SPEED_UNIT}"


def _format_rate(distance_m: float, duration_s: float) -> str:
    if _USE_SPEED:
        return _format_speed(_speed_per_unit(distance_m, duration_s))
    pace = _pace_seconds_per_unit(distance_m, duration_s)
    return _format_pace_seconds(pace) if pace else "—"


def _format_rate_delta(
    target_dist: float,
    target_dur: float,
    cand_dist: float,
    cand_dur: float,
) -> str:
    if _USE_SPEED:
        ts = _speed_per_unit(target_dist, target_dur)
        cs = _speed_per_unit(cand_dist, cand_dur)
        if ts is None or cs is None:
            return "—"
        # For speed, "faster than target" should read positive.
        return _format_speed(cs - ts, signed=True)
    tp = _pace_seconds_per_unit(target_dist, target_dur)
    cp = _pace_seconds_per_unit(cand_dist, cand_dur)
    if tp is None or cp is None:
        return "—"
    return _format_pace_seconds(cp - tp, signed=True)


def _format_distance_signed(meters: float) -> str:
    value = meters_to(meters, units.distance)
    return f"{value:+.2f} {units.distance}"


rows = []
# Lead with the target activity so the user can scan deltas side-by-side
# with the same columns as the candidates.
rows.append(
    {
        "id": target.activity_id,
        "Date": _date_label(target.start_ts),
        "Sport": target.sport,
        "Distance": format_distance(target.distance_m, cfg) if target.distance_m else "—",
        "ΔDistance": "—",
        "Duration (min)": f"{target_seconds / 60:.0f}" if target_seconds else "—",
        "ΔDuration (min)": "—",
        _RATE_HEADER: _format_rate(target.distance_m, target_seconds),
        _RATE_DELTA_HEADER: "—",
        f"Elev gain ({units.elevation})": "—",
        "Score": "(target)",
    }
)
for s in similar:
    if s.id == target.activity_id:
        continue  # don't list the target twice if it matched itself
    distance_delta = s.distance_m - target.distance_m
    duration_delta = s.moving_time_s - target_seconds
    rows.append(
        {
            "id": s.id,
            "Date": _date_label(s.start_ts),
            "Sport": s.sport,
            "Distance": format_distance(s.distance_m, cfg) if s.distance_m else "—",
            "ΔDistance": _format_distance_signed(distance_delta) if distance_delta else "—",
            "Duration (min)": f"{s.moving_time_s / 60:.0f}" if s.moving_time_s else "—",
            "ΔDuration (min)": f"{duration_delta / 60:+.1f}" if duration_delta else "—",
            _RATE_HEADER: _format_rate(s.distance_m, s.moving_time_s),
            _RATE_DELTA_HEADER: _format_rate_delta(
                target.distance_m, target_seconds, s.distance_m, s.moving_time_s
            ),
            f"Elev gain ({units.elevation})": (
                f"{meters_to_elev(s.elevation_gain_m, units.elevation):.0f}"
            ),
            "Score": f"{s.score:.3f}",
        }
    )

df = pd.DataFrame(rows)
st.dataframe(df, width="stretch", hide_index=True)

if _USE_SPEED:
    rate_caption = f"**Speed** is shown in {_SPEED_UNIT} (positive ΔSpeed = faster than target). "
else:
    rate_caption = f"**Pace** is shown in {units.pace} (negative ΔPace = faster than target). "

st.caption(
    "First row is the **target** activity (Score = '(target)'). Below it are similar "
    "activities ranked by Score (0 = identical, lower is closer). "
    + rate_caption
    + "Rates use moving time, falling back to total when missing. Negative duration delta = shorter."
)
