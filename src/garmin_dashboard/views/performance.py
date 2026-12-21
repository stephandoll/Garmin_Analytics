"""Performance by sport, recent best efforts and all-time records."""

from __future__ import annotations

from datetime import date, timedelta
from functools import partial

import pandas as pd
import streamlit as st

from garmin_analytics.sport_taxonomy import classify
from garmin_analytics.units import (
    distance_to_meters,
    elevation_to_meters,
    format_distance,
    format_elevation,
    format_pace,
    format_speed,
    meters_to,
    meters_to_elev,
    mps_to_speed,
)
from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_activity_date_bounds,
    load_activity_peak_curve,
    load_peak_power_curve,
    load_performance_trends,
    load_yoy_cumulative,
    local_today,
    selectable_sports,
)
from garmin_dashboard.components.charts import (
    activity_peak_curve_chart,
    adjusted_speed_pace_trend_chart,
    efficiency_factor_trend_chart,
    has_weather_observations,
    peak_power_curve_chart,
    yoy_cumulative_chart,
)
from garmin_dashboard.components.layout import empty_state, metric_grid, render_chart
from garmin_dashboard.components.navigation import ACTIVITIES, PERFORMANCE
from garmin_dashboard.reports import records


def _sport(mtime: int, key: str) -> str:
    sports = selectable_sports(mtime) or ("cycling", "running")
    default = next(
        (
            i
            for preferred in ("cycling", "running")
            for i, s in enumerate(sports)
            if preferred in s.lower()
        ),
        0,
    )
    return st.sidebar.selectbox("Sport", sports, index=default, key=key)


def _date_filters(mtime: int, sport: str) -> tuple[date, date]:
    bounds = load_activity_date_bounds(mtime, sport=sport)
    end_day = bounds["end"] or local_today()
    start_day = bounds["start"] or end_day - timedelta(days=365)
    key = f"{sport}_{start_day}_{end_day}"
    start = st.sidebar.date_input(
        "Start date",
        start_day,
        min_value=start_day,
        max_value=end_day,
        key=f"pt_start_{key}",
        format="YYYY-MM-DD",
    )
    end = st.sidebar.date_input(
        "End date",
        end_day,
        min_value=start_day,
        max_value=end_day,
        key=f"pt_end_{key}",
        format="YYYY-MM-DD",
    )
    if not isinstance(start, date) or not isinstance(end, date):
        st.warning("Choose both dates. Showing all available history for this sport.")
        return start_day, end_day
    if end < start:
        st.warning("End date was before start date; using the start date as the end date.")
        end = start
    return start, end


def _filtered_trends(mtime: int, sport: str, start: date, end: date) -> pd.DataFrame:
    units = get_config().units
    smoothing = st.sidebar.slider("Smoothing window (activities)", 1, 15, 5, step=2)
    with st.sidebar.expander("Distance and elevation"):
        minimum = st.number_input(f"Minimum distance ({units.distance})", 0.0, 1000.0, 0.0, 1.0)
        maximum = st.number_input(f"Maximum distance ({units.distance})", 0.0, 1000.0, 0.0, 5.0)
        elevation = st.number_input(
            f"Maximum elevation gain ({units.elevation})", 0.0, 100000.0, 0.0, 100.0
        )
        st.caption("Zero means no limit.")
    return load_performance_trends(
        mtime,
        sport=sport,
        start=start,
        end=end,
        min_distance_m=distance_to_meters(minimum, units.distance) if minimum else None,
        max_distance_m=distance_to_meters(maximum, units.distance) if maximum else None,
        max_elevation_gain_m=elevation_to_meters(elevation, units.elevation) if elevation else None,
        smoothing_window=smoothing,
    )


def _speed_and_efficiency(performance: pd.DataFrame, sport: str) -> None:
    cfg = get_config()
    running = "run" in sport.lower()
    st.subheader(
        "Adjusted pace" if running else "Adjusted speed",
        help="Points are raw observations. The rolling median adjusts for elevation gain, with a separate weather overlay when available.",
    )
    render_chart(
        adjusted_speed_pace_trend_chart(
            performance,
            sport=sport,
            distance_unit=cfg.units.distance,
            pace_unit=cfg.units.pace,
            elevation_unit=cfg.units.elevation,
        )
    )
    if has_weather_observations(performance):
        st.caption(
            "Weather adjustment uses data from [Open-Meteo](https://open-meteo.com/) "
            "([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/))."
        )
    cols = metric_grid(4)
    latest = float(performance.iloc[-1]["adjusted_speed_mps"])
    cols[0].metric(
        "Latest adjusted pace" if running else "Latest adjusted speed",
        format_pace(latest, cfg) if running else format_speed(latest, cfg),
    )
    cols[1].metric("Activities", len(performance))
    cols[2].metric("Median distance", format_distance(performance["distance_m"].median(), cfg))
    cols[3].metric(
        "Median elevation", format_elevation(performance["elevation_gain_m"].median(), cfg)
    )

    st.subheader("Efficiency factor")
    for unit, cohort in performance.groupby("efficiency_unit"):
        chart = efficiency_factor_trend_chart(cohort)
        chart.update_yaxes(title=f"Efficiency ({unit})")
        render_chart(chart, key=f"ef-{unit}")


def _cohorts(performance: pd.DataFrame) -> None:
    cfg = get_config()
    cohort = performance.assign(
        distance_bucket=(performance["distance_m"] / 5000).round() * 5000,
        elevation_bucket=(performance["elevation_gain_m"] / 100).round() * 100,
    )
    summary = (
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
    summary = (
        summary[summary["activities"] >= 2]
        .sort_values(["activities", "last_day"], ascending=False)
        .head(10)
        .copy()
    )
    if summary.empty:
        st.info("No comparable groups found in this filtered set.")
        return
    summary["distance_bucket"] = summary["distance_bucket"].map(
        lambda m: f"~{format_distance(m, cfg, places=0)}"
    )
    summary["elevation_bucket"] = summary["elevation_bucket"].map(
        lambda m: f"~{format_elevation(m, cfg)}"
    )
    summary["median_speed"] = summary["median_speed"].map(lambda v: format_speed(v, cfg))
    st.dataframe(
        summary.rename(
            columns={
                "distance_bucket": "Distance",
                "elevation_bucket": "Elevation",
                "efficiency_unit": "EF unit",
                "activities": "Activities",
                "first_day": "First",
                "last_day": "Latest",
                "median_speed": "Median speed",
                "median_efficiency": "Median EF",
            }
        ).round(2),
        hide_index=True,
    )


def _detail(performance: pd.DataFrame) -> None:
    cfg = get_config()
    detail = pd.DataFrame(
        {
            "Day": performance["day"],
            "Activity": performance["activity_id"],
            f"Distance ({cfg.units.distance})": performance["distance_m"].map(
                partial(meters_to, unit=cfg.units.distance)
            ),
            "Duration (min)": performance["duration_s"] / 60,
            f"Elevation ({cfg.units.elevation})": performance["elevation_gain_m"].map(
                partial(meters_to_elev, unit=cfg.units.elevation)
            ),
            "Avg HR (bpm)": performance["avg_hr"],
            "Avg power (W)": performance["avg_power"],
            "Load": performance["training_load"],
            "Efficiency": performance["efficiency_factor"],
            "EF unit": performance["efficiency_unit"],
        }
    )
    event = st.dataframe(
        detail.round(2), hide_index=True, selection_mode="single-row", on_select="rerun"
    )
    if event.selection.rows:
        activity_id = int(detail.iloc[event.selection.rows[0]]["Activity"])
        ACTIVITIES.drill_down(
            "Open activity",
            "Browse",
            value=activity_id,
            description=f"Activity #{activity_id} from Performance",
            key="open_trend",
        )


def _trends() -> None:
    mtime = cache_mtime()
    sport = _sport(mtime, "pt_sport")
    start, end = _date_filters(mtime, sport)
    performance = _filtered_trends(mtime, sport, start, end)
    st.caption(f"{sport.title()} · {start} to {end}")
    unit = get_config().units.distance
    if performance.empty:
        empty_state(
            "No performance data matches these filters",
            "Widen the date range or remove distance and elevation limits.",
        )
    else:
        _activity_trends(performance, sport)

    yearly = load_yoy_cumulative(mtime, sport=sport, years=4)
    if yearly.empty or not yearly["distance_m"].any():
        return
    st.subheader("Year-over-year cumulative progress")
    st.caption(f"{sport.title()} · four calendar years, independent of the activity filters")
    render_chart(
        yoy_cumulative_chart(
            yearly,
            value_col="distance_m",
            title="Distance",
            value_to_user_units=partial(meters_to, unit=unit),
            unit_label=unit,
        )
    )


def _activity_trends(performance: pd.DataFrame, sport: str) -> None:
    unit = get_config().units.distance
    speed_rows = performance["efficiency_unit"] == "(m/s)/bpm"
    performance.loc[speed_rows, ["efficiency_factor", "smoothed_efficiency_factor"]] *= (
        mps_to_speed(1.0, unit)
    )
    performance.loc[speed_rows, "efficiency_unit"] = "mph/bpm" if unit == "mi" else "(km/h)/bpm"
    _speed_and_efficiency(performance, sport)
    with st.expander("Comparable efforts by distance and elevation", on_change="rerun") as groups:
        if groups.open:
            _cohorts(performance)
    with st.expander("Activity detail", on_change="rerun") as details:
        if details.open:
            _detail(performance)


def _best_efforts() -> None:
    mtime = cache_mtime()
    cfg = get_config()
    sport = _sport(mtime, "best_effort_sport")
    st.caption(f"{sport.title()} · best efforts over the last 30, 90 and 365 days")
    if classify(sport).base_sport == "cycling":
        st.subheader("Cycling power by duration")
        render_chart(peak_power_curve_chart(load_peak_power_curve(mtime)))
    st.subheader("Fastest qualifying activities")
    render_chart(
        activity_peak_curve_chart(
            load_activity_peak_curve(mtime, sport=sport),
            sport=sport,
            distance_to_user_units=partial(meters_to, unit=cfg.units.distance),
            distance_unit=cfg.units.distance,
            pace_unit=cfg.units.pace,
        )
    )


view = PERFORMANCE.select_view()
if view == "Trends":
    _trends()
elif view == "Best efforts":
    _best_efforts()
else:
    records.render()
