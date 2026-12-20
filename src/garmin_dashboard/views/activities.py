"""Browse activities or compare a target to similar efforts."""

from __future__ import annotations

import streamlit as st

from garmin_analytics.units import format_distance, format_pace, meters_to
from garmin_dashboard._data import (
    ActivityRow,
    cache_mtime,
    get_config,
    load_activities,
    load_activity_map,
    selectable_sports,
)
from garmin_dashboard.components.filters import date_range_picker, sport_multiselect
from garmin_dashboard.components.layout import empty_state, metric_grid
from garmin_dashboard.components.map_view import ColorMetric, render_activity_map
from garmin_dashboard.components.navigation import ACTIVITIES, linked_value
from garmin_dashboard.reports import compare


def _browse(mtime: int) -> ActivityRow | None:
    with st.sidebar:
        window = date_range_picker(default_days=90, key="ab_dates")
        sports = sport_multiselect(selectable_sports(mtime), key="ab_sports")
        limit = st.slider("Max activities", 20, 1000, 200, step=20, key="ab_limit")

    if window is None:
        return None
    start, end = window
    activities = load_activities(mtime, sports=sports or None, start=start, end=end, limit=limit)
    st.caption(f"{len(activities)} activities · {start} to {end}")
    if not activities:
        empty_state("No matching activities", "Widen the date range or clear the sport filter.")
        return None

    unit = get_config().units.distance
    rows = [
        {
            "ID": a.activity_id,
            "Date": a.start_ts.date(),
            "Sport": f"{a.sport}/{a.sub_sport}" if a.sub_sport else a.sport,
            f"Distance ({unit})": round(meters_to(a.distance_m, unit), 2) if a.distance_m else None,
            "Duration (min)": round(a.duration_s / 60) if a.duration_s else None,
            "Avg HR (bpm)": a.avg_hr,
            "Avg power (W)": a.avg_power,
            "Load": a.training_load,
        }
        for a in activities
    ]
    # Let Streamlit key the selection by the displayed rows. A fixed key reuses
    # a row index after a filter or sync has put a different activity there.
    event = st.dataframe(rows, hide_index=True, on_select="rerun", selection_mode="single-row")
    selection = event.selection.rows
    if selection and selection[0] < len(activities):
        return activities[selection[0]]
    return st.selectbox(
        "Select a row above or choose an activity",
        activities,
        format_func=lambda a: f"#{a.activity_id} · {a.start_ts.date()} · {a.sport}",
    )


def _detail(mtime: int, selected: ActivityRow) -> None:
    cfg = get_config()
    st.subheader(f"{selected.sport.title()} · {selected.start_ts:%Y-%m-%d %H:%M %Z}")
    cols = metric_grid(4)
    cols[0].metric("Distance", format_distance(selected.distance_m, cfg))
    cols[1].metric(
        "Duration", f"{selected.duration_s / 60:.0f} min" if selected.duration_s else "—"
    )
    pace = (
        format_pace(selected.distance_m / selected.duration_s, cfg)
        if selected.distance_m and selected.duration_s
        else "—"
    )
    cols[2].metric("Avg pace", pace)
    cols[3].metric(
        "Training load", "—" if selected.training_load is None else f"{selected.training_load:.0f}"
    )
    ACTIVITIES.drill_down(
        "Compare this activity",
        "Compare",
        value=selected.activity_id,
        description=f"Comparing activity #{selected.activity_id} from Browse",
        key="compare_activity",
    )
    st.subheader("Route map")
    metrics: tuple[ColorMetric, ...] = ("speed", "heart_rate", "power")
    default = cfg.dashboard.map_color_metric
    metric = st.radio(
        "Color the route by",
        options=metrics,
        index=metrics.index("heart_rate" if default == "hr" else default),
        format_func=lambda v: {"speed": "Speed", "heart_rate": "Heart rate", "power": "Power"}[v],
        horizontal=True,
        key="ab_map_metric",
    )
    render_activity_map(load_activity_map(mtime, selected.activity_id), metric=metric)


def render() -> None:
    view = ACTIVITIES.select_view()
    mtime = cache_mtime()
    activity_id = linked_value(int)
    selected = None
    if activity_id is not None:
        # A linked record can predate the browser window or exceed the target picker's row limit.
        matches = load_activities(mtime, activity_id=activity_id, limit=1)
        if not matches:
            st.warning("This activity is no longer available. Reset to choose another activity.")
            return
        selected = matches[0]
    if view == "Compare":
        compare.render(mtime, selected)
    else:
        selected = selected or _browse(mtime)
        if selected is not None:
            _detail(mtime, selected)


render()
