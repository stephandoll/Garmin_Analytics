"""Route Library -- frequent and familiar route segments."""

from __future__ import annotations

from typing import Any

import streamlit as st

from garmin_analytics.sport_taxonomy import classify
from garmin_analytics.units import format_distance
from garmin_dashboard._data import (
    get_config,
    load_route_heatmap_bundle,
    route_heatmap_cache_key,
)
from garmin_dashboard.components.map_view import RouteHeatmapData, render_route_heatmap
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Route Library -- Garmin Analytics", page_icon="🧭", layout="wide")
st.title("Route Library")

cfg = get_config()
render_sync_banner(cfg)


def _segment_sport_icon(sport: str | None, sub_sport: str | None) -> str:
    base = classify(sport, sub_sport).base_sport
    if base == "cycling":
        return "🚴"
    if base == "running":
        return "🏃"
    return "📍"


def _activity_url(activity_id: int | None) -> str:
    if activity_id is None:
        return ""
    return f"https://connect.garmin.com/modern/activity/{activity_id}"


def _top_segment_rows(data: RouteHeatmapData, limit: int) -> list[dict[str, Any]]:
    rows = sorted(data.segments, key=lambda segment: segment.count, reverse=True)[:limit]
    return [
        {
            "Rank": idx,
            "Sport": _segment_sport_icon(segment.sample_sport, segment.sample_sub_sport),
            "Activities": segment.count,
            "Length": format_distance(segment.length_m, cfg),
            "Start": f"{segment.start_lat:.4f}, {segment.start_lon:.4f}",
            "End": f"{segment.end_lat:.4f}, {segment.end_lon:.4f}",
            "Sample": _activity_url(segment.sample_activity_id),
        }
        for idx, segment in enumerate(rows, start=1)
    ]


_SEGMENT_COLUMN_CONFIG = {
    "Sample": st.column_config.LinkColumn("Sample", display_text="Open activity"),
}


SPORT_OPTIONS = {
    "Cycling": "cycling",
    "Running": "running",
}

with st.sidebar:
    st.header("Route library")
    sport_label = st.radio(
        "Sport",
        options=list(SPORT_OPTIONS),
        horizontal=True,
        key="route_library_sport",
    )
    segment_limit = st.slider("Top segments", min_value=5, max_value=50, value=15, step=5)

bundle = load_route_heatmap_bundle(route_heatmap_cache_key(), sport_base=SPORT_OPTIONS[sport_label])
all_history = bundle.all_history

st.caption(
    "This page reuses the route heatmap cache to list the roads/trails you repeat most often. "
    "Future planned routes can use these segments for familiarity and novelty scoring."
)

st.subheader(f"{sport_label} route library")
cols = st.columns(4)
cols[0].metric("Activities considered", f"{all_history.activity_count:,}")
cols[1].metric("Activities with GPS", f"{all_history.gps_activity_count:,}")
cols[2].metric("Unique segments", f"{len(all_history.segments):,}")
cols[3].metric("Max frequency", f"{all_history.max_frequency:,}")

st.subheader("Most frequent segments")
rows = _top_segment_rows(all_history, segment_limit)
if rows:
    st.dataframe(rows, hide_index=True, width="stretch", column_config=_SEGMENT_COLUMN_CONFIG)
else:
    st.info("No route segments are available yet.")

st.subheader("Familiarity map")
render_route_heatmap(all_history, height=500)

st.subheader("Yearly libraries")
if not bundle.yearly:
    st.info("No yearly route libraries are available.")
else:
    selected_year = st.selectbox(
        "Year",
        options=list(bundle.available_years),
        format_func=str,
        key=f"route_library_year_{SPORT_OPTIONS[sport_label]}",
    )
    by_year = {data.year: data for data in bundle.yearly}
    yearly = by_year[selected_year]
    st.dataframe(
        _top_segment_rows(yearly, segment_limit),
        hide_index=True,
        width="stretch",
        column_config=_SEGMENT_COLUMN_CONFIG,
    )
    render_route_heatmap(yearly, height=420)
