"""Stress & Recovery page -- 90-day stress / RHR / sleep / body-battery trends."""

from __future__ import annotations

from datetime import timedelta

import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_daily_health_history,
)
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(
    page_title="Stress & Recovery -- Garmin Analytics", page_icon="🛌", layout="wide"
)
st.title("Stress & Recovery")

cfg = get_config()
render_sync_banner(cfg)

with st.sidebar:
    st.header("Window")
    history_days = st.slider("History window (days)", min_value=14, max_value=365, value=90, step=7)

mtime = cache_mtime()
df = load_daily_health_history(mtime, days=history_days)

if df.empty:
    st.info(
        "No health data yet. Click *Run sync now* to pull stress, sleep, and "
        "heart-rate data from Garmin Connect, then refresh."
    )
    st.stop()

# Show one chart per metric so missing data on one axis doesn't blank out the others.
df_plot = df.reset_index().rename(columns={"day": "Day"})

st.subheader("Daily averages")
kpi_cols = st.columns(4)
metric_specs = [
    ("avg_stress", "Avg stress", "low is better"),
    ("body_battery_min", "Body battery min", "higher is better"),
    ("resting_hr", "Resting HR", "lower is better"),
    ("sleep_score", "Sleep score", "higher is better"),
]
for (col_name, label, hint), kpi_col in zip(metric_specs, kpi_cols, strict=False):
    series = df[col_name].dropna()
    value = "—" if series.empty else f"{series.iloc[-1]:.0f}"
    previous = series.get(series.index[-1] - timedelta(days=7)) if not series.empty else None
    delta = None if previous is None else f"{series.iloc[-1] - previous:+.0f} vs 7d ago"
    kpi_col.metric(label=label, value=value, delta=delta, help=hint)

# ---- Stress timeline ----
st.subheader("Daily mean stress")
stress_df = df_plot[["Day", "avg_stress"]].dropna()
if stress_df.empty:
    st.info("No stress samples in this window.")
else:
    fig = px.line(stress_df, x="Day", y="avg_stress", markers=True)
    fig.add_hrect(y0=0, y1=25, fillcolor="green", opacity=0.05, line_width=0)
    fig.add_hrect(y0=25, y1=50, fillcolor="yellow", opacity=0.05, line_width=0)
    fig.add_hrect(y0=50, y1=75, fillcolor="orange", opacity=0.05, line_width=0)
    fig.add_hrect(y0=75, y1=100, fillcolor="red", opacity=0.05, line_width=0)
    fig.update_layout(height=320, margin={"l": 10, "r": 10, "t": 10, "b": 10})
    st.plotly_chart(fig, width="stretch")

# ---- Resting HR & body battery ----
left, right = st.columns(2)

with left:
    st.subheader("Resting heart rate")
    rhr_df = df_plot[["Day", "resting_hr"]].dropna()
    if rhr_df.empty:
        st.info("No resting HR data in this window.")
    else:
        baseline = rhr_df["resting_hr"].rolling(window=14, min_periods=1).mean()
        fig = go.Figure()
        fig.add_trace(
            go.Scatter(x=rhr_df["Day"], y=rhr_df["resting_hr"], name="Daily", mode="lines+markers")
        )
        fig.add_trace(go.Scatter(x=rhr_df["Day"], y=baseline, name="14d baseline", mode="lines"))
        fig.update_layout(height=300, margin={"l": 10, "r": 10, "t": 10, "b": 10})
        st.plotly_chart(fig, width="stretch")

with right:
    st.subheader("Body battery minimum")
    bb_df = df_plot[["Day", "body_battery_min"]].dropna()
    if bb_df.empty:
        st.info("No body-battery data in this window.")
    else:
        fig = px.area(bb_df, x="Day", y="body_battery_min")
        fig.update_layout(height=300, margin={"l": 10, "r": 10, "t": 10, "b": 10})
        st.plotly_chart(fig, width="stretch")

# ---- Sleep ----
st.subheader("Sleep quality")
sleep_df = df_plot[["Day", "sleep_score", "sleep_hours"]].dropna(how="all")
if sleep_df.empty:
    st.info("No sleep data in this window.")
else:
    fig = go.Figure()
    if sleep_df["sleep_score"].notna().any():
        fig.add_trace(
            go.Scatter(
                x=sleep_df["Day"],
                y=sleep_df["sleep_score"],
                name="Sleep score",
                yaxis="y1",
                mode="lines+markers",
            )
        )
    if sleep_df["sleep_hours"].notna().any():
        fig.add_trace(
            go.Bar(
                x=sleep_df["Day"],
                y=sleep_df["sleep_hours"],
                name="Sleep hours",
                yaxis="y2",
                opacity=0.4,
            )
        )
    fig.update_layout(
        height=320,
        margin={"l": 10, "r": 10, "t": 10, "b": 10},
        yaxis={"title": "Score (0-100)", "side": "left"},
        yaxis2={"title": "Hours", "overlaying": "y", "side": "right"},
        legend={"orientation": "h", "y": 1.05},
    )
    st.plotly_chart(fig, width="stretch")

st.caption("Tip: shorten the window to see week-over-week movement; lengthen it to spot trends.")
