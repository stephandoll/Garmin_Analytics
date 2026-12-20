"""Season goals, event readiness and stage logistics."""

from __future__ import annotations

from datetime import date, timedelta

import streamlit as st

from garmin_analytics.units import distance_to_meters
from garmin_dashboard._data import (
    cache_mtime,
    event_readiness_thresholds,
    get_config,
    load_event_readiness,
    local_today,
)
from garmin_dashboard.components.navigation import PLANNING, linked_value
from garmin_dashboard.reports import readiness, season, stages
from garmin_dashboard.reports.readiness import EventInputs, EventLink


def _inputs(*, tour: bool) -> EventInputs | None:
    cfg = get_config()
    unit = cfg.units.distance
    key = "tour" if tour else "event"
    distance = (120.0 if tour else 100.0) if unit == "mi" else (190.0 if tour else 160.0)
    with st.sidebar:
        sport = "cycling" if tour else st.text_input("Primary sport", value="cycling")
        weeks = st.slider("History (weeks)", 4, 52, 20 if tour else 16, key=f"{key}_weeks")
        with st.expander("Fallback event and targets"):
            name = st.text_input(
                "Event name", "Gravel bike tour" if tour else "Bike tour", key=f"{key}_name"
            )
            day = st.date_input(
                "Event date",
                local_today(cfg) + timedelta(days=180),
                key=f"{key}_day",
                format="YYYY-MM-DD",
            )
            if not isinstance(day, date):
                st.warning("Select a date to use as the fallback event.")
                return None
            hours = st.number_input("Weekly target hours", 0.0, 40.0, 8.0, 0.5, key=f"{key}_hours")
            target = st.number_input(
                f"Weekly distance ({unit})", 0.0, 1000.0, distance, 5.0, key=f"{key}_distance"
            )
            long_ride = None if tour else st.number_input("Long ride (hours)", 0.0, 24.0, 5.0, 0.5)
        try:
            thresholds = event_readiness_thresholds(cfg)
            if not tour:
                thresholds = readiness.threshold_controls(thresholds)
        except ValueError as exc:
            st.error(str(exc))
            return None
    return EventInputs(
        name, day, sport, weeks, hours, distance_to_meters(target, unit), long_ride, thresholds
    )


def _event(*, tour: bool) -> None:
    linked = linked_value(EventLink)
    inputs = linked.inputs if linked else _inputs(tour=tour)
    if inputs is None:
        return
    progress = load_event_readiness(
        cache_mtime(),
        fallback_event_name=inputs.name,
        fallback_event_date=inputs.day,
        sport=inputs.sport,
        weeks=inputs.weeks,
        weekly_hours_target=inputs.hours,
        weekly_distance_target_m=inputs.distance_m,
        long_ride_hours_target=inputs.long_ride_hours,
        thresholds=inputs.thresholds,
    )
    # The loader selects the next matching block, which can change after a sync.
    selection = EventLink(
        inputs,
        progress["event_source"],
        tuple(
            (row.date, row.title, tuple(row.course_ids))
            for row in progress["event_days"].itertuples()
        ),
    )
    if linked is not None and linked != selection:
        st.warning("The selected event block has changed. Reset to load the current event.")
        return

    summary = progress["event_summary"]
    st.subheader(summary.get("name") or inputs.name)
    source = "Garmin Connect" if selection.source == "garmin_connect" else "Fallback event"
    st.caption(
        f"{source} · {inputs.sport.title()} · {summary.get('start_date') or inputs.day} · {inputs.weeks} weeks of history"
    )
    if selection.source != "garmin_connect":
        st.warning("No synced future event block found. Using fallback inputs.")
    PLANNING.drill_down(
        "Check readiness for these stages" if tour else "View stages for this event",
        "Event readiness" if tour else "Stages & forecast",
        value=selection,
        description=f"Using targets from {'Stages & forecast' if tour else 'Event readiness'}",
        key="tour_to_event" if tour else "event_to_tour",
    )
    if tour:
        stages.render(progress)
    else:
        readiness.render(progress, inputs.thresholds)


view = PLANNING.select_view()
if view == "Season":
    season.render()
else:
    _event(tour=view == "Stages & forecast")
