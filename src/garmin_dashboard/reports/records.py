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
from garmin_dashboard.components.layout import empty_state, render_chart
from garmin_dashboard.components.navigation import ACTIVITIES


def _format_value(rec: PersonalRecord) -> str:  # noqa: PLR0911 -- 10 unit-specific formatters
    if rec.value is None:
        return "—"
    cfg = get_config()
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


def render() -> None:
    records = load_personal_records(cache_mtime())
    if not records:
        empty_state("No personal records yet", "Sync an activity that produced a record.")
        return
    sports = sorted({r.sport for r in records})
    st.caption(f"{len(records)} all-time bests · {len(sports)} sports")
    for sport in sports:
        sport_records = [r for r in records if r.sport == sport]
        with st.expander(f"{sport.title()} ({len(sport_records)})", expanded=True):
            grid = st.grid(3, border=True)
            for rec in sport_records:
                with grid.cell():
                    st.metric(rec.category or "PR", _format_value(rec))
                    if rec.achieved_ts:
                        st.caption(f"Set on {rec.achieved_ts.date()}")
                    if rec.activity_id is not None:
                        ACTIVITIES.drill_down(
                            f"Open activity #{rec.activity_id}",
                            "Browse",
                            value=rec.activity_id,
                            description=f"From {sport} records",
                            key=f"open_pr_{rec.record_id}",
                        )
    _timeline(records, sports)


def _timeline(records: list[PersonalRecord], sports: list[str]) -> None:
    st.subheader("Lifetime PR timeline")
    timeline_records = [r for r in records if r.achieved_ts is not None]
    if not timeline_records:
        st.caption("No timestamped records to plot.")
        return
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
    render_chart(fig)
