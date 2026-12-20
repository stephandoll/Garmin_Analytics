"""Event thresholds, schedule, readiness projection and local report exports."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from functools import partial
from typing import Any

import pandas as pd
import streamlit as st

from garmin_analytics.units import distance_to_meters, format_distance, format_elevation, meters_to
from garmin_dashboard._data import (
    EventReadinessThresholds,
    build_event_readiness_exports,
    get_config,
    local_today,
    parse_durability_days,
)
from garmin_dashboard.components.charts import (
    fitness_projection_chart,
    long_ride_progression_chart,
    readiness_gap_chart,
    readiness_stack_chart,
    tour_durability_chart,
    tour_training_progress_chart,
)
from garmin_dashboard.components.layout import metric_grid, render_chart


@dataclass(frozen=True)
class EventInputs:
    name: str
    day: date
    sport: str
    weeks: int
    hours: float
    distance_m: float
    long_ride_hours: float | None
    thresholds: EventReadinessThresholds


@dataclass(frozen=True)
class EventLink:
    inputs: EventInputs
    source: str
    stages: tuple[tuple[date, str, tuple[str, ...]], ...]


def threshold_controls(base_thresholds: EventReadinessThresholds) -> EventReadinessThresholds:
    cfg = get_config()
    with st.expander("Advanced readiness thresholds"):
        event_group_gap_days = st.number_input(
            "Event grouping max gap (days)",
            min_value=1,
            value=base_thresholds.event_group_gap_days,
            step=1,
        )
        active_day_min_distance = st.number_input(
            f"Historical active-day distance ({cfg.units.distance})",
            min_value=0.0,
            value=meters_to(float(base_thresholds.active_day_min_distance_m), cfg.units.distance),
            step=5.0,
        )
        active_day_min_hours = st.number_input(
            "Historical active-day hours",
            min_value=0.0,
            value=base_thresholds.active_day_min_hours,
            step=0.5,
        )
        durability_windows = st.text_input(
            "Durability lookback windows (days)",
            value=",".join(str(v) for v in base_thresholds.durability_windows_days),
        )
        durability_blocks = st.text_input(
            "Durability block lengths (days)",
            value=",".join(str(v) for v in base_thresholds.durability_block_days),
        )
        durability_warning_pct = st.number_input(
            "Durability warning threshold (%)",
            min_value=0.0,
            value=base_thresholds.durability_warning_pct,
            step=5.0,
        )
        match_distance_weight = st.number_input(
            "Match weight: distance",
            min_value=0.0,
            value=base_thresholds.match_distance_weight,
            step=0.05,
        )
        match_elevation_weight = st.number_input(
            "Match weight: elevation",
            min_value=0.0,
            value=base_thresholds.match_elevation_weight,
            step=0.05,
        )
        match_days_weight = st.number_input(
            "Match weight: event days",
            min_value=0.0,
            value=base_thresholds.match_days_weight,
            step=0.05,
        )
        fatigue_tsb_threshold = st.number_input(
            "Fatigue TSB threshold",
            value=base_thresholds.fatigue_tsb_threshold,
            step=1.0,
        )
        fresh_status_tsb_threshold = st.number_input(
            "Very fresh TSB threshold",
            value=base_thresholds.fresh_status_tsb_threshold,
            step=1.0,
        )
    return replace(
        base_thresholds,
        event_group_gap_days=int(event_group_gap_days),
        active_day_min_distance_m=distance_to_meters(active_day_min_distance, cfg.units.distance),
        active_day_min_hours=float(active_day_min_hours),
        match_distance_weight=float(match_distance_weight),
        match_elevation_weight=float(match_elevation_weight),
        match_days_weight=float(match_days_weight),
        durability_windows_days=parse_durability_days(durability_windows, "lookback windows"),
        durability_block_days=parse_durability_days(durability_blocks, "block lengths"),
        durability_warning_pct=float(durability_warning_pct),
        fatigue_tsb_threshold=float(fatigue_tsb_threshold),
        fresh_status_tsb_threshold=float(fresh_status_tsb_threshold),
    )


def render(progress: dict[str, Any], thresholds: EventReadinessThresholds) -> None:
    _headline(progress)
    _projection(progress, thresholds)
    _schedule(progress["planned_schedule"])
    _signals(progress["readiness"])
    _history(progress)
    _weekly_detail(progress["weekly"])
    _exports(progress)


def _headline(progress: dict[str, Any]) -> None:
    cfg = get_config()
    plan_cache = progress["plan_cache"]
    readiness = progress["readiness"]
    confidence = progress.get("confidence") or readiness.get("confidence") or {}
    plan_source = progress["plan_source"]
    event_summary = progress["event_summary"]
    event_start = event_summary["start_date"]
    days_to_event = (event_start - local_today(cfg)).days if event_start else "—"

    source_status = plan_cache.get("status")
    if plan_source in {"garmin_connect", "garmin_connect_db"}:
        st.caption(
            f"Garmin Connect calendar · {plan_cache.get('workout_count', 0)} planned workouts"
        )
    elif source_status in {"missing", "disabled", "unsupported", "error"}:
        st.warning(
            "Garmin Connect plan/calendar data is not available; using fallback targets. "
            f"Sync status: {source_status}."
        )
    else:
        st.info("Using fallback training targets.")

    kpi_cols = metric_grid(6)
    kpi_cols[0].metric("Days to event", days_to_event)
    kpi_cols[1].metric("Event days", event_summary.get("days", 0))
    kpi_cols[2].metric("Readiness", str(readiness.get("status", "data limited")).title())
    for col, (label, field) in zip(
        kpi_cols[3:],
        [
            ("CTL now", "ctl"),
            ("Projected CTL", "projected_ctl"),
            ("Projected TSB", "projected_tsb"),
        ],
        strict=True,
    ):
        value = readiness.get(field)
        col.metric(label, "—" if value is None else f"{value:.1f}")
    confidence_label = str(confidence.get("label") or "Unknown")
    confidence_score = confidence.get("score")
    if confidence_score is not None:
        confidence_label += f" ({confidence_score:.0f}/100)"
    with st.expander(f"Projection confidence: {confidence_label}"):
        for reason in confidence.get("reasons") or ["No confidence details available."]:
            st.write(f"- {reason}")


def _projection(progress: dict[str, Any], thresholds: EventReadinessThresholds) -> None:
    cfg = get_config()
    weekly = progress["weekly"]
    to_user = partial(meters_to, unit=cfg.units.distance)
    st.subheader("Fitness projection")
    render_chart(fitness_projection_chart(progress["projection"]))

    st.divider(gap="small")
    st.subheader("Training schedule and plan progress")
    render_chart(
        tour_training_progress_chart(
            weekly,
            distance_to_user_units=to_user,
            unit_label=cfg.units.distance,
        ),
    )

    left, right = st.columns([1, 1])
    with left:
        st.subheader("Long-ride progression")
        render_chart(long_ride_progression_chart(weekly))

    with right:
        st.subheader("Readiness gap")
        render_chart(
            readiness_gap_chart(
                progress["readiness"],
                progress["event_summary"],
                progress["durability"],
                durability_window_days=thresholds.primary_durability_window,
            ),
        )


def _schedule(planned_schedule: pd.DataFrame) -> None:
    cfg = get_config()
    if not planned_schedule.empty:
        with st.expander("Planned workouts to event"):
            schedule = planned_schedule.copy()
            date_col = "date" if "date" in schedule else "workout_date"
            keep = [
                col
                for col in (
                    date_col,
                    "title",
                    "sport",
                    "workout_type",
                    "duration_sec",
                    "distance_m",
                    "planned_load",
                    "plan_name",
                )
                if col in schedule.columns
            ]
            display = schedule[keep].copy()
            if "duration_sec" in display:
                display["duration_h"] = display["duration_sec"].map(
                    lambda s: None if s is None else float(s) / 3600.0
                )
                display = display.drop(columns=["duration_sec"])
            if "distance_m" in display:
                display["distance"] = display["distance_m"].map(
                    lambda m: format_distance(float(m or 0.0), cfg)
                )
                display = display.drop(columns=["distance_m"])
            st.dataframe(display, hide_index=True, width="stretch")


def _signals(readiness: dict[str, Any]) -> None:
    st.subheader("Readiness signals and action flags")
    render_chart(readiness_stack_chart(readiness))
    flags = readiness.get("flags") or []
    if flags:
        for flag in flags:
            st.write(f"- {flag}")
    else:
        st.write("- No readiness flags available.")


def _exports(progress: dict[str, Any]) -> None:
    with st.expander("Export event readiness", on_change="rerun") as panel:
        if not panel.open:
            return
        exports = build_event_readiness_exports(progress, get_config())
        st.download_button(
            "Download Markdown summary",
            data=exports["markdown"],
            file_name="event_readiness_summary.md",
            mime="text/markdown",
        )
        st.download_button(
            "Download JSON snapshot",
            data=exports["json"],
            file_name="event_readiness_snapshot.json",
            mime="application/json",
        )
        for name, csv_text in exports["csv"].items():
            st.download_button(
                f"Download {name.replace('_', ' ')} CSV",
                data=csv_text,
                file_name=f"event_readiness_{name}.csv",
                mime="text/csv",
            )


def _history(progress: dict[str, Any]) -> None:
    cfg = get_config()
    historical_events = progress["historical_events"]
    st.subheader("Historical comparison and durability")
    left, right = st.columns([1, 1])
    with left:
        render_chart(
            tour_durability_chart(
                progress["durability"],
                target_distance_m=float(progress["event_summary"].get("total_distance_m") or 0.0),
                distance_to_user_units=partial(meters_to, unit=cfg.units.distance),
                unit_label=cfg.units.distance,
            ),
        )
    with right:
        if historical_events.empty:
            st.info("No historical multi-day cycling blocks matched this event yet.")
        else:
            hist = historical_events.copy()
            hist["Distance"] = hist["total_distance_m"].map(
                lambda m: format_distance(float(m), cfg)
            )
            hist["Elevation"] = hist["total_elevation_m"].map(
                lambda m: format_elevation(float(m), cfg)
            )
            hist_display = hist[
                [
                    "start_date",
                    "end_date",
                    "days",
                    "Distance",
                    "Elevation",
                    "total_hours",
                    "total_load",
                    "ctl_start",
                    "tsb_start",
                ]
            ].rename(
                columns={
                    "start_date": "Start",
                    "end_date": "End",
                    "days": "Days",
                    "total_hours": "Hours",
                    "total_load": "Load",
                    "ctl_start": "CTL start",
                    "tsb_start": "TSB start",
                }
            )
            numeric = ["Hours", "Load", "CTL start", "TSB start"]
            hist_display[numeric] = hist_display[numeric].round(1)
            st.dataframe(hist_display, hide_index=True, width="stretch")


def _weekly_detail(weekly: pd.DataFrame) -> None:
    if weekly.empty:
        return
    cfg = get_config()
    with st.expander("Weekly detail"):
        detail = weekly.copy()
        detail["actual_distance"] = detail["actual_distance_m"].map(
            lambda m: format_distance(float(m), cfg)
        )
        detail["planned_distance"] = detail["planned_distance_m"].map(
            lambda m: format_distance(float(m), cfg) if float(m or 0) > 0 else "—"
        )
        display = detail[
            [
                "week",
                "planned_hours",
                "actual_hours",
                "planned_distance",
                "actual_distance",
                "actual_load",
                "long_ride_hours",
                "hours_completion_pct",
            ]
        ].rename(
            columns={
                "week": "Week",
                "planned_hours": "Planned h",
                "actual_hours": "Actual h",
                "planned_distance": "Planned distance",
                "actual_distance": "Actual distance",
                "actual_load": "Load",
                "long_ride_hours": "Longest ride h",
                "hours_completion_pct": "Hours %",
            }
        )
        numeric = ["Planned h", "Actual h", "Load", "Longest ride h", "Hours %"]
        display[numeric] = display[numeric].round(1)
        st.dataframe(display, hide_index=True, width="stretch")
