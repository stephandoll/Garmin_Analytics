"""Selected Monday-to-Sunday week and its prior-week comparison."""

from __future__ import annotations

from datetime import date, timedelta

import plotly.express as px
import streamlit as st

from garmin_analytics.units import format_distance, meters_to
from garmin_dashboard._data import (
    WeeklyReview,
    cache_mtime,
    get_config,
    load_weekly_review,
    local_today,
)
from garmin_dashboard.components.layout import metric_grid, render_chart


def render() -> None:
    cfg = get_config()
    mtime = cache_mtime()

    with st.sidebar:
        today = local_today(cfg)
        default_week = today - timedelta(days=7 + today.weekday())
        week_start = st.date_input("Week starting (Mon)", value=default_week, key="review_week")
        if not isinstance(week_start, date):
            st.info("Select a date to review its Monday-to-Sunday week.")
            return
        # Snap to Monday for consistent comparisons.
        if week_start.weekday() != 0:
            week_start -= timedelta(days=week_start.weekday())
            st.caption(f"Snapped to Monday: {week_start.isoformat()}")

    review = load_weekly_review(mtime, week_start)

    st.subheader(f"Week of {review.week_start.isoformat()} - {review.week_end.isoformat()}")

    kpi_cols = metric_grid(4)
    kpi_cols[0].metric("Activities", review.activity_count)
    kpi_cols[1].metric(
        "Distance",
        format_distance(review.total_distance_m, cfg) if review.total_distance_m else "—",
    )
    kpi_cols[2].metric(
        "Moving time",
        f"{review.total_duration_s / 3600:.1f} h" if review.total_duration_s else "—",
        help="Total duration when moving time is unavailable.",
    )
    kpi_cols[3].metric(
        "Training load",
        f"{review.total_training_load:.0f}" if review.total_training_load else "—",
    )

    st.divider(gap="small")

    cols = metric_grid(4)
    cols[0].metric(
        "Avg sleep score",
        "—" if review.avg_sleep_score is None else f"{review.avg_sleep_score:.0f}",
    )
    cols[1].metric(
        "Avg sleep hours",
        "—" if review.avg_sleep_hours is None else f"{review.avg_sleep_hours:.1f} h",
    )
    cols[2].metric(
        "Avg stress",
        "—" if review.avg_stress is None else f"{review.avg_stress:.0f}",
    )
    cols[3].metric(
        "Avg resting HR",
        "—" if review.avg_resting_hr is None else f"{review.avg_resting_hr:.0f} bpm",
    )

    st.divider(gap="small")

    fitness_cols = metric_grid(3)
    fitness_cols[0].metric(
        "CTL (fitness)",
        "—" if review.ctl_current is None else f"{review.ctl_current:.1f}",
        delta=None if review.ctl_delta is None else f"{review.ctl_delta:+.1f} vs prev week",
    )
    fitness_cols[1].metric(
        "ATL (fatigue)",
        "—" if review.atl_current is None else f"{review.atl_current:.1f}",
    )
    fitness_cols[2].metric(
        "TSB (form)",
        "—" if review.tsb_current is None else f"{review.tsb_current:+.1f}",
        help="Positive = fresh / tapered, negative = fatigued",
    )

    _sport_charts(review)
    _summary(review)


def _sport_charts(review: WeeklyReview) -> None:
    cfg = get_config()
    if review.distance_by_sport or review.duration_by_sport:
        chart_cols = st.columns(2)

        with chart_cols[0]:
            st.subheader("Distance by sport")
            unit_label = cfg.units.distance  # "mi" or "km"
            dist_col = f"Distance ({unit_label})"
            dist_df = sorted(
                (
                    {"Sport": s, dist_col: meters_to(d, unit_label)}
                    for s, d in review.distance_by_sport.items()
                    if d > 0
                ),
                key=lambda r: r[dist_col],
                reverse=True,
            )
            if dist_df:
                fig_d = px.bar(dist_df, x="Sport", y=dist_col)
                fig_d.update_layout(height=300, margin={"l": 10, "r": 10, "t": 10, "b": 10})
                render_chart(fig_d)
            else:
                st.info("No distance recorded for this week.")

        with chart_cols[1]:
            st.subheader("Time by sport")
            time_df = sorted(
                (
                    {"Sport": s, "Hours": dur / 3600.0}
                    for s, dur in review.duration_by_sport.items()
                    if dur > 0
                ),
                key=lambda r: r["Hours"],
                reverse=True,
            )
            if time_df:
                fig_t = px.bar(time_df, x="Sport", y="Hours")
                fig_t.update_layout(height=300, margin={"l": 10, "r": 10, "t": 10, "b": 10})
                render_chart(fig_t)
            else:
                st.info("No moving time recorded for this week.")
    else:
        st.info("No activities recorded for this week.")


def _summary(review: WeeklyReview) -> None:
    cfg = get_config()
    st.divider(gap="small")
    bullets = [
        f"- {review.activity_count} activities, {format_distance(review.total_distance_m, cfg)} total",
        f"- Moving time: {review.total_duration_s / 3600:.1f} hours, training load: {review.total_training_load:.0f}",
    ]
    if review.avg_sleep_score is not None:
        duration = (
            f" ({review.avg_sleep_hours:.1f} h/night)" if review.avg_sleep_hours is not None else ""
        )
        bullets.append(f"- Avg sleep score {review.avg_sleep_score:.0f}{duration}")
    if review.avg_stress is not None:
        bullets.append(f"- Avg stress {review.avg_stress:.0f} / 100")
    if review.avg_resting_hr is not None:
        bullets.append(f"- Avg resting HR {review.avg_resting_hr:.0f} bpm")
    if review.ctl_delta is not None:
        bullets.append(f"- CTL change: {review.ctl_delta:+.1f} vs prior week")
    if review.tsb_current is not None:
        state = (
            "fresh / tapered"
            if review.tsb_current > 5
            else "fatigued"
            if review.tsb_current < -10
            else "balanced"
        )
        bullets.append(f"- TSB {review.tsb_current:+.1f} ({state})")
    with st.expander("Copy weekly summary"):
        st.code("\n".join(bullets), language=None, wrap_lines=True)
