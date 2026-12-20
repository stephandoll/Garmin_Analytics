"""Weekly Review page -- packaged stats for the past 7 days vs. the prior week."""

from __future__ import annotations

from datetime import date, timedelta

import plotly.express as px
import streamlit as st

from garmin_analytics.units import format_distance
from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_weekly_review,
    local_today,
)
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Weekly Review -- Garmin Analytics", page_icon="📅", layout="wide")
st.title("Weekly Review")

cfg = get_config()
render_sync_banner(cfg)
mtime = cache_mtime()


def _last_monday(today: date | None = None) -> date:
    today = today or local_today(cfg)
    return today - timedelta(days=today.weekday())


with st.sidebar:
    st.header("Week")
    default_week = _last_monday(local_today(cfg) - timedelta(days=7))
    week_start = st.date_input("Week starting (Mon)", value=default_week)
    if isinstance(week_start, tuple):
        week_start = week_start[0]
    # Snap to Monday for consistent comparisons.
    if week_start.weekday() != 0:
        week_start -= timedelta(days=week_start.weekday())
        st.caption(f"Snapped to Monday: {week_start.isoformat()}")

review = load_weekly_review(mtime, week_start)

st.subheader(f"Week of {review.week_start.isoformat()} - {review.week_end.isoformat()}")

kpi_cols = st.columns(4)
kpi_cols[0].metric("Activities", review.activity_count)
kpi_cols[1].metric(
    "Distance",
    format_distance(review.total_distance_m, cfg) if review.total_distance_m else "—",
)
kpi_cols[2].metric(
    "Moving time (total if unavailable)",
    f"{review.total_duration_s / 3600:.1f} h" if review.total_duration_s else "—",
)
kpi_cols[3].metric(
    "Training load",
    f"{review.total_training_load:.0f}" if review.total_training_load else "—",
)

st.divider()

cols = st.columns(4)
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
    "—" if review.avg_resting_hr is None else f"{review.avg_resting_hr:.0f}",
)

st.divider()

fitness_cols = st.columns(3)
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

if review.distance_by_sport or review.duration_by_sport:
    chart_cols = st.columns(2)

    with chart_cols[0]:
        st.subheader("Distance by sport")
        unit_label = cfg.units.distance  # "mi" or "km"
        divisor = 1609.344 if unit_label == "mi" else 1000.0
        dist_col = f"Distance ({unit_label})"
        dist_df = sorted(
            (
                {"Sport": s, dist_col: d / divisor}
                for s, d in review.distance_by_sport.items()
                if d > 0
            ),
            key=lambda r: r[dist_col],
            reverse=True,
        )
        if dist_df:
            fig_d = px.bar(dist_df, x="Sport", y=dist_col)
            fig_d.update_layout(height=300, margin={"l": 10, "r": 10, "t": 10, "b": 10})
            st.plotly_chart(fig_d, width="stretch")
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
            st.plotly_chart(fig_t, width="stretch")
        else:
            st.info("No moving time recorded for this week.")
else:
    st.info("No activities recorded for this week.")

# A short text summary the user can copy / paste into a coach DM.
st.divider()
st.subheader("Summary")
bullets = [
    f"- **{review.activity_count}** activities, **{format_distance(review.total_distance_m, cfg)}** total",
    f"- Moving time: **{review.total_duration_s / 3600:.1f} hours**, training load: **{review.total_training_load:.0f}**",
]
if review.avg_sleep_score is not None:
    duration = (
        f" ({review.avg_sleep_hours:.1f} h/night)" if review.avg_sleep_hours is not None else ""
    )
    bullets.append(f"- Avg sleep score **{review.avg_sleep_score:.0f}**{duration}")
if review.avg_stress is not None:
    bullets.append(f"- Avg stress **{review.avg_stress:.0f}** / 100")
if review.avg_resting_hr is not None:
    bullets.append(f"- Avg resting HR **{review.avg_resting_hr:.0f}** bpm")
if review.ctl_delta is not None:
    direction = "increased" if review.ctl_delta > 0 else "decreased"
    bullets.append(f"- CTL **{direction}** by **{abs(review.ctl_delta):.1f}** vs prior week")
if review.tsb_current is not None:
    state = (
        "fresh / tapered"
        if review.tsb_current > 5
        else "fatigued"
        if review.tsb_current < -10
        else "balanced"
    )
    bullets.append(f"- TSB **{review.tsb_current:+.1f}** ({state})")
st.markdown("\n".join(bullets))
