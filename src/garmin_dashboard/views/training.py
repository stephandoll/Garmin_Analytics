"""All-sport training load, weekly risk and intensity distribution."""

from __future__ import annotations

from functools import partial

import pandas as pd
import streamlit as st

from garmin_analytics.units import meters_to
from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_ctl_atl_tsb,
    load_training_risk,
    load_weekly_volume,
    local_today,
)
from garmin_dashboard.components.charts import (
    ctl_atl_tsb_chart,
    training_risk_chart,
    weekly_volume_chart,
)
from garmin_dashboard.components.filters import TrainingWindow
from garmin_dashboard.components.layout import empty_state, metric_grid, render_chart
from garmin_dashboard.components.navigation import TRAINING, linked_value
from garmin_dashboard.reports import zones


def _load_and_volume() -> None:
    cfg = get_config()
    linked = linked_value(TrainingWindow)
    window = linked or TrainingWindow()
    prefix = "linked_" if linked else ""
    with st.sidebar:
        days = st.slider(
            "Load history (days)", 30, 730, window.days, step=5, key=f"{prefix}load_days"
        )
        weeks = st.slider(
            "Volume history (weeks)", 4, 104, window.weeks, key=f"{prefix}volume_weeks"
        )

    mtime = cache_mtime()
    series = load_ctl_atl_tsb(mtime, days=days)
    weekly = load_weekly_volume(mtime, weeks=weeks)
    st.caption(f"All sports · {days} days ending {local_today(cfg)}")
    if series.dates and any(series.atl):
        cols = metric_grid(3)
        cols[0].metric("Fitness (CTL)", f"{series.ctl[-1]:.1f}", help="42-day weighted load")
        cols[1].metric("Fatigue (ATL)", f"{series.atl[-1]:.1f}", help="7-day weighted load")
        cols[2].metric("Form (TSB)", f"{series.tsb[-1]:+.1f}", help="Yesterday's CTL minus ATL")
        st.subheader("Fitness and form")
        render_chart(ctl_atl_tsb_chart(series))
    else:
        empty_state("No training load in this window", "Sync an activity with training load.")

    st.subheader(f"Weekly distance by sport · {weeks} weeks")
    unit = cfg.units.distance
    to_user = partial(meters_to, unit=unit)
    render_chart(weekly_volume_chart(weekly, distance_to_user_units=to_user, unit_label=unit))
    if not weekly.empty:
        totals = weekly.groupby("sport")["distance_m"].sum().sort_values(ascending=False)
        with st.expander("Sport totals"):
            st.dataframe(
                [
                    {"Sport": sport, f"Distance ({unit})": round(to_user(m), 1)}
                    for sport, m in totals.items()
                ],
                hide_index=True,
            )


def _risk() -> None:
    window = linked_value(TrainingWindow)
    weeks = st.sidebar.slider(
        "Risk history (weeks)",
        8,
        52,
        window.weeks if window else 16,
        key="linked_risk_weeks" if window else "risk_weeks",
    )
    risk = load_training_risk(cache_mtime(), weeks=weeks)
    st.caption(f"All sports · {weeks} weeks · weeks start on Monday")
    if risk.empty or not risk["weekly_load"].any():
        empty_state("No training load in this window", "Widen the window or sync more activities.")
        return

    latest = risk.iloc[-1]
    st.subheader(f"Week of {latest['week']}")
    cols = metric_grid(4)
    for col, (name, field, fmt) in zip(
        cols,
        [
            ("Weekly load", "weekly_load", ".0f"),
            ("Ramp", "ramp_pct", "+.0f"),
            ("Monotony", "monotony", ".2f"),
            ("Strain", "strain", ".0f"),
        ],
        strict=True,
    ):
        value = latest[field]
        suffix = "%" if field == "ramp_pct" else ""
        col.metric(name, "—" if pd.isna(value) else f"{value:{fmt}}{suffix}")
    if pd.isna(latest["ramp_pct"]):
        st.caption("Ramp requires a complete week and positive load in the preceding week.")
    render_chart(training_risk_chart(risk))
    with st.expander("Weekly details"):
        st.dataframe(
            risk.rename(
                columns={
                    "week": "Week",
                    "weekly_load": "Load",
                    "ramp_pct": "Ramp (%)",
                    "monotony": "Monotony",
                    "strain": "Strain",
                }
            ).round(2),
            hide_index=True,
        )


view = TRAINING.select_view()
if view == "Load & volume":
    _load_and_volume()
elif view == "Risk":
    _risk()
else:
    zones.render()
