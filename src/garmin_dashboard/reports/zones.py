"""Training Zones and Recovery page -- weekly HR-zone mix over recovery signals."""

from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_heat_acclimation,
    load_hr_distribution,
    load_hr_drift,
    load_hr_zone_bounds,
    load_weekly_zone_recovery,
    load_zone_recovery_activity_days,
    local_today,
    selectable_sports,
)
from garmin_dashboard.components.charts import (
    heat_acclimation_chart,
    hr_distribution_chart,
    hr_drift_chart,
    training_zones_recovery_chart,
)
from garmin_dashboard.components.layout import metric_grid, render_chart

RECOVERY_METRICS = {
    "Sleep score": ("avg_sleep_score", "Avg sleep score"),
    "HRV": ("avg_hrv_ms", "Avg HRV (ms)"),
    "Body battery low": ("avg_body_battery_min", "Avg daily body battery low"),
    "Resting HR": ("avg_resting_hr", "Avg resting HR"),
    "Training readiness": ("avg_training_readiness", "Avg training readiness"),
    "TSB": ("tsb", "TSB (form)"),
    "ATL": ("atl", "ATL (fatigue)"),
    "Mean stress": ("avg_stress", "Avg stress"),
}


def render() -> None:
    cfg = get_config()
    mtime = cache_mtime()
    with st.sidebar:
        weeks = st.slider("Weeks", min_value=4, max_value=52, value=12, step=1, key="zone_weeks")
        default_end_day = local_today(cfg)
        end_day = st.date_input("End date", value=default_end_day, format="YYYY-MM-DD")
        if not isinstance(end_day, date):
            st.info("Choose an end date for the zone history.")
            return

        sports = list(selectable_sports(mtime))
        selected_sports = st.multiselect("Sports", options=sports, default=sports)
        zone_mode = st.radio("Zone scale", options=["percent", "minutes"], horizontal=True)
        recovery_name = st.selectbox("Recovery overlay", options=list(RECOVERY_METRICS), index=0)

        with st.expander("Heart rate and acclimation"):
            hr_scale = st.radio("HR scale", options=["minutes", "percent"], horizontal=True)
            drift_mode = st.radio(
                "Drift view",
                options=["residual", "actual"],
                format_func=lambda m: "vs expected" if m == "residual" else "raw average HR",
                horizontal=True,
            )
            acclimation_days = st.slider(
                "Days of acclimation history", min_value=30, max_value=365, value=120, step=15
            )

    if not selected_sports:
        st.info("Select at least one sport to see training zones.")
        return
    sport_filter = tuple(selected_sports)
    df = load_weekly_zone_recovery(
        mtime,
        weeks=weeks,
        sports=sport_filter,
        end_date=end_day,
    )
    if df.empty:
        st.info("No activity zone data in this window. Widen the window or click *Run sync now*.")
        return

    active = df[df["total_zone_minutes"] > 0]
    if active.empty:
        st.info("Activities were found, but no heart-rate zone data is available for this window.")
        return

    activity_days = load_zone_recovery_activity_days(
        mtime, weeks=weeks, sports=sport_filter, end_date=end_day
    )
    latest = active.iloc[-1]
    st.caption(f"Latest active week: {latest['week']} · {weeks} weeks ending {end_day}")
    cols = metric_grid(4)
    cols[0].metric("Z3 share", f"{latest['z3_pct']:.0f}%")
    cols[1].metric("Easy Z1+Z2", f"{latest['low_pct']:.0f}%")
    cols[2].metric("Hard Z4+Z5", f"{latest['high_pct']:.0f}%")
    cols[3].metric("Training load", f"{latest['total_training_load']:.0f}")

    recovery_col, recovery_label = RECOVERY_METRICS[recovery_name]
    st.subheader("Weekly zone mix over recovery")
    render_chart(
        training_zones_recovery_chart(
            df,
            zone_mode=zone_mode,
            recovery_col=recovery_col,
            recovery_label=recovery_label,
            activity_days=activity_days,
        ),
    )
    st.caption(
        "Bars show HR time in Z1-Z5 for activities in each week. The line overlays the "
        "selected recovery signal. Activity markers sit above the bars; shape indicates "
        "sport mix, size indicates duration, and hover shows exact hours."
    )

    _markers(activity_days)
    _weekly_details(df, latest)
    _distribution(mtime, weeks, sport_filter, end_day, hr_scale)
    _drift(mtime, weeks, sport_filter, end_day, drift_mode)
    _acclimation(mtime, acclimation_days, end_day)


def _markers(activity_days: pd.DataFrame) -> None:
    if not activity_days.empty:
        with st.expander("Daily activity marker details", expanded=False):
            marker_display = activity_days[["day", "label", "duration_hours", "sports"]].copy()
            marker_display["duration_hours"] = marker_display["duration_hours"].round(1)
            marker_display = marker_display.rename(
                columns={
                    "day": "Day",
                    "label": "Activities",
                    "duration_hours": "Duration (h)",
                    "sports": "Sports",
                }
            )
            st.dataframe(marker_display, hide_index=True, width="stretch")


def _distribution(
    mtime: int, weeks: int, sport_filter: tuple[str, ...], end_day: date, hr_scale: str
) -> None:
    st.subheader("Heart-rate distribution")
    hr_distribution = load_hr_distribution(
        mtime,
        weeks=weeks,
        sports=sport_filter,
        end_date=end_day,
    )
    zone_info = load_hr_zone_bounds(mtime, on_date=end_day)
    render_chart(
        hr_distribution_chart(
            hr_distribution,
            zone_bounds=zone_info["bounds"],
            x_mode=hr_scale,
        ),
    )

    if hr_distribution.empty:
        st.caption("No per-second heart-rate stream is available for this window.")
    else:
        total_minutes = float(hr_distribution["minutes"].sum())
        weighted_mean = float(
            (hr_distribution["bpm"] * hr_distribution["minutes"]).sum() / max(total_minutes, 1e-9)
        )
        cumulative = hr_distribution["minutes"].cumsum() / max(total_minutes, 1e-9)
        median_bpm = int(hr_distribution.loc[(cumulative >= 0.5).idxmax(), "bpm"])
        peak_bpm = int(hr_distribution.loc[hr_distribution["minutes"].idxmax(), "bpm"])
        hr_cols = metric_grid(4)
        hr_cols[0].metric("Time-weighted mean HR", f"{weighted_mean:.0f} bpm")
        hr_cols[1].metric("Median HR", f"{median_bpm} bpm")
        hr_cols[2].metric("Most common HR", f"{peak_bpm} bpm")
        hr_cols[3].metric("Total HR time", f"{total_minutes / 60:.1f} h")

        if zone_info["bounds"]:
            basis = f"Bars are colored by zone using the {zone_info['source']}."
            if zone_info["lthr"]:
                basis += f" Profile LTHR {zone_info['lthr']} bpm."
            st.caption(
                f"{basis} Read straight from the per-second activity stream, so it is "
                "unaffected by zone changes made after a ride. Garmin does not sync its "
                "configured zone table, so these boundaries are reconstructed -- check them "
                "against Connect if you have customised your zones by hand."
            )
        else:
            st.caption(
                "Zone shading is off because neither a max HR nor a resting HR could be "
                "resolved from the warehouse. Set Max HR and Resting HR in Garmin Connect "
                "(User Settings -> Heart Rate Zones), then sync."
            )


def _drift(
    mtime: int, weeks: int, sport_filter: tuple[str, ...], end_day: date, drift_mode: str
) -> None:
    st.subheader("Heart-rate drift over time")
    drift = load_hr_drift(mtime, weeks=weeks, sports=sport_filter, end_date=end_day)
    render_chart(
        hr_drift_chart(
            drift.rides,
            mode=drift_mode,
            baseline_end=drift.baseline_end,
            baseline_rms=drift.baseline_rms,
        ),
    )

    if drift.rides.empty:
        st.caption(
            "Needs at least 8 rides of 25+ minutes with heart rate and distance in this "
            "window. Widen the window or include more sports."
        )
    else:
        residuals = drift.rides["residual"]
        recent = drift.rides.tail(5)["residual"]
        early_mask = (
            drift.rides["day"] <= drift.baseline_end
            if drift.baseline_end is not None
            else drift.rides.index < len(drift.rides) // 2
        )
        early_mean = float(drift.rides.loc[early_mask, "residual"].mean())
        late_mean = (
            float(drift.rides.loc[~early_mask, "residual"].mean())
            if (~early_mask).any()
            else early_mean
        )

        drift_cols = metric_grid(4)
        drift_cols[0].metric("Latest 5 rides", f"{recent.mean():+.1f} bpm")
        drift_cols[1].metric("Shift vs baseline", f"{late_mean - early_mean:+.1f} bpm")
        drift_cols[2].metric("Baseline noise", f"{drift.baseline_rms:.1f} bpm")
        drift_cols[3].metric("Rides modelled", f"{len(drift.rides)}")

        if drift.used_full_window:
            st.caption(
                f"`avg HR ~ speed + climb/km + duration`, fitted separately per sport across "
                f"{drift.baseline_rides} rides. Some sports had too few rides before "
                f"{drift.baseline_end:%b %d} to form their own baseline, so they were fitted "
                "across the whole window; the dashed line still marks the baseline boundary. "
                "Marker size is ride duration."
            )
        else:
            st.caption(
                f"`avg HR ~ speed + climb/km + duration`, fitted separately per sport on the "
                f"{drift.baseline_rides} rides up to {drift.baseline_end:%b %d}, then applied "
                "to every ride. Marker size is ride duration. Because there is no power meter, "
                "speed and climbing stand in for work done, so treat single rides with wind or "
                "traffic as noisy."
            )

        shift = late_mean - early_mean
        if drift.baseline_rms and shift >= 2 * drift.baseline_rms:
            st.warning(
                f"Heart rate is running {shift:+.1f} bpm above the baseline expectation for "
                f"the same speed and terrain -- more than twice the {drift.baseline_rms:.1f} bpm "
                "ride-to-ride noise. Check heat acclimation, acute load, sleep and hydration "
                "before reading these rides as a fitness change."
            )
        elif residuals.notna().any() and abs(shift) < (drift.baseline_rms or 0):
            st.success("Heart rate is tracking its speed/terrain expectation within normal noise.")


def _acclimation(mtime: int, acclimation_days: int, end_day: date) -> None:
    st.subheader("Heat and altitude acclimation")
    acclimation = load_heat_acclimation(mtime, days=acclimation_days, end_date=end_day)
    render_chart(heat_acclimation_chart(acclimation))

    if acclimation.empty or acclimation["heat_pct"].dropna().empty:
        st.caption("No acclimation data recorded in this window.")
    else:
        heat_series = acclimation.dropna(subset=["heat_pct"])
        latest_heat = float(heat_series["heat_pct"].iloc[-1])
        peak_heat = float(heat_series["heat_pct"].max())
        recent = heat_series.tail(28)["heat_pct"]
        change = float(recent.iloc[-1] - recent.iloc[0]) if len(recent) > 1 else 0.0
        trend = heat_series["heat_trend"].iloc[-1] if "heat_trend" in heat_series else None

        accl_cols = metric_grid(3)
        accl_cols[0].metric(
            "Heat acclimation now", f"{latest_heat:.0f}%", f"{change:+.0f} pts / 4wk"
        )
        accl_cols[1].metric("Window peak", f"{peak_heat:.0f}%")
        accl_cols[2].metric("Garmin trend", str(trend or "--").replace("_", " ").title())

        st.caption(
            "Heat acclimation expands plasma volume, which raises stroke volume and lowers "
            "heart rate at a fixed workload. A falling curve typically shows up as a higher "
            "HR for the same perceived effort one to two weeks later."
        )
        if peak_heat - latest_heat >= 15:
            st.info(
                f"Heat acclimation has fallen {peak_heat - latest_heat:.0f} points from its "
                f"window peak of {peak_heat:.0f}%. Expect submaximal HR to read a few beats "
                "higher than it did at peak adaptation for the same effort."
            )


def _weekly_details(df: pd.DataFrame, latest: pd.Series) -> None:
    flags: list[str] = []
    if latest["z3_pct"] >= 40:
        flags.append(f"Latest week is gray-zone heavy: Z3 is {latest['z3_pct']:.0f}% of zone time.")
    if latest["z3_minutes"] > latest["z1_minutes"] + latest["z2_minutes"]:
        flags.append("Z3 minutes exceed Z1+Z2 minutes, so easy volume is not dominating the week.")
    if latest["tsb"] is not None and latest["tsb"] < -40:
        flags.append(f"TSB is still deeply negative at {latest['tsb']:.1f}.")
    if latest["avg_sleep_score"] is not None and latest["avg_sleep_score"] < 60:
        flags.append(f"Average sleep score is low at {latest['avg_sleep_score']:.0f}.")

    if flags:
        st.warning(" ".join(flags))
    else:
        st.success("Latest week does not trip the default gray-zone or recovery flags.")

    display = df[
        [
            "week",
            "activity_count",
            "total_zone_minutes",
            "z1_pct",
            "z2_pct",
            "z3_pct",
            "z4_pct",
            "z5_pct",
            "total_training_load",
            "avg_sleep_score",
            "avg_hrv_ms",
            "avg_body_battery_min",
            "avg_resting_hr",
            "avg_stress",
            "tsb",
            "zone_source",
        ]
    ].copy()
    display = display.rename(
        columns={
            "week": "Week",
            "activity_count": "Activities",
            "total_zone_minutes": "Zone min",
            "z1_pct": "Z1 %",
            "z2_pct": "Z2 %",
            "z3_pct": "Z3 %",
            "z4_pct": "Z4 %",
            "z5_pct": "Z5 %",
            "total_training_load": "Load",
            "avg_sleep_score": "Sleep",
            "avg_hrv_ms": "HRV",
            "avg_body_battery_min": "Body battery low",
            "avg_resting_hr": "RHR",
            "avg_stress": "Stress",
            "tsb": "TSB",
            "zone_source": "Zone source",
        }
    )
    numeric_cols = [c for c in display.columns if c not in {"Week", "Zone source"}]
    display[numeric_cols] = display[numeric_cols].round(1)
    with st.expander("Weekly details"):
        st.dataframe(display, hide_index=True, width="stretch")
