"""Streamlit entry point — Home page.

Shows the sync-health banner and a "last 7 days at a glance" tile grid
covering sleep, stress, body battery, resting HR, plus the most recent
activity and current training-load snapshot (CTL/ATL/TSB).

Run with::

    streamlit run src/garmin_dashboard/Home.py

or via ``scripts/bash/dashboard.sh`` or ``scripts/dashboard.ps1``.
"""

from __future__ import annotations

import streamlit as st

from garmin_analytics.units import format_distance, format_pace
from garmin_dashboard._data import (
    activity_timestamp_local_date,
    cache_mtime,
    get_config,
    load_ctl_atl_tsb,
    load_last_activity,
    load_recent_health_summary,
    local_today,
)
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Garmin Analytics", page_icon="🏃", layout="wide")
st.title("Garmin Analytics")

cfg = get_config()
render_sync_banner(cfg)

st.subheader("Last 7 days at a glance")
mtime = cache_mtime()
rollups = load_recent_health_summary(mtime, days=7)


def _fmt(val: float | None, unit: str = "", places: int = 0) -> str:
    if val is None:
        return "—"
    return f"{val:.{places}f}{unit}"


def _avg(vals: list[float | None]) -> float | None:
    clean = [v for v in vals if v is not None]
    return sum(clean) / len(clean) if clean else None


col1, col2, col3, col4 = st.columns(4)
col1.metric(
    "Avg sleep score (7d)",
    _fmt(_avg([r.sleep_score for r in rollups]), places=0),
)
col2.metric(
    "Avg stress (7d)",
    _fmt(_avg([r.avg_stress for r in rollups]), places=0),
)
col3.metric(
    "Avg wake body battery (7d)",
    _fmt(_avg([r.body_battery_wake for r in rollups]), places=0),
)
col4.metric(
    "Avg resting HR (7d)",
    _fmt(_avg([r.resting_hr for r in rollups]), " bpm", places=0),
)

st.markdown("---")

left, right = st.columns([2, 1])

with left:
    st.subheader("Current training-load snapshot")
    series = load_ctl_atl_tsb(mtime, days=90)
    if series.dates:
        st.write(
            f"As of **{series.dates[-1].isoformat()}** -- "
            f"CTL **{series.ctl[-1]:.1f}** (fitness), "
            f"ATL **{series.atl[-1]:.1f}** (fatigue), "
            f"TSB **{series.tsb[-1]:+.1f}** (form)."
        )
        st.caption("See the **Fitness Trends** page for the full chart and weekly volume.")
    else:
        st.info("No training-load history yet -- complete a few activities first.")

with right:
    st.subheader("Most recent activity")
    last = load_last_activity(mtime)
    if last is None:
        st.info("No activities in the warehouse yet.")
    else:
        sport_label = f"{last.sport} / {last.sub_sport}" if last.sub_sport else last.sport
        last_day = activity_timestamp_local_date(last.start_ts, cfg) or last.start_ts.date()
        st.write(f"**{sport_label}** -- {last_day.isoformat()}")
        dist_text = format_distance(last.distance_m, cfg)
        st.write(f"Distance: **{dist_text}**")
        if last.duration_s:
            dur_min = last.duration_s / 60.0
            st.write(f"Duration: **{dur_min:.0f} min**")
        if last.distance_m and last.duration_s:
            avg_mps = last.distance_m / last.duration_s
            st.write(f"Avg pace: **{format_pace(avg_mps, cfg)}**")
        if last.training_load is not None:
            st.write(f"Training load: **{last.training_load:.0f}**")

st.markdown("---")
st.subheader("Daily detail")

if any(r.sleep_score or r.avg_stress or r.body_battery_wake for r in rollups):
    table_rows = [
        {
            "Day": r.day.isoformat(),
            "Sleep score": "—" if r.sleep_score is None else f"{r.sleep_score:.0f}",
            "Sleep (h)": "—" if r.sleep_hours is None else f"{r.sleep_hours:.1f}",
            "Avg stress": "—" if r.avg_stress is None else f"{r.avg_stress:.0f}",
            "Wake body battery": (
                "—" if r.body_battery_wake is None else f"{r.body_battery_wake:.0f}"
            ),
            "Resting HR": "—" if r.resting_hr is None else f"{r.resting_hr:.0f}",
        }
        for r in rollups
    ]
    st.dataframe(table_rows, hide_index=True, width="stretch")
else:
    st.info(
        f"No intraday health data yet for {local_today(cfg).isoformat()} - 7d. "
        "Click *Run sync now* after wearing your watch."
    )
