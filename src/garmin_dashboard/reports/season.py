"""Season targets, projection scenarios and upcoming workouts."""

from __future__ import annotations

import math
from datetime import timedelta

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from garmin_analytics.units import distance_to_meters, format_distance, meters_to
from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_ctl_atl_tsb,
    load_training_plan_calendar_cache,
    load_training_risk,
    load_weekly_volume,
    local_today,
)
from garmin_dashboard.components.filters import TrainingWindow
from garmin_dashboard.components.layout import metric_grid, render_chart
from garmin_dashboard.components.navigation import TRAINING


def _weekly_target_chart(weekly: pd.DataFrame, *, target_distance_m: float) -> go.Figure:
    cfg = get_config()
    fig = go.Figure()
    if weekly.empty:
        fig.add_annotation(text="No weekly volume data", showarrow=False)
        fig.update_layout(height=340)
        return fig
    grouped = weekly.groupby("week", as_index=False)["distance_m"].sum()
    fig.add_trace(
        go.Bar(
            x=grouped["week"],
            y=grouped["distance_m"].map(lambda value: meters_to(float(value), cfg.units.distance)),
            name="Actual distance",
        )
    )
    fig.add_trace(
        go.Scatter(
            x=grouped["week"],
            y=[meters_to(target_distance_m, cfg.units.distance)] * len(grouped),
            name="Target",
            mode="lines",
            line={"dash": "dash", "color": "#dc2626"},
        )
    )
    fig.update_layout(
        height=340,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        yaxis={"title": f"Distance ({cfg.units.distance})"},
        hovermode="x unified",
    )
    return fig


def _scenario_rows(current_ctl: float | None, weekly_load: float | None) -> list[dict[str, str]]:
    if current_ctl is None:
        return []
    baseline = weekly_load if weekly_load is not None else current_ctl * 7
    scenarios = [
        ("Maintain", baseline, "Hold current fitness while managing freshness."),
        ("Conservative build", baseline * 1.08, "Small sustainable weekly load increase."),
        ("Aggressive build", baseline * 1.18, "Useful only if recovery is strong."),
        ("Taper", baseline * 0.65, "Reduce fatigue before a target event."),
    ]
    rows = []
    for name, load, note in scenarios:
        # Seven daily EWMA steps at a constant daily load (42-day CTL).
        projected_ctl = current_ctl + (load / 7.0 - current_ctl) * (1 - math.exp(-7 / 42))
        rows.append(
            {
                "Scenario": name,
                "Weekly load target": f"{load:.0f}",
                "Projected CTL direction": f"{projected_ctl - current_ctl:+.1f}",
                "Note": note,
            }
        )
    return rows


def render() -> None:
    cfg = get_config()
    mtime = cache_mtime()
    with st.sidebar:
        weeks = st.slider("History window (weeks)", min_value=8, max_value=104, value=26, step=2)
        fitness_days = st.slider(
            "Fitness window (days)", min_value=90, max_value=730, value=365, step=30
        )
        target_distance = st.number_input(
            f"Weekly distance target ({cfg.units.distance})",
            min_value=0.0,
            max_value=1000.0,
            value=120.0 if cfg.units.distance == "mi" else 190.0,
            step=5.0,
        )
        target_distance_m = distance_to_meters(target_distance, cfg.units.distance)

    weekly = load_weekly_volume(mtime, weeks=weeks)
    fitness = load_ctl_atl_tsb(mtime, days=fitness_days)
    risk = load_training_risk(mtime, weeks=min(weeks, 52))
    today = local_today(cfg)
    end = today + timedelta(days=120)
    plan_cache = load_training_plan_calendar_cache(mtime, window=(today, end))
    upcoming = plan_cache["planned_workouts"]

    current_ctl = fitness.ctl[-1] if fitness.ctl else None
    current_tsb = fitness.tsb[-1] if fitness.tsb else None
    recent_weekly_load = None
    if not risk.empty and "weekly_load" in risk:
        complete = risk[risk["week"] + timedelta(days=6) <= today]
        loads = pd.to_numeric(complete["weekly_load"], errors="coerce").dropna()
        if not loads.empty:
            recent_weekly_load = float(loads.tail(4).mean())

    st.caption(f"Season targets · {weeks} weeks · recent load uses up to four complete weeks")
    cols = metric_grid(4)
    cols[0].metric("CTL", "—" if current_ctl is None else f"{current_ctl:.1f}")
    cols[1].metric("TSB", "—" if current_tsb is None else f"{current_tsb:+.1f}")
    cols[2].metric(
        "Avg recent load", "—" if recent_weekly_load is None else f"{recent_weekly_load:.0f}"
    )
    cols[3].metric("Planned workouts", len(upcoming), help=f"From today through {end}")

    st.subheader("Actual versus weekly target")
    render_chart(_weekly_target_chart(weekly, target_distance_m=target_distance_m))

    with st.container(horizontal=True):
        TRAINING.drill_down(
            "View load and volume",
            "Load & volume",
            value=TrainingWindow(days=fitness_days, weeks=weeks),
            description=f"From Season: {fitness_days} load days and {weeks} volume weeks",
            key="season_load",
        )
        TRAINING.drill_down(
            "View training risk",
            "Risk",
            value=TrainingWindow(weeks=min(weeks, 52)),
            description=f"From Season: {min(weeks, 52)} risk weeks",
            key="season_risk",
        )

    st.subheader("Projection scenarios")
    scenario_rows = _scenario_rows(current_ctl, recent_weekly_load)
    if scenario_rows:
        st.dataframe(scenario_rows, hide_index=True, width="stretch")
    else:
        st.info("Not enough fitness/load data to build scenarios.")

    st.subheader(f"Upcoming workouts through {end}")
    if upcoming:
        if len(upcoming) > 20:
            st.caption(f"Showing the next 20 of {len(upcoming)} workouts.")
        st.dataframe(
            [
                {
                    "Date": item.get("date"),
                    "Title": item.get("title") or item.get("workout_type"),
                    "Sport": item.get("sport"),
                    "Duration (min)": round(item["duration_sec"] / 60, 1)
                    if item.get("duration_sec")
                    else None,
                    "Distance": (
                        format_distance(float(item["distance_m"]), cfg)
                        if item.get("distance_m")
                        else "—"
                    ),
                }
                for item in upcoming[:20]
            ],
            hide_index=True,
            width="stretch",
        )
    else:
        st.info("No planned workouts in this window.")
