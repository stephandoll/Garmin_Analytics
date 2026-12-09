"""Event Readiness page -- event demand, training schedule, and readiness projection."""

from __future__ import annotations

import math
from datetime import date, timedelta
from functools import partial

import streamlit as st

from garmin_analytics.gpx import GPX_MIME_TYPE
from garmin_analytics.units import format_distance, format_elevation, meters_to, meters_to_elev
from garmin_dashboard._data import (
    EventReadinessThresholds,
    build_event_readiness_exports,
    cache_mtime,
    event_readiness_thresholds,
    get_config,
    load_event_readiness,
    local_today,
)
from garmin_dashboard.components.charts import (
    combined_course_elevation_profile_chart,
    course_elevation_profile_chart,
    event_demand_chart,
    event_effort_chart,
    fitness_projection_chart,
    long_ride_progression_chart,
    readiness_gap_chart,
    readiness_stack_chart,
    tour_durability_chart,
    tour_training_progress_chart,
)
from garmin_dashboard.components.map_view import (
    render_combined_course_route_map,
    render_course_route_map,
)
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Event Readiness -- Garmin Analytics", page_icon="🚴", layout="wide")
st.title("Event Readiness")

cfg = get_config()
render_sync_banner(cfg)
mtime = cache_mtime()


def _distance_to_meters(value: float) -> float:
    return value * 1609.344 if cfg.units.distance == "mi" else value * 1000.0


def _fmt_num(value: float | None, suffix: str = "", places: int = 1) -> str:
    if value is None:
        return "—"
    return f"{float(value):.{places}f}{suffix}"


def _fmt_pct(value: float | None, places: int = 0) -> str:
    if value is None:
        return "—"
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(numeric):
        return "—"
    return f"{numeric:.{places}f}%"


def _parse_ints(value: str, fallback: tuple[int, ...]) -> tuple[int, ...]:
    out: list[int] = []
    for part in value.split(","):
        text = part.strip()
        if not text:
            continue
        try:
            parsed = int(text)
        except ValueError:
            continue
        if parsed > 0:
            out.append(parsed)
    return tuple(dict.fromkeys(out)) or fallback


def _primary_durability_window(values: tuple[int, ...]) -> int:
    if 180 in values:
        return 180
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


with st.sidebar:
    st.header("Fallback event and targets")
    event_name = st.text_input("Fallback event name", value="Bike tour")
    default_event = local_today(cfg) + timedelta(days=180)
    event_day = st.date_input("Event date", value=default_event, format="YYYY-MM-DD")
    if isinstance(event_day, tuple):
        event_day = event_day[0]
    if not isinstance(event_day, date):
        event_day = default_event

    sport = st.text_input("Primary sport", value="cycling")
    weeks = st.slider("Progress window (weeks)", min_value=4, max_value=52, value=16, step=1)
    weekly_hours_target = st.number_input(
        "Fallback weekly target hours",
        min_value=0.0,
        max_value=40.0,
        value=8.0,
        step=0.5,
    )
    weekly_distance_target = st.number_input(
        f"Fallback weekly target distance ({cfg.units.distance})",
        min_value=0.0,
        max_value=1000.0,
        value=100.0 if cfg.units.distance == "mi" else 160.0,
        step=5.0,
    )
    long_ride_hours_target = st.number_input(
        "Fallback long-ride target hours",
        min_value=0.0,
        max_value=24.0,
        value=5.0,
        step=0.5,
    )
    base_thresholds = event_readiness_thresholds(cfg)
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
            min_value=1.0,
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
    thresholds = EventReadinessThresholds(
        event_group_gap_days=int(event_group_gap_days),
        active_day_min_distance_m=_distance_to_meters(float(active_day_min_distance)),
        active_day_min_hours=float(active_day_min_hours),
        match_distance_weight=float(match_distance_weight),
        match_elevation_weight=float(match_elevation_weight),
        match_days_weight=float(match_days_weight),
        historical_match_limit=base_thresholds.historical_match_limit,
        durability_windows_days=_parse_ints(
            durability_windows,
            base_thresholds.durability_windows_days,
        ),
        durability_block_days=_parse_ints(durability_blocks, base_thresholds.durability_block_days),
        durability_warning_pct=float(durability_warning_pct),
        fatigue_tsb_threshold=float(fatigue_tsb_threshold),
        very_fresh_tsb_threshold=base_thresholds.very_fresh_tsb_threshold,
        fresh_status_tsb_threshold=float(fresh_status_tsb_threshold),
        taper_tsb_min=base_thresholds.taper_tsb_min,
        building_ctl_delta=base_thresholds.building_ctl_delta,
        day1_load_spike_ratio=base_thresholds.day1_load_spike_ratio,
        low_sleep_score=base_thresholds.low_sleep_score,
        high_stress=base_thresholds.high_stress,
        low_body_battery=base_thresholds.low_body_battery,
    )

progress = load_event_readiness(
    mtime,
    fallback_event_date=event_day,
    fallback_event_name=event_name,
    sport=sport,
    weeks=weeks,
    weekly_hours_target=weekly_hours_target,
    weekly_distance_target_m=_distance_to_meters(weekly_distance_target),
    long_ride_hours_target=long_ride_hours_target,
    thresholds=thresholds,
)

plan_cache = progress["plan_cache"]
readiness = progress["readiness"]
confidence = progress.get("confidence") or readiness.get("confidence") or {}
weekly = progress["weekly"]
plan_source = progress["plan_source"]
event_source = progress["event_source"]
event_summary = progress["event_summary"]
event_days = progress["event_days"]
expected_effort = progress["expected_effort"]
historical_events = progress["historical_events"]
durability = progress["durability"]
projection = progress["projection"]
planned_schedule = progress["planned_schedule"]
event_start = event_summary.get("start_date") or event_day
days_to_event = (event_start - local_today(cfg)).days

source_status = plan_cache.get("status")
if progress.get("event_source") == "garmin_connect":
    st.success(
        f"Using synced Garmin Connect events for the next event block "
        f"({event_summary.get('days', 0)} day(s))."
    )
else:
    st.warning("No synced future Garmin event block found; using fallback event inputs.")

if plan_source in {"garmin_connect", "garmin_connect_db"}:
    st.success(
        f"Using synced Garmin Connect plan/calendar data "
        f"({plan_cache.get('workout_count', 0)} planned workouts)."
    )
elif source_status in {"missing", "disabled", "unsupported", "error"}:
    st.warning(
        "Garmin Connect plan/calendar data is not available; using sidebar targets. "
        f"Sync status: {source_status}."
    )
else:
    st.info("Using sidebar targets for planned training targets.")

st.subheader(f"{event_summary.get('name') or event_name}: readiness headline")
kpi_cols = st.columns(6)
kpi_cols[0].metric("Days to event", days_to_event)
kpi_cols[1].metric("Event days", event_summary.get("days", 0))
kpi_cols[2].metric("Readiness", str(readiness.get("status", "data limited")).title())
kpi_cols[3].metric("CTL now", _fmt_num(readiness.get("ctl"), places=1))
kpi_cols[4].metric("Projected CTL", _fmt_num(readiness.get("projected_ctl"), places=1))
kpi_cols[5].metric("Projected TSB", _fmt_num(readiness.get("projected_tsb"), places=1))
confidence_label = str(confidence.get("label") or "Unknown")
confidence_score = confidence.get("score")
st.info(
    f"Projection confidence: **{confidence_label}**"
    + (f" ({float(confidence_score):.0f}/100)." if confidence_score is not None else ".")
)
with st.expander("Projection confidence details"):
    for reason in confidence.get("reasons") or ["No confidence details available."]:
        st.write(f"- {reason}")

demand_cols = st.columns(4)
demand_cols[0].metric(
    "Total distance",
    format_distance(float(event_summary.get("total_distance_m") or 0.0), cfg),
)
demand_cols[1].metric(
    "Total elevation",
    format_elevation(float(event_summary.get("total_elevation_m") or 0.0), cfg),
)
demand_cols[2].metric(
    "Hardest day distance",
    format_distance(float(event_summary.get("max_day_distance_m") or 0.0), cfg),
)
demand_cols[3].metric(
    "Hardest day climb",
    format_elevation(float(event_summary.get("max_day_elevation_m") or 0.0), cfg),
)

st.markdown("---")
st.subheader("Event demand and expected effort")
to_user = partial(meters_to, unit=cfg.units.distance)
to_elevation = partial(meters_to_elev, unit=cfg.units.elevation)
left, right = st.columns([1, 1])
with left:
    st.plotly_chart(
        event_demand_chart(
            event_days,
            distance_to_user_units=to_user,
            elevation_to_user_units=to_elevation,
            distance_unit=cfg.units.distance,
            elevation_unit=cfg.units.elevation,
        ),
        width="stretch",
    )
with right:
    st.plotly_chart(event_effort_chart(expected_effort), width="stretch")

surface_known_days = int(event_summary.get("surface_known_days") or 0)
if surface_known_days:
    surface_cols = st.columns(3)
    surface_cols[0].metric("Unpaved", _fmt_pct(event_summary.get("unpaved_pct")))
    surface_cols[1].metric(
        "Unpaved distance",
        format_distance(float(event_summary.get("unpaved_distance_m") or 0.0), cfg),
    )
    surface_cols[2].metric(
        "Surface effort factor",
        _fmt_num(event_summary.get("surface_adjustment_factor"), "x", places=2),
    )
    st.caption(
        "Estimated hours and load apply a conservative surface adjustment: "
        "a fully unpaved course is modeled as 25% slower than recent average pace."
    )
elif event_source == "garmin_connect":
    st.caption(
        "Synced Garmin course details do not include paved/unpaved percentages for this event block."
    )

if not event_days.empty:
    with st.expander("Daily event details", expanded=True):
        detail = event_days.copy()
        detail["Distance"] = detail["distance_m"].map(lambda m: format_distance(float(m), cfg))
        detail["Elevation"] = detail["elevation_gain_m"].map(
            lambda m: format_elevation(float(m), cfg)
        )
        detail["Unpaved"] = detail.get("unpaved_pct", None)
        if "Unpaved" in detail:
            detail["Unpaved"] = detail["Unpaved"].map(_fmt_pct)
        display_cols = ["date", "title", "Distance", "Elevation", "Unpaved", "course_url"]
        display = detail[display_cols].rename(
            columns={
                "date": "Date",
                "title": "Event",
                "course_url": "Course",
            }
        )
        st.dataframe(
            display,
            hide_index=True,
            width="stretch",
            column_config={
                "Course": st.column_config.LinkColumn(
                    "Course",
                    help="Open the Garmin course in a new browser tab.",
                )
            },
        )

    course_rows = [
        row
        for row in event_days.to_dict("records")
        if row.get("route_points") or row.get("elevation_profile")
    ]
    if course_rows:
        with st.expander("Course maps and elevation profiles", expanded=True):
            selected_idx = st.selectbox(
                "Event day",
                options=list(range(len(course_rows))),
                format_func=lambda idx: (
                    f"{course_rows[idx].get('date')} - {course_rows[idx].get('title')}"
                ),
            )
            selected_course = course_rows[selected_idx]
            map_col, profile_col = st.columns([1, 1])
            with map_col:
                st.markdown("**Route map**")
                render_course_route_map(selected_course.get("route_points") or [])
            with profile_col:
                st.markdown("**Elevation profile**")
                st.plotly_chart(
                    course_elevation_profile_chart(
                        selected_course.get("elevation_profile") or [],
                        distance_to_user_units=to_user,
                        elevation_to_user_units=to_elevation,
                        distance_unit=cfg.units.distance,
                        elevation_unit=cfg.units.elevation,
                    ),
                    width="stretch",
                )
            course_url = selected_course.get("course_url")
            if course_url:
                st.markdown(f"[Open Garmin course]({course_url})")
    elif event_source == "garmin_connect" and event_days["course_url"].notna().any():
        st.info("Garmin course links are synced, but route geometry has not been fetched yet.")

combined_course = progress.get("combined_course")
if combined_course is not None and (combined_course.has_route or combined_course.has_profile):
    st.markdown("---")
    st.subheader("Combined course (all event days)")
    total_cols = st.columns(3)
    total_cols[0].metric(
        "Total course distance",
        format_distance(float(combined_course.total_distance_m), cfg),
    )
    total_cols[1].metric(
        "Total course climb",
        format_elevation(float(combined_course.total_elevation_gain_m), cfg),
    )
    total_cols[2].metric("Event days", combined_course.day_count)
    if combined_course.day_count == 1:
        st.caption("This event block has a single day; the combined course matches that day.")

    combined_map_col, combined_profile_col = st.columns([1, 1])
    with combined_map_col:
        st.markdown("**Combined route map**")
        if combined_course.has_route:
            render_combined_course_route_map(combined_course.segments)
        else:
            st.info("No route geometry is available for these courses yet.")
    with combined_profile_col:
        st.markdown("**Total elevation profile**")
        if combined_course.has_profile:
            st.plotly_chart(
                combined_course_elevation_profile_chart(
                    combined_course.profile,
                    combined_course.boundaries,
                    distance_to_user_units=to_user,
                    elevation_to_user_units=to_elevation,
                    distance_unit=cfg.units.distance,
                    elevation_unit=cfg.units.elevation,
                ),
                width="stretch",
            )
        else:
            st.info("No elevation profile is available for these courses yet.")

    if combined_course.has_route and combined_course.mapped_day_count < combined_course.day_count:
        st.caption(
            f"Route geometry is available for {combined_course.mapped_day_count} of "
            f"{combined_course.day_count} event days."
        )

    gpx_disabled = not combined_course.has_route
    download_col, disk_col = st.columns([1, 1])
    with download_col:
        st.download_button(
            "Download combined GPX",
            data=combined_course.gpx_text.encode("utf-8"),
            file_name=combined_course.gpx_filename,
            mime=GPX_MIME_TYPE,
            disabled=gpx_disabled,
        )
    with disk_col:
        if st.button("Write combined GPX to disk", disabled=gpx_disabled):
            target_dir = cfg.event_readiness_gpx_output_dir
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                target_path = target_dir / combined_course.gpx_filename
                target_path.write_text(combined_course.gpx_text, encoding="utf-8")
            except OSError as exc:
                st.error(f"Could not write GPX file: {exc}")
            else:
                st.success(f"Wrote combined GPX to {target_path}")
    if gpx_disabled:
        st.caption("GPX export needs route geometry; sync course details to enable it.")
    else:
        st.caption(
            "The GPX is one continuous track so Garmin Connect imports every day "
            "(consecutive days are joined end-to-end)."
        )

st.markdown("---")
st.subheader("Fitness projection")
st.plotly_chart(fitness_projection_chart(projection), width="stretch")
st.caption(
    "Confidence reflects event source, course detail, planned-load coverage, projection horizon, "
    "fitness/recovery availability, and historical comparators."
)

st.markdown("---")
st.subheader("Training schedule and plan progress")
st.plotly_chart(
    tour_training_progress_chart(
        weekly,
        distance_to_user_units=to_user,
        unit_label=cfg.units.distance,
    ),
    width="stretch",
)

left, right = st.columns([1, 1])
with left:
    st.subheader("Long-ride progression")
    st.plotly_chart(long_ride_progression_chart(weekly), width="stretch")

with right:
    st.subheader("Readiness gap")
    st.plotly_chart(
        readiness_gap_chart(
            readiness,
            event_summary,
            durability,
            durability_window_days=_primary_durability_window(thresholds.durability_windows_days),
        ),
        width="stretch",
    )

if not planned_schedule.empty:
    with st.expander("Planned workouts to event", expanded=True):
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

st.markdown("---")
st.subheader("Readiness signals and action flags")
st.plotly_chart(readiness_stack_chart(readiness), width="stretch")
flags = readiness.get("flags") or []
if flags:
    for flag in flags:
        st.write(f"- {flag}")
else:
    st.write("- No readiness flags available.")

st.markdown("---")
st.subheader("Export and share")
exports = build_event_readiness_exports(progress, cfg)
with st.expander("Download local Event Readiness artifacts"):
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

st.markdown("---")
st.subheader("Historical comparison and durability")
left, right = st.columns([1, 1])
with left:
    st.plotly_chart(
        tour_durability_chart(
            durability,
            target_distance_m=float(event_summary.get("total_distance_m") or 0.0),
            distance_to_user_units=to_user,
            unit_label=cfg.units.distance,
        ),
        width="stretch",
    )
with right:
    if historical_events.empty:
        st.info("No historical multi-day cycling blocks matched this event yet.")
    else:
        hist = historical_events.copy()
        hist["Distance"] = hist["total_distance_m"].map(lambda m: format_distance(float(m), cfg))
        hist["Elevation"] = hist["total_elevation_m"].map(lambda m: format_elevation(float(m), cfg))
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

if not weekly.empty:
    st.markdown("---")
    st.subheader("Weekly detail")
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
