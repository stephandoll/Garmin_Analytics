"""Personal Records page -- sport-grouped cards + lifetime PR timeline."""

from __future__ import annotations

import plotly.graph_objects as go
import streamlit as st

from garmin_analytics.units import format_distance, format_elevation
from garmin_dashboard._data import (
    PersonalRecord,
    cache_mtime,
    get_config,
    load_personal_records,
)
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(page_title="Personal Records -- Garmin Analytics", page_icon="🏆", layout="wide")
st.title("Personal Records")

cfg = get_config()
render_sync_banner(cfg)
mtime = cache_mtime()


def _format_value(rec: PersonalRecord) -> str:  # noqa: PLR0911 -- 10 unit-specific formatters
    if rec.value is None:
        return "—"
    unit = (rec.unit or "").strip().lower()
    val = float(rec.value)

    if unit in {"sec", "seconds", "s"}:
        return _format_duration(val)
    if unit in {"m", "meters", "metres"}:
        category = (rec.category or "").lower()
        if any(keyword in category for keyword in ("ascent", "descent", "elev", "climb")):
            return format_elevation(val, cfg)
        return format_distance(val, cfg)
    if unit in {"km"}:
        return format_distance(val * 1000.0, cfg)
    if unit in {"watts", "w"}:
        return f"{val:.0f} W"
    if unit in {"bpm"}:
        return f"{val:.0f} bpm"
    if unit in {"count", "steps"}:
        return f"{val:,.0f}"
    if unit in {"days", "day"}:
        return f"{val:.0f} days"
    if unit:
        return f"{val:.2f} {unit}"
    return f"{val:.2f}"


def _format_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


records = load_personal_records(mtime)

if not records:
    st.info(
        "No personal records found in the warehouse yet. Sync at least "
        "one activity that produced a PR."
    )
    st.stop()

sports = sorted({rec.sport for rec in records})

st.subheader(f"{len(records)} all-time bests across {len(sports)} sport(s)")
st.caption(
    "Sport-grouped cards show the current best for each category. "
    "Click a row to see the activity that set the record in the Activity Browser."
)

for sport in sports:
    sport_records = [r for r in records if r.sport == sport]
    with st.expander(f"{sport.title()} ({len(sport_records)})", expanded=True):
        cols_per_row = 3
        for i in range(0, len(sport_records), cols_per_row):
            row_records = sport_records[i : i + cols_per_row]
            row_cols = st.columns(cols_per_row)
            for col, rec in zip(row_cols, row_records, strict=False):
                with col:
                    st.markdown(f"**{rec.category or 'PR'}**")
                    st.metric(
                        label=" ",
                        value=_format_value(rec),
                        label_visibility="collapsed",
                    )
                    if rec.achieved_ts:
                        st.caption(f"Set on {rec.achieved_ts.date().isoformat()}")
                    if rec.activity_id is not None:
                        st.caption(f"Activity #{rec.activity_id}")

st.markdown("---")
st.subheader("Lifetime PR timeline")

timeline_records = [r for r in records if r.achieved_ts is not None]
if not timeline_records:
    st.caption("No timestamped records to plot.")
else:
    fig = go.Figure()
    # Group by sport so each gets its own color and legend row.
    for sport in sports:
        sport_recs = [r for r in timeline_records if r.sport == sport]
        if not sport_recs:
            continue
        sport_recs.sort(key=lambda r: r.achieved_ts)  # type: ignore[arg-type, return-value]
        fig.add_trace(
            go.Scatter(
                x=[r.achieved_ts for r in sport_recs],
                y=[r.category or "PR" for r in sport_recs],
                mode="markers+text",
                marker={"size": 12},
                name=sport.title(),
                text=[_format_value(r) for r in sport_recs],
                textposition="top center",
                hovertemplate=("<b>%{y}</b><br>%{x|%Y-%m-%d}<br>%{text}<extra></extra>"),
            )
        )
    fig.update_layout(
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        xaxis={"title": "Date set"},
        yaxis={"title": "Record category", "automargin": True},
        hovermode="closest",
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
    )
    st.plotly_chart(fig, width="stretch")
