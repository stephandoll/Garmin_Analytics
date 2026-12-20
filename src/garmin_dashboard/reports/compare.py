"""Compare one selected activity with similar past efforts."""

from __future__ import annotations

from datetime import timedelta

import streamlit as st

from garmin_analytics.config import Config
from garmin_analytics.similarity import SimilarActivity
from garmin_analytics.sport_taxonomy import classify
from garmin_analytics.units import (
    format_distance,
    format_pace,
    format_speed,
    meters_to,
    meters_to_elev,
    mps_to_speed,
    seconds_per_distance,
)
from garmin_dashboard._data import (
    ActivityRow,
    activity_timestamp_local_date,
    get_config,
    load_activities,
    load_similar_activities,
    local_today,
    selectable_sports,
)
from garmin_dashboard.components.filters import date_range_picker, sport_multiselect
from garmin_dashboard.components.layout import empty_state, metric_grid
from garmin_dashboard.components.navigation import ACTIVITIES

_RANGE_PRESETS = {"Last 90 days": 90, "Last 1 year": 365, "Last 3 years": 365 * 3}


def _pick_target(mtime: int, cfg: Config) -> ActivityRow | None:
    with st.sidebar:
        preset = st.selectbox(
            "Target date range", ["All time", *_RANGE_PRESETS, "Custom"], key="cs_range_preset"
        )
        if preset == "Custom":
            window = date_range_picker(default_days=90, key="cs_dates", label="Custom range")
            if window is None:
                return None
            start, end = window
        else:
            end = local_today(cfg)
            start = (
                None if preset == "All time" else end - timedelta(days=_RANGE_PRESETS[preset] - 1)
            )
        sports = sport_multiselect(selectable_sports(mtime), key="cs_sports")
    activities = load_activities(mtime, sports=sports or None, start=start, end=end, limit=5000)
    if not activities:
        empty_state("No matching targets", "Widen the date range or clear the sport filter.")
        return None

    def label(act: ActivityRow) -> str:
        bits = [f"#{act.activity_id}", str(act.start_ts.date()), act.sport]
        if act.distance_m:
            bits.append(format_distance(act.distance_m, cfg))
        if act.duration_s:
            bits.append(f"{act.duration_s / 60:.0f} min")
        return " · ".join(bits)

    return st.selectbox("Target activity", activities, format_func=label)


def render(mtime: int, target: ActivityRow | None) -> None:
    cfg = get_config()
    target = target or _pick_target(mtime, cfg)
    if target is None:
        return
    with st.sidebar.expander("Match tolerances", expanded=True):
        distance_pct = st.slider("Distance ±%", 5, 50, 10, step=5) / 100
        duration_pct = st.slider("Duration ±%", 5, 50, 15, step=5) / 100
        elevation_pct = st.slider("Elevation gain ±%", 5, 100, 25, step=5) / 100
        max_results = st.slider("Max similar", 3, 25, 10)
        match_family = st.checkbox("Match within sport family", value=True)
    similar = load_similar_activities(
        mtime,
        target.activity_id,
        max_results=max_results,
        match_on_family=match_family,
        distance_pct=distance_pct,
        elevation_pct=elevation_pct,
        duration_pct=duration_pct,
    )
    seconds = target.moving_time_s or target.duration_s
    cols = metric_grid(4)
    cols[0].metric(
        "Target distance", format_distance(target.distance_m, cfg) if target.distance_m else "—"
    )
    cols[1].metric("Moving time", f"{seconds / 60:.0f} min" if seconds else "—")
    cols[2].metric("Avg HR", "—" if target.avg_hr is None else f"{target.avg_hr:.0f} bpm")
    cols[3].metric("Avg power", "—" if target.avg_power is None else f"{target.avg_power:.0f} W")
    ACTIVITIES.drill_down(
        "Open target activity",
        "Browse",
        value=target.activity_id,
        description=f"Target #{target.activity_id} from Compare",
        key="open_target",
    )
    st.subheader(
        "1 similar activity" if len(similar) == 1 else f"{len(similar)} similar activities"
    )
    if not similar:
        empty_state(
            "No matches within these tolerances",
            "Widen the bands or uncheck 'Match within sport family'.",
        )
        return
    _comparison_table(target, similar, cfg)


def _rate_delta(target: float, candidate: float, *, speed: bool, cfg: Config) -> str:
    if not target or not candidate:
        return "—"
    if speed:
        unit = "mph" if cfg.units.distance == "mi" else "km/h"
        return f"{mps_to_speed(candidate - target, cfg.units.distance):+.1f} {unit}"
    delta = seconds_per_distance(candidate, cfg.units.pace) - seconds_per_distance(
        target, cfg.units.pace
    )
    minutes, seconds = divmod(round(abs(delta)), 60)
    return f"{'+' if delta >= 0 else '-'}{minutes}:{seconds:02d} {cfg.units.pace}"


def _comparison_table(target: ActivityRow, similar: list[SimilarActivity], cfg: Config) -> None:
    speed = classify(target.sport, target.sub_sport).base_sport == "cycling"
    rate = "Speed" if speed else "Pace"
    formatter = format_speed if speed else format_pace
    seconds = target.moving_time_s or target.duration_s
    mps = target.distance_m / seconds if seconds else 0
    distance = cfg.units.distance
    elevation = cfg.units.elevation
    rows = [
        {
            "ID": target.activity_id,
            "Date": target.start_ts.date(),
            "Sport": target.sport,
            f"Distance ({distance})": round(meters_to(target.distance_m, distance), 2),
            f"ΔDistance ({distance})": None,
            "Duration (min)": round(seconds / 60, 1) if seconds else None,
            "ΔDuration (min)": None,
            rate: formatter(mps, cfg) if mps else "—",
            f"Δ{rate}": "—",
            f"Elev gain ({elevation})": None,
            "Score": None,
        }
    ]
    for candidate in similar:
        if candidate.id == target.activity_id:
            continue
        other = candidate.distance_m / candidate.moving_time_s if candidate.moving_time_s else 0
        rows.append(
            {
                "ID": candidate.id,
                "Date": activity_timestamp_local_date(candidate.start_ts, cfg),
                "Sport": candidate.sport,
                f"Distance ({distance})": round(meters_to(candidate.distance_m, distance), 2),
                f"ΔDistance ({distance})": round(
                    meters_to(candidate.distance_m - target.distance_m, distance), 2
                ),
                "Duration (min)": round(candidate.moving_time_s / 60, 1),
                "ΔDuration (min)": round((candidate.moving_time_s - seconds) / 60, 1),
                rate: formatter(other, cfg) if other else "—",
                f"Δ{rate}": _rate_delta(mps, other, speed=speed, cfg=cfg),
                f"Elev gain ({elevation})": round(
                    meters_to_elev(candidate.elevation_gain_m, elevation)
                ),
                "Score": round(candidate.score, 3),
            }
        )
    st.dataframe(rows, hide_index=True)
    direction = "Positive speed" if speed else "Negative pace"
    st.caption(
        f"Target first, then closest matches (lower score is closer). {direction} deltas are faster. "
        "Rates use moving time, falling back to total duration."
    )
