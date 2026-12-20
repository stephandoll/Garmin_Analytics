"""Recovery trends, daily intraday readings and sleep analysis."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from garmin_dashboard._data import (
    cache_mtime,
    load_daily_health_history,
)
from garmin_dashboard.components.filters import history_days
from garmin_dashboard.components.layout import empty_state, metric_grid, render_chart
from garmin_dashboard.components.navigation import RECOVERY
from garmin_dashboard.reports import daily, sleep


def _trends() -> None:
    with st.sidebar:
        days = history_days(key="recovery_days", minimum=14, default=90)

    mtime = cache_mtime()
    df = load_daily_health_history(mtime, days=days)

    if df.empty:
        empty_state("No health data in this window", "Widen the date range or sync your watch.")
        return

    # Show one chart per metric so missing data on one axis doesn't blank out the others.
    df_plot = df.reset_index().rename(columns={"day": "Day"})

    st.caption(f"Latest readings over {days} days · change from seven days earlier")
    kpi_cols = metric_grid(4)
    metric_specs = [
        ("avg_stress", "Avg stress", "low is better"),
        ("body_battery_min", "Body battery min", "higher is better"),
        ("resting_hr", "Resting HR (bpm)", "lower is better"),
        ("sleep_score", "Sleep score", "higher is better"),
    ]
    for (col_name, label, hint), kpi_col in zip(metric_specs, kpi_cols, strict=False):
        series = df[col_name].dropna()
        value = "—" if series.empty else f"{series.iloc[-1]:.0f}"
        previous = series.get(series.index[-1] - timedelta(days=7)) if not series.empty else None
        delta = None if previous is None else f"{series.iloc[-1] - previous:+.0f} vs 7d ago"
        kpi_col.metric(
            label=label,
            value=value,
            delta=delta,
            help=hint,
            delta_color="inverse" if col_name in {"avg_stress", "resting_hr"} else "normal",
        )

    _stress(df_plot)
    _heart_and_battery(df_plot)
    _sleep_quality(df_plot)


def _stress(df_plot: pd.DataFrame) -> None:
    st.subheader("Daily mean stress")
    stress_df = df_plot[["Day", "avg_stress"]].dropna()
    if stress_df.empty:
        st.info("No stress samples in this window.")
    else:
        fig = px.line(
            stress_df, x="Day", y="avg_stress", markers=True, labels={"avg_stress": "Stress"}
        )
        fig.add_hrect(y0=0, y1=25, fillcolor="green", opacity=0.05, line_width=0)
        fig.add_hrect(y0=25, y1=50, fillcolor="yellow", opacity=0.05, line_width=0)
        fig.add_hrect(y0=50, y1=75, fillcolor="orange", opacity=0.05, line_width=0)
        fig.add_hrect(y0=75, y1=100, fillcolor="red", opacity=0.05, line_width=0)
        fig.update_layout(height=320, margin={"l": 10, "r": 10, "t": 10, "b": 10})
        render_chart(fig)


def _heart_and_battery(df_plot: pd.DataFrame) -> None:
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
                go.Scatter(
                    x=rhr_df["Day"], y=rhr_df["resting_hr"], name="Daily", mode="lines+markers"
                )
            )
            fig.add_trace(
                go.Scatter(x=rhr_df["Day"], y=baseline, name="14d baseline", mode="lines")
            )
            fig.update_layout(height=300, yaxis_title="Resting HR (bpm)")
            render_chart(fig)

    with right:
        st.subheader("Body Battery")
        bb_df = df_plot.set_index("Day")[["body_battery_min", "body_battery_wake"]].dropna(
            how="all"
        )
        if bb_df.empty:
            st.info("No body-battery data in this window.")
        else:
            fig = go.Figure()
            for field, name in (("body_battery_min", "Daily low"), ("body_battery_wake", "Wake")):
                if bb_df[field].notna().any():
                    fig.add_scatter(x=bb_df.index, y=bb_df[field], name=name, mode="lines+markers")
            fig.update_layout(height=300, yaxis_title="Charge")
            render_chart(fig)


def _sleep_quality(df_plot: pd.DataFrame) -> None:
    st.subheader("Sleep quality")
    sleep_df = df_plot[["Day", "sleep_score", "sleep_hours"]].dropna(
        subset=["sleep_score", "sleep_hours"], how="all"
    )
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
        render_chart(fig)


view = RECOVERY.select_view()
if view == "Trends":
    _trends()
elif view == "Daily snapshot":
    daily.render()
else:
    sleep.render()
