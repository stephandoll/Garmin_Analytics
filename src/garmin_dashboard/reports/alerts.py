"""Status and alert rules formerly shown on the Fitness Command Center."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Literal

import pandas as pd

from garmin_dashboard.components.navigation import RECOVERY, TRAINING, Destination


@dataclass(frozen=True)
class Alert:
    severity: Literal["High", "Medium", "Low"]
    title: str
    detail: str
    action: str
    destination: Destination
    view: str


def recent_average(values: Iterable[float | None]) -> float | None:
    """Alerts use seven valid observations, not necessarily seven consecutive days."""
    recent = [v for v in values if v is not None][-7:]
    return sum(recent) / len(recent) if recent else None


def latest_risk(risk: pd.DataFrame, column: str) -> tuple[float | None, date | None]:
    valid = risk.dropna(subset=[column])
    if valid.empty:
        return None, None
    row = valid.iloc[-1]
    return float(row[column]), row["week"]


def headline(ctl: float | None, atl: float | None, tsb: float | None) -> str:
    if tsb is None or ctl is None or atl is None:
        return "Data limited"
    if tsb < -20:
        return "Recovery focus"
    if tsb > 25:
        return "Fresh / underloaded"
    return "Building with fatigue" if atl > ctl else "Balanced"


def build_alerts(
    *,
    tsb: float | None,
    ramp_pct: float | None,
    monotony: float | None,
    sleep_score: float | None,
    stress: float | None,
    body_battery: float | None,
    resting_hr: float | None,
    z4z5_pct: float | None,
) -> list[Alert]:
    alerts: list[Alert] = []
    if tsb is not None and tsb < -20:
        alerts.append(
            Alert(
                "High",
                "Fatigue risk",
                f"TSB is deeply negative ({tsb:+.1f}).",
                "Favor recovery or easy endurance until form improves.",
                TRAINING,
                "Load & volume",
            )
        )
    elif tsb is not None and tsb > 25:
        alerts.append(
            Alert(
                "Medium",
                "Very fresh",
                f"TSB is high ({tsb:+.1f}), which may indicate under-loading.",
                "If you feel good, add endurance volume or a focused quality session.",
                TRAINING,
                "Load & volume",
            )
        )
    if ramp_pct is not None and ramp_pct > 30:
        alerts.append(
            Alert(
                "High",
                "Load ramp is steep",
                f"Weekly training load is up {ramp_pct:.0f}% versus the prior week.",
                "Cap the next hard session or add a low-load day.",
                TRAINING,
                "Risk",
            )
        )
    if monotony is not None and monotony > 2:
        alerts.append(
            Alert(
                "Medium",
                "Training monotony elevated",
                f"Daily load variation is low (monotony {monotony:.1f}).",
                "Mix easy, hard, and rest days more deliberately.",
                TRAINING,
                "Risk",
            )
        )
    if sleep_score is not None and sleep_score < 65:
        alerts.append(
            Alert(
                "Medium",
                "Sleep is limiting recovery",
                f"Recent sleep score average is {sleep_score:.0f}.",
                "Prioritize sleep before adding more intensity.",
                RECOVERY,
                "Sleep",
            )
        )
    if stress is not None and stress > 55:
        alerts.append(
            Alert(
                "Medium",
                "Stress is elevated",
                f"Recent mean stress is {stress:.0f}.",
                "Keep endurance work conversational and watch recovery markers.",
                RECOVERY,
                "Trends",
            )
        )
    if body_battery is not None and body_battery < 35:
        alerts.append(
            Alert(
                "Medium",
                "Low body battery",
                f"Recent wake body battery average is {body_battery:.0f}.",
                "Avoid stacking hard sessions on low-recovery mornings.",
                RECOVERY,
                "Trends",
            )
        )
    if resting_hr is not None and resting_hr > 60 and sleep_score is not None and sleep_score < 70:
        alerts.append(
            Alert(
                "Medium",
                "RHR and sleep both look strained",
                f"Recent resting HR is {resting_hr:.0f} bpm with sleep score {sleep_score:.0f}.",
                "Consider an easier day and monitor for illness or accumulated fatigue.",
                RECOVERY,
                "Trends",
            )
        )
    if z4z5_pct is not None and z4z5_pct > 25:
        alerts.append(
            Alert(
                "Medium",
                "High intensity share",
                f"Recent Z4/Z5 share is {z4z5_pct:.0f}%.",
                "Add more easy volume if this is not an intentional intensity block.",
                TRAINING,
                "Zones",
            )
        )
    if (
        not alerts
        and tsb is not None
        and any(value is not None for value in (sleep_score, stress, body_battery, resting_hr))
    ):
        alerts.append(
            Alert(
                "Low",
                "No major red flags",
                "Available load and recovery signals are within the alert thresholds.",
                "Continue the plan and reassess after the next hard session.",
                TRAINING,
                "Load & volume",
            )
        )
    return sorted(alerts, key=lambda alert: alert.severity != "High")
