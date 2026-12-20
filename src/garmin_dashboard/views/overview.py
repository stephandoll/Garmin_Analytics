"""Today's signals and the selected calendar week's review."""

from __future__ import annotations

from collections.abc import Iterable

import streamlit as st

from garmin_analytics.units import format_distance, format_pace
from garmin_dashboard._data import (
    ActivityRow,
    HealthRollup,
    cache_mtime,
    get_config,
    load_ctl_atl_tsb,
    load_last_activity,
    load_recent_health_summary,
    load_training_risk,
    load_weekly_zone_recovery,
    local_today,
)
from garmin_dashboard.components.layout import empty_state, metric_grid
from garmin_dashboard.components.navigation import ACTIVITIES, OVERVIEW, RECOVERY, TRAINING
from garmin_dashboard.reports import weekly
from garmin_dashboard.reports.alerts import (
    Alert,
    build_alerts,
    headline,
    latest_risk,
    recent_average,
)


def _show_alert(alert: Alert) -> None:
    color = {"High": "red", "Medium": "orange", "Low": "green"}[alert.severity]
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.badge(f"{alert.severity} priority", color=color)
        st.markdown(f"**{alert.title}**", width="content")
    st.write(f"{alert.detail} {alert.action}")
    alert.destination.link(
        f"View {alert.destination.title.lower()} · {alert.view.lower()}", alert.view
    )


def _health(week: list[HealthRollup]) -> None:
    def average(values: Iterable[float | None], unit: str = "") -> str:
        avg = recent_average(values)
        return "—" if avg is None else f"{avg:.0f}{unit}"

    st.subheader("Seven-day averages")
    cols = metric_grid(4)
    cols[0].metric("Sleep score", average(r.sleep_score for r in week))
    cols[1].metric("Stress", average(r.avg_stress for r in week))
    cols[2].metric("Wake Body Battery", average(r.body_battery_wake for r in week))
    cols[3].metric("Resting HR", average((r.resting_hr for r in week), " bpm"))
    if not any(
        value is not None
        for r in week
        for value in (r.sleep_score, r.sleep_hours, r.avg_stress, r.body_battery_wake, r.resting_hr)
    ):
        empty_state("No health data in the last seven days", "Sync after wearing your watch.")
        return
    with st.expander("Daily values"):
        st.dataframe(
            [
                {
                    "Day": r.day,
                    "Sleep score": r.sleep_score,
                    "Sleep (h)": r.sleep_hours,
                    "Avg stress": r.avg_stress,
                    "Wake Body Battery": r.body_battery_wake,
                    "Resting HR (bpm)": r.resting_hr,
                }
                for r in week
            ],
            hide_index=True,
            column_config={"Sleep (h)": st.column_config.NumberColumn(format="%.1f")},
        )
        RECOVERY.link("Explore a day", "Daily snapshot")


def _latest_activity(activity: ActivityRow | None) -> None:
    st.subheader("Latest activity")
    if activity is None:
        empty_state("No activities yet", "Sync a recorded activity to see its details.")
        return
    cfg = get_config()
    sport = " / ".join(filter(None, (activity.sport, activity.sub_sport)))
    details = [
        f"**{sport}**",
        str(activity.start_ts.date()),
        format_distance(activity.distance_m, cfg),
    ]
    if activity.duration_s:
        details.append(f"{activity.duration_s / 60:.0f} min")
        if activity.distance_m:
            details.append(format_pace(activity.distance_m / activity.duration_s, cfg))
    if activity.training_load is not None:
        details.append(f"Load {activity.training_load:.0f}")
    st.markdown(" · ".join(details))
    ACTIVITIES.drill_down(
        "Open activity",
        "Browse",
        value=activity.activity_id,
        description="Latest activity from Overview",
        key="open_latest",
    )


def _today() -> None:
    with st.sidebar.expander("Alert windows"):
        fitness_days = st.slider("Fitness trend days", 60, 365, 180, step=30, key="today_load")
        risk_weeks = st.slider("Risk weeks", 8, 26, 16, key="today_risk")
        recovery_days = st.slider("Recovery days", 14, 120, 45, key="today_recovery")
        zone_weeks = st.slider("Zone/recovery weeks", 4, 24, 12, key="today_zones")
        st.caption("Recovery alerts use the last seven available readings in this window.")

    mtime = cache_mtime()
    last = load_last_activity(mtime)
    history = load_recent_health_summary(mtime, days=recovery_days)
    fitness = load_ctl_atl_tsb(mtime, days=fitness_days)
    risk = load_training_risk(mtime, weeks=risk_weeks)
    zones = load_weekly_zone_recovery(mtime, weeks=zone_weeks)
    ctl = atl = tsb = None
    if last is not None and fitness.dates and any(fitness.atl):
        ctl, atl, tsb = fitness.ctl[-1], fitness.atl[-1], fitness.tsb[-1]
    ramp, ramp_week = latest_risk(risk, "ramp_pct")
    monotony, _ = latest_risk(risk, "monotony")
    alerts = build_alerts(
        tsb=tsb,
        ramp_pct=ramp,
        monotony=monotony,
        sleep_score=recent_average(r.sleep_score for r in history),
        stress=recent_average(r.avg_stress for r in history),
        body_battery=recent_average(r.body_battery_wake for r in history),
        resting_hr=recent_average(r.resting_hr for r in history),
        z4z5_pct=None if zones.empty else float(zones.iloc[-1]["high_pct"]),
    )
    with st.container(border=True):
        st.subheader(
            headline(ctl, atl, tsb),
            help="Training status and alerts are heuristic signals, not medical or coaching advice.",
        )
        if alerts:
            _show_alert(alerts[0])
            if len(alerts) > 1:
                with st.expander(f"Other alerts ({len(alerts) - 1})"):
                    for alert in alerts[1:]:
                        _show_alert(alert)
        else:
            st.info("More training or recovery data is needed to assess current signals.")
            TRAINING.link("View load history")
        if ctl is not None and atl is not None and tsb is not None:
            st.caption(
                f"As of {local_today()} · Fitness (CTL) **{ctl:.1f}** · "
                f"Fatigue (ATL) **{atl:.1f}** · Form (TSB) **{tsb:+.1f}**"
            )
        if ramp is not None:
            st.caption(f"Latest comparable week ({ramp_week}) · Ramp **{ramp:+.0f}%**")
    _health(history[-7:])
    _latest_activity(last)


if OVERVIEW.select_view() == "Today":
    _today()
else:
    weekly.render()
