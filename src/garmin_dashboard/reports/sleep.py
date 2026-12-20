"""Sleep Analysis page -- sleep need, quality drivers, and recovery patterns."""

from __future__ import annotations

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from garmin_dashboard._data import cache_mtime, load_sleep_analysis
from garmin_dashboard.components.filters import history_days
from garmin_dashboard.components.layout import empty_state, metric_grid, render_chart


def _fmt_hours(value) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.2f} h"


def _fmt_num(value, suffix: str = "", places: int = 0) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.{places}f}{suffix}"


def render() -> None:
    with st.sidebar:
        days = history_days(key="sleep_days", minimum=30, default=93)

    analysis = load_sleep_analysis(cache_mtime(), days=days)
    nights = analysis["nights"]
    if nights.empty:
        empty_state("No sleep data in this window", "Widen the window or sync your watch.")
        return

    sleep_need = analysis["sleep_need"]

    st.caption(f"Sleep and recovery · {len(nights)} nights in the last {days} days")
    kpi_cols = metric_grid(4)
    kpi_cols[0].metric("Avg sleep", _fmt_hours(sleep_need.get("current_avg_hours")))
    kpi_cols[1].metric("Best window", sleep_need.get("best_bucket") or "—")
    kpi_cols[2].metric("Truly rested nights", _fmt_num(sleep_need.get("rested_rate_pct"), "%", 0))
    if sleep_need.get("garmin_sleep_need_avg_hours") is not None:
        kpi_cols[3].metric(
            "Garmin sleep need", _fmt_hours(sleep_need.get("garmin_sleep_need_avg_hours"))
        )
    else:
        kpi_cols[3].metric("Median sleep", _fmt_hours(sleep_need.get("current_median_hours")))

    best_bucket = sleep_need.get("best_bucket")
    if best_bucket:
        st.caption(
            f"Estimated from this window: **{best_bucket}** has the strongest recovery signal. "
            "The derived 'truly rested' flag requires top-third recovery index, sleep score >= 75, "
            "and next-day Body Battery peak >= 75."
        )
    _duration_buckets(analysis["bucket_summary"])
    _drivers(analysis["predictors"], analysis["training_summary"])
    _rhythm(analysis["weekday_summary"])
    _nightly_detail(nights)


def _duration_buckets(bucket_summary: pd.DataFrame) -> None:
    st.divider(gap="small")
    st.subheader("Recovery by sleep-duration bucket")
    if bucket_summary.empty:
        st.info("Not enough sleep-duration variation to build duration buckets.")
    else:
        fig = go.Figure()
        fig.add_trace(
            go.Bar(
                x=bucket_summary["duration_bucket"].astype(str),
                y=bucket_summary["rested_pct"],
                name="Truly rested %",
                marker={"color": "#10b981"},
                yaxis="y1",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=bucket_summary["duration_bucket"].astype(str),
                y=bucket_summary["avg_recovery_index"],
                name="Recovery index",
                mode="lines+markers",
                yaxis="y2",
                line={"color": "#2563eb", "width": 3},
            )
        )
        fig.update_layout(
            height=360,
            margin={"l": 16, "r": 16, "t": 24, "b": 16},
            legend={"orientation": "h", "y": 1.08},
            yaxis={"title": "Truly rested (%)", "rangemode": "tozero"},
            yaxis2={"title": "Recovery index", "overlaying": "y", "side": "right"},
            hovermode="x unified",
        )
        render_chart(fig)
        table = bucket_summary.rename(
            columns={
                "duration_bucket": "Sleep window",
                "nights": "Nights",
                "rested_pct": "Rested %",
                "avg_sleep_score": "Sleep score",
                "avg_hrv_ms": "HRV (ms)",
                "avg_next_body_battery": "Next-day BB",
                "avg_recovery_index": "Recovery idx",
            }
        ).copy()
        numeric_cols = [c for c in table.columns if c != "Sleep window"]
        table[numeric_cols] = table[numeric_cols].round(1)
        with st.expander("Sleep windows"):
            st.dataframe(table, hide_index=True, width="stretch")


def _drivers(predictors: pd.DataFrame, training_summary: pd.DataFrame) -> None:
    st.divider(gap="small")
    left, right = st.columns([1, 1])

    with left:
        st.subheader("What predicts rested nights")
        if predictors.empty:
            st.info("Not enough variation to compute recovery correlations.")
        else:
            pred = predictors.copy()
            pred["direction"] = pred["correlation"].map(
                lambda v: "Positive" if v >= 0 else "Negative"
            )
            fig = px.bar(
                pred,
                x="correlation",
                y="signal",
                orientation="h",
                color="direction",
                color_discrete_map={"Positive": "#10b981", "Negative": "#dc2626"},
            )
            fig.update_layout(
                height=420,
                margin={"l": 8, "r": 8, "t": 8, "b": 8},
                showlegend=False,
                xaxis={"title": "Pearson r vs recovery index"},
                yaxis={"title": ""},
            )
            render_chart(fig)

    with right:
        st.subheader("Training load shifts sleep need")
        if training_summary.empty:
            st.info("Not enough training-load variation to split into quartiles.")
        else:
            display = training_summary.rename(
                columns={
                    "training_quartile": "Training-load quartile",
                    "nights": "Nights",
                    "avg_atl": "ATL",
                    "avg_acwr": "ACWR",
                    "avg_sleep_hours": "Sleep h",
                    "avg_sleep_score": "Sleep score",
                    "avg_hrv_ms": "HRV",
                    "avg_next_body_battery": "Next-day BB",
                    "avg_recovery_index": "Recovery idx",
                }
            ).copy()
            numeric_cols = [c for c in display.columns if c != "Training-load quartile"]
            display[numeric_cols] = display[numeric_cols].round(1)
            st.dataframe(display, hide_index=True, width="stretch")


def _rhythm(weekday_summary: pd.DataFrame) -> None:
    st.divider(gap="small")
    st.subheader("Weekly rhythm")
    if weekday_summary.empty:
        st.info("Not enough data to build weekday patterns.")
    else:
        fig = go.Figure()
        fig.add_trace(
            go.Bar(
                x=weekday_summary["weekday"],
                y=weekday_summary["avg_training_hours"],
                name="Training hours",
                marker={"color": "#94a3b8"},
                yaxis="y1",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=weekday_summary["weekday"],
                y=weekday_summary["avg_sleep_score"],
                name="Sleep score",
                mode="lines+markers",
                line={"color": "#10b981", "width": 3},
                yaxis="y2",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=weekday_summary["weekday"],
                y=weekday_summary["avg_hrv_ms"],
                name="HRV",
                mode="lines+markers",
                line={"color": "#06b6d4", "width": 2, "dash": "dot"},
                yaxis="y2",
            )
        )
        fig.update_layout(
            height=360,
            margin={"l": 16, "r": 16, "t": 24, "b": 16},
            legend={"orientation": "h", "y": 1.08},
            yaxis={"title": "Training hours"},
            yaxis2={"title": "Sleep score / HRV", "overlaying": "y", "side": "right"},
            hovermode="x unified",
        )
        render_chart(fig)
        weekday_table = weekday_summary.rename(
            columns={
                "weekday": "Day",
                "nights": "Nights",
                "avg_sleep_hours": "Sleep h",
                "avg_sleep_score": "Sleep score",
                "avg_hrv_ms": "HRV",
                "avg_sleep_stress": "Sleep stress",
                "avg_training_hours": "Training h",
                "avg_recovery_index": "Recovery idx",
            }
        ).copy()
        numeric_cols = [c for c in weekday_table.columns if c != "Day"]
        weekday_table[numeric_cols] = weekday_table[numeric_cols].round(1)
        with st.expander("Weekday averages"):
            st.dataframe(weekday_table, hide_index=True, width="stretch")


def _nightly_detail(nights: pd.DataFrame) -> None:
    detail_cols = [
        "day",
        "sleep_hours",
        "sleep_score",
        "hrv_ms",
        "awake_hours",
        "rem_hours",
        "deep_hours",
        "sleep_stress",
        "next_body_battery_max",
        "next_avg_stress",
        "daily_training_load",
        "recovery_index",
        "truly_rested",
    ]
    detail = (
        nights[detail_cols]
        .rename(
            columns={
                "day": "Day",
                "sleep_hours": "Sleep h",
                "sleep_score": "Score",
                "hrv_ms": "HRV",
                "awake_hours": "Awake h",
                "rem_hours": "REM h",
                "deep_hours": "Deep h",
                "sleep_stress": "Sleep stress",
                "next_body_battery_max": "Next-day BB",
                "next_avg_stress": "Next-day stress",
                "daily_training_load": "Training load",
                "recovery_index": "Recovery idx",
                "truly_rested": "Rested",
            }
        )
        .copy()
    )
    with st.expander("Nightly detail"):
        st.dataframe(
            detail.round(1).sort_values("Day", ascending=False), hide_index=True, width="stretch"
        )
