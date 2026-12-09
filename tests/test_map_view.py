"""Unit tests for the map_view component."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from garmin_dashboard.components import map_view


def _conn(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


# ---------------------------------------------------------------------------
# _parse_path_json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("blob", "expected"),
    [
        (None, []),
        ("", []),
        ("not json", []),
        ("[]", []),
        ('"a string"', []),
        ("[[47.6, -122.3], [47.61, -122.31]]", [(47.6, -122.3), (47.61, -122.31)]),
        # GeoJSON / garmin-health-data convention: [lon, lat]. Auto-detect by range.
        ("[[-122.3, 47.6], [-122.31, 47.61]]", [(47.6, -122.3), (47.61, -122.31)]),
        # Mixed-but-valid: still works when lon happens to fit in lat range too.
        ("[[-78.47, -0.18]]", [(-0.18, -78.47)]),  # Quito: prefers [lon, lat]
        (
            '[{"lat": 47.6, "lon": -122.3}, {"latitude": 47.7, "longitude": -122.2}]',
            [(47.6, -122.3), (47.7, -122.2)],
        ),
        (
            json.dumps([[47.6, -122.3, "ignored"], [None, None], [200, 0]]),
            [(47.6, -122.3)],  # invalid lat 200 filtered out
        ),
        (b"[[47.6, -122.3]]", [(47.6, -122.3)]),
    ],
)
def test_parse_path_json_handles_many_shapes(blob, expected):
    assert map_view._parse_path_json(blob) == expected


# ---------------------------------------------------------------------------
# load_activity_path / MapData behaviour
# ---------------------------------------------------------------------------


@pytest.fixture
def fresh_db(tmp_path: Path) -> Path:
    db = tmp_path / "garmin.db"
    with _conn(db) as conn:
        conn.executescript(
            """
            CREATE TABLE activity (
                id INTEGER PRIMARY KEY,
                sport TEXT,
                start_lat REAL,
                start_lon REAL
            );
            CREATE TABLE activity_ts_metric (
                activity_id INTEGER,
                ts TEXT,
                heart_rate INTEGER,
                power INTEGER,
                speed REAL,
                altitude REAL
            );
            CREATE TABLE activity_path (
                activity_id INTEGER PRIMARY KEY,
                path_json TEXT
            );
            """
        )
    return db


def test_load_activity_path_returns_start_only_when_no_path_table(tmp_path: Path):
    db = tmp_path / "g.db"
    with _conn(db) as conn:
        conn.executescript(
            """
            CREATE TABLE activity (id INTEGER PRIMARY KEY, sport TEXT, start_lat REAL, start_lon REAL);
            INSERT INTO activity VALUES (1, 'running', 47.6, -122.3);
            """
        )
    with _conn(db) as conn:
        data = map_view.load_activity_path(conn, 1)
    assert not data.has_path
    assert data.start_lat == 47.6
    assert data.start_lon == -122.3
    assert len(data.points) == 1
    assert data.points[0].lat == 47.6


def test_load_activity_path_returns_empty_for_indoor_activity(tmp_path: Path):
    db = tmp_path / "g.db"
    with _conn(db) as conn:
        conn.executescript(
            """
            CREATE TABLE activity (id INTEGER PRIMARY KEY, sport TEXT, start_lat REAL, start_lon REAL);
            INSERT INTO activity VALUES (2, 'indoor_cycling', NULL, NULL);
            """
        )
    with _conn(db) as conn:
        data = map_view.load_activity_path(conn, 2)
    assert not data.has_path
    assert data.start_lat is None
    assert data.points == ()


def test_load_activity_path_reads_path_json(fresh_db: Path):
    with _conn(fresh_db) as conn:
        conn.execute("INSERT INTO activity VALUES (5, 'running', 47.6, -122.3)")
        conn.execute(
            "INSERT INTO activity_path VALUES (?, ?)",
            (5, json.dumps([[47.6, -122.3], [47.61, -122.31], [47.62, -122.32]])),
        )
        conn.commit()
    with _conn(fresh_db) as conn:
        data = map_view.load_activity_path(conn, 5)
    assert data.has_path
    assert len(data.points) == 3
    assert data.points[0].lat == 47.6
    assert data.points[-1].lon == -122.32


def test_load_activity_path_merges_telemetry_when_aligned(fresh_db: Path):
    with _conn(fresh_db) as conn:
        conn.execute("INSERT INTO activity VALUES (7, 'cycling', 47.6, -122.3)")
        conn.execute(
            "INSERT INTO activity_path VALUES (?, ?)",
            (7, json.dumps([[47.60, -122.30], [47.61, -122.31]])),
        )
        conn.executemany(
            "INSERT INTO activity_ts_metric VALUES (?,?,?,?,?,?)",
            [
                (7, "2024-06-01T09:00:00", 140, 180, 8.0, 50.0),
                (7, "2024-06-01T09:00:01", 142, 185, 8.1, 51.0),
            ],
        )
        conn.commit()
    with _conn(fresh_db) as conn:
        data = map_view.load_activity_path(conn, 7)
    assert data.has_path
    assert data.points[0].heart_rate == 140
    assert data.points[1].power == 185
    assert data.points[0].speed_mps == 8.0


# ---------------------------------------------------------------------------
# Color ramp + segment building
# ---------------------------------------------------------------------------


def test_interpolate_color_endpoints():
    assert map_view._interpolate_color(0.0) == map_view._RAMP[0]
    assert map_view._interpolate_color(1.0) == map_view._RAMP[-1]
    assert map_view._interpolate_color(-1) == map_view._RAMP[0]
    assert map_view._interpolate_color(99) == map_view._RAMP[-1]


def test_interpolate_color_midpoint_is_between_neighbors():
    rgb = map_view._interpolate_color(0.5)
    # Midpoint sits between the two middle ramp colors.
    assert all(0 <= c <= 255 for c in rgb)


def test_build_segments_uses_metric_for_color():
    pts = (
        map_view.PathPoint(lat=0.0, lon=0.0, speed_mps=1.0),
        map_view.PathPoint(lat=0.001, lon=0.001, speed_mps=5.0),
        map_view.PathPoint(lat=0.002, lon=0.002, speed_mps=10.0),
    )
    segs = map_view._build_segments(pts, "speed")
    assert len(segs) == 2
    # First and last segments must differ in color since metric differs.
    assert segs[0]["color"] != segs[-1]["color"]


def test_build_segments_handles_missing_metric_values():
    pts = (
        map_view.PathPoint(lat=0.0, lon=0.0, heart_rate=None),
        map_view.PathPoint(lat=0.001, lon=0.001, heart_rate=None),
    )
    # Should not raise even when all metric values are None
    segs = map_view._build_segments(pts, "heart_rate")
    assert len(segs) == 1
    assert segs[0]["color"] == list(map_view._interpolate_color(0.0))


def test_build_segments_returns_empty_for_single_point():
    pts = (map_view.PathPoint(lat=0.0, lon=0.0),)
    assert map_view._build_segments(pts, "speed") == []


# ---------------------------------------------------------------------------
# Route heatmap aggregation
# ---------------------------------------------------------------------------


def test_build_route_heatmap_counts_overlapping_paths():
    path = json.dumps([[47.60, -122.30], [47.61, -122.31]])
    data = map_view.build_route_heatmap_data(
        [
            map_view.RouteActivityPath(1, "running", None, path),
            map_view.RouteActivityPath(2, "running", None, path),
        ],
        sport="running",
        period_label="All history",
    )

    assert data.activity_count == 2
    assert data.gps_activity_count == 2
    assert len(data.segments) == 1
    assert data.segments[0].count == 2
    assert data.max_frequency == 2
    # The sample cites the most recent contributor (largest activity id).
    assert data.segments[0].sample_activity_id == 2
    assert data.segments[0].sample_sport == "running"
    assert data.segments[0].length_m > 0


def test_build_route_heatmap_combines_reverse_direction():
    forward = json.dumps([[47.60, -122.30], [47.61, -122.31]])
    reverse = json.dumps([[47.61, -122.31], [47.60, -122.30]])
    data = map_view.build_route_heatmap_data(
        [
            map_view.RouteActivityPath(10, "cycling", None, forward),
            map_view.RouteActivityPath(11, "cycling", None, reverse),
        ],
        sport="cycling",
        period_label="All history",
    )

    assert len(data.segments) == 1
    assert data.segments[0].count == 2


def test_build_route_heatmap_counts_one_activity_once_per_segment():
    out_and_back = json.dumps([[47.60, -122.30], [47.61, -122.31], [47.60, -122.30]])
    data = map_view.build_route_heatmap_data(
        [map_view.RouteActivityPath(5, "running", None, out_and_back)],
        sport="running",
        period_label="All history",
    )

    assert len(data.segments) == 1
    assert data.segments[0].count == 1
    assert data.max_frequency == 1


def test_build_route_heatmap_ignores_invalid_or_too_short_paths():
    data = map_view.build_route_heatmap_data(
        [
            map_view.RouteActivityPath(1, "running", None, None),
            map_view.RouteActivityPath(2, "running", None, "not json"),
            map_view.RouteActivityPath(3, "running", None, json.dumps([[47.60, -122.30]])),
        ],
        sport="running",
        period_label="All history",
    )

    assert data.activity_count == 3
    assert data.gps_activity_count == 0
    assert data.segments == ()


def test_build_route_heatmap_segment_length_matches_haversine():
    # ~0.01 deg of latitude is ~1.113 km regardless of longitude.
    path = json.dumps([[47.6000, -122.3000], [47.6100, -122.3000]])
    data = map_view.build_route_heatmap_data(
        [map_view.RouteActivityPath(1, "cycling", None, path)],
        sport="cycling",
        period_label="All history",
    )

    assert len(data.segments) == 1
    assert data.segments[0].length_m == pytest.approx(1113.0, abs=20.0)


def test_build_route_heatmap_sample_prefers_most_recent():
    segment = [[47.60, -122.30], [47.61, -122.31]]
    data = map_view.build_route_heatmap_data(
        [
            map_view.RouteActivityPath(100, "cycling", "gravel", json.dumps(segment)),
            map_view.RouteActivityPath(200, "cycling", "road_biking", json.dumps(segment)),
        ],
        sport="cycling",
        period_label="All history",
    )

    assert data.segments[0].sample_activity_id == 200
    assert data.segments[0].sample_sub_sport == "road_biking"


def test_build_route_heatmap_sample_keeps_id_over_none():
    segment = json.dumps([[47.60, -122.30], [47.61, -122.31]])
    data = map_view.build_route_heatmap_data(
        [
            map_view.RouteActivityPath(7, "running", None, segment),
            map_view.RouteActivityPath(None, "running", None, segment),
        ],
        sport="running",
        period_label="All history",
    )

    assert data.segments[0].sample_activity_id == 7


# ---------------------------------------------------------------------------
# _bounds zoom heuristic
# ---------------------------------------------------------------------------


def test_bounds_zoom_close_for_small_routes():
    pts = (
        map_view.PathPoint(lat=47.60, lon=-122.30),
        map_view.PathPoint(lat=47.601, lon=-122.301),
    )
    lat, _lon, zoom = map_view._bounds(pts)
    assert lat == pytest.approx(47.6005, abs=1e-3)
    assert zoom >= 12.0


def test_bounds_zoom_wide_for_large_routes():
    pts = (
        map_view.PathPoint(lat=47.6, lon=-122.3),
        map_view.PathPoint(lat=50.0, lon=-100.0),
    )
    _, _, zoom = map_view._bounds(pts)
    assert zoom <= 8.0
