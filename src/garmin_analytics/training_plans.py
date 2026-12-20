"""Training-plan proposal and local creation helpers."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from datetime import date, timedelta
from typing import Any

from .config import Config
from .sport_taxonomy import classify

__all__ = [
    "create_local_plan_artifact",
    "propose_training_plan",
    "validate_reviewed_plan",
]

_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_SUPPORTED_SPORTS = {"cycling", "running"}
_INTENSITY_FACTORS = {
    "recovery": 0.45,
    "easy": 0.60,
    "endurance": 0.72,
    "tempo": 0.88,
    "intervals": 1.05,
    "long": 0.76,
}


def propose_training_plan(
    *,
    evidence: dict[str, Any] | None,
    goal: str,
    sport: str = "auto",
    start_date: date | str,
    weeks: int = 8,
    days_per_week: int = 4,
    available_days: list[str] | None = None,
    long_day: str | None = None,
    experience_level: str = "intermediate",
    event_date: date | str | None = None,
    event_distance_m: float | None = None,
    constraints: str | None = None,
) -> dict[str, Any]:
    """Return a reviewed-required training-plan proposal."""

    start = _coerce_date(start_date, "start_date")
    event = _coerce_date(event_date, "event_date") if event_date else None
    weeks = _bounded_int(weeks, low=1, high=52, name="weeks")
    days_per_week = _bounded_int(days_per_week, low=1, high=7, name="days_per_week")
    end = start + timedelta(days=weeks * 7 - 1)
    if event is not None and not end - timedelta(days=6) <= event <= end + timedelta(days=1):
        raise ValueError("event_date must fall in the final week or the day after it; adjust weeks")
    evidence = evidence or {}
    normalized_goal = goal.strip() or "general fitness"
    resolved_sport = _resolve_sport(sport, evidence)
    warnings = _evidence_warnings(evidence, resolved_sport, constraints)
    days = _resolve_training_days(days_per_week, available_days, long_day)
    long_weekday = _resolve_long_weekday(long_day, days)
    base_minutes = _base_duration_minutes(evidence, resolved_sport, experience_level)

    week_payloads: list[dict[str, Any]] = []
    workouts: list[dict[str, Any]] = []
    for week_index in range(weeks):
        week_start = start + timedelta(days=week_index * 7)
        phase = _phase_for_week(week_index, weeks, event)
        week_multiplier = _week_load_multiplier(week_index, weeks, event is not None)
        week_workouts = _build_week_workouts(
            sport=resolved_sport,
            goal=normalized_goal,
            week_start=week_start,
            week_index=week_index,
            training_days=days,
            long_weekday=long_weekday,
            base_minutes=base_minutes,
            multiplier=week_multiplier,
            phase=phase,
        )
        if event is not None:
            week_workouts = [w for w in week_workouts if date.fromisoformat(w["date"]) < event]
        workouts.extend(week_workouts)
        week_payloads.append(
            {
                "week": week_index + 1,
                "start_date": week_start.isoformat(),
                "theme": phase,
                "target_load": round(sum(w["estimated_load"] for w in week_workouts), 1),
                "workouts": [w["workout_id"] for w in week_workouts],
            }
        )

    if not workouts:
        raise ValueError("No available training days before event_date")
    payload: dict[str, Any] = {
        "schema_version": 1,
        "proposal_id": "",
        "review_required": True,
        "created_for": {
            "user_id": evidence.get("user_id"),
            "goal": normalized_goal,
            "sport": resolved_sport,
            "requested_sport": sport,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "weeks": weeks,
            "days_per_week": days_per_week,
            "available_days": [_DAY_NAMES[d] for d in days],
            "long_day": _DAY_NAMES[long_weekday],
            "experience_level": experience_level,
            "event_date": event.isoformat() if event else None,
            "event_distance_m": event_distance_m,
            "constraints": constraints,
        },
        "assumptions": _assumptions(evidence, resolved_sport, event),
        "evidence": _summarize_evidence(evidence),
        "warnings": warnings,
        "weeks": week_payloads,
        "workouts": workouts,
        "units": {
            "duration": "seconds",
            "distance": "meters",
            "heart_rate": "bpm",
            "power": "watts",
            "training_load": "arbitrary_load_units",
        },
        "garmin_export": {
            "mode": "scheduled_workouts",
            "supported_sports": sorted(_SUPPORTED_SPORTS),
            "workouts": [_garmin_export_workout(w) for w in workouts],
        },
    }
    payload["proposal_id"] = _stable_id("proposal", payload)
    return payload


def _step_seconds(steps: list[dict[str, Any]]) -> float:
    total = 0.0
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("invalid workout step")
        if step.get("type") == "repeat":
            repeats = step.get("repetitions", step.get("iterations"))
            if not isinstance(repeats, int) or repeats < 1 or not step.get("steps"):
                raise ValueError("invalid repeat group")
            total += repeats * _step_seconds(step["steps"])
        else:
            seconds = float(step["duration_sec"])
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("invalid step duration")
            total += seconds
    return total


def _validate_workout(workout: dict[str, Any], idx: int) -> list[str]:
    required = ("workout_id", "date", "sport", "title", "duration_sec")
    errors = [f"workouts[{idx}].{key} is required" for key in required if not workout.get(key)]
    if errors:
        return errors
    try:
        date.fromisoformat(str(workout["date"]))
        duration = float(workout["duration_sec"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("invalid duration")
        if workout.get("steps") and _step_seconds(workout["steps"]) != duration:
            raise ValueError("steps do not add up to duration_sec")
    except (KeyError, ValueError, TypeError) as exc:
        errors.append(f"workouts[{idx}]: {exc}")
    return errors


def validate_reviewed_plan(plan: dict[str, Any]) -> tuple[bool, list[str]]:
    """Validate that ``plan`` is a complete reviewed proposal payload."""

    errors: list[str] = []
    if not isinstance(plan, dict):
        return False, ["plan must be an object"]
    if plan.get("schema_version") != 1:
        errors.append("plan.schema_version must be 1")
    if not plan.get("proposal_id") and not plan.get("plan_id"):
        errors.append("plan must include proposal_id or plan_id")
    if not isinstance(plan.get("created_for", {}), dict):
        errors.append("plan.created_for must be an object")
    workouts = plan.get("workouts")
    if not isinstance(workouts, list) or not workouts:
        errors.append("plan.workouts must be a non-empty list")
    else:
        for idx, workout in enumerate(workouts):
            if not isinstance(workout, dict):
                errors.append(f"workouts[{idx}] must be an object")
                continue
            errors.extend(_validate_workout(workout, idx))
        if not errors:
            ids = {str(w["workout_id"]) for w in workouts}
            if len(ids) != len(workouts):
                errors.append("Workout IDs must be unique")
            export = plan.get("garmin_export")
            if export is not None and (
                not isinstance(export, dict)
                or export.get("workouts") != [_garmin_export_workout(w) for w in workouts]
            ):
                errors.append(
                    "garmin_export differs from reviewed workouts; remove it or regenerate it"
                )
    return not errors, errors


def create_local_plan_artifact(
    plan: dict[str, Any],
    *,
    config: Config,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Create a local JSON artifact for a reviewed plan unless ``dry_run`` is true."""

    valid, errors = validate_reviewed_plan(plan)
    if not valid:
        return {"status": "error", "errors": errors}

    plan_id = str(plan.get("plan_id") or _stable_id("plan", plan))
    filename = f"{_safe_filename(plan_id)}.json"
    target = config.training_plans_output_dir / filename
    operation = {"type": "write_json", "path": str(target), "plan_id": plan_id}
    if dry_run:
        return {
            "status": "dry_run",
            "local_artifact": None,
            "operations": [operation],
            "errors": [],
        }

    target.parent.mkdir(parents=True, exist_ok=True)
    final_plan = dict(plan)
    final_plan["plan_id"] = plan_id
    final_plan["review_required"] = False
    target.write_text(json.dumps(final_plan, indent=2, sort_keys=True), encoding="utf-8")
    return {
        "status": "created",
        "local_artifact": str(target),
        "operations": [operation],
        "errors": [],
    }


def _build_week_workouts(
    *,
    sport: str,
    goal: str,
    week_start: date,
    week_index: int,
    training_days: list[int],
    long_weekday: int,
    base_minutes: int,
    multiplier: float,
    phase: str,
) -> list[dict[str, Any]]:
    workouts: list[dict[str, Any]] = []
    for day_idx, weekday in enumerate(training_days):
        workout_date = week_start + timedelta(days=(weekday - week_start.weekday()) % 7)
        kind = _workout_kind(day_idx, weekday, long_weekday, goal, phase)
        duration_min = _duration_for(kind, base_minutes, multiplier, phase)
        intensity = _intensity_for(kind)
        workout_id = f"w{week_index + 1:02d}-{day_idx + 1:02d}"
        workout = {
            "workout_id": workout_id,
            "date": workout_date.isoformat(),
            "weekday": _DAY_NAMES[weekday],
            "sport": sport,
            "type": kind,
            "title": _workout_title(sport, kind),
            "duration_sec": int(duration_min * 60),
            "intensity": intensity,
            "estimated_load": round(duration_min * _INTENSITY_FACTORS[kind], 1),
            "notes": _workout_notes(kind, phase),
            "steps": _steps_for_workout(kind, duration_min),
        }
        workouts.append(workout)
    return sorted(workouts, key=lambda w: w["date"])


def _workout_kind(day_idx: int, weekday: int, long_weekday: int, goal: str, phase: str) -> str:
    if phase == "recovery":
        return "recovery" if day_idx == 0 else "easy"
    if phase == "taper":
        return "tempo" if day_idx == 1 and len(goal) > 0 else "easy"
    if weekday == long_weekday:
        return "long"
    if day_idx == 1 and _goal_implies_quality(goal):
        return "intervals"
    if day_idx == 1:
        return "tempo"
    return "easy" if day_idx % 2 == 0 else "endurance"


def _goal_implies_quality(goal: str) -> bool:
    lowered = goal.lower()
    return any(
        token in lowered for token in ("race", "pr", "speed", "threshold", "fast", "5k", "10k")
    )


def _duration_for(kind: str, base_minutes: int, multiplier: float, phase: str) -> int:
    factors = {
        "recovery": 0.65,
        "easy": 1.0,
        "endurance": 1.15,
        "tempo": 1.05,
        "intervals": 1.0,
        "long": 1.75,
    }
    taper_factor = 0.75 if phase == "taper" else 1.0
    return max(20, round(base_minutes * factors[kind] * multiplier * taper_factor))


def _intensity_for(kind: str) -> dict[str, Any]:
    if kind in {"recovery", "easy", "long", "endurance"}:
        return {"target": "easy aerobic", "hr_zone": "Z1-Z2", "power_zone": "Z1-Z2"}
    if kind == "tempo":
        return {"target": "steady tempo", "hr_zone": "Z3", "power_zone": "Z3"}
    return {"target": "controlled intervals", "hr_zone": "Z4-Z5", "power_zone": "Z4-Z5"}


def _steps_for_workout(kind: str, duration_min: int) -> list[dict[str, Any]]:
    warmup = min(10, max(5, duration_min // 5))
    cooldown = warmup
    main = max(5, duration_min - warmup - cooldown)
    if kind == "intervals":
        interval = max(1, min(5, main // 6))
        recovery = interval
        repeats = max(3, min(6, main // (interval + recovery)))
        cooldown += main - repeats * (interval + recovery)
        return [
            _step("warmup", warmup, "Z1"),
            {
                "type": "repeat",
                "repetitions": repeats,
                "steps": [
                    _step("interval", interval, "Z4"),
                    _step("recovery", recovery, "Z1"),
                ],
            },
            _step("cooldown", cooldown, "Z1"),
        ]
    if kind == "tempo":
        return [
            _step("warmup", warmup, "Z1"),
            _step("tempo", main, "Z3"),
            _step("cooldown", cooldown, "Z1"),
        ]
    return [
        _step("warmup", warmup, "Z1"),
        _step(kind, main, "Z1" if kind == "recovery" else "Z2"),
        _step("cooldown", cooldown, "Z1"),
    ]


def _step(step_type: str, minutes: int, target: str) -> dict[str, Any]:
    return {"type": step_type, "duration_sec": int(minutes * 60), "target": target}


def _workout_title(sport: str, kind: str) -> str:
    label = {
        "recovery": "Recovery",
        "easy": "Easy",
        "endurance": "Endurance",
        "tempo": "Tempo",
        "intervals": "Intervals",
        "long": "Long",
    }[kind]
    return f"{label} {sport.title()}"


def _workout_notes(kind: str, phase: str) -> str:
    if phase == "recovery":
        return "Keep this deliberately easy; skip intensity if fatigue is high."
    if phase == "taper":
        return "Reduce volume while keeping light rhythm; finish feeling fresh."
    if kind == "intervals":
        return "Keep reps controlled; stop early if form or recovery degrades."
    if kind == "long":
        return "Stay aerobic and prioritize fueling, hydration, and consistency."
    return "Stay conversational and keep the effort sustainable."


def _garmin_export_workout(workout: dict[str, Any]) -> dict[str, Any]:
    return {
        "workout_id": workout["workout_id"],
        "date": workout["date"],
        "sport": workout["sport"],
        "name": workout["title"],
        "duration_sec": workout["duration_sec"],
        "steps": workout.get("steps", []),
    }


def _resolve_sport(requested: str, evidence: dict[str, Any]) -> str:
    lowered = (requested or "auto").strip().lower()
    if lowered in _SUPPORTED_SPORTS:
        return lowered
    activities = evidence.get("activities")
    if isinstance(activities, list):
        counts = Counter(
            base
            for a in activities
            if isinstance(a, dict)
            and (base := classify(a.get("sport"), a.get("sub_sport")).base_sport)
            in _SUPPORTED_SPORTS
        )
        if counts:
            return counts.most_common(1)[0][0]
    return "cycling"


def _resolve_training_days(
    days_per_week: int, available_days: list[str] | None, long_day: str | None
) -> list[int]:
    if available_days is not None:
        parsed = sorted({_parse_weekday(d) for d in available_days})
        if len(parsed) < days_per_week:
            raise ValueError("Not enough distinct available_days for days_per_week")
        if long_day and _parse_weekday(long_day) not in parsed:
            raise ValueError("long_day must be one of available_days")
    else:
        parsed = [1, 3, 5, 6] if days_per_week >= 4 else [1, 3, 6]
    if long_day:
        parsed.append(_parse_weekday(long_day))
    unique = sorted(set(parsed))
    if len(unique) < days_per_week:
        for candidate in (0, 1, 2, 3, 4, 5, 6):
            if candidate not in unique:
                unique.append(candidate)
            if len(unique) >= days_per_week:
                break
    selected = sorted(unique[:days_per_week])
    if long_day:
        long_weekday = _parse_weekday(long_day)
        if long_weekday not in selected:
            selected = sorted([*selected[: max(0, days_per_week - 1)], long_weekday])
    return selected


def _resolve_long_weekday(long_day: str | None, training_days: list[int]) -> int:
    if long_day:
        parsed = _parse_weekday(long_day)
        if parsed in training_days:
            return parsed
    return 5 if 5 in training_days else training_days[-1]


def _parse_weekday(value: str) -> int:
    key = value.strip().lower()
    if key not in _WEEKDAYS:
        raise ValueError(f"unknown weekday: {value!r}")
    return _WEEKDAYS[key]


def _base_duration_minutes(evidence: dict[str, Any], sport: str, experience_level: str) -> int:
    activities = evidence.get("activities")
    durations: list[float] = []
    if isinstance(activities, list):
        for activity in activities:
            if not isinstance(activity, dict):
                continue
            if classify(activity.get("sport"), activity.get("sub_sport")).base_sport != sport:
                continue
            duration = (
                activity.get("duration")
                or activity.get("duration_sec")
                or activity.get("duration_s")
            )
            try:
                if duration:
                    durations.append(float(duration) / 60.0)
            except (TypeError, ValueError):
                continue
    if durations:
        avg = sum(durations[:8]) / min(len(durations), 8)
        return int(max(25, min(90, avg * 0.75)))
    defaults = {"beginner": 30, "intermediate": 45, "advanced": 60}
    return defaults.get(experience_level.lower(), 45)


def _phase_for_week(week_index: int, weeks: int, event: date | None) -> str:
    if event is not None and week_index >= max(0, weeks - 2):
        return "taper"
    if (week_index + 1) % 4 == 0:
        return "recovery"
    if week_index < max(1, weeks // 3):
        return "base"
    return "build"


def _week_load_multiplier(week_index: int, weeks: int, has_event: bool) -> float:
    if has_event and week_index >= max(0, weeks - 2):
        return 0.65 if week_index == weeks - 1 else 0.8
    block_week = week_index % 4
    if block_week == 3:
        return 0.7
    return 1.0 + (block_week * 0.08) + min(0.25, week_index * 0.015)


def _evidence_warnings(
    evidence: dict[str, Any], sport: str, constraints: str | None
) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    if not evidence.get("activities"):
        warnings.append(
            {
                "code": "limited_activity_history",
                "message": "No recent activities were available; plan uses conservative defaults.",
            }
        )
    zones = evidence.get("zones")
    if not isinstance(zones, dict) or not (zones.get("hr_zones") or zones.get("power_zones")):
        warnings.append(
            {
                "code": "missing_zones",
                "message": "No HR or power zones were available; intensity targets use zone labels only.",
            }
        )
    status = evidence.get("training_status")
    if isinstance(status, dict) and str(status.get("status", "")).lower() in {
        "overreaching",
        "strained",
        "recovery",
    }:
        warnings.append(
            {
                "code": "training_status_caution",
                "message": f"Current training status is {status.get('status')}; consider reducing intensity.",
            }
        )
    if constraints and any(
        word in constraints.lower() for word in ("injury", "ill", "sick", "pain")
    ):
        warnings.append(
            {
                "code": "health_constraint",
                "message": "Constraints mention injury, illness, or pain; review with a qualified professional.",
            }
        )
    if sport not in _SUPPORTED_SPORTS:
        warnings.append(
            {"code": "unsupported_sport", "message": f"Sport {sport!r} uses generic workouts."}
        )
    return warnings


def _assumptions(evidence: dict[str, Any], sport: str, event: date | None) -> list[str]:
    assumptions = [
        f"Plan is optimized for {sport} using recent local Garmin history.",
        "Easy days should remain easy; reduce or skip workouts when recovery is poor.",
    ]
    if event:
        assumptions.append("Final weeks taper volume toward the target event date.")
    if not evidence.get("activities"):
        assumptions.append(
            "Recent activity history was unavailable, so default durations are conservative."
        )
    return assumptions


def _summarize_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    activities = evidence.get("activities")
    if not isinstance(activities, list):
        activities = []
    return {
        "window_days": evidence.get("window_days"),
        "activity_count": len(activities),
        "training_load_latest": evidence.get("training_load_latest"),
        "training_status": evidence.get("training_status"),
        "zones": evidence.get("zones"),
        "recovery": evidence.get("recovery"),
    }


def _coerce_date(value: date | str, name: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"{name} must be YYYY-MM-DD") from exc


def _bounded_int(value: int, *, low: int, high: int, name: str) -> int:
    if value < low or value > high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return int(value)


def _stable_id(prefix: str, payload: dict[str, Any]) -> str:
    payload_copy = dict(payload)
    payload_copy.pop("proposal_id", None)
    payload_copy.pop("plan_id", None)
    blob = json.dumps(payload_copy, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}-{digest}"


def _safe_filename(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in value).strip("-")
