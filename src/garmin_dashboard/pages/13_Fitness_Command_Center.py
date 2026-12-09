"""Fitness Command Center -- actionable training and recovery alerts."""

from __future__ import annotations

import math

import pandas as pd
import streamlit as st

from garmin_dashboard._data import (
    cache_mtime,
    get_config,
    load_ctl_atl_tsb,
    load_daily_health_history,
    load_training_risk,
    load_weekly_zone_recovery,
)
from garmin_dashboard.components.charts import (
    ctl_atl_tsb_chart,
    training_risk_chart,
    training_zones_recovery_chart,
)
from garmin_dashboard.components.sync_status import render_sync_banner

st.set_page_config(
    page_title="Fitness Command Center -- Garmin Analytics", page_icon="🚦", layout="wide"
)
st.title("Fitness Command Center")

cfg = get_config()
render_sync_banner(cfg)
mtime = cache_mtime()


def _latest_number(frame: pd.DataFrame, column: str) -> float | None:
    if frame.empty or column not in frame:
        return None
    series = pd.to_numeric(frame[column], errors="coerce").dropna()
    return None if series.empty else float(series.iloc[-1])


def _avg_recent(frame: pd.DataFrame, column: str, days: int = 7) -> float | None:
    if frame.empty or column not in frame:
        return None
    series = pd.to_numeric(frame[column], errors="coerce").dropna().tail(days)
    return None if series.empty else float(series.mean())


def _add_alert(
    alerts: list[dict[str, str]],
    severity: str,
    title: str,
    detail: str,
    action: str,
) -> None:
    alerts.append({"severity": severity, "title": title, "detail": detail, "action": action})


def _build_alerts(
    *,
    ctl: float | None,
    atl: float | None,
    tsb: float | None,
    ramp_pct: float | None,
    monotony: float | None,
    sleep_score: float | None,
    stress: float | None,
    body_battery: float | None,
    resting_hr: float | None,
    z4z5_pct: float | None,
) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []
    if tsb is not None and tsb < -20:
        _add_alert(
            alerts,
            "High",
            "Fatigue risk",
            f"TSB is deeply negative ({tsb:+.1f}).",
            "Favor recovery or easy endurance until form improves.",
        )
    elif tsb is not None and tsb > 25:
        _add_alert(
            alerts,
            "Medium",
            "Very fresh",
            f"TSB is high ({tsb:+.1f}), which may indicate under-loading.",
            "If you feel good, add endurance volume or a focused quality session.",
        )
    if ramp_pct is not None and ramp_pct > 30:
        _add_alert(
            alerts,
            "High",
            "Load ramp is steep",
            f"Weekly training load is up {ramp_pct:.0f}% versus the prior week.",
            "Cap the next hard session or add a low-load day.",
        )
    if monotony is not None and monotony > 2:
        _add_alert(
            alerts,
            "Medium",
            "Training monotony elevated",
            f"Daily load variation is low (monotony {monotony:.1f}).",
            "Mix easy, hard, and rest days more deliberately.",
        )
    if sleep_score is not None and sleep_score < 65:
        _add_alert(
            alerts,
            "Medium",
            "Sleep is limiting recovery",
            f"Recent sleep score average is {sleep_score:.0f}.",
            "Prioritize sleep before adding more intensity.",
        )
    if stress is not None and stress > 55:
        _add_alert(
            alerts,
            "Medium",
            "Stress is elevated",
            f"Recent mean stress is {stress:.0f}.",
            "Keep endurance work conversational and watch recovery markers.",
        )
    if body_battery is not None and body_battery < 35:
        _add_alert(
            alerts,
            "Medium",
            "Low body battery",
            f"Recent wake body battery average is {body_battery:.0f}.",
            "Avoid stacking hard sessions on low-recovery mornings.",
        )
    if resting_hr is not None and resting_hr > 60 and sleep_score is not None and sleep_score < 70:
        _add_alert(
            alerts,
            "Medium",
            "RHR and sleep both look strained",
            f"Recent resting HR is {resting_hr:.0f} bpm with sleep score {sleep_score:.0f}.",
            "Consider an easier day and monitor for illness or accumulated fatigue.",
        )
    if z4z5_pct is not None and z4z5_pct > 25:
        _add_alert(
            alerts,
            "Medium",
            "High intensity share",
            f"Recent Z4/Z5 share is {z4z5_pct:.0f}%.",
            "Add more easy volume if this is not an intentional intensity block.",
        )
    if not alerts and ctl is not None and atl is not None:
        _add_alert(
            alerts,
            "Low",
            "No major red flags",
            f"CTL {ctl:.1f}, ATL {atl:.1f}, and current recovery markers look usable.",
            "Continue the plan and reassess after the next hard session.",
        )
    return alerts


with st.sidebar:
    st.header("Windows")
    fitness_days = st.slider("Fitness trend days", min_value=60, max_value=365, value=180, step=30)
    risk_weeks = st.slider("Risk weeks", min_value=8, max_value=26, value=16, step=1)
    recovery_days = st.slider("Recovery days", min_value=14, max_value=120, value=45, step=7)
    zone_weeks = st.slider("Zone/recovery weeks", min_value=4, max_value=24, value=12, step=1)

fitness = load_ctl_atl_tsb(mtime, days=fitness_days)
risk = load_training_risk(mtime, weeks=risk_weeks)
health = load_daily_health_history(mtime, days=recovery_days)
zones = load_weekly_zone_recovery(mtime, weeks=zone_weeks)

ctl = fitness.ctl[-1] if fitness.ctl else None
atl = fitness.atl[-1] if fitness.atl else None
tsb = fitness.tsb[-1] if fitness.tsb else None
ramp_pct = _latest_number(risk, "ramp_pct")
monotony = _latest_number(risk, "monotony")
sleep_score = _avg_recent(health, "sleep_score")
stress = _avg_recent(health, "avg_stress")
body_battery = _avg_recent(health, "body_battery_wake")
resting_hr = _avg_recent(health, "resting_hr")
z4z5_pct = None
if not zones.empty and {"z4_pct", "z5_pct"}.issubset(zones.columns):
    latest_zone = zones.tail(1)
    z4z5_pct = float(latest_zone["z4_pct"].iloc[0] + latest_zone["z5_pct"].iloc[0])

alerts = _build_alerts(
    ctl=ctl,
    atl=atl,
    tsb=tsb,
    ramp_pct=ramp_pct,
    monotony=monotony,
    sleep_score=sleep_score,
    stress=stress,
    body_battery=body_battery,
    resting_hr=resting_hr,
    z4z5_pct=z4z5_pct,
)

headline = "Data limited"
if tsb is not None:
    if tsb < -20:
        headline = "Recovery focus"
    elif tsb > 25:
        headline = "Fresh / underloaded"
    elif ctl is not None and atl is not None and atl > ctl:
        headline = "Building with fatigue"
    else:
        headline = "Balanced"

st.subheader("Today at a glance")
cols = st.columns(5)
cols[0].metric("Status", headline)
cols[1].metric("CTL", "—" if ctl is None else f"{ctl:.1f}")
cols[2].metric("ATL", "—" if atl is None else f"{atl:.1f}")
cols[3].metric("TSB", "—" if tsb is None else f"{tsb:+.1f}")
cols[4].metric("Ramp", "—" if ramp_pct is None or math.isnan(ramp_pct) else f"{ramp_pct:+.0f}%")

st.subheader("Action alerts")
for alert in alerts:
    icon = {"High": "🔴", "Medium": "🟠", "Low": "🟢"}.get(alert["severity"], "Info")
    with st.container(border=True):
        st.markdown(f"**{icon} {alert['title']}** ({alert['severity']})")
        st.write(alert["detail"])
        st.caption(alert["action"])

st.divider()
left, right = st.columns([1, 1])
with left:
    st.subheader("Fitness and form")
    st.plotly_chart(ctl_atl_tsb_chart(fitness), width="stretch")
with right:
    st.subheader("Ramp, monotony, strain")
    st.plotly_chart(training_risk_chart(risk), width="stretch")

st.subheader("Intensity mix over recovery")
st.plotly_chart(
    training_zones_recovery_chart(
        zones,
        zone_mode="percent",
        recovery_col="sleep_score",
        recovery_label="Sleep score",
    ),
    width="stretch",
)

st.caption(
    "Alerts are heuristic and evidence-based; use them as a prompt to inspect the underlying trend, "
    "not as automatic medical or coaching advice."
)
