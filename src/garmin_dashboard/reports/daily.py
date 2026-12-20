"""Daily Snapshot (24h) page -- overlaid intraday curves for any chosen day.

Answers "what did my whole day look like?" by stacking the 2-15 minute
intraday streams Garmin captures continuously: heart rate, stress,
body battery, respiration. Sleep summary from the same day is shown
alongside, plus an annotation strip for any activities that started on
that day.

The page interprets the chosen date as the user's *local* calendar day
(per ``cfg.user.timezone``), queries the matching UTC window in the
warehouse, and shifts returned timestamps back to local time so the
00:00-24:00 axis lines up with the user's real day.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import plotly.graph_objects as go
import streamlit as st

from garmin_analytics.intraday import downsample_series
from garmin_analytics.timeutil import day_range, user_tz
from garmin_analytics.units import meters_to
from garmin_dashboard._data import (
    ActivityRow,
    cache_mtime,
    get_config,
    load_activities_local_day,
    load_daily_intraday_local,
    load_sleep_for_day,
    local_today,
)
from garmin_dashboard.components.layout import metric_grid, render_chart


def render() -> None:
    cfg = get_config()
    mtime = cache_mtime()

    with st.sidebar:
        default_day = local_today(cfg) - timedelta(days=1)
        chosen = st.date_input(
            "Date",
            value=default_day,
            key="snapshot_date",
            format="YYYY-MM-DD",
        )
        if not isinstance(chosen, date):
            st.info("Select a date to view its intraday readings.")
            return
        rolling = st.slider(
            "Rolling smoothing (samples)",
            min_value=1,
            max_value=15,
            value=cfg.dashboard.default_rolling_window_samples,
            help="Trailing rolling mean applied to each series for legibility.",
        )

    st.subheader(f"Intraday streams — {chosen.isoformat()}")
    st.caption(f"Local time · {cfg.user.timezone}")
    activities = load_activities_local_day(mtime, chosen, limit=50)
    loaded = _intraday(mtime, chosen, rolling, activities)
    _summary(loaded, activities, load_sleep_for_day(mtime, chosen))


def _intraday(
    mtime: int, chosen: date, rolling: int, activities: list[ActivityRow]
) -> dict[str, list[float]]:
    cfg = get_config()
    METRICS = [
        ("heart_rate", "Heart rate (bpm)", "#dc2626"),
        ("stress", "Stress", "#f59e0b"),
        ("body_battery", "Body battery", "#10b981"),
        ("respiration", "Respiration (breaths/min)", "#3b82f6"),
    ]

    fig = go.Figure()
    loaded: dict[str, list[float]] = {}
    tz = user_tz(cfg)
    for metric, label, color in METRICS:
        raw = load_daily_intraday_local(mtime, chosen, metric, target_points=None)
        if raw is None or not raw.rows:
            continue
        loaded[metric] = [float(v) for _, v in raw.rows]
        curve = downsample_series(
            raw.rows, target_points=500, rolling_window=rolling, metric=metric
        )
        instants = [datetime.fromisoformat(ts) for ts, _ in curve.rows]
        xs = [t.timestamp() for t in instants]
        ys = [v for _, v in curve.rows]
        use_gl = len(xs) > 500
        cls = go.Scattergl if use_gl else go.Scatter
        fig.add_trace(
            cls(
                x=xs,
                y=ys,
                mode="lines",
                name=label,
                line={"color": color, "width": 1.5},
                customdata=[t.astimezone(tz).strftime("%H:%M %Z") for t in instants],
                hovertemplate=f"%{{customdata}}<br>{label}: %{{y:.0f}}<extra></extra>",
            )
        )

    if not loaded:
        st.info(
            f"No intraday data in the warehouse for {chosen.isoformat()}. "
            "Wear the watch through the day and click *Run sync now*."
        )
    else:
        day_start, day_end = day_range(chosen, cfg)
        ticks = [
            day_start + timedelta(hours=h)
            for h in range(0, int((day_end - day_start).total_seconds() // 3600) + 1, 3)
        ]
        fig.update_layout(
            margin={"l": 16, "r": 16, "t": 24, "b": 16},
            xaxis={
                "title": "Time of day (local)",
                "range": [day_start.timestamp(), day_end.timestamp()],
                "tickvals": [t.timestamp() for t in ticks],
                "ticktext": [t.astimezone(tz).strftime("%H:%M") for t in ticks],
            },
            yaxis={"title": "Value"},
            hovermode="x unified",
            legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
        )

        for act in activities:
            start_ts = act.start_ts.timestamp()
            fig.add_vrect(
                x0=start_ts,
                x1=start_ts + max(0.0, act.duration_s),
                fillcolor="#94a3b8",
                opacity=0.15,
                line_width=0,
                annotation_text=act.sport,
                annotation_position="top left",
            )

        render_chart(fig)
    return loaded


def _summary(
    loaded: dict[str, list[float]], activities: list[ActivityRow], sleep: dict[str, Any] | None
) -> None:
    unit = get_config().units.distance
    st.divider(gap="small")
    col_kpi, col_sleep = st.columns([2, 1])

    with col_kpi:
        st.subheader("Daily summary")
        daily_kpis = metric_grid(4)
        resting = (sleep or {}).get("resting_hr")
        daily_kpis[0].metric("Resting HR", "—" if resting is None else f"{resting:.0f} bpm")
        stress_ys = loaded.get("stress", [])
        daily_kpis[1].metric(
            "Avg stress", "—" if not stress_ys else f"{sum(stress_ys) / len(stress_ys):.0f}"
        )
        bb_ys = loaded.get("body_battery", [])
        if bb_ys:
            daily_kpis[2].metric(
                "Body battery range",
                f"{min(bb_ys):.0f} → {max(bb_ys):.0f}",
            )
        else:
            daily_kpis[2].metric("Body battery range", "—")
        resp_ys = loaded.get("respiration", [])
        daily_kpis[3].metric(
            "Avg respiration",
            "—" if not resp_ys else f"{sum(resp_ys) / len(resp_ys):.0f} br/min",
        )

        if activities:
            st.caption("Activities on this day (local time):")
            st.dataframe(
                [
                    {
                        "Sport": a.sport,
                        "Start": a.start_ts.strftime("%H:%M %Z"),
                        "Duration (min)": round(a.duration_s / 60) if a.duration_s else None,
                        f"Distance ({unit})": round(meters_to(a.distance_m, unit), 2),
                    }
                    for a in activities
                ],
                hide_index=True,
                width="stretch",
            )
        else:
            st.caption("No activities recorded on this day.")

    with col_sleep:
        st.subheader("Sleep (night ending this day)")
        if not sleep:
            st.info("No sleep data for this date.")
        else:

            def _sec_to_h(val) -> str:
                try:
                    return f"{float(val) / 3600:.1f}h"
                except (TypeError, ValueError):
                    return "—"

            score = (
                sleep.get("score")
                or sleep.get("sleep_score")
                or sleep.get("overall_score")
                or sleep.get("score_overall_value")
            )
            st.metric("Sleep score", "—" if score is None else f"{float(score):.0f}")
            rows = []
            for label, keys in [
                ("Total", ("total_seconds", "total_sleep_seconds", "sleep_time_seconds")),
                ("Deep", ("deep_seconds", "deep_sleep_seconds")),
                ("Light", ("light_seconds", "light_sleep_seconds")),
                ("REM", ("rem_seconds", "rem_sleep_seconds")),
                ("Awake", ("awake_seconds", "awake_sleep_seconds")),
            ]:
                val = next((sleep[k] for k in keys if k in sleep and sleep[k] is not None), None)
                if val is not None:
                    rows.append({"Phase": label, "Duration": _sec_to_h(val)})
            if rows:
                st.dataframe(rows, hide_index=True, width="stretch")
            avg_hrv = sleep.get("avg_hrv") or sleep.get("avg_overnight_hrv")
            avg_spo2 = sleep.get("avg_spo2") or sleep.get("average_spo2")
            if avg_hrv is not None:
                st.caption(f"Avg HRV: {float(avg_hrv):.0f} ms")
            if avg_spo2 is not None:
                st.caption(f"Avg SpO2: {float(avg_spo2):.0f}%")
