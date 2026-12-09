"""Tests for OSM-derived course surface estimation."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from garmin_analytics.config import Config, PathsConfig, TrainingPlansConfig
from garmin_analytics.course_surface import (
    SurfaceEstimate,
    backfill_course_surfaces,
    estimate_course_surface_from_osm,
    merge_surface_estimate,
)
from garmin_analytics.training_plan_sync import ensure_calendar_tables


def _route_payload() -> dict[str, Any]:
    return {
        "courseId": 1,
        "courseName": "Mixed surface course",
        "geoPoints": [
            {"latitude": 47.0, "longitude": -122.000, "distance": 0},
            {"latitude": 47.0, "longitude": -121.995, "distance": 500},
            {"latitude": 47.0, "longitude": -121.990, "distance": 1000},
            {"latitude": 47.0, "longitude": -121.985, "distance": 1500},
            {"latitude": 47.0, "longitude": -121.980, "distance": 2000},
        ],
    }


def test_estimate_course_surface_from_osm_classifies_nearby_ways() -> None:
    def fake_fetcher(_endpoint: str, _query: str, _timeout: int) -> dict[str, Any]:
        return {
            "elements": [
                {
                    "type": "way",
                    "id": 1,
                    "tags": {"surface": "asphalt"},
                    "geometry": [
                        {"lat": 47.0, "lon": -122.000},
                        {"lat": 47.0, "lon": -121.990},
                    ],
                },
                {
                    "type": "way",
                    "id": 2,
                    "tags": {"surface": "gravel"},
                    "geometry": [
                        {"lat": 47.0, "lon": -121.990},
                        {"lat": 47.0, "lon": -121.980},
                    ],
                },
            ]
        }

    estimate = estimate_course_surface_from_osm(
        _route_payload(),
        endpoint="https://example.test/overpass",
        fetcher=fake_fetcher,
    )

    assert estimate is not None
    assert estimate.unpaved_pct == pytest.approx(50.0)
    assert estimate.paved_pct == pytest.approx(50.0)
    assert estimate.unknown_pct == pytest.approx(0.0)
    merged = merge_surface_estimate(_route_payload(), estimate)
    assert merged["unpavedPercentage"] == pytest.approx(50.0)
    assert merged["pavedPercentage"] == pytest.approx(50.0)
    assert merged["osmSurfaceEstimate"]["sample_count"] == estimate.sample_count


def test_backfill_course_surfaces_updates_existing_course_raw_json(tmp_path: Path) -> None:
    db = tmp_path / "garmin_data.db"
    cfg = Config(
        paths=PathsConfig(db_path=str(db)),
        training_plans=TrainingPlansConfig(output_dir=str(tmp_path / "plans")),
    )
    with sqlite3.connect(db) as conn:
        ensure_calendar_tables(conn)
        conn.execute(
            "INSERT INTO garmin_course_detail VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "garmin_connect",
                "course-1",
                "Course 1",
                2000,
                100,
                50,
                "[]",
                "[]",
                json.dumps(_route_payload()),
                "2026-06-01T00:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO garmin_calendar_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "event-1",
                "garmin_connect",
                "2026-07-01",
                "Tour day",
                "event",
                "cycling",
                2000,
                100,
                "course-1",
                "Course 1",
                None,
                "event-1",
                None,
                "{}",
                "2026-06-01T00:00:00Z",
            ),
        )
        conn.commit()

    def fake_estimator(*_args: Any, **_kwargs: Any) -> SurfaceEstimate:
        return SurfaceEstimate(
            unpaved_distance_m=750,
            paved_distance_m=1250,
            unknown_distance_m=0,
            unpaved_pct=37.5,
            paved_pct=62.5,
            unknown_pct=0.0,
            sample_count=4,
            classified_sample_count=4,
            radius_m=30,
        )

    result = backfill_course_surfaces(
        config=cfg,
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 12),
        estimator=fake_estimator,
    )

    assert result["status"] == "ok"
    assert result["updated_count"] == 1
    with sqlite3.connect(db) as conn:
        raw = json.loads(
            conn.execute(
                "SELECT raw_json FROM garmin_course_detail WHERE course_id = 'course-1'"
            ).fetchone()[0]
        )
    assert raw["unpavedPercentage"] == pytest.approx(37.5)
    assert raw["osmSurfaceEstimate"]["source"] == "osm_overpass"
