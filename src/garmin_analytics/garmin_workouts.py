"""Optional Garmin Connect workout push adapter for reviewed training plans."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol

from .accounts import selected_account
from .accounts import tokenstore_path as _tokenstore_path
from .config import Config, ConfigError
from .training_plans import _garmin_export_workout, _stable_id, validate_reviewed_plan

__all__ = ["GarminWorkoutClient", "push_training_plan_to_garmin"]


class GarminWorkoutClient(Protocol):
    """Minimal client surface needed to upload and schedule workouts."""

    def upload_workout(self, workout: dict[str, Any]) -> dict[str, Any]:
        """Create a workout in Garmin Connect and return its remote payload."""

    def schedule_workout(self, workout_id: int | str, workout_date: str) -> dict[str, Any]:
        """Schedule an existing Garmin workout on the given local date."""


def push_training_plan_to_garmin(
    plan: dict[str, Any],
    *,
    config: Config,
    dry_run: bool = True,
    confirm: bool = False,
    allow_partial: bool = False,
    client: GarminWorkoutClient | None = None,
) -> dict[str, Any]:
    """Push reviewed plan workouts to Garmin Connect or return planned operations."""

    valid, errors = validate_reviewed_plan(plan)
    if not valid:
        return _error("invalid_plan", errors)

    try:
        account = (
            config.user.user_id
            if client is not None
            else selected_account(config.db_path, config.user.user_id)
        )
        reviewed_account = plan.get("created_for", {}).get("user_id")
        if reviewed_account != account and (reviewed_account is not None or not dry_run):
            raise ConfigError("Configured account differs from the reviewed plan.")
    except ConfigError as exc:
        return _error("ambiguous_account", [str(exc)])
    operations, unsupported = _operations_for_plan(plan)
    if unsupported and not allow_partial:
        return {
            "status": "unsupported",
            "operations": operations,
            "created_workouts": [],
            "unsupported_workouts": unsupported,
            "errors": ["one or more workouts cannot be represented for Garmin Connect"],
            "warnings": [],
        }

    if dry_run:
        return {
            "status": "dry_run",
            "user_id": account,
            "operations": operations,
            "created_workouts": [],
            "unsupported_workouts": unsupported,
            "errors": [],
            "warnings": _warnings_for_push(config, client),
        }

    client, preflight_error = _preflight_live_push(
        config=config, confirm=confirm, client=client, account=account
    )
    if preflight_error is not None:
        return preflight_error

    if client is None:
        raise RuntimeError("Garmin client unavailable after preflight")
    return _execute_push_operations(
        operations,
        unsupported=unsupported,
        allow_partial=allow_partial,
        client=client,
        receipts=config.training_plans_output_dir / "receipts",
        account=account,
    )


def _save_receipt(path: Path, receipt: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(receipt), encoding="utf-8")
    tmp.replace(path)


def _execute_push_operations(
    operations: list[dict[str, Any]],
    *,
    unsupported: list[dict[str, Any]],
    allow_partial: bool,
    client: GarminWorkoutClient,
    receipts: Path,
    account: int | None,
) -> dict[str, Any]:
    created: list[dict[str, Any]] = []
    push_errors: list[str] = []
    receipts.mkdir(parents=True, exist_ok=True)
    for operation in operations:
        if operation.get("unsupported"):
            continue
        try:
            key = _stable_id("push", {"user_id": account, "operation": operation})
            path = receipts / f"{key}.json"
            if path.exists():
                receipt = json.loads(path.read_text(encoding="utf-8"))
                created.append(receipt)
                if receipt["scheduled"]:
                    continue
            else:
                uploaded = client.upload_workout(operation["workout"])
                workout_id = (
                    uploaded.get("workoutId") or uploaded.get("workout_id") or uploaded.get("id")
                )
                if workout_id is None:
                    raise RuntimeError("Garmin upload response did not include workoutId")
                receipt = {
                    "workout_id": operation["workout_id"],
                    "garmin_workout_id": workout_id,
                    "date": operation["date"],
                    "scheduled": False,
                }
                created.append(receipt)
                _save_receipt(path, receipt)
                receipt["upload_response"] = uploaded
            scheduled = client.schedule_workout(receipt["garmin_workout_id"], operation["date"])
            receipt["scheduled"] = True
            _save_receipt(
                path, {key: value for key, value in receipt.items() if key != "upload_response"}
            )
            receipt["schedule_response"] = scheduled
        except Exception as exc:
            push_errors.append(f"{operation['workout_id']}: {type(exc).__name__}: {exc}")
            if not allow_partial:
                break

    status = "success"
    if push_errors or unsupported:
        status = "partial" if created else "error"
    return {
        "status": status,
        "user_id": account,
        "operations": operations,
        "created_workouts": created,
        "unsupported_workouts": unsupported,
        "errors": push_errors,
        "warnings": [],
    }


def _preflight_live_push(
    *,
    config: Config,
    confirm: bool,
    client: GarminWorkoutClient | None,
    account: int | None,
) -> tuple[GarminWorkoutClient | None, dict[str, Any] | None]:
    if not config.training_plans.garmin_push_enabled:
        return client, _error("disabled", ["Garmin push is disabled in [training_plans]."])
    if not confirm:
        return client, _error(
            "confirmation_required", ["confirm=true is required for Garmin writes."]
        )
    try:
        resolved = client or _build_optional_client(account)
    except Exception as exc:
        return client, _error(
            "client_unavailable",
            [f"Garmin workout client could not be initialized: {type(exc).__name__}: {exc}"],
        )
    if resolved is None:
        return client, _error(
            "missing_dependency",
            [
                "No Garmin workout client is available; install the push extra and authenticate first."
            ],
        )
    return resolved, None


def _unsupported_steps(steps: list[dict[str, Any]]) -> Iterator[str]:
    for step in steps:
        if step.get("type") == "repeat":
            yield from _unsupported_steps(step["steps"])
        elif step.get("target") and not re.fullmatch(r"Z[1-5]", str(step["target"])):
            yield f"Cannot represent target {step['target']!r} as a single HR zone"


def _operations_for_plan(plan: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    operations: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    for reviewed in plan["workouts"]:
        workout = _garmin_export_workout(reviewed)
        sport = str(workout.get("sport", "")).lower()
        operation = {
            "type": "create_and_schedule_workout",
            "workout_id": workout.get("workout_id"),
            "date": workout.get("date"),
            "sport": sport,
            "workout": workout,
        }
        issues = list(_unsupported_steps(workout.get("steps") or []))
        if sport not in {"running", "cycling"}:
            issues.append("only running and cycling workouts are currently mapped")
        if issues:
            operation["unsupported"] = True
            unsupported.append(
                {
                    "workout_id": workout.get("workout_id"),
                    "sport": sport,
                    "reason": "; ".join(issues),
                }
            )
        operations.append(operation)
    return operations, unsupported


def _warnings_for_push(config: Config, client: GarminWorkoutClient | None) -> list[str]:
    warnings: list[str] = []
    if not config.training_plans.garmin_push_enabled:
        warnings.append("Garmin push is disabled in [training_plans]; live mode would be refused.")
    if client is None:
        warnings.append(
            "No Garmin client was provided; live mode requires the optional push adapter."
        )
    return warnings


def _build_optional_client(account: int | None) -> GarminWorkoutClient | None:
    store = _tokenstore_path(account)
    if account is None or not (store / "garmin_tokens.json").is_file():
        raise ConfigError("Sign in to the selected Garmin account before pushing workouts.")
    try:
        from garminconnect import Garmin  # type: ignore[import-not-found]
        from garminconnect.workout import (  # type: ignore[import-not-found]
            CyclingWorkout,
            RunningWorkout,
            WorkoutSegment,
            create_cooldown_step,
            create_interval_step,
            create_recovery_step,
            create_repeat_group,
            create_warmup_step,
        )
    except ImportError:
        return None

    class _GarminConnectWorkoutClient:
        def __init__(self) -> None:
            self._client = Garmin()
            self._client.login(str(store))

        def upload_workout(self, workout: dict[str, Any]) -> dict[str, Any]:
            sport = str(workout.get("sport", "")).lower()
            workout_obj = _to_garmin_workout(
                workout,
                sport=sport,
                running_cls=RunningWorkout,
                cycling_cls=CyclingWorkout,
                segment_cls=WorkoutSegment,
                warmup_fn=create_warmup_step,
                interval_fn=create_interval_step,
                recovery_fn=create_recovery_step,
                cooldown_fn=create_cooldown_step,
                repeat_fn=create_repeat_group,
            )
            if sport == "running":
                return self._client.upload_running_workout(workout_obj)
            if sport == "cycling":
                return self._client.upload_cycling_workout(workout_obj)
            raise ValueError(f"unsupported sport for Garmin workout upload: {sport}")

        def schedule_workout(self, workout_id: int | str, workout_date: str) -> dict[str, Any]:
            result = self._client.schedule_workout(workout_id, workout_date)
            return result if isinstance(result, dict) else {"result": result}

    return _GarminConnectWorkoutClient()


def _to_garmin_workout(
    workout: dict[str, Any],
    *,
    sport: str,
    running_cls: Any,
    cycling_cls: Any,
    segment_cls: Any,
    warmup_fn: Any,
    interval_fn: Any,
    recovery_fn: Any,
    cooldown_fn: Any,
    repeat_fn: Any,
) -> Any:
    sport_type_id = 1 if sport == "running" else 2
    sport_type = {"sportTypeId": sport_type_id, "sportTypeKey": sport}
    duration = float(workout.get("duration_sec") or 1800)
    steps = _to_garmin_steps(
        workout,
        warmup_fn=warmup_fn,
        interval_fn=interval_fn,
        recovery_fn=recovery_fn,
        cooldown_fn=cooldown_fn,
        repeat_fn=repeat_fn,
    )
    segment = segment_cls(segmentOrder=1, sportType=sport_type, workoutSteps=steps)
    cls = running_cls if sport == "running" else cycling_cls
    return cls(
        workoutName=str(workout.get("name") or workout.get("title") or "Garmin Analytics Workout"),
        sportType=sport_type,
        estimatedDurationInSecs=int(duration),
        workoutSegments=[segment],
    )


def _to_garmin_steps(
    workout: dict[str, Any],
    *,
    warmup_fn: Any,
    interval_fn: Any,
    recovery_fn: Any,
    cooldown_fn: Any,
    repeat_fn: Any,
) -> list[Any]:
    source_steps = workout.get("steps")
    if not isinstance(source_steps, list) or not source_steps:
        duration = float(workout.get("duration_sec") or 1800)
        warmup = max(300.0, min(600.0, duration * 0.2))
        cooldown = warmup
        main = max(300.0, duration - warmup - cooldown)
        source_steps = [
            {"type": "warmup", "duration_sec": warmup},
            {"type": "interval", "duration_sec": main},
            {"type": "cooldown", "duration_sec": cooldown},
        ]

    ordered_steps: list[Any] = []
    next_order = 1
    for step in source_steps:
        garmin_step, next_order = _to_garmin_step(
            step,
            step_order=next_order,
            warmup_fn=warmup_fn,
            interval_fn=interval_fn,
            recovery_fn=recovery_fn,
            cooldown_fn=cooldown_fn,
            repeat_fn=repeat_fn,
        )
        ordered_steps.append(garmin_step)
    return ordered_steps


def _to_garmin_step(
    step: dict[str, Any],
    *,
    step_order: int,
    warmup_fn: Any,
    interval_fn: Any,
    recovery_fn: Any,
    cooldown_fn: Any,
    repeat_fn: Any,
) -> tuple[Any, int]:
    step_type = str(step.get("type", "interval")).lower()
    if step_type == "repeat":
        nested_steps: list[Any] = []
        nested_order = step_order + 1
        for child in step.get("steps") or []:
            nested, nested_order = _to_garmin_step(
                child,
                step_order=nested_order,
                warmup_fn=warmup_fn,
                interval_fn=interval_fn,
                recovery_fn=recovery_fn,
                cooldown_fn=cooldown_fn,
                repeat_fn=repeat_fn,
            )
            nested_steps.append(nested)
        group = repeat_fn(
            max(1, int(step.get("repetitions") or step.get("iterations") or 1)),
            nested_steps,
            step_order,
        )
        return group, nested_order

    duration = float(step.get("duration_sec") or 300.0)
    builder = {"warmup": warmup_fn, "cooldown": cooldown_fn, "recovery": recovery_fn}.get(
        step_type, interval_fn
    )
    target = step.get("target")
    if not target:
        return builder(duration, step_order=step_order), step_order + 1
    # Garmin's warmup/recovery helpers accept targetType but not zoneNumber.
    target_type = {
        "workoutTargetTypeId": 4,
        "workoutTargetTypeKey": "heart.rate.zone",
        "displayOrder": 1,
    }
    result = builder(duration, step_order=step_order, target_type=target_type)
    zone = int(target[1:])
    if isinstance(result, dict):
        result["zoneNumber"] = zone
    else:
        result.zoneNumber = zone
    return result, step_order + 1


def _error(code: str, errors: list[str]) -> dict[str, Any]:
    return {
        "status": "error",
        "code": code,
        "operations": [],
        "created_workouts": [],
        "unsupported_workouts": [],
        "errors": errors,
        "warnings": [],
    }
