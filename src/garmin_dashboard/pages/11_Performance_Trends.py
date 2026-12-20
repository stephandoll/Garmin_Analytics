"""Performance Trends page -- adjusted speed/pace and efficiency over time."""

from __future__ import annotations

import math
from datetime import date, timedelta

import streamlit as st

from garmin_analytics.sport_taxonomy import classify
from garmin_analytics.units import (
    format_distance,
    format_elevation,
    format_pace,
    meters_to,
    mps_to_speed,
)
from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_activity_date_bounds,
    load_activity_peak_curve,
    load_peak_power_curve,
    load_performance_trends,
    load_training_risk,
    load_yoy_cumulative,
    local_today,
    selectable_sports,
)
from garmin_dashboard.components.charts import (
    activity_peak_curve_chart,
    adjusted_speed_pace_trend_chart,
    efficiency_factor_trend_chart,
    peak_power_curve_chart,
    training_risk_chart,
    yoy_cumulative_chart,
)
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(
    page_title="Performance Trends -- Garmin Analytics", page_icon="📊", layout="wide"
)
st.title("Performance Trends")

cfg = get_config()
render_sync_banner(cfg)
mtime = cache_mtime()


def _default_sport(options: list[str]) -> str:
    for preferred in ("cycling", "running"):
        for option in options:
            if preferred in option.lower():
                return option
    return options[0] if options else "cycling"


def _distance_to_meters(value: float) -> float:
    return value * 1609.344 if cfg.units.distance == "mi" else value * 1000.0


def _is_missing(value) -> bool:
    if value is None:
        return True
    try:
        return math.isnan(float(value))
    except (TypeError, ValueError):
        return False


with st.sidebar:
    st.header("Filters")
    sports = list(selectable_sports(mtime))
    if sports:
        sport = st.selectbox(
            "Sport",
            options=sports,
            index=sports.index(_default_sport(sports)),
            key="pt_sport",
        )
    else:
        sport = st.selectbox("Sport", options=["cycling", "running"], index=0)
    bounds = load_activity_date_bounds(mtime, sport=sport)
    db_start = bounds["start"]
    db_end = bounds["end"]
    if db_start is None or db_end is None:
        today = local_today(cfg)
        db_start = today - timedelta(days=365)
        db_end = today
    sport_key = "".join(ch if ch.isalnum() else "_" for ch in sport.lower())
    bounds_key = f"{sport_key}_{db_start.isoformat()}_{db_end.isoformat()}"
    start = st.date_input(
        "Start date",
        value=db_start,
        min_value=db_start,
        max_value=db_end,
        key=f"pt_start_date_{bounds_key}",
        format="YYYY-MM-DD",
    )
    end = st.date_input(
        "End date",
        value=db_end,
        min_value=db_start,
        max_value=db_end,
        key=f"pt_end_date_{bounds_key}",
        format="YYYY-MM-DD",
    )
    if isinstance(start, tuple):
        start = start[0] if start else db_start
    if isinstance(end, tuple):
        end = end[-1] if end else db_end
    if not isinstance(start, date):
        start = db_start
    if not isinstance(end, date):
        end = db_end
    if end < start:
        st.warning("End date was before start date; using the start date as the end date.")
        end = start
    st.caption(
        f"Available {db_start.isoformat()} to {db_end.isoformat()} "
        "(defaults to all available history)."
    )
    smoothing_window = st.slider("Smoothing window (activities)", 1, 15, 5, step=2)
    min_distance = st.number_input(
        f"Minimum distance ({cfg.units.distance})",
        min_value=0.0,
        max_value=1000.0,
        value=0.0,
        step=1.0,
    )
    max_distance = st.number_input(
        f"Maximum distance ({cfg.units.distance}; 0 = no max)",
        min_value=0.0,
        max_value=1000.0,
        value=0.0,
        step=5.0,
    )
    max_elevation = st.number_input(
        f"Maximum elevation gain ({cfg.units.elevation}; 0 = no max)",
        min_value=0.0,
        max_value=100000.0,
        value=0.0,
        step=100.0,
    )

distance_min_m = _distance_to_meters(min_distance) if min_distance > 0 else None
distance_max_m = _distance_to_meters(max_distance) if max_distance > 0 else None
elevation_max_m = (
    max_elevation / 3.28084 if cfg.units.elevation == "ft" and max_elevation > 0 else max_elevation
)
elevation_max_m = elevation_max_m if elevation_max_m and elevation_max_m > 0 else None

performance = load_performance_trends(
    mtime,
    sport=sport,
    start=start,
    end=end,
    min_distance_m=distance_min_m,
    max_distance_m=distance_max_m,
    max_elevation_gain_m=elevation_max_m,
    smoothing_window=smoothing_window,
)

if performance.empty:
    st.info("No performance trend data matches the current filters.")
    st.stop()

st.caption(
    "Raw speed/pace is shown as points; the trend line uses a trailing rolling median, "
    "simple elevation-gain adjustment, and a weather-adjusted overlay when weather data exists."
)

summary_cols = st.columns(4)
summary_cols[0].metric("Activities", len(performance))
summary_cols[1].metric(
    "Median distance", format_distance(float(performance["distance_m"].median()), cfg)
)
summary_cols[2].metric(
    "Median elevation",
    format_elevation(float(performance["elevation_gain_m"].median()), cfg),
)
latest = performance.iloc[-1]
if "run" in sport.lower():
    summary_cols[3].metric(
        "Latest adjusted pace", format_pace(float(latest["adjusted_speed_mps"]), cfg)
    )
else:
    speed = mps_to_speed(float(latest["adjusted_speed_mps"]), cfg.units.distance)
    unit = "mph" if cfg.units.distance == "mi" else "km/h"
    summary_cols[3].metric("Latest adjusted speed", f"{speed:.1f} {unit}")

st.subheader("Adjusted speed / pace trend")
st.plotly_chart(
    adjusted_speed_pace_trend_chart(
        performance,
        sport=sport,
        distance_unit=cfg.units.distance,
        pace_unit=cfg.units.pace,
        elevation_unit=cfg.units.elevation,
    ),
    width="stretch",
)

st.subheader("Efficiency factor trend")
speed_rows = performance["efficiency_unit"] == "(m/s)/bpm"
performance.loc[speed_rows, ["efficiency_factor", "smoothed_efficiency_factor"]] *= mps_to_speed(
    1.0, cfg.units.distance
)
performance.loc[speed_rows, "efficiency_unit"] = (
    "mph/bpm" if cfg.units.distance == "mi" else "(km/h)/bpm"
)
for ef_unit, cohort_ef in performance.groupby("efficiency_unit"):
    chart = efficiency_factor_trend_chart(cohort_ef)
    chart.update_yaxes(title=f"Efficiency ({ef_unit})")
    st.plotly_chart(chart, width="stretch", key=f"ef-{ef_unit}")

st.markdown("---")
st.subheader("Peak performance curve")
if classify(sport).base_sport == "cycling":
    peak_curve = load_peak_power_curve(mtime)
    st.plotly_chart(peak_power_curve_chart(peak_curve), width="stretch")
    st.caption("Cycling power-duration bests compare recent 30/90/365-day windows.")
activity_peak = load_activity_peak_curve(mtime, sport=sport)
st.plotly_chart(
    activity_peak_curve_chart(
        activity_peak,
        sport=sport,
        distance_to_user_units=lambda value: meters_to(float(value), cfg.units.distance),
        distance_unit=cfg.units.distance,
        pace_unit=cfg.units.pace,
    ),
    width="stretch",
)
st.caption("Activity-level bests compare fastest qualifying efforts across 30/90/365-day windows.")

st.markdown("---")
st.subheader("Training risk: ramp, monotony, and strain")
risk = load_training_risk(mtime, weeks=16)
st.plotly_chart(training_risk_chart(risk), width="stretch")
if not risk.empty:
    latest_risk = risk.iloc[-1]
    risk_cols = st.columns(3)
    risk_cols[0].metric("Latest weekly load", f"{latest_risk['weekly_load']:.0f}")
    risk_cols[1].metric(
        "Ramp",
        "—" if _is_missing(latest_risk["ramp_pct"]) else f"{latest_risk['ramp_pct']:+.0f}%",
    )
    risk_cols[2].metric(
        "Monotony",
        "—" if _is_missing(latest_risk["monotony"]) else f"{latest_risk['monotony']:.2f}",
    )

st.markdown("---")
st.subheader("Repeated-route / comparable cohort trends")
cohort = performance.copy()
cohort["distance_bucket"] = (cohort["distance_m"] / 5000.0).round() * 5.0
cohort["elevation_bucket"] = (cohort["elevation_gain_m"] / 100.0).round() * 100.0
cohort_summary = (
    cohort.groupby(["distance_bucket", "elevation_bucket", "efficiency_unit"], dropna=False)
    .agg(
        activities=("activity_id", "count"),
        first_day=("day", "min"),
        last_day=("day", "max"),
        median_speed=("adjusted_speed_mps", "median"),
        median_efficiency=("efficiency_factor", "median"),
    )
    .reset_index()
)
cohort_summary = cohort_summary[cohort_summary["activities"] >= 2].sort_values(
    ["activities", "last_day"], ascending=False
)
if cohort_summary.empty:
    st.info("No repeated route-like cohorts found in this filtered set.")
else:
    display = cohort_summary.head(10).copy()
    display["Distance bucket"] = display["distance_bucket"].map(
        lambda v: f"~{format_distance(float(v) * 1000.0, cfg, places=0)}"
    )
    display["Elevation bucket"] = display["elevation_bucket"].map(
        lambda v: f"~{format_elevation(float(v), cfg)}"
    )
    display["Median speed"] = display["median_speed"].map(
        lambda v: (
            f"{mps_to_speed(float(v), cfg.units.distance):.1f} "
            f"{'mph' if cfg.units.distance == 'mi' else 'km/h'}"
        )
    )
    display = display.rename(
        columns={
            "activities": "Activities",
            "first_day": "First",
            "last_day": "Latest",
            "median_efficiency": "Median EF",
            "efficiency_unit": "EF unit",
        }
    )
    st.dataframe(
        display[
            [
                "Distance bucket",
                "Elevation bucket",
                "Activities",
                "First",
                "Latest",
                "Median speed",
                "Median EF",
                "EF unit",
            ]
        ],
        hide_index=True,
        width="stretch",
    )

st.markdown("---")
st.subheader("Year-over-year cumulative progress")
yoy = load_yoy_cumulative(mtime, sport=sport, years=4)
st.plotly_chart(
    yoy_cumulative_chart(
        yoy,
        value_col="distance_m",
        title="Distance",
        value_to_user_units=lambda value: meters_to(float(value), cfg.units.distance),
        unit_label=cfg.units.distance,
    ),
    width="stretch",
)

st.markdown("---")
st.subheader("Activity detail")
detail = performance[
    [
        "day",
        "activity_id",
        "distance_m",
        "duration_s",
        "elevation_gain_m",
        "avg_hr",
        "avg_power",
        "training_load",
        "efficiency_factor",
        "efficiency_unit",
    ]
].copy()
detail["Distance"] = detail["distance_m"].map(lambda value: format_distance(float(value), cfg))
detail["Elevation"] = detail["elevation_gain_m"].map(
    lambda value: format_elevation(float(value), cfg)
)
detail["Duration (min)"] = (detail["duration_s"] / 60.0).round(0)
detail = detail.rename(
    columns={
        "day": "Day",
        "activity_id": "Activity",
        "avg_hr": "Avg HR",
        "avg_power": "Avg power",
        "training_load": "Load",
        "efficiency_factor": "Efficiency",
        "efficiency_unit": "EF unit",
    }
)
display_cols = [
    "Day",
    "Activity",
    "Distance",
    "Duration (min)",
    "Elevation",
    "Avg HR",
    "Avg power",
    "Load",
    "Efficiency",
    "EF unit",
]
numeric_cols = ["Avg HR", "Avg power", "Load", "Efficiency"]
detail[numeric_cols] = detail[numeric_cols].round(2)
st.dataframe(detail[display_cols], hide_index=True, width="stretch")
