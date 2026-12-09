"""Training-plan proposal and creation MCP helpers."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import Any

from garmin_analytics.config import Config
from garmin_analytics.garmin_workouts import GarminWorkoutClient
from garmin_analytics.garmin_workouts import push_training_plan_to_garmin as _push_to_garmin
from garmin_analytics.timeutil import local_today
from garmin_analytics.training_plans import create_local_plan_artifact
from garmin_analytics.training_plans import propose_training_plan as _propose_training_plan

from . import activity_tools, fitness_tools, meta_tools

__all__ = [
    "create_training_plan",
    "propose_training_plan",
]


def propose_training_plan(
    conn: sqlite3.Connection,
    *,
    config: Config,
    goal: str,
    sport: str = "auto",
    start_date: str | None = None,
    weeks: int = 8,
    days_per_week: int = 4,
    available_days: list[str] | None = None,
    long_day: str | None = None,
    experience_level: str = "intermediate",
    event_date: str | None = None,
    event_distance_m: float | None = None,
    constraints: str | None = None,
    evidence_days: int = 30,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Return a reviewed-required training-plan proposal."""

    evidence_window = min(max(7, evidence_days), 90)
    proposal_start = start_date or (local_today(config) + timedelta(days=1)).isoformat()
    evidence = _training_plan_evidence(conn, config=config, days=evidence_window, end_date=end_date)
    return _propose_training_plan(
        evidence=evidence,
        goal=goal,
        sport=sport,
        start_date=proposal_start,
        weeks=weeks,
        days_per_week=days_per_week,
        available_days=available_days,
        long_day=long_day,
        experience_level=experience_level,
        event_date=event_date,
        event_distance_m=event_distance_m,
        constraints=constraints,
    )


def create_training_plan(
    plan: dict[str, Any],
    *,
    config: Config,
    create_local: bool = True,
    push_to_garmin: bool = False,
    dry_run: bool | None = None,
    confirm: bool = False,
    allow_partial: bool = False,
    garmin_client: GarminWorkoutClient | None = None,
) -> dict[str, Any]:
    """Create a reviewed plan locally and optionally push workouts to Garmin Connect."""

    effective_dry_run = config.training_plans.default_dry_run if dry_run is None else dry_run
    local_result: dict[str, Any] | None = None
    push_result: dict[str, Any] | None = None
    errors: list[str] = []

    if create_local:
        local_result = create_local_plan_artifact(plan, config=config, dry_run=effective_dry_run)
        errors.extend(local_result.get("errors") or [])
        if local_result.get("status") == "error":
            return {
                "status": "error",
                "local": local_result,
                "garmin": None,
                "errors": errors,
                "warnings": [],
            }

    if push_to_garmin:
        push_result = _push_to_garmin(
            plan,
            config=config,
            dry_run=effective_dry_run,
            confirm=confirm,
            allow_partial=allow_partial,
            client=garmin_client,
        )
        errors.extend(push_result.get("errors") or [])

    status = _combined_status(
        local_result, push_result, create_local, push_to_garmin, effective_dry_run
    )
    warnings = []
    if local_result:
        warnings.extend(local_result.get("warnings") or [])
    if push_result:
        warnings.extend(push_result.get("warnings") or [])
    return {
        "status": status,
        "dry_run": effective_dry_run,
        "local": local_result,
        "garmin": push_result,
        "errors": errors,
        "warnings": warnings,
    }


def _training_plan_evidence(
    conn: sqlite3.Connection,
    *,
    config: Config,
    days: int,
    end_date: str | None,
) -> dict[str, Any]:
    evidence = fitness_tools.training_recommendation_context(
        conn, days=min(days, 30), end_date=end_date
    )
    recent = activity_tools.recent_activities(conn, n=50)
    zones = meta_tools.get_current_zones(conn, config=config)
    evidence["activities"] = recent.get("activities", evidence.get("activities", []))
    evidence["activity_count"] = recent.get("count", evidence.get("activity_count", 0))
    evidence["zones"] = zones
    return evidence


def _combined_status(
    local_result: dict[str, Any] | None,
    push_result: dict[str, Any] | None,
    create_local: bool,
    push_to_garmin: bool,
    dry_run: bool,
) -> str:
    if push_result and push_result.get("status") in {"error", "unsupported"}:
        return str(push_result["status"])
    if push_result and push_result.get("status") == "partial":
        return "partial"
    if dry_run:
        return "dry_run"
    if push_to_garmin and push_result:
        return str(push_result.get("status", "success"))
    if create_local and local_result:
        return str(local_result.get("status", "created"))
    return "no_op"
