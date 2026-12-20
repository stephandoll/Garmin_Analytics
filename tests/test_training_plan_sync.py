"""Tests for Garmin Connect training-plan calendar sync."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import garmin_analytics.training_plan_sync as sync_mod
from garmin_analytics.config import Config, PathsConfig, TrainingPlansConfig
from garmin_analytics.course_surface import SurfaceEstimate
from garmin_analytics.training_plan_sync import (
    ensure_calendar_tables,
    load_cached_plan_calendar,
    load_calendar_events_from_db,
    load_course_details_from_db,
    load_planned_workouts_from_db,
    normalize_calendar_event,
    normalize_course_detail,
    normalize_planned_workout,
    sync_training_plan_calendar,
)


class _FakePlanClient:
    def __init__(self) -> None:
        self.month_calls: list[tuple[int | str, int | str]] = []

    def get_training_plans(self) -> dict[str, Any]:
        return {"trainingPlans": [{"planId": 123, "planName": "Bike Tour Build"}]}

    def get_scheduled_workouts(self, year: int | str, month: int | str) -> dict[str, Any]:
        self.month_calls.append((year, month))
        return {
            "scheduledWorkouts": [
                {
                    "scheduledWorkoutId": "sched-1",
                    "calendarDate": f"{year}-{int(month):02d}-10",
                    "trainingPlanId": 123,
                    "workout": {
                        "workoutId": 456,
                        "workoutName": "Long endurance ride",
                        "sportType": {"sportTypeKey": "cycling"},
                        "durationSeconds": 7200,
                        "distanceMeters": 60000,
                    },
                },
                {
                    "id": 999,
                    "itemType": "event",
                    "date": f"{year}-{int(month):02d}-20",
                    "title": "July Bike Tour Day 1",
                    "activityTypeId": 2,
                    "completionTarget": {"unit": "mile", "unitType": "distance", "value": 62.14},
                    "calendarItemId": "cal-999",
                    "courseId": 12345,
                },
                {
                    "id": "sched-2",
                    "itemType": "workout",
                    "date": f"{year}-{int(month):02d}-12",
                    "title": "Fetched duration ride",
                    "workoutId": 789,
                },
            ]
        }

    def get_all_day_events(self, cdate: str) -> dict[str, Any]:
        return {
            "events": [
                {
                    "eventId": f"event-{cdate}",
                    "calendarDate": cdate,
                    "eventName": "Bike tour day",
                    "eventType": "race",
                    "sportType": {"sportTypeKey": "cycling"},
                    "distanceMeters": 100000,
                    "elevationGainMeters": 1500,
                    "course": {"courseId": 987, "courseName": "Mountain route"},
                }
            ]
        }

    def get_workout_by_id(self, workout_id: int | str) -> dict[str, Any]:
        assert str(workout_id) == "789"
        return {
            "workoutId": 789,
            "workoutName": "Fetched duration ride",
            "sportType": {"sportTypeKey": "cycling"},
            "estimatedDurationInSecs": 5400,
            "estimatedDistanceInMeters": 45000,
        }

    def connectapi(self, path: str) -> dict[str, Any]:
        course_id = path.rsplit("/", 1)[-1]
        if course_id == "12345":
            return {
                "courseId": 12345,
                "courseName": "Updated July route",
                "distanceMeter": 101000,
                "elevationGainMeter": 1550,
                "trackPoints": [
                    {"latitude": 47.1, "longitude": -122.1, "elevation": 10, "distance": 0},
                    {"latitude": 47.2, "longitude": -122.2, "elevation": 50, "distance": 1000},
                ],
            }
        return {
            "courseId": course_id,
            "courseName": "Mountain route",
            "distanceMeter": 100500,
            "elevationGainMeter": 1600,
            "elevationLossMeter": 1400,
            "elevationProfile": [
                {"distance": 0, "elevation": 25},
                {"distance": 1000, "elevation": 125},
            ],
        }


class _MutableEventClient:
    def __init__(
        self,
        *,
        course_id: str,
        distance_m: float,
        elevation_m: float,
        nested_course_summary: bool = False,
    ) -> None:
        self.course_id = course_id
        self.distance_m = distance_m
        self.elevation_m = elevation_m
        self.nested_course_summary = nested_course_summary

    def get_training_plans(self) -> dict[str, Any]:
        return {"trainingPlans": []}

    def get_scheduled_workouts(self, year: int | str, month: int | str) -> dict[str, Any]:
        return {"scheduledWorkouts": []}

    def get_all_day_events(self, cdate: str) -> dict[str, Any]:
        return {
            "events": [
                {
                    "eventId": "event-1",
                    "calendarItemId": "calendar-1",
                    "calendarDate": cdate,
                    "eventName": "Bike tour day",
                    "eventType": "race",
                    "sportType": {"sportTypeKey": "cycling"},
                    "courseId": self.course_id,
                }
            ]
        }

    def connectapi(self, path: str) -> dict[str, Any]:
        course_id = path.rsplit("/", 1)[-1]
        summary = {
            "courseId": course_id,
            "courseName": f"Route {course_id}",
            "distanceMeter": self.distance_m,
            "elevationGainMeter": self.elevation_m,
        }
        payload = {
            "trackPoints": [[-122.1, 47.1, 10], [-122.2, 47.2, 20]],
        }
        if self.nested_course_summary:
            payload["course"] = summary
        else:
            payload.update(summary)
        return payload


def test_normalize_planned_workout_handles_nested_garmin_payload() -> None:
    workout = normalize_planned_workout(
        {
            "scheduledWorkoutId": "sched-1",
            "calendarDate": "2026-04-10",
            "trainingPlanId": 123,
            "workout": {
                "workoutId": 456,
                "workoutName": "Tempo ride",
                "sportType": {"sportTypeKey": "cycling"},
                "durationSeconds": 3600,
            },
        },
        training_plans=[{"planId": 123, "planName": "Tour Plan"}],
    )

    assert workout is not None
    assert workout.date == "2026-04-10"
    assert workout.sport == "cycling"
    assert workout.title == "Tempo ride"
    assert workout.duration_sec == 3600
    assert workout.plan_name == "Tour Plan"


def test_normalize_calendar_event_handles_course_payload() -> None:
    event = normalize_calendar_event(
        {
            "eventId": 1,
            "calendarDate": "2026-07-01",
            "eventName": "Tour day 1",
            "eventType": "race",
            "sportType": {"sportTypeKey": "cycling"},
            "distanceMeters": 120000,
            "course": {"courseId": 987, "courseName": "Gravel route"},
        }
    )

    assert event is not None
    assert event.date == "2026-07-01"
    assert event.title == "Tour day 1"
    assert event.sport == "cycling"
    assert event.distance_m == 120000
    assert event.course_url == "https://connect.garmin.com/modern/course/987"


def test_calendar_event_handles_scheduled_event_payload() -> None:
    event = normalize_calendar_event(
        {
            "id": 999,
            "itemType": "event",
            "date": "2026-07-01",
            "title": "July Bike Tour Day 1",
            "activityTypeId": 2,
            "completionTarget": {"unit": "mile", "unitType": "distance", "value": 62.14},
            "calendarItemId": "cal-999",
            "courseId": 12345,
        }
    )
    workout = normalize_planned_workout(
        {
            "id": 999,
            "itemType": "event",
            "date": "2026-07-01",
            "title": "July Bike Tour Day 1",
            "activityTypeId": 2,
            "completionTarget": {"unit": "mile", "unitType": "distance", "value": 62.14},
            "calendarItemId": "cal-999",
            "courseId": 12345,
        }
    )

    assert workout is None
    assert event is not None
    assert event.sport == "cycling"
    assert round(event.distance_m or 0) == 100005
    assert event.course_url == "https://connect.garmin.com/modern/course/12345"


def test_flat_workout_with_distance_is_not_calendar_event() -> None:
    raw = {
        "workoutId": 789,
        "itemType": "workout",
        "date": "2026-04-12",
        "title": "Endurance ride",
        "durationSeconds": 5400,
        "distanceMeters": 45000,
    }

    event = normalize_calendar_event(raw)
    workout = normalize_planned_workout(raw)

    assert event is None
    assert workout is not None
    assert workout.title == "Endurance ride"
    assert workout.duration_sec == 5400
    assert workout.distance_m == 45000


def test_activity_calendar_item_is_not_event() -> None:
    raw = {
        "id": 23169854180,
        "itemType": "activity",
        "date": "2026-06-07",
        "title": "Seattle Road Cycling",
        "activityTypeId": 10,
        "completionTarget": {"unit": "mile", "unitType": "distance", "value": 50.0},
        "courseId": 12345,
    }

    assert normalize_calendar_event(raw) is None
    assert normalize_planned_workout(raw) is None


def test_normalize_course_detail_extracts_route_and_elevation_profile() -> None:
    course = normalize_course_detail(
        "987",
        {
            "course": {
                "courseId": 987,
                "courseName": "Gravel route",
                "distanceMeter": 1000,
                "elevationGainMeter": 100,
            },
            "trackPoints": [[-122.1, 47.1, 10], [-122.2, 47.2, 40]],
        },
    )

    assert course is not None
    assert course.course_id == "987"
    assert course.course_name == "Gravel route"
    route_points = json.loads(course.route_points_json or "[]")
    elevation_profile = json.loads(course.elevation_profile_json or "[]")
    assert route_points[0] == {"elevation_m": 10.0, "lat": 47.1, "lon": -122.1}
    assert elevation_profile[1]["elevation_m"] == 40.0


def test_sync_training_plan_calendar_writes_cache(tmp_path: Path) -> None:
    cfg = Config(
        paths=PathsConfig(db_path=str(tmp_path / "garmin_data.db")),
        training_plans=TrainingPlansConfig(output_dir=str(tmp_path / "plans")),
    )
    client = _FakePlanClient()

    result = sync_training_plan_calendar(
        config=cfg,
        client=client,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )

    assert result["status"] == "ok"
    assert result["workout_count"] == 2
    assert result["event_count"] == 31
    assert result["course_detail_count"] == 2
    assert result["db_write_status"] == "ok"
    assert client.month_calls == [(2026, 4)]
    cached = load_cached_plan_calendar(config=cfg)
    assert cached["planned_workouts"][0]["title"] == "Long endurance ride"
    db_workouts = load_planned_workouts_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )
    db_events = load_calendar_events_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )
    assert db_workouts[0]["title"] == "Long endurance ride"
    fetched = next(row for row in db_workouts if row["title"] == "Fetched duration ride")
    assert fetched["duration_sec"] == 5400
    assert fetched["distance_m"] == 45000
    assert fetched["planned_load"] == 63
    assert len(db_events) == 31
    assert not any((row.get("title") or "").startswith("July Bike Tour") for row in db_workouts)
    assert any((row.get("title") or "").startswith("July Bike Tour") for row in db_events)
    db_courses = load_course_details_from_db(config=cfg)
    assert set(db_courses) == {"987", "12345"}
    assert json.loads(db_courses["12345"]["route_points_json"])[0]["lat"] == 47.1


def test_sync_updates_event_distance_elevation_when_garmin_route_changes(tmp_path: Path) -> None:
    cfg = Config(
        paths=PathsConfig(db_path=str(tmp_path / "garmin_data.db")),
        training_plans=TrainingPlansConfig(output_dir=str(tmp_path / "plans")),
    )
    first = sync_training_plan_calendar(
        config=cfg,
        client=_MutableEventClient(course_id="old", distance_m=1000, elevation_m=50),
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 1),
    )
    second = sync_training_plan_calendar(
        config=cfg,
        client=_MutableEventClient(course_id="new", distance_m=2000, elevation_m=125),
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 1),
    )

    assert first["status"] == "ok"
    assert second["status"] == "ok"
    events = load_calendar_events_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 1),
    )
    assert len(events) == 1
    assert events[0]["course_id"] == "new"
    assert events[0]["distance_m"] == 2000
    assert events[0]["elevation_gain_m"] == 125
    courses = load_course_details_from_db(config=cfg)
    assert courses["new"]["distance_m"] == 2000
    assert json.loads(courses["new"]["route_points_json"])[1]["elevation_m"] == 20


def test_sync_uses_nested_course_detail_summary_for_event_metrics(tmp_path: Path) -> None:
    cfg = Config(
        paths=PathsConfig(db_path=str(tmp_path / "garmin_data.db")),
        training_plans=TrainingPlansConfig(output_dir=str(tmp_path / "plans")),
    )

    result = sync_training_plan_calendar(
        config=cfg,
        client=_MutableEventClient(
            course_id="nested",
            distance_m=1234,
            elevation_m=56,
            nested_course_summary=True,
        ),
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 1),
    )

    assert result["status"] == "ok"
    events = load_calendar_events_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 1),
    )
    assert events[0]["course_name"] == "Route nested"
    assert events[0]["distance_m"] == 1234
    assert events[0]["elevation_gain_m"] == 56


def test_rate_limit_stops_remaining_calls_and_preserves_cache(tmp_path):
    cfg = Config(repo_root=tmp_path)
    cache = cfg.training_plan_calendar_cache_path
    cache.parent.mkdir()
    cache.write_text('{"status":"previous"}')
    calls = []

    class Limited(_FakePlanClient):
        def get_all_day_events(self, cdate):
            calls.append(cdate)
            raise RuntimeError("HTTP 429")

    result = sync_training_plan_calendar(
        config=cfg, client=Limited(), start_date=date(2026, 4, 5), end_date=date(2026, 4, 30)
    )
    assert calls == ["2026-04-05"]
    assert result["status"] == "error" and "429" in result["errors"][0]
    assert not cfg.db_path.exists()
    assert json.loads(cache.read_text()) == {"status": "previous"}


def test_sync_adds_osm_surface_when_garmin_course_lacks_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Config(
        paths=PathsConfig(db_path=str(tmp_path / "garmin_data.db")),
        training_plans=TrainingPlansConfig(
            output_dir=str(tmp_path / "plans"), course_surface_osm_enabled=True
        ),
    )

    def fake_estimate(*_args: Any, **_kwargs: Any) -> SurfaceEstimate:
        return SurfaceEstimate(
            unpaved_distance_m=250,
            paved_distance_m=750,
            unknown_distance_m=0,
            unpaved_pct=25.0,
            paved_pct=75.0,
            unknown_pct=0.0,
            sample_count=4,
            classified_sample_count=4,
            radius_m=30,
        )

    monkeypatch.setattr(sync_mod, "estimate_course_surface_from_osm", fake_estimate)

    result = sync_training_plan_calendar(
        config=cfg,
        client=_MutableEventClient(course_id="surface", distance_m=1000, elevation_m=50),
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 1),
    )

    assert result["status"] == "ok"
    courses = load_course_details_from_db(config=cfg)
    raw = json.loads(courses["surface"]["raw_json"])
    assert raw["unpavedPercentage"] == 25.0
    assert raw["osmSurfaceEstimate"]["classified_sample_count"] == 4


def test_sync_refresh_rolls_back_when_event_upsert_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Config(
        paths=PathsConfig(db_path=str(tmp_path / "garmin_data.db")),
        training_plans=TrainingPlansConfig(output_dir=str(tmp_path / "plans")),
    )
    ok = sync_training_plan_calendar(
        config=cfg,
        client=_FakePlanClient(),
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )
    assert ok["status"] == "ok"
    before_events = load_calendar_events_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )
    before_workouts = load_planned_workouts_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )

    def fail_upsert(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(sync_mod, "upsert_calendar_events", fail_upsert)
    failed = sync_training_plan_calendar(
        config=cfg,
        client=_FakePlanClient(),
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )

    assert failed["status"] == "partial"
    assert failed["db_write_status"] == "error"
    after_events = load_calendar_events_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )
    after_workouts = load_planned_workouts_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )
    assert after_events == before_events
    assert after_workouts == before_workouts


def test_sync_preserves_events_when_event_sync_disabled(tmp_path: Path) -> None:
    cfg = Config(
        paths=PathsConfig(db_path=str(tmp_path / "garmin_data.db")),
        training_plans=TrainingPlansConfig(
            output_dir=str(tmp_path / "plans"),
            event_sync_enabled=False,
        ),
    )
    with sqlite3.connect(cfg.db_path) as conn:
        ensure_calendar_tables(conn)
        conn.execute(
            "INSERT INTO garmin_calendar_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "event:existing",
                "garmin_connect",
                "2026-04-20",
                "Existing event",
                "event",
                "cycling",
                1000,
                10,
                "course",
                "Course",
                None,
                "existing",
                None,
                "{}",
                "2026-04-01T00:00:00Z",
            ),
        )
        conn.commit()

    result = sync_training_plan_calendar(
        config=cfg,
        client=_FakePlanClient(),
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )

    assert result["status"] == "ok"
    assert result["event_count"] == 0
    events = load_calendar_events_from_db(
        config=cfg,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 4, 30),
    )
    assert [row["title"] for row in events] == ["Existing event"]


def test_sync_training_plan_calendar_respects_disabled_config(tmp_path: Path) -> None:
    cfg = Config(
        training_plans=TrainingPlansConfig(
            output_dir=str(tmp_path / "plans"),
            calendar_sync_enabled=False,
        )
    )

    result = sync_training_plan_calendar(config=cfg, client=_FakePlanClient())

    assert result["status"] == "disabled"
    assert result["planned_workouts"] == []
    assert not cfg.training_plan_calendar_cache_path.exists()
