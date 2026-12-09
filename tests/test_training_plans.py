"""Tests for training-plan proposal and creation helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from garmin_analytics.config import Config, TrainingPlansConfig
from garmin_analytics.garmin_workouts import (
    _to_garmin_workout,
    _tokenstore_path,
    push_training_plan_to_garmin,
)
from garmin_analytics.training_plans import (
    create_local_plan_artifact,
    propose_training_plan,
)


def _plan() -> dict[str, Any]:
    evidence = {
        "window_days": 14,
        "activities": [
            {"sport": "running", "duration": 2400},
            {"sport": "running", "duration": 3000},
        ],
        "training_load_latest": {"ctl": 35, "atl": 40, "tsb": -5},
        "training_status": {"status": "maintaining"},
        "zones": {"hr_zones": [{"zone": 1}], "power_zones": None},
    }
    return propose_training_plan(
        evidence=evidence,
        goal="5K PR",
        sport="running",
        start_date="2024-07-01",
        weeks=4,
        days_per_week=3,
        available_days=["Tuesday", "Thursday", "Saturday"],
        long_day="Saturday",
    )


def test_propose_training_plan_is_review_required_and_deterministic() -> None:
    first = _plan()
    second = _plan()
    assert first == second
    assert first["review_required"] is True
    assert first["proposal_id"].startswith("proposal-")
    assert len(first["weeks"]) == 4
    assert len(first["workouts"]) == 12
    assert {w["weekday"] for w in first["workouts"]} == {"Tuesday", "Thursday", "Saturday"}
    long_workouts = [w for w in first["workouts"] if w["type"] == "long"]
    assert long_workouts
    assert all(w["weekday"] == "Saturday" for w in long_workouts)


def test_propose_training_plan_warns_on_missing_evidence() -> None:
    plan = propose_training_plan(
        evidence={},
        goal="build endurance",
        sport="cycling",
        start_date="2024-07-01",
        weeks=1,
        days_per_week=2,
    )
    codes = {w["code"] for w in plan["warnings"]}
    assert {"limited_activity_history", "missing_zones"}.issubset(codes)


def test_propose_training_plan_keeps_preferred_long_day_when_many_days_available() -> None:
    plan = propose_training_plan(
        evidence={},
        goal="build endurance",
        sport="cycling",
        start_date="2024-07-01",
        weeks=1,
        days_per_week=3,
        available_days=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"],
        long_day="Saturday",
    )
    assert "Saturday" in plan["created_for"]["available_days"]
    assert any(w["type"] == "long" and w["weekday"] == "Saturday" for w in plan["workouts"])


def test_create_local_plan_artifact_dry_run_does_not_write(tmp_path: Path) -> None:
    cfg = Config(training_plans=TrainingPlansConfig(output_dir=str(tmp_path / "plans")))
    result = create_local_plan_artifact(_plan(), config=cfg, dry_run=True)
    assert result["status"] == "dry_run"
    assert result["local_artifact"] is None
    assert not (tmp_path / "plans").exists()


def test_create_local_plan_artifact_writes_reviewed_plan(tmp_path: Path) -> None:
    cfg = Config(training_plans=TrainingPlansConfig(output_dir=str(tmp_path / "plans")))
    result = create_local_plan_artifact(_plan(), config=cfg, dry_run=False)
    assert result["status"] == "created"
    path = Path(result["local_artifact"])
    assert path.is_file()
    assert path.read_text(encoding="utf-8").startswith("{")


def test_push_training_plan_dry_run_is_safe_when_disabled() -> None:
    cfg = Config(training_plans=TrainingPlansConfig(garmin_push_enabled=False))
    result = push_training_plan_to_garmin(_plan(), config=cfg, dry_run=True)
    assert result["status"] == "dry_run"
    assert result["created_workouts"] == []
    assert result["operations"]
    assert any("disabled" in warning for warning in result["warnings"])


def test_push_training_plan_live_requires_config_opt_in() -> None:
    cfg = Config(training_plans=TrainingPlansConfig(garmin_push_enabled=False))
    result = push_training_plan_to_garmin(_plan(), config=cfg, dry_run=False, confirm=True)
    assert result["status"] == "error"
    assert result["code"] == "disabled"


class _FakeGarminClient:
    def __init__(self) -> None:
        self.uploaded: list[dict[str, Any]] = []
        self.scheduled: list[tuple[int, str]] = []

    def upload_workout(self, workout: dict[str, Any]) -> dict[str, Any]:
        self.uploaded.append(workout)
        return {"workoutId": len(self.uploaded)}

    def schedule_workout(self, workout_id: int | str, workout_date: str) -> dict[str, Any]:
        self.scheduled.append((int(workout_id), workout_date))
        return {"scheduledWorkoutId": f"s{workout_id}"}


def test_push_training_plan_live_uses_injected_client_when_confirmed() -> None:
    cfg = Config(training_plans=TrainingPlansConfig(garmin_push_enabled=True))
    client = _FakeGarminClient()
    result = push_training_plan_to_garmin(
        _plan(),
        config=cfg,
        dry_run=False,
        confirm=True,
        client=client,
    )
    assert result["status"] == "success"
    assert len(result["created_workouts"]) == len(client.uploaded) == len(client.scheduled)


class _FakeWorkout:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


class _FakeSegment:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


def _fake_step(step_type: str):
    def _inner(duration_seconds: float, step_order: int, target_type: dict | None = None):
        return {
            "type": step_type,
            "duration_seconds": duration_seconds,
            "step_order": step_order,
            "target_type": target_type,
        }

    return _inner


def _fake_repeat(iterations: int, workout_steps: list, step_order: int):
    return {
        "type": "repeat",
        "iterations": iterations,
        "workout_steps": workout_steps,
        "step_order": step_order,
    }


def test_garmin_workout_conversion_passes_required_step_order() -> None:
    interval_workout = next(
        w for w in _plan()["garmin_export"]["workouts"] if w["workout_id"] == "w01-02"
    )
    workout_obj = _to_garmin_workout(
        interval_workout,
        sport="running",
        running_cls=_FakeWorkout,
        cycling_cls=_FakeWorkout,
        segment_cls=_FakeSegment,
        warmup_fn=_fake_step("warmup"),
        interval_fn=_fake_step("interval"),
        recovery_fn=_fake_step("recovery"),
        cooldown_fn=_fake_step("cooldown"),
        repeat_fn=_fake_repeat,
    )
    segment = workout_obj.kwargs["workoutSegments"][0]
    steps = segment.kwargs["workoutSteps"]
    assert steps[0]["step_order"] == 1
    assert steps[1]["step_order"] == 2
    assert [child["step_order"] for child in steps[1]["workout_steps"]] == [3, 4]
    assert steps[2]["step_order"] == 5
    assert workout_obj.kwargs["sportType"]["sportTypeKey"] == "running"


def test_tokenstore_path_prefers_user_subdirectory(tmp_path: Path, monkeypatch) -> None:
    token_dir = tmp_path / ".garminconnect" / "2877636"
    token_dir.mkdir(parents=True)
    (token_dir / "garmin_tokens.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert _tokenstore_path() == token_dir
