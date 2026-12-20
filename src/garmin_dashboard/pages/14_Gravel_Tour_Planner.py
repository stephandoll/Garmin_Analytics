"""Gravel Tour Planner -- stage-by-stage route, surface, effort, and conditions."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pandas as pd
import streamlit as st

from garmin_analytics.timeutil import local_iso
from garmin_analytics.units import (
    celsius_to,
    format_distance,
    format_elevation,
    format_speed,
    meters_to,
    meters_to_elev,
)
from garmin_analytics.weather_forecast import (
    ForecastStage,
    forecast_stage_key,
    load_forecast_cache,
    refresh_stage_forecasts,
)
from garmin_dashboard._data import cache_mtime, get_config, load_event_readiness, local_today
from garmin_dashboard.components.charts import (
    course_elevation_profile_chart,
    event_demand_chart,
    event_effort_chart,
    tour_durability_chart,
)
from garmin_dashboard.components.map_view import render_course_route_map
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(
    page_title="Gravel Tour Planner -- Garmin Analytics", page_icon="🏕️", layout="wide"
)
st.title("Gravel Tour Planner")

cfg = get_config()
render_sync_banner(cfg)
mtime = cache_mtime()


def _distance_to_user(value_m: float) -> float:
    return meters_to(value_m, cfg.units.distance)


def _elevation_to_user(value_m: float) -> float:
    return meters_to_elev(value_m, cfg.units.elevation)


def _fmt_pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.0f}%"


def _stage_point(row: dict[str, Any]) -> tuple[float, float] | None:
    points = row.get("route_points")
    if not isinstance(points, list) or not points:
        return None
    for point in points:
        if not isinstance(point, dict):
            continue
        try:
            lat = float(point["lat"])
            lon = float(point["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
    return None


def _forecast_stages(event_days: pd.DataFrame) -> list[ForecastStage]:
    stages: list[ForecastStage] = []
    for idx, row in enumerate(event_days.to_dict("records"), start=1):
        point = _stage_point(row)
        if point is None:
            continue
        stage_day = row.get("date")
        if not isinstance(stage_day, date):
            continue
        title = str(row.get("title") or f"Stage {idx}")
        stages.append(
            ForecastStage(
                stage_id=str(row.get("event_id") or row.get("course_ids") or idx),
                title=title,
                date=stage_day.isoformat(),
                lat=point[0],
                lon=point[1],
            )
        )
    return stages


def _forecast_source_label(value: Any) -> str:
    if value == "open-meteo-climatology":
        return "Typical (climatology)"
    if value == "open-meteo":
        return "Forecast"
    return "—"


def _forecast_rows(stages: list[ForecastStage]) -> list[dict[str, Any]]:
    cache = load_forecast_cache(cfg)
    rows: list[dict[str, Any]] = []
    for stage in stages:
        cached = cache.get(forecast_stage_key(stage), {})
        rows.append(
            {
                "Date": stage.date,
                "Stage": stage.title,
                "Source": _forecast_source_label(cached.get("source")) if cached else "—",
                "Temp": (
                    "—"
                    if cached.get("temp_min_c") is None or cached.get("temp_max_c") is None
                    else (
                        f"{celsius_to(float(cached['temp_min_c']), cfg.units.temperature):.0f}-"
                        f"{celsius_to(float(cached['temp_max_c']), cfg.units.temperature):.0f}"
                        f"°{cfg.units.temperature}"
                    )
                ),
                "Precip": (
                    "—"
                    if cached.get("precip_probability_pct") is None
                    else f"{float(cached['precip_probability_pct']):.0f}%"
                ),
                "Wind": (
                    "—"
                    if cached.get("wind_speed_ms") is None
                    else format_speed(float(cached["wind_speed_ms"]), cfg)
                ),
                "Fetched": local_iso(cached["fetched_at"], cfg)
                if cached.get("fetched_at")
                else "not cached",
            }
        )
    return rows


with st.sidebar:
    st.header("Tour")
    event_name = st.text_input("Fallback tour name", value="Gravel bike tour")
    default_event = local_today(cfg) + timedelta(days=180)
    event_day = st.date_input("Fallback event date", value=default_event, format="YYYY-MM-DD")
    if isinstance(event_day, tuple):
        event_day = event_day[0]
    if not isinstance(event_day, date):
        event_day = default_event
    weeks = st.slider("Planning window (weeks)", min_value=4, max_value=52, value=20, step=1)
    weekly_hours_target = st.number_input(
        "Weekly target hours", min_value=0.0, max_value=40.0, value=8.0, step=0.5
    )
    weekly_distance_target = st.number_input(
        f"Weekly target distance ({cfg.units.distance})",
        min_value=0.0,
        max_value=1000.0,
        value=120.0 if cfg.units.distance == "mi" else 190.0,
        step=5.0,
    )

progress = load_event_readiness(
    mtime,
    sport="cycling",
    weeks=weeks,
    fallback_event_name=event_name,
    fallback_event_date=event_day,
    weekly_hours_target=weekly_hours_target,
    weekly_distance_target_m=(
        weekly_distance_target * 1609.344
        if cfg.units.distance == "mi"
        else weekly_distance_target * 1000.0
    ),
)

event_days = progress["event_days"]
event_summary = progress["event_summary"]
expected_effort = progress["expected_effort"]
durability = progress["durability"]

st.subheader(event_summary.get("name") or event_name)
cols = st.columns(5)
cols[0].metric("Days", int(event_summary.get("days") or len(event_days)))
cols[1].metric("Distance", format_distance(float(event_summary.get("total_distance_m") or 0), cfg))
cols[2].metric(
    "Elevation", format_elevation(float(event_summary.get("total_elevation_m") or 0), cfg)
)
cols[3].metric("Unpaved", _fmt_pct(event_summary.get("unpaved_pct")))
cols[4].metric("Readiness", str(progress["readiness"].get("status", "data limited")))

if event_days.empty:
    st.info("No Garmin event or fallback stage data is available yet.")
    st.stop()

st.subheader("Stage table")
display = event_days.copy()
display["Distance"] = display["distance_m"].map(
    lambda value: format_distance(float(value or 0), cfg)
)
display["Elevation"] = display["elevation_gain_m"].map(
    lambda value: format_elevation(float(value or 0), cfg)
)
if "unpaved_pct" in display:
    display["Unpaved"] = display["unpaved_pct"].map(_fmt_pct)
else:
    display["Unpaved"] = "—"
st.dataframe(
    display[["date", "title", "Distance", "Elevation", "Unpaved", "course_url"]].rename(
        columns={"date": "Date", "title": "Stage", "course_url": "Course"}
    ),
    hide_index=True,
    width="stretch",
    column_config={"Course": st.column_config.LinkColumn("Course")},
)

left, right = st.columns([1, 1])
with left:
    st.subheader("Tour demand")
    st.plotly_chart(
        event_demand_chart(
            event_days,
            distance_to_user_units=_distance_to_user,
            elevation_to_user_units=_elevation_to_user,
            distance_unit=cfg.units.distance,
            elevation_unit=cfg.units.elevation,
        ),
        width="stretch",
    )
with right:
    st.subheader("Expected effort")
    st.plotly_chart(event_effort_chart(expected_effort), width="stretch")

st.subheader("Stage map and elevation")
course_rows = [
    row
    for row in event_days.to_dict("records")
    if row.get("route_points") or row.get("elevation_profile")
]
if course_rows:
    selected_idx = st.selectbox(
        "Stage",
        options=list(range(len(course_rows))),
        format_func=lambda idx: f"{course_rows[idx].get('date')} - {course_rows[idx].get('title')}",
    )
    selected = course_rows[selected_idx]
    map_col, profile_col = st.columns([1, 1])
    with map_col:
        render_course_route_map(selected.get("route_points") or [], height=420)
    with profile_col:
        st.plotly_chart(
            course_elevation_profile_chart(
                selected.get("elevation_profile") or [],
                distance_to_user_units=_distance_to_user,
                elevation_to_user_units=_elevation_to_user,
                distance_unit=cfg.units.distance,
                elevation_unit=cfg.units.elevation,
            ),
            width="stretch",
        )
else:
    st.info("No route geometry is available for these stages yet.")

st.subheader("Durability comparison")
st.plotly_chart(
    tour_durability_chart(
        durability,
        target_distance_m=float(event_summary.get("total_distance_m") or 0.0),
        distance_to_user_units=_distance_to_user,
        unit_label=cfg.units.distance,
    ),
    width="stretch",
)

st.subheader("Forecast and conditions")
forecast_stages = _forecast_stages(event_days)
if not forecast_stages:
    st.info(
        "Forecasts need stage dates and route points. Sync course geometry to enable this view."
    )
else:
    st.caption(
        "Forecast refresh sends rounded stage/course coordinates to Open-Meteo. "
        "Exact full-resolution route traces are not sent. Stages within ~16 days use "
        "the live forecast; dates further out show typical conditions (climatology) "
        "averaged from recent years."
    )
    if st.button("Refresh forecast cache", type="primary"):
        try:
            with st.spinner("Fetching conditions from Open-Meteo..."):
                result = refresh_stage_forecasts(forecast_stages, config=cfg)
        except Exception as exc:  # surface provider/network errors instead of crashing
            st.error(f"Could not refresh some forecasts: {exc}")
        else:
            if result.failures:
                notify = st.warning if result.refreshed else st.error
                notify(
                    f"Updated {result.refreshed} stages; retained {result.retained} previous readings. "
                    f"Failed: {'; '.join(result.failures)}"
                )
            else:
                st.success(f"Refreshed {result.refreshed} stage forecasts.")
    st.dataframe(_forecast_rows(forecast_stages), hide_index=True, width="stretch")
