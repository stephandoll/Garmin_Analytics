"""Fitness Trends page -- CTL / ATL / TSB plus weekly distance by sport."""

from __future__ import annotations

from functools import partial

import streamlit as st

from garmin_analytics.units import meters_to
from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_ctl_atl_tsb,
    load_weekly_volume,
)
from garmin_dashboard.components.charts import ctl_atl_tsb_chart, weekly_volume_chart
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Fitness Trends -- Garmin Analytics", page_icon="📈", layout="wide")
st.title("Fitness Trends")

cfg = get_config()
render_sync_banner(cfg)

with st.sidebar:
    st.header("Window")
    fitness_days = st.slider(
        "CTL/ATL/TSB window (days)", min_value=30, max_value=365, value=180, step=15
    )
    volume_weeks = st.slider(
        "Weekly volume window (weeks)", min_value=4, max_value=52, value=12, step=1
    )

mtime = cache_mtime()
series = load_ctl_atl_tsb(mtime, days=fitness_days)
weekly = load_weekly_volume(mtime, weeks=volume_weeks)

st.subheader("Performance management chart")
if series.dates:
    cols = st.columns(3)
    cols[0].metric("CTL (fitness)", f"{series.ctl[-1]:.1f}")
    cols[1].metric("ATL (fatigue)", f"{series.atl[-1]:.1f}")
    cols[2].metric("TSB (form)", f"{series.tsb[-1]:+.1f}")
    st.plotly_chart(ctl_atl_tsb_chart(series), width='stretch')
    st.caption(
        "CTL = 42-day EWMA of training load (fitness). "
        "ATL = 7-day EWMA (fatigue). "
        "TSB = yesterday's CTL - yesterday's ATL (form, +/- balance). "
        "Positive TSB = fresh; deeply negative = overreaching."
    )
else:
    st.info("Not enough training-load data yet to compute CTL/ATL/TSB.")

st.markdown("---")
st.subheader("Weekly distance by sport")

unit_label = cfg.units.distance
to_user = partial(meters_to, unit=unit_label)
st.plotly_chart(
    weekly_volume_chart(weekly, distance_to_user_units=to_user, unit_label=unit_label),
    width='stretch',
)

if not weekly.empty:
    total_per_sport = (
        weekly.assign(distance_user=lambda df: df["distance_m"].map(to_user))
        .groupby("sport")["distance_user"]
        .sum()
        .sort_values(ascending=False)
    )
    st.caption("Totals over the selected window:")
    st.dataframe(
        [{"Sport": s, f"Distance ({unit_label})": f"{v:.1f}"} for s, v in total_per_sport.items()],
        hide_index=True,
        width='stretch',
    )
