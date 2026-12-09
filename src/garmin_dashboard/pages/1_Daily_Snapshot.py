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

import plotly.graph_objects as go
import streamlit as st

from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_activities_local_day,
    load_daily_intraday_local,
    load_sleep_for_day,
    local_today,
)
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Daily Snapshot -- Garmin Analytics", page_icon="🕒", layout="wide")
st.title("Daily Snapshot (24h)")

cfg = get_config()
render_sync_banner(cfg)
mtime = cache_mtime()


with st.sidebar:
    st.header("Day")
    default_day = local_today(cfg) - timedelta(days=1)
    chosen = st.date_input(
        "Date",
        value=default_day,
        key="snapshot_date",
        format="YYYY-MM-DD",
    )
    if isinstance(chosen, tuple):  # date_input may return a range
        chosen = chosen[0]
    if not isinstance(chosen, date):
        chosen = default_day
    st.caption(f"Local timezone: **{cfg.user.timezone}** (set in config).")
    rolling = st.slider(
        "Rolling smoothing (samples)",
        min_value=1,
        max_value=15,
        value=cfg.dashboard.default_rolling_window_samples,
        help="Trailing rolling mean applied to each series for legibility.",
    )

st.subheader(f"Intraday streams — {chosen.isoformat()}")

METRICS = [
    ("heart_rate", "Heart rate (bpm)", "#dc2626"),
    ("stress", "Stress", "#f59e0b"),
    ("body_battery", "Body battery", "#10b981"),
    ("respiration", "Respiration (breaths/min)", "#3b82f6"),
]


# Distance display preference (mi vs km) drives both the activity table
# header and the per-row value.
_DIST_UNIT = cfg.units.distance  # "mi" | "km"
if _DIST_UNIT == "mi":
    _DIST_LABEL = "Distance (mi)"

    def _fmt_distance(m: float | None) -> str:
        if not m:
            return "—"
        return f"{m / 1609.344:.2f}"
else:
    _DIST_LABEL = "Distance (km)"

    def _fmt_distance(m: float | None) -> str:
        if not m:
            return "—"
        return f"{m / 1000.0:.2f}"


def _parse_ts(raw: str) -> datetime | None:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None


def _series_for(metric: str) -> tuple[list[datetime], list[float]]:
    result = load_daily_intraday_local(mtime, chosen, metric, rolling_window=rolling)
    if result is None or not result.rows:
        return [], []
    xs: list[datetime] = []
    ys: list[float] = []
    for raw_ts, val, *_ in result.rows:
        ts = _parse_ts(raw_ts) if isinstance(raw_ts, str) else None
        if ts is None or val is None:
            continue
        xs.append(ts)
        ys.append(float(val))
    return xs, ys


fig = go.Figure()
any_series = False
loaded: dict[str, tuple[list[datetime], list[float]]] = {}
for metric, label, color in METRICS:
    xs, ys = _series_for(metric)
    loaded[metric] = (xs, ys)
    if not xs:
        continue
    any_series = True
    use_gl = len(xs) > 500
    cls = go.Scattergl if use_gl else go.Scatter
    fig.add_trace(
        cls(
            x=xs,
            y=ys,
            mode="lines",
            name=label,
            line={"color": color, "width": 1.5},
            hovertemplate=f"%{{x|%H:%M}}<br>{label}: %{{y:.0f}}<extra></extra>",
        )
    )

# Resolve activities for the chosen LOCAL day exactly once so the chart
# and the table below use the same set.
activities = load_activities_local_day(mtime, chosen, limit=50)

if not any_series:
    st.info(
        f"No intraday data in the warehouse for {chosen.isoformat()}. "
        "Wear the watch through the day and re-run `scripts/sync.ps1`."
    )
else:
    day_start = datetime.combine(chosen, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    fig.update_layout(
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        xaxis={
            "title": "Time of day (local)",
            "range": [day_start.isoformat(), day_end.isoformat()],
            "tickformat": "%H:%M",
        },
        yaxis={"title": "Value"},
        hovermode="x unified",
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
    )

    for act in activities:
        end_ts = act.start_ts + timedelta(seconds=max(0.0, act.duration_s))
        fig.add_vrect(
            x0=act.start_ts,
            x1=end_ts,
            fillcolor="#94a3b8",
            opacity=0.15,
            line_width=0,
            annotation_text=act.sport,
            annotation_position="top left",
        )

    st.plotly_chart(fig, width="stretch")

st.markdown("---")
col_kpi, col_sleep = st.columns([2, 1])

with col_kpi:
    st.subheader("Daily summary")
    daily_kpis = st.columns(4)
    hr_xs, hr_ys = loaded.get("heart_rate", ([], []))
    daily_kpis[0].metric("Resting HR (min)", "—" if not hr_ys else f"{min(hr_ys):.0f} bpm")
    stress_xs, stress_ys = loaded.get("stress", ([], []))
    daily_kpis[1].metric(
        "Avg stress", "—" if not stress_ys else f"{sum(stress_ys) / len(stress_ys):.0f}"
    )
    bb_xs, bb_ys = loaded.get("body_battery", ([], []))
    if bb_ys:
        daily_kpis[2].metric(
            "Body battery range",
            f"{min(bb_ys):.0f} → {max(bb_ys):.0f}",
        )
    else:
        daily_kpis[2].metric("Body battery range", "—")
    resp_xs, resp_ys = loaded.get("respiration", ([], []))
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
                    "Start": a.start_ts.strftime("%H:%M"),
                    "Duration (min)": f"{a.duration_s / 60:.0f}" if a.duration_s else "—",
                    _DIST_LABEL: _fmt_distance(a.distance_m),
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
    sleep = load_sleep_for_day(mtime, chosen)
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
