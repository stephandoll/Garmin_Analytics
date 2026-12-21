"""Plotly chart factories shared by dashboard pages.

Charts here return ``plotly.graph_objects.Figure`` objects so pages can
embed them with ``st.plotly_chart(fig, width='stretch')``.

Conventions:

* Shared styling is applied by ``layout.render_chart``.
* Charts return EMPTY figures (with an annotation) when data is missing
  so pages can render unconditionally without try/except.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from garmin_analytics.metrics import TrainingLoadSeries
from garmin_analytics.units import meters_to, meters_to_elev, mps_to_speed, seconds_per_distance

__all__ = [
    "activity_peak_curve_chart",
    "adjusted_speed_pace_trend_chart",
    "combined_course_elevation_profile_chart",
    "course_elevation_profile_chart",
    "ctl_atl_tsb_chart",
    "efficiency_factor_trend_chart",
    "empty_figure",
    "event_demand_chart",
    "event_effort_chart",
    "fitness_projection_chart",
    "has_weather_observations",
    "heat_acclimation_chart",
    "hr_distribution_chart",
    "hr_drift_chart",
    "long_ride_progression_chart",
    "peak_power_curve_chart",
    "readiness_gap_chart",
    "readiness_stack_chart",
    "style_chart",
    "tour_durability_chart",
    "tour_training_progress_chart",
    "training_risk_chart",
    "training_zones_recovery_chart",
    "weekly_volume_chart",
    "yoy_cumulative_chart",
]


_CTL_COLOR = "#3979dc"  # blue -- fitness
_ATL_COLOR = "#dc542d"  # red-orange -- fatigue
_TSB_COLOR = "#159661"  # green -- form
_ZONE_COLORS = {
    "z1": "#94a3b8",
    "z2": "#22c55e",
    "z3": "#f59e0b",
    "z4": "#f97316",
    "z5": "#dc2626",
}


def style_chart(fig: go.Figure) -> go.Figure:
    """Apply shared presentation without changing trace data or domain-specific axes."""
    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        margin={"l": 12, "r": 12, "t": 24, "b": 12},
        hovermode=fig.layout.hovermode or "x unified",
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
    )
    fig.update_xaxes(automargin=True)
    fig.update_yaxes(automargin=True)
    return fig


def _activity_marker_symbol(sports: str) -> str:
    sport_l = sports.lower()
    if "," in sport_l:
        return "star"
    if "cycl" in sport_l or "bike" in sport_l:
        return "diamond"
    if "run" in sport_l:
        return "triangle-up"
    if "walk" in sport_l or "hike" in sport_l:
        return "square"
    if "swim" in sport_l:
        return "circle"
    return "circle-open"


def _activity_marker_size(hours: float) -> float:
    return min(22.0, max(8.0, 7.0 + float(hours) * 2.5))


def empty_figure(message: str = "No data yet") -> go.Figure:
    fig = go.Figure()
    fig.update_layout(
        annotations=[
            {
                "text": message,
                "xref": "paper",
                "yref": "paper",
                "showarrow": False,
                "font": {"size": 15},
            }
        ],
        xaxis={"visible": False},
        yaxis={"visible": False},
        margin={"l": 16, "r": 16, "t": 16, "b": 16},
    )
    return fig


def ctl_atl_tsb_chart(series: TrainingLoadSeries) -> go.Figure:
    """Line chart of CTL (fitness), ATL (fatigue), and TSB (form) over time."""
    if not series.dates:
        return empty_figure("No training-load data yet")

    use_gl = len(series.dates) > 500
    cls = go.Scattergl if use_gl else go.Scatter
    fig = go.Figure()
    fig.add_trace(
        cls(
            x=list(series.dates),
            y=list(series.ctl),
            mode="lines",
            name="CTL (fitness)",
            line={"color": _CTL_COLOR, "width": 2},
            hovertemplate="%{x|%Y-%m-%d}<br>CTL %{y:.1f}<extra></extra>",
        )
    )
    fig.add_trace(
        cls(
            x=list(series.dates),
            y=list(series.atl),
            mode="lines",
            name="ATL (fatigue)",
            line={"color": _ATL_COLOR, "width": 2, "dash": "dash"},
            hovertemplate="%{x|%Y-%m-%d}<br>ATL %{y:.1f}<extra></extra>",
        )
    )
    fig.add_trace(
        cls(
            x=list(series.dates),
            y=list(series.tsb),
            mode="lines",
            name="TSB (form)",
            line={"color": _TSB_COLOR, "width": 2, "dash": "dot"},
            yaxis="y2",
            hovertemplate="%{x|%Y-%m-%d}<br>TSB %{y:.1f}<extra></extra>",
        )
    )
    fig.update_layout(
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
        xaxis={"title": "Date"},
        yaxis={"title": "CTL / ATL"},
        yaxis2={
            "title": "TSB",
            "overlaying": "y",
            "side": "right",
            "showgrid": False,
            "zeroline": True,
            "zerolinecolor": "#9ca3af",
        },
        hovermode="x unified",
    )
    return fig


def weekly_volume_chart(
    weekly: pd.DataFrame,
    *,
    distance_to_user_units,
    unit_label: str,
) -> go.Figure:
    """Stacked bar chart of weekly distance by sport.

    ``distance_to_user_units`` converts meters to the user's preferred
    unit and ``unit_label`` is the suffix shown on the y-axis (e.g. "mi"
    or "km").
    """
    if weekly.empty:
        return empty_figure("No activities in this window yet")

    pivot = (
        weekly.assign(distance_user=lambda df: df["distance_m"].map(distance_to_user_units))
        .pivot_table(
            index="week",
            columns="sport",
            values="distance_user",
            aggfunc="sum",
            fill_value=0.0,
        )
        .sort_index()
    )
    weeks = [w if isinstance(w, date) else pd.Timestamp(w).date() for w in pivot.index]

    fig = go.Figure()
    for sport in pivot.columns:
        fig.add_trace(
            go.Bar(
                x=weeks,
                y=pivot[sport].tolist(),
                name=str(sport),
                hovertemplate=(
                    f"%{{x|%Y-%m-%d}}<br>{sport}: %{{y:.1f}} {unit_label}<extra></extra>"
                ),
            )
        )
    fig.update_layout(
        barmode="stack",
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
        xaxis={"title": "Week starting (Mon)"},
        yaxis={"title": f"Distance ({unit_label})"},
    )
    return fig


def has_weather_observations(frame: pd.DataFrame) -> bool:
    return any(
        col in frame and frame[col].notna().any()
        for col in ("weather_temp_c", "weather_wind_ms", "weather_humidity_pct")
    )


def adjusted_speed_pace_trend_chart(
    performance: pd.DataFrame,
    *,
    sport: str,
    distance_unit: str,
    pace_unit: str,
    elevation_unit: str = "ft",
) -> go.Figure:
    """Show raw and climb-adjusted speed/pace over time."""

    if performance.empty:
        return empty_figure("No performance trend data in this window yet")

    running = "run" in sport.lower()
    frame = performance.copy()
    has_weather = has_weather_observations(frame)
    if running:
        frame["raw_y"] = frame["speed_mps"].map(
            lambda value: seconds_per_distance(float(value), pace_unit) / 60.0
        )
        frame["smooth_y"] = frame["smoothed_adjusted_speed_mps"].map(
            lambda value: (
                seconds_per_distance(float(value), pace_unit) / 60.0
                if value and value > 0
                else None
            )
        )
        if has_weather and "smoothed_weather_adjusted_speed_mps" in frame:
            frame["weather_y"] = frame["smoothed_weather_adjusted_speed_mps"].map(
                lambda value: (
                    seconds_per_distance(float(value), pace_unit) / 60.0
                    if value and value > 0
                    else None
                )
            )
        y_title = f"Pace ({pace_unit})"
        hover_label = "Pace"
        yaxis = {"title": y_title, "autorange": "reversed"}
    else:
        frame["raw_y"] = frame["speed_mps"].map(
            lambda value: mps_to_speed(float(value), distance_unit)
        )
        frame["smooth_y"] = frame["smoothed_adjusted_speed_mps"].map(
            lambda value: mps_to_speed(float(value), distance_unit) if value else None
        )
        if has_weather and "smoothed_weather_adjusted_speed_mps" in frame:
            frame["weather_y"] = frame["smoothed_weather_adjusted_speed_mps"].map(
                lambda value: mps_to_speed(float(value), distance_unit) if value else None
            )
        y_title = "Speed (mph)" if distance_unit == "mi" else "Speed (km/h)"
        hover_label = "Speed"
        yaxis = {"title": y_title}

    frame["hover_distance"] = frame["distance_m"].map(
        lambda v: meters_to(float(v), distance_unit) if pd.notna(v) else None
    )
    frame["hover_elevation"] = frame["elevation_gain_m"].map(
        lambda v: meters_to_elev(float(v), elevation_unit) if pd.notna(v) else None
    )

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=frame["day"],
            y=frame["raw_y"],
            mode="markers",
            name=f"Raw {hover_label.lower()}",
            marker={"color": "#93c5fd", "size": 7, "opacity": 0.65},
            customdata=frame[["activity_id", "hover_distance", "hover_elevation"]],
            hovertemplate=(
                "%{x|%Y-%m-%d}<br>"
                f"{hover_label}: %{{y:.2f}}<br>"
                "Activity #%{customdata[0]}<br>"
                f"Distance %{{customdata[1]:.1f}} {distance_unit}<br>"
                f"Elev %{{customdata[2]:.0f}} {elevation_unit}<extra></extra>"
            ),
        )
    )
    fig.add_trace(
        go.Scatter(
            x=frame["day"],
            y=frame["smooth_y"],
            mode="lines+markers",
            name="Smoothed adjusted trend",
            line={"color": "#2563eb", "width": 3},
            hovertemplate=f"%{{x|%Y-%m-%d}}<br>Smoothed {hover_label}: %{{y:.2f}}<extra></extra>",
        )
    )
    if "weather_y" in frame and frame["weather_y"].notna().any():
        fig.add_trace(
            go.Scatter(
                x=frame["day"],
                y=frame["weather_y"],
                mode="lines",
                name="Weather-adjusted trend",
                line={"color": "#0f766e", "width": 2, "dash": "dot"},
                hovertemplate=(
                    f"%{{x|%Y-%m-%d}}<br>Weather-adjusted {hover_label}: %{{y:.2f}}<extra></extra>"
                ),
            )
        )
    fig.update_layout(
        height=420,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Activity date"},
        yaxis=yaxis,
        hovermode="x unified",
    )
    return fig


def efficiency_factor_trend_chart(performance: pd.DataFrame) -> go.Figure:
    """Show output per heartbeat over time."""

    if performance.empty or "efficiency_factor" not in performance:
        return empty_figure("No efficiency data in this window yet")
    frame = performance.dropna(subset=["efficiency_factor"]).copy()
    if frame.empty:
        return empty_figure("No HR-backed efficiency data in this window yet")
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=frame["day"],
            y=frame["efficiency_factor"],
            mode="markers",
            name="Activity EF",
            marker={"color": "#a7f3d0", "size": 7, "opacity": 0.7},
        )
    )
    if frame["smoothed_efficiency_factor"].notna().any():
        fig.add_trace(
            go.Scatter(
                x=frame["day"],
                y=frame["smoothed_efficiency_factor"],
                mode="lines+markers",
                name="Smoothed EF",
                line={"color": "#10b981", "width": 3},
            )
        )
    fig.update_layout(
        height=340,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Activity date"},
        yaxis={"title": "Efficiency factor"},
        hovermode="x unified",
    )
    return fig


def peak_power_curve_chart(curve: pd.DataFrame) -> go.Figure:
    """Show cycling peak power curves across comparison windows."""

    if curve.empty or not curve["watts"].notna().any():
        return empty_figure("No power curve data in this window yet")
    fig = go.Figure()
    labels = {
        5: "5s",
        30: "30s",
        60: "1m",
        300: "5m",
        1200: "20m",
        3600: "60m",
    }
    for window, frame in curve.groupby("window_days", sort=True):
        if not frame["watts"].notna().any():
            continue
        frame = frame.sort_values("duration_sec")
        fig.add_trace(
            go.Scatter(
                x=[labels.get(int(d), f"{int(d)}s") for d in frame["duration_sec"]],
                y=frame["watts"],
                mode="lines+markers",
                name=f"{int(window)}d best",
                customdata=frame["activity_id"],
                hovertemplate=("%{x}<br>%{y:.0f} W<br>Activity #%{customdata}<extra></extra>"),
            )
        )
    fig.update_layout(
        height=360,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Duration"},
        yaxis={"title": "Best power (W)"},
        hovermode="x unified",
    )
    return fig


def activity_peak_curve_chart(
    curve: pd.DataFrame,
    *,
    sport: str,
    distance_to_user_units,
    distance_unit: str,
    pace_unit: str,
) -> go.Figure:
    """Show best activity-level speed/pace by distance threshold."""

    if curve.empty or not curve["speed_mps"].gt(0).any():
        return empty_figure("No activities meet the minimum distance in these windows")
    running = "run" in sport.lower()
    fig = go.Figure()
    for window, frame in curve.groupby("window_days", sort=True):
        if not frame["speed_mps"].gt(0).any():
            continue
        frame = frame.sort_values("distance_m").copy()
        labels = [
            f"{distance_to_user_units(float(d)):.0f} {distance_unit}" for d in frame["distance_m"]
        ]
        if running:
            y = [
                seconds_per_distance(float(v), pace_unit) / 60.0 if float(v) > 0 else None
                for v in frame["speed_mps"]
            ]
            title = f"Pace ({pace_unit})"
        else:
            y = [
                mps_to_speed(float(v), distance_unit) if float(v) > 0 else None
                for v in frame["speed_mps"]
            ]
            title = "Speed (mph)" if distance_unit == "mi" else "Speed (km/h)"
        fig.add_trace(
            go.Scatter(
                x=labels,
                y=y,
                mode="lines+markers",
                name=f"{int(window)}d best",
                customdata=frame["activity_id"],
                hovertemplate="%{x}<br>%{y:.2f}<br>Activity #%{customdata}<extra></extra>",
            )
        )
    yaxis = {"title": title}
    if running:
        yaxis["autorange"] = "reversed"
    fig.update_layout(
        height=340,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Minimum distance"},
        yaxis=yaxis,
        hovermode="x unified",
    )
    return fig


def training_risk_chart(risk: pd.DataFrame) -> go.Figure:
    """Align the weekly risk signals without stacking two scales on the same edge."""

    if risk.empty:
        return empty_figure("No training-risk data in this window yet")
    has_variation = risk["monotony"].notna().any()
    rows = 2 if has_variation else 1
    fig = make_subplots(
        rows=rows,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.12,
        specs=[[{"secondary_y": True}] for _ in range(rows)],
    )
    fig.add_bar(
        x=risk["week"],
        y=risk["weekly_load"],
        name="Weekly load",
        marker_color="#729fe8",
        hovertemplate="Load %{y:.0f}<extra></extra>",
        row=1,
        col=1,
    )
    fig.update_yaxes(title_text="Weekly load", row=1, col=1, secondary_y=False)
    if risk["ramp_pct"].notna().any():
        fig.add_scatter(
            x=risk["week"],
            y=risk["ramp_pct"],
            name="Ramp",
            mode="lines+markers",
            line={"color": _ATL_COLOR, "width": 2},
            hovertemplate="Ramp %{y:+.1f}%<extra></extra>",
            row=1,
            col=1,
            secondary_y=True,
        )
        fig.update_yaxes(title_text="Ramp (%)", showgrid=False, row=1, col=1, secondary_y=True)
    if has_variation:
        fig.add_scatter(
            x=risk["week"],
            y=risk["monotony"],
            name="Monotony",
            mode="lines+markers",
            line={"color": _CTL_COLOR, "width": 2},
            hovertemplate="Monotony %{y:.2f}<extra></extra>",
            row=2,
            col=1,
            secondary_y=False,
        )
        fig.add_scatter(
            x=risk["week"],
            y=risk["strain"],
            name="Strain",
            mode="lines+markers",
            line={"color": "#a06ade", "width": 2, "dash": "dot"},
            hovertemplate="Strain %{y:.1f}<extra></extra>",
            row=2,
            col=1,
            secondary_y=True,
        )
        fig.update_yaxes(title_text="Monotony", row=2, col=1, secondary_y=False)
        fig.update_yaxes(title_text="Strain", showgrid=False, row=2, col=1, secondary_y=True)
    fig.update_xaxes(title_text="Week starting (Mon)", row=rows, col=1)
    fig.update_layout(height=470 if has_variation else 320, hovermode="x unified")
    return fig


def yoy_cumulative_chart(
    cumulative: pd.DataFrame,
    *,
    value_col: str,
    title: str,
    value_to_user_units,
    unit_label: str,
) -> go.Figure:
    """Show year-over-year cumulative progress."""

    if cumulative.empty:
        return empty_figure("No year-over-year data yet")
    fig = go.Figure()
    for year, frame in cumulative.groupby("year", sort=True):
        fig.add_trace(
            go.Scatter(
                x=frame["day_of_year"],
                y=frame[value_col].map(value_to_user_units),
                mode="lines",
                name=str(year),
                hovertemplate=f"Day %{{x}}<br>{year}: %{{y:.1f}} {unit_label}<extra></extra>",
            )
        )
    fig.update_layout(
        height=360,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Day of year"},
        yaxis={"title": f"{title} ({unit_label})"},
        hovermode="x unified",
    )
    return fig


def event_demand_chart(
    event_days: pd.DataFrame,
    *,
    distance_to_user_units,
    elevation_to_user_units,
    distance_unit: str,
    elevation_unit: str,
) -> go.Figure:
    """Show daily event distance and elevation demand."""

    if event_days.empty:
        return empty_figure("No event demand data available yet")
    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=event_days["date"],
            y=event_days["distance_m"].map(distance_to_user_units),
            name=f"Distance ({distance_unit})",
            marker={"color": "#2563eb"},
        )
    )
    fig.add_trace(
        go.Scatter(
            x=event_days["date"],
            y=event_days["elevation_gain_m"].map(elevation_to_user_units),
            name=f"Elevation ({elevation_unit})",
            mode="lines+markers",
            yaxis="y2",
            line={"color": "#f97316", "width": 3},
        )
    )
    fig.update_layout(
        height=360,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Event day"},
        yaxis={"title": f"Distance ({distance_unit})", "rangemode": "tozero"},
        yaxis2={
            "title": f"Elevation ({elevation_unit})",
            "overlaying": "y",
            "side": "right",
            "rangemode": "tozero",
        },
        hovermode="x unified",
    )
    return fig


def event_effort_chart(expected_effort: pd.DataFrame) -> go.Figure:
    """Show estimated time and training load for each event day."""

    if expected_effort.empty:
        return empty_figure("No expected effort estimates available yet")
    surface_adjusted = (
        "surface_adjustment_factor" in expected_effort
        and expected_effort["surface_adjustment_factor"].fillna(1.0).gt(1.0).any()
    )
    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=expected_effort["date"],
            y=expected_effort["estimated_hours"],
            name="Estimated hours (surface-adjusted)" if surface_adjusted else "Estimated hours",
            marker={"color": "#38bdf8"},
        )
    )
    fig.add_trace(
        go.Scatter(
            x=expected_effort["date"],
            y=expected_effort["estimated_load"],
            name="Estimated load",
            mode="lines+markers",
            yaxis="y2",
            line={"color": "#dc2626", "width": 3},
        )
    )
    fig.update_layout(
        height=340,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Event day"},
        yaxis={"title": "Estimated hours", "rangemode": "tozero"},
        yaxis2={"title": "Estimated load", "overlaying": "y", "side": "right"},
        hovermode="x unified",
    )
    return fig


def course_elevation_profile_chart(
    profile: Sequence[dict],
    *,
    distance_to_user_units,
    elevation_to_user_units,
    distance_unit: str,
    elevation_unit: str,
) -> go.Figure:
    """Show a Garmin course elevation profile."""

    rows: list[tuple[float, float]] = []
    has_distance = False
    for idx, point in enumerate(profile, start=1):
        elevation = point.get("elevation_m")
        if elevation is None:
            continue
        distance = point.get("distance_m")
        if distance is not None:
            has_distance = True
        try:
            x_value = float(distance) if distance is not None else float(idx)
            y_value = float(elevation)
        except (TypeError, ValueError):
            continue
        rows.append((x_value, y_value))
    if len(rows) < 2:
        return empty_figure("No elevation profile is available for this course yet")
    x = [distance_to_user_units(distance) if has_distance else distance for distance, _ in rows]
    y = [elevation_to_user_units(elevation) for _, elevation in rows]
    fig = go.Figure(
        go.Scatter(
            x=x,
            y=y,
            mode="lines",
            fill="tozeroy",
            line={"color": "#f97316", "width": 3},
            name="Elevation",
        )
    )
    fig.update_layout(
        height=300,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        xaxis={"title": f"Distance ({distance_unit})" if has_distance else "Profile point"},
        yaxis={"title": f"Elevation ({elevation_unit})", "rangemode": "tozero"},
    )
    return fig


def combined_course_elevation_profile_chart(
    profile: Sequence[Mapping],
    boundaries: Sequence[Mapping] | None = None,
    *,
    distance_to_user_units,
    elevation_to_user_units,
    distance_unit: str,
    elevation_unit: str,
) -> go.Figure:
    """Show the combined elevation profile across all event days.

    ``profile`` points carry cumulative ``distance_m``, ``elevation_m``, and a
    per-day ``day_index`` / ``color`` / ``label`` so each day is drawn in the
    same color as the combined route map. ``boundaries`` (``[{distance_m,
    label}]``) marks each day's start with a faint divider.
    """

    rows: list[tuple[float, float, int, Sequence[int] | None, str]] = []
    for point in profile:
        elevation = point.get("elevation_m")
        distance = point.get("distance_m")
        if elevation is None or distance is None:
            continue
        try:
            d_value = float(distance)
            e_value = float(elevation)
        except (TypeError, ValueError):
            continue
        rows.append(
            (
                d_value,
                e_value,
                int(point.get("day_index") or 0),
                point.get("color"),
                str(point.get("label") or ""),
            )
        )
    if len(rows) < 2:
        return empty_figure("No elevation profile is available for these courses yet")

    fig = go.Figure()
    seen_labels: set[str] = set()
    run: list[tuple[float, float, int, Sequence[int] | None, str]] = []

    def _flush(segment: list[tuple[float, float, int, Sequence[int] | None, str]]) -> None:
        if len(segment) < 1:
            return
        rgb = segment[-1][3] or [249, 115, 22]
        r, g, b = int(rgb[0]), int(rgb[1]), int(rgb[2])
        label = segment[-1][4] or "Course"
        show = label not in seen_labels
        seen_labels.add(label)
        fig.add_trace(
            go.Scatter(
                x=[distance_to_user_units(d) for d, *_ in segment],
                y=[elevation_to_user_units(e) for _, e, *_ in segment],
                mode="lines",
                fill="tozeroy",
                line={"color": f"rgb({r},{g},{b})", "width": 2},
                fillcolor=f"rgba({r},{g},{b},0.25)",
                name=label,
                legendgroup=label,
                showlegend=show,
            )
        )

    current_day: int | None = None
    for entry in rows:
        if current_day is not None and entry[2] != current_day:
            _flush(run)
            run = [run[-1]] if run else []  # bridge so days abut without a visual gap
        run.append(entry)
        current_day = entry[2]
    _flush(run)

    for boundary in boundaries or []:
        distance = boundary.get("distance_m")
        if distance is None:
            continue
        try:
            x_value = distance_to_user_units(float(distance))
        except (TypeError, ValueError):
            continue
        fig.add_vline(
            x=x_value,
            line_width=1,
            line_dash="dot",
            line_color="rgba(100,100,100,0.4)",
            annotation_text=str(boundary.get("label") or ""),
            annotation_position="top",
            annotation_font_size=10,
        )

    fig.update_layout(
        height=320,
        margin={"l": 16, "r": 16, "t": 28, "b": 16},
        xaxis={"title": f"Cumulative distance ({distance_unit})"},
        yaxis={"title": f"Elevation ({elevation_unit})", "rangemode": "tozero"},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
    )
    return fig


def fitness_projection_chart(projection: pd.DataFrame) -> go.Figure:
    """Show CTL, ATL, and TSB with projected future values dashed."""

    if projection.empty:
        return empty_figure("No fitness projection data available yet")
    fig = go.Figure()
    metrics = [
        ("ctl", "CTL (fitness)", _CTL_COLOR, "y"),
        ("atl", "ATL (fatigue)", _ATL_COLOR, "y"),
        ("tsb", "TSB (form)", _TSB_COLOR, "y2"),
    ]
    for col, name, color, axis in metrics:
        if col not in projection:
            continue
        actual = projection[~projection["projected"]]
        projected = projection[projection["projected"]]
        if not actual.empty:
            fig.add_trace(
                go.Scatter(
                    x=actual["date"],
                    y=actual[col],
                    name=name,
                    mode="lines",
                    yaxis=axis,
                    line={"color": color, "width": 2},
                )
            )
        if not projected.empty:
            bridge = projection[projection["date"] <= projected.iloc[0]["date"]].tail(1)
            segment = pd.concat([bridge, projected], ignore_index=True)
            fig.add_trace(
                go.Scatter(
                    x=segment["date"],
                    y=segment[col],
                    name=f"{name} projected",
                    mode="lines",
                    yaxis=axis,
                    line={"color": color, "width": 2, "dash": "dash"},
                )
            )
    fig.update_layout(
        height=420,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Date"},
        yaxis={"title": "CTL / ATL", "rangemode": "tozero"},
        yaxis2={"title": "TSB", "overlaying": "y", "side": "right"},
        hovermode="x unified",
    )
    return fig


def readiness_gap_chart(
    readiness: dict,
    event_summary: dict,
    durability: pd.DataFrame,
    *,
    durability_window_days: int = 180,
) -> go.Figure:
    """Score key readiness dimensions against event demand."""

    target_days = int(event_summary.get("days") or 1)
    target_distance = float(event_summary.get("total_distance_m") or 0.0)
    distance_score = None
    if not durability.empty and target_distance > 0:
        matches = durability[
            (durability["window_days"] == durability_window_days)
            & (durability["block_days"] == max(1, target_days))
        ]
        if not matches.empty:
            distance_score = min(
                150.0, 100.0 * float(matches.iloc[0]["distance_m"]) / target_distance
            )
    projected_tsb = readiness.get("projected_tsb")
    form_score = None
    if projected_tsb is not None:
        form_score = max(0.0, min(100.0, 100.0 - abs(float(projected_tsb) - 2.0) * 3.0))
    rows = [
        ("Distance durability", distance_score),
        ("Sleep", readiness.get("sleep_score_7d")),
        ("Training readiness", readiness.get("training_readiness_7d")),
        ("Start form", form_score),
    ]
    rows = [(name, value) for name, value in rows if value is not None]
    if not rows:
        return empty_figure("No readiness-gap scores available yet")
    fig = go.Figure(
        go.Bar(
            x=[name for name, _ in rows],
            y=[float(value) for _, value in rows],
            marker={"color": ["#2563eb", "#10b981", "#38bdf8", "#f59e0b"][: len(rows)]},
        )
    )
    fig.update_layout(
        height=320,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        yaxis={"title": "Score / percent", "rangemode": "tozero"},
    )
    return fig


def tour_durability_chart(
    durability: pd.DataFrame,
    *,
    target_distance_m: float,
    distance_to_user_units,
    unit_label: str,
) -> go.Figure:
    """Show best recent rolling multi-day blocks against event demand."""

    if durability.empty:
        return empty_figure("No rolling durability data available yet")
    frame = durability.copy()
    frame["distance_user"] = frame["distance_m"].map(distance_to_user_units)
    frame["label"] = frame["block_days"].map(lambda d: f"{int(d)}d")
    fig = go.Figure()
    for window in sorted(frame["window_days"].unique()):
        subset = frame[frame["window_days"] == window]
        fig.add_trace(
            go.Bar(
                x=subset["label"],
                y=subset["distance_user"],
                name=f"Best in {int(window)}d",
            )
        )
    if target_distance_m > 0:
        target = distance_to_user_units(target_distance_m)
        fig.add_hline(
            y=target,
            line={"color": "#dc2626", "dash": "dash"},
            annotation_text="Event total",
            annotation_position="top left",
        )
    fig.update_layout(
        barmode="group",
        height=340,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Rolling block length"},
        yaxis={"title": f"Distance ({unit_label})", "rangemode": "tozero"},
    )
    return fig


def tour_training_progress_chart(
    weekly: pd.DataFrame,
    *,
    distance_to_user_units,
    unit_label: str,
) -> go.Figure:
    """Show planned vs actual training hours with distance overlay."""

    if weekly.empty:
        return empty_figure("No training progress data in this window yet")
    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=weekly["week"],
            y=weekly["planned_hours"],
            name="Planned hours",
            marker={"color": "#bfdbfe"},
        )
    )
    fig.add_trace(
        go.Bar(
            x=weekly["week"],
            y=weekly["actual_hours"],
            name="Actual hours",
            marker={"color": "#2563eb"},
        )
    )
    fig.add_trace(
        go.Scatter(
            x=weekly["week"],
            y=weekly["actual_distance_m"].map(distance_to_user_units),
            name=f"Actual distance ({unit_label})",
            mode="lines+markers",
            yaxis="y2",
            line={"color": "#10b981", "width": 3},
        )
    )
    if "planned_distance_m" in weekly and weekly["planned_distance_m"].fillna(0).sum() > 0:
        fig.add_trace(
            go.Scatter(
                x=weekly["week"],
                y=weekly["planned_distance_m"].map(distance_to_user_units),
                name=f"Planned distance ({unit_label})",
                mode="lines",
                yaxis="y2",
                line={"color": "#86efac", "width": 2, "dash": "dot"},
            )
        )
    fig.update_layout(
        barmode="group",
        height=420,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Week starting (Mon)"},
        yaxis={"title": "Training hours"},
        yaxis2={"title": f"Distance ({unit_label})", "overlaying": "y", "side": "right"},
        hovermode="x unified",
    )
    return fig


def long_ride_progression_chart(weekly: pd.DataFrame) -> go.Figure:
    """Show weekly longest ride duration against the target long ride."""

    if weekly.empty:
        return empty_figure("No long-ride data in this window yet")
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=weekly["week"],
            y=weekly["long_ride_hours"],
            name="Longest ride",
            mode="lines+markers",
            line={"color": "#f97316", "width": 3},
        )
    )
    if "target_long_ride_hours" in weekly and weekly["target_long_ride_hours"].fillna(0).sum() > 0:
        fig.add_trace(
            go.Scatter(
                x=weekly["week"],
                y=weekly["target_long_ride_hours"],
                name="Target long ride",
                mode="lines",
                line={"color": "#fed7aa", "width": 2, "dash": "dash"},
            )
        )
    fig.update_layout(
        height=340,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "y": 1.08},
        xaxis={"title": "Week starting (Mon)"},
        yaxis={"title": "Hours"},
        hovermode="x unified",
    )
    return fig


def readiness_stack_chart(readiness: dict) -> go.Figure:
    """Bar chart of current readiness signals."""

    rows = [
        ("Sleep score", readiness.get("sleep_score_7d"), "#10b981"),
        ("Training readiness", readiness.get("training_readiness_7d"), "#2563eb"),
        ("Body battery low", readiness.get("body_battery_low_7d"), "#f59e0b"),
        ("Stress", readiness.get("stress_7d"), "#dc2626"),
    ]
    rows = [(name, value, color) for name, value, color in rows if value is not None]
    if not rows:
        return empty_figure("No readiness signals in this window yet")
    fig = go.Figure(
        go.Bar(
            x=[name for name, _, _ in rows],
            y=[float(value) for _, value, _ in rows],
            marker={"color": [color for _, _, color in rows]},
        )
    )
    fig.update_layout(
        height=320,
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        yaxis={"title": "Score / value", "rangemode": "tozero"},
    )
    return fig


def training_zones_recovery_chart(
    weekly: pd.DataFrame,
    *,
    zone_mode: str,
    recovery_col: str,
    recovery_label: str,
    activity_days: pd.DataFrame | None = None,
) -> go.Figure:
    """Stack weekly HR-zone bars with recovery and daily activity overlays."""
    if weekly.empty:
        return empty_figure("No zone/recovery data in this window yet")

    y_suffix = "pct" if zone_mode == "percent" else "minutes"
    y_title = "Time in zone (%)" if zone_mode == "percent" else "Time in zone (minutes)"
    hover_suffix = "%" if zone_mode == "percent" else " min"
    marker_y = (
        104.0 if zone_mode == "percent" else max(weekly["total_zone_minutes"].max(), 1.0) * 1.08
    )
    fig = go.Figure()
    for zone in ("z1", "z2", "z3", "z4", "z5"):
        col = f"{zone}_{y_suffix}"
        if col not in weekly:
            continue
        fig.add_trace(
            go.Bar(
                x=weekly["week"],
                y=weekly[col],
                name=zone.upper(),
                marker={"color": _ZONE_COLORS[zone]},
                hovertemplate=(
                    f"%{{x|%Y-%m-%d}}<br>{zone.upper()}: %{{y:.1f}}{hover_suffix}<extra></extra>"
                ),
            )
        )

    if activity_days is not None and not activity_days.empty:
        duration_hours = activity_days["duration_hours"].fillna(0.0).astype(float)
        show_labels = len(activity_days) <= 14
        activity_trace = {
            "x": activity_days["day"],
            "y": [marker_y] * len(activity_days),
            "name": "Activities",
            "mode": "markers+text" if show_labels else "markers",
            "marker": {
                "symbol": [_activity_marker_symbol(str(s)) for s in activity_days["sports"]],
                "size": [_activity_marker_size(h) for h in duration_hours],
                "color": "#111827",
                "line": {"color": "#ffffff", "width": 1},
            },
            "customdata": activity_days["hover"],
            "hovertemplate": "%{customdata}<extra></extra>",
            "cliponaxis": False,
        }
        if show_labels:
            activity_trace["text"] = [f"{h:.1f}h" for h in duration_hours]
            activity_trace["textposition"] = "top center"
            activity_trace["textfont"] = {"size": 10}
        fig.add_trace(
            go.Scatter(
                **activity_trace,
            )
        )

    if recovery_col in weekly and weekly[recovery_col].notna().any():
        fig.add_trace(
            go.Scatter(
                x=weekly["week"],
                y=weekly[recovery_col],
                name=recovery_label,
                mode="lines+markers",
                yaxis="y2",
                line={"color": "#2563eb", "width": 3},
                marker={"size": 7},
                hovertemplate="%{x|%Y-%m-%d}<br>" + recovery_label + ": %{y:.1f}<extra></extra>",
            )
        )

    yaxis = {"title": y_title, "rangemode": "tozero"}
    if zone_mode == "percent":
        yaxis["range"] = [0, 115]
    else:
        yaxis["range"] = [0, marker_y * 1.12]
    fig.update_layout(
        barmode="stack",
        margin={"l": 16, "r": 16, "t": 24, "b": 16},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
        xaxis={"title": "Week starting (Mon); activity markers use local day"},
        yaxis=yaxis,
        yaxis2={
            "title": recovery_label,
            "overlaying": "y",
            "side": "right",
            "showgrid": False,
        },
        hovermode="x unified",
    )
    return fig


def latest_value(series: Sequence[float]) -> float | None:
    return float(series[-1]) if series else None


_HEAT_COLOR = "#ea580c"  # orange -- heat adaptation
_ALTITUDE_COLOR = "#7c3aed"  # violet -- altitude adaptation


def hr_distribution_chart(
    distribution: pd.DataFrame,
    *,
    zone_bounds: Sequence[int] | None = None,
    x_mode: str = "minutes",
) -> go.Figure:
    """Show how much time was spent at each heart rate across the window.

    ``zone_bounds`` is the upper edge of each zone (Garmin's 5-zone model gives
    five values; the last is the Z5 ceiling and is not drawn as a divider).
    When supplied, bars are colored by zone and the internal boundaries are
    drawn; when ``None`` the bars fall back to a single neutral color so the
    chart still renders with no zones configured.
    """
    if distribution.empty:
        return empty_figure("No heart-rate stream in this window yet")

    y_col = "minutes" if x_mode == "minutes" else "pct"
    y_title = "Time at HR (minutes)" if x_mode == "minutes" else "Share of HR time (%)"
    hover_suffix = " min" if x_mode == "minutes" else "%"

    bpm = distribution["bpm"].astype(int)
    values = distribution[y_col].astype(float)

    if zone_bounds:
        edges = list(zone_bounds)
        zone_keys = list(_ZONE_COLORS)

        def zone_for(value: int) -> str:
            for idx, upper in enumerate(edges):
                if value <= upper:
                    return zone_keys[idx]
            return zone_keys[-1]

        colors = [_ZONE_COLORS[zone_for(v)] for v in bpm]
        zone_labels = [zone_for(v).upper() for v in bpm]
    else:
        colors = ["#64748b"] * len(bpm)
        zone_labels = ["--"] * len(bpm)

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=bpm,
            y=values,
            marker={"color": colors},
            customdata=zone_labels,
            name="Time at HR",
            hovertemplate=(
                "%{x} bpm (%{customdata})<br>%{y:.1f}" + hover_suffix + "<extra></extra>"
            ),
            showlegend=False,
        )
    )

    total = float(values.sum())
    if total > 0:
        weighted_mean = float((bpm * values).sum() / total)
        fig.add_vline(
            x=weighted_mean,
            line={"color": "#111827", "width": 2, "dash": "dot"},
            annotation_text=f"mean {weighted_mean:.0f}",
            annotation_position="top right",
        )

    if zone_bounds:
        # Only the dividers *between* zones are meaningful; a 5-value bound
        # list ends with the Z5 ceiling, which would render as a stray "Z6".
        for idx, edge in enumerate(list(zone_bounds)[:4]):
            fig.add_vline(
                x=edge + 0.5,
                line={"color": "#94a3b8", "width": 1},
                annotation_text=f"Z{idx + 2}",
                annotation_position="top left",
                annotation_font={"size": 10, "color": "#64748b"},
            )

    fig.update_layout(
        margin={"l": 16, "r": 16, "t": 28, "b": 16},
        bargap=0.05,
        xaxis={"title": "Heart rate (bpm)"},
        yaxis={"title": y_title, "rangemode": "tozero"},
        hovermode="x",
    )
    return fig


def hr_drift_chart(
    rides: pd.DataFrame,
    *,
    mode: str = "residual",
    baseline_end: date | None = None,
    baseline_rms: float | None = None,
) -> go.Figure:
    """Plot per-ride heart rate over time against a speed/terrain baseline.

    ``mode='residual'`` shows how many beats above or below the modelled
    expectation each ride landed -- the view that isolates drift from simply
    riding harder. ``mode='actual'`` shows raw average HR with the model's
    prediction as a reference line.
    """
    if rides.empty:
        return empty_figure("Not enough rides with HR + distance to model drift")

    # Plotly needs a real datetime axis here: bare ``date`` objects break the
    # annotated vline it draws for the baseline boundary.
    days = pd.to_datetime(rides["day"])
    minutes = rides["minutes"].fillna(0.0).astype(float)
    sizes = [_activity_marker_size(m / 60.0) for m in minutes]
    hover_extra = [
        f"{d:%Y-%m-%d} &middot; {sport}<br>{hr:.0f} bpm actual vs {pred:.0f} expected<br>{m:.0f} min"
        for d, sport, hr, pred, m in zip(
            days,
            rides["sport"].fillna("unknown"),
            rides["avg_hr"],
            rides["predicted_hr"],
            minutes,
            strict=True,
        )
    ]

    fig = go.Figure()

    if mode == "actual":
        fig.add_trace(
            go.Scatter(
                x=days,
                y=rides["predicted_hr"],
                name="Expected for the effort",
                mode="lines",
                line={"color": "#94a3b8", "width": 2, "dash": "dash"},
                customdata=hover_extra,
                hovertemplate="%{customdata}<extra></extra>",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=days,
                y=rides["avg_hr"],
                name="Actual average HR",
                mode="markers",
                marker={
                    "size": sizes,
                    "color": _ATL_COLOR,
                    "line": {"color": "#ffffff", "width": 1},
                },
                customdata=hover_extra,
                hovertemplate="%{customdata}<extra></extra>",
            )
        )
        fig.update_layout(yaxis={"title": "Average HR (bpm)"})
    else:
        if baseline_rms:
            fig.add_hrect(
                y0=-baseline_rms,
                y1=baseline_rms,
                fillcolor="#94a3b8",
                opacity=0.15,
                line_width=0,
                annotation_text=f"baseline noise +/-{baseline_rms:.1f} bpm",
                annotation_position="top left",
                annotation_font={"size": 10, "color": "#64748b"},
            )
        fig.add_hline(y=0, line={"color": "#475569", "width": 1})

        split = None if baseline_end is None else pd.Timestamp(baseline_end)
        colors = [_CTL_COLOR if (split is None or d <= split) else _ATL_COLOR for d in days]
        fig.add_trace(
            go.Scatter(
                x=days,
                y=rides["residual"],
                name="Ride",
                mode="markers",
                marker={
                    "size": sizes,
                    "color": colors,
                    "line": {"color": "#ffffff", "width": 1},
                },
                customdata=hover_extra,
                hovertemplate="%{customdata}<extra></extra>",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=days,
                y=rides["rolling"],
                name="10-day mean",
                mode="lines",
                line={"color": "#111827", "width": 3},
                hovertemplate="%{x|%Y-%m-%d}<br>10-day mean: %{y:+.1f} bpm<extra></extra>",
            )
        )
        fig.update_layout(yaxis={"title": "HR above expected (bpm)"})

    if baseline_end is not None:
        # add_vline(annotation_text=...) crashes on datetime axes in plotly
        # (it averages the raw x values), so draw the shape and label directly.
        split_x = pd.Timestamp(baseline_end)
        fig.add_shape(
            type="line",
            xref="x",
            yref="paper",
            x0=split_x,
            x1=split_x,
            y0=0,
            y1=1,
            line={"color": "#d97706", "width": 1.5, "dash": "dash"},
        )
        fig.add_annotation(
            x=split_x,
            xref="x",
            yref="paper",
            y=1.0,
            yanchor="bottom",
            text="baseline ends",
            showarrow=False,
            font={"size": 10, "color": "#b45309"},
        )

    fig.update_layout(
        margin={"l": 16, "r": 16, "t": 28, "b": 16},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
        xaxis={"title": "Ride date"},
        hovermode="closest",
    )
    return fig


def heat_acclimation_chart(acclimation: pd.DataFrame) -> go.Figure:
    """Plot Garmin's heat-acclimation trend with altitude adaptation alongside.

    Heat acclimation expands plasma volume, so a falling curve usually shows up
    as a higher heart rate for the same effort a week or two later.
    """
    if acclimation.empty or "heat_pct" not in acclimation:
        return empty_figure("No acclimation data in this window yet")

    heat = acclimation.dropna(subset=["heat_pct"])
    if heat.empty:
        return empty_figure("No heat-acclimation data in this window yet")

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=heat["day"],
            y=heat["heat_pct"],
            name="Heat acclimation",
            mode="lines",
            line={"color": _HEAT_COLOR, "width": 3},
            fill="tozeroy",
            fillcolor="rgba(234, 88, 12, 0.16)",
            hovertemplate="%{x|%Y-%m-%d}<br>Heat acclimation: %{y:.0f}%<extra></extra>",
        )
    )

    if "current_altitude_m" in acclimation:
        altitude = acclimation.dropna(subset=["current_altitude_m"])
        if not altitude.empty and float(altitude["current_altitude_m"].max()) > 0:
            fig.add_trace(
                go.Scatter(
                    x=altitude["day"],
                    y=altitude["current_altitude_m"],
                    name="Altitude",
                    mode="lines",
                    yaxis="y2",
                    line={"color": _ALTITUDE_COLOR, "width": 2, "dash": "dot"},
                    hovertemplate="%{x|%Y-%m-%d}<br>Altitude: %{y:,.0f} m<extra></extra>",
                )
            )

    fig.update_layout(
        margin={"l": 16, "r": 16, "t": 28, "b": 16},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
        xaxis={"title": "Day"},
        yaxis={"title": "Heat acclimation (%)", "range": [0, 105]},
        yaxis2={
            "title": "Altitude (m)",
            "overlaying": "y",
            "side": "right",
            "showgrid": False,
            "rangemode": "tozero",
        },
        hovermode="x unified",
    )
    return fig
