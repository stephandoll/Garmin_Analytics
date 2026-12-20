"""Route density and frequent segments for the same sport and period."""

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
from garmin_dashboard.components.layout import metric_grid
from garmin_dashboard.components.map_view import RouteHeatmapData, render_route_heatmap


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
    cfg = get_config()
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


def render() -> None:
    sport = st.sidebar.radio("Sport", ["Cycling", "Running"], horizontal=True, key="routes_sport")
    bundle = load_route_heatmap_bundle(route_heatmap_cache_key(), sport_base=sport.lower())
    periods = {"All history": bundle.all_history, **{str(d.year): d for d in bundle.yearly}}
    period = st.sidebar.selectbox(
        "Period", list(periods), key=f"routes_period_{sport}", disabled=not bundle.yearly
    )
    limit = st.sidebar.slider("Top segments", 5, 50, 15, step=5, key="routes_limit")
    data = periods[period]
    st.caption(f"{sport} · {period} · warmer, wider segments indicate more frequent use")
    cols = metric_grid(4)
    cols[0].metric("Activities", f"{data.activity_count:,}")
    cols[1].metric("With GPS", f"{data.gps_activity_count:,}")
    cols[2].metric("Unique segments", f"{len(data.segments):,}")
    cols[3].metric("Max frequency", f"{data.max_frequency:,}")
    render_route_heatmap(data)
    if not data.has_segments:
        return
    st.subheader("Most frequent segments")
    st.dataframe(
        _top_segment_rows(data, limit),
        hide_index=True,
        column_config={
            "Sample": st.column_config.LinkColumn("Sample", display_text="Open activity")
        },
    )


render()
