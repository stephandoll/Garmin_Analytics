"""Route Heatmaps page -- all-history and yearly route-density maps."""

from __future__ import annotations

import streamlit as st

from garmin_dashboard._data import (
    get_config,
    load_route_heatmap_bundle,
    route_heatmap_cache_key,
)
from garmin_dashboard.components.map_view import RouteHeatmapData, render_route_heatmap
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Route Heatmaps -- Garmin Analytics", page_icon="🗺️", layout="wide")
st.title("Route Heatmaps")

cfg = get_config()
render_sync_banner(cfg)


def _render_summary(data: RouteHeatmapData) -> None:
    cols = st.columns(4)
    cols[0].metric("Activities considered", f"{data.activity_count:,}")
    cols[1].metric("Activities with GPS paths", f"{data.gps_activity_count:,}")
    cols[2].metric("Route segments", f"{len(data.segments):,}")
    cols[3].metric("Max segment frequency", f"{data.max_frequency:,}")


SPORT_OPTIONS = {
    "Cycling": "cycling",
    "Running": "running",
}

with st.sidebar:
    st.header("Filters")
    sport_label = st.radio(
        "Sport",
        options=list(SPORT_OPTIONS),
        horizontal=True,
        key="route_heatmap_sport",
    )

sport_base = SPORT_OPTIONS[sport_label]
bundle = load_route_heatmap_bundle(route_heatmap_cache_key(), sport_base=sport_base)

st.caption(
    "Maps are built from detailed GPS paths only. Hotter and wider segments indicate "
    "roads or trails used by more activities."
)

st.subheader(f"{sport_label} all history")
_render_summary(bundle.all_history)
render_route_heatmap(bundle.all_history)

st.markdown("---")
st.subheader(f"{sport_label} by year")

if not bundle.yearly:
    st.info(f"No yearly GPS route heatmaps are available for {sport_label.lower()}.")
else:
    years = list(bundle.available_years)
    selected_year = st.selectbox(
        "Year",
        options=years,
        index=0,
        format_func=str,
        key=f"route_heatmap_year_{sport_base}",
    )
    by_year = {data.year: data for data in bundle.yearly}
    selected = by_year[selected_year]
    _render_summary(selected)
    render_route_heatmap(selected)
