"""Event stages, surface, combined course exports and opt-in forecasts."""

from __future__ import annotations

from datetime import date
from functools import partial
from typing import Any

import pandas as pd
import streamlit as st

from garmin_analytics.gpx import GPX_MIME_TYPE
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
from garmin_dashboard._data import CombinedCourse, get_config
from garmin_dashboard.components.charts import (
    combined_course_elevation_profile_chart,
    course_elevation_profile_chart,
    event_demand_chart,
    event_effort_chart,
)
from garmin_dashboard.components.layout import metric_grid, render_chart
from garmin_dashboard.components.map_view import (
    render_combined_course_route_map,
    render_course_route_map,
)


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
    cfg = get_config()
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


def render(progress: dict[str, Any]) -> None:
    cfg = get_config()
    event_days = progress["event_days"]
    event_summary = progress["event_summary"]
    expected_effort = progress["expected_effort"]
    if event_days.empty:
        st.info("No Garmin event or fallback stage data is available yet.")
        return
    count = len(event_days)
    st.caption(
        f"{count} {'stage' if count == 1 else 'stages'} · Readiness: {progress['readiness'].get('status', 'data limited')}"
    )
    demand_cols = metric_grid(4 if count > 1 else 2)
    demand_cols[0].metric(
        "Total distance",
        format_distance(float(event_summary.get("total_distance_m") or 0.0), cfg),
    )
    demand_cols[1].metric(
        "Total elevation",
        format_elevation(float(event_summary.get("total_elevation_m") or 0.0), cfg),
    )
    if count > 1:
        demand_cols[2].metric(
            "Longest stage",
            format_distance(float(event_summary.get("max_day_distance_m") or 0.0), cfg),
        )
        demand_cols[3].metric(
            "Most climbing in a day",
            format_elevation(float(event_summary.get("max_day_elevation_m") or 0.0), cfg),
        )

    st.divider(gap="small")
    st.subheader("Event demand and expected effort")
    to_user = partial(meters_to, unit=cfg.units.distance)
    to_elevation = partial(meters_to_elev, unit=cfg.units.elevation)
    left, right = st.columns([1, 1])
    with left:
        render_chart(
            event_demand_chart(
                event_days,
                distance_to_user_units=to_user,
                elevation_to_user_units=to_elevation,
                distance_unit=cfg.units.distance,
                elevation_unit=cfg.units.elevation,
            ),
        )
    with right:
        render_chart(event_effort_chart(expected_effort))

    _surface(event_summary, progress["event_source"])
    _course_details(event_days, progress["event_source"])
    _combined_course(progress.get("combined_course"))
    _forecast(event_days)


def _surface(event_summary: dict[str, Any], event_source: str) -> None:
    cfg = get_config()
    surface_known_days = int(event_summary.get("surface_known_days") or 0)
    if surface_known_days:
        surface_cols = metric_grid(3)
        surface_cols[0].metric("Unpaved", _fmt_pct(event_summary.get("unpaved_pct")))
        surface_cols[1].metric(
            "Unpaved distance",
            format_distance(float(event_summary.get("unpaved_distance_m") or 0.0), cfg),
        )
        factor = event_summary.get("surface_adjustment_factor")
        surface_cols[2].metric("Surface effort factor", "—" if factor is None else f"{factor:.2f}x")
        st.caption(
            "Estimated hours and load apply a conservative surface adjustment: "
            "a fully unpaved course is modeled as 25% slower than recent average pace. "
            "Optional surface estimates use data from "
            "[OpenStreetMap contributors](https://www.openstreetmap.org/copyright)."
        )
    elif event_source == "garmin_connect":
        st.caption(
            "Synced Garmin course details do not include paved/unpaved percentages for this event block."
        )


def _course_details(event_days: pd.DataFrame, event_source: str) -> None:
    cfg = get_config()
    to_user = partial(meters_to, unit=cfg.units.distance)
    to_elevation = partial(meters_to_elev, unit=cfg.units.elevation)
    if not event_days.empty:
        with st.expander("Stage table", expanded=True):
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
                    "title": "Stage",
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
                    "Stage",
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
                    render_chart(
                        course_elevation_profile_chart(
                            selected_course.get("elevation_profile") or [],
                            distance_to_user_units=to_user,
                            elevation_to_user_units=to_elevation,
                            distance_unit=cfg.units.distance,
                            elevation_unit=cfg.units.elevation,
                        ),
                    )
                course_url = selected_course.get("course_url")
                if course_url:
                    st.markdown(f"[Open Garmin course]({course_url})")
        elif event_source == "garmin_connect" and event_days["course_url"].notna().any():
            st.info("Garmin course links are synced, but route geometry has not been fetched yet.")
        else:
            st.info("No route geometry is available for these stages yet.")


def _combined_course(combined_course: CombinedCourse | None) -> None:
    if combined_course is None or not (combined_course.has_route or combined_course.has_profile):
        return
    cfg = get_config()
    if combined_course.day_count > 1:
        st.divider(gap="small")
        st.subheader("Combined course (all event days)")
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
                render_chart(
                    combined_course_elevation_profile_chart(
                        combined_course.profile,
                        combined_course.boundaries,
                        distance_to_user_units=partial(meters_to, unit=cfg.units.distance),
                        elevation_to_user_units=partial(meters_to_elev, unit=cfg.units.elevation),
                        distance_unit=cfg.units.distance,
                        elevation_unit=cfg.units.elevation,
                    ),
                )
            else:
                st.info("No elevation profile is available for these courses yet.")

        if (
            combined_course.has_route
            and combined_course.mapped_day_count < combined_course.day_count
        ):
            st.caption(
                f"Route geometry is available for {combined_course.mapped_day_count} of "
                f"{combined_course.day_count} event days."
            )

    with st.container():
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


def _forecast(event_days: pd.DataFrame) -> None:
    cfg = get_config()
    st.subheader("Forecast and conditions")
    forecast_stages = _forecast_stages(event_days)
    if not forecast_stages:
        st.info(
            "Forecasts need stage dates and route points. Sync course geometry to enable this view."
        )
    else:
        st.caption(
            "Refresh sends dates and stage coordinates rounded to three decimals to "
            "[Open-Meteo](https://open-meteo.com/) "
            "([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)), even when "
            "activity weather backfill is off. Stages within ~16 days use "
            "the live forecast; dates further out show typical conditions (climatology) "
            "averaged from recent years."
        )
        if st.button("Refresh forecast cache", type="primary"):
            try:
                with st.spinner("Fetching conditions from Open-Meteo..."):
                    result = refresh_stage_forecasts(forecast_stages, config=cfg)
            except (OSError, ValueError, RuntimeError) as exc:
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
