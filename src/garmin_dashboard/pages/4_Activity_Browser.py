"""Activity Browser page -- filterable table + per-activity detail view.

The detail panel includes the GPS route map (via ``map_view``) when the
selected activity has GPS data; per-second telemetry charts are left to
a future dedicated activity-detail page.
"""

from __future__ import annotations

import streamlit as st

from garmin_analytics.units import format_distance, format_pace
from garmin_dashboard._data import (
    activity_timestamp_local_date,
    cache_mtime,
    get_config,
    load_activities,
    load_activity_map,
    selectable_sports,
)
from garmin_dashboard.components.filters import date_range_picker, sport_multiselect
from garmin_dashboard.components.map_view import render_activity_map
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Activity Browser -- Garmin Analytics", page_icon="🚴", layout="wide")
st.title("Activity Browser")

cfg = get_config()
render_sync_banner(cfg)

mtime = cache_mtime()

with st.sidebar:
    st.header("Filters")
    start, end = date_range_picker(default_days=90, key="ab_dates")
    sports = sport_multiselect(selectable_sports(mtime), key="ab_sports")
    limit = st.slider("Max activities", min_value=20, max_value=1000, value=200, step=20)

activities = load_activities(
    mtime,
    sports=sports or None,
    start=start,
    end=end,
    limit=limit,
)

st.subheader(f"{len(activities)} activities in {start.isoformat()} - {end.isoformat()}")

if not activities:
    st.info("No activities match the current filters.")
    st.stop()


def _activity_day(a) -> str:
    return (activity_timestamp_local_date(a.start_ts, cfg) or a.start_ts.date()).isoformat()


table_rows = [
    {
        "id": a.activity_id,
        "Date": _activity_day(a),
        "Sport": f"{a.sport}/{a.sub_sport}" if a.sub_sport else a.sport,
        "Distance": format_distance(a.distance_m, cfg) if a.distance_m else "—",
        "Duration (min)": f"{a.duration_s / 60.0:.0f}" if a.duration_s else "—",
        "Avg HR": "—" if a.avg_hr is None else f"{a.avg_hr:.0f}",
        "Avg Power (W)": "—" if a.avg_power is None else f"{a.avg_power:.0f}",
        "TL": "—" if a.training_load is None else f"{a.training_load:.0f}",
    }
    for a in activities
]
st.caption("Click a row to drill into that activity below.")
table_event = st.dataframe(
    table_rows,
    hide_index=True,
    width="stretch",
    on_select="rerun",
    selection_mode="single-row",
    key="ab_table",
)

st.markdown("---")
st.subheader("Activity detail")

selected_rows = getattr(table_event, "selection", {}).get("rows", []) if table_event else []
option_labels = {f"{a.activity_id} -- {_activity_day(a)} -- {a.sport}": a for a in activities}
label_list = list(option_labels.keys())

if selected_rows:
    default_index = int(selected_rows[0])
    if default_index < 0 or default_index >= len(label_list):
        default_index = 0
else:
    default_index = 0

selected_label = st.selectbox(
    "Or pick from the list",
    options=label_list,
    index=default_index,
)
selected = option_labels[selected_label]

cols = st.columns(4)
cols[0].metric("Distance", format_distance(selected.distance_m, cfg))
cols[1].metric("Duration", f"{selected.duration_s / 60.0:.0f} min" if selected.duration_s else "—")
if selected.distance_m and selected.duration_s:
    avg_mps = selected.distance_m / selected.duration_s
    cols[2].metric("Avg pace", format_pace(avg_mps, cfg))
else:
    cols[2].metric("Avg pace", "—")
cols[3].metric(
    "Training load",
    "—" if selected.training_load is None else f"{selected.training_load:.0f}",
)

st.markdown("---")
st.subheader("Route map")

metric_choice = st.radio(
    "Color the route by",
    options=["speed", "heart_rate", "power"],
    format_func=lambda v: {"speed": "Speed", "heart_rate": "Heart rate", "power": "Power"}[v],
    horizontal=True,
    key="ab_map_metric",
)
map_data = load_activity_map(mtime, selected.activity_id)
render_activity_map(map_data, metric=metric_choice)
