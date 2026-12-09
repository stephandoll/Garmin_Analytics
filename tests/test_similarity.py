"""Tests for src/garmin_analytics/similarity.py."""

from __future__ import annotations

import sqlite3

import pytest

from garmin_analytics.similarity import (
    DEFAULT_TOLERANCE,
    Tolerance,
    find_similar_activities,
    score_match,
)


@pytest.fixture
def activity_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE activity ("
        "id INTEGER PRIMARY KEY, sport TEXT, sub_sport TEXT, start_ts TEXT, "
        "distance REAL, elevation_gain REAL, moving_time REAL)"
    )
    # Target — 40km road cycling, 500m elevation, 1h45m moving.
    conn.execute(
        "INSERT INTO activity VALUES (1, 'cycling', 'road', '2024-06-01T08:00', 40000, 500, 6300)"
    )
    # Very similar road ride.
    conn.execute(
        "INSERT INTO activity VALUES (2, 'cycling', 'road', '2024-06-08T08:00', 39000, 480, 6200)"
    )
    # Slightly different but inside bands.
    conn.execute(
        "INSERT INTO activity VALUES (3, 'cycling', 'road', '2024-06-15T08:00', 44000, 600, 6800)"
    )
    # Too long.
    conn.execute(
        "INSERT INTO activity VALUES (4, 'cycling', 'road', '2024-06-22T08:00', 60000, 900, 9000)"
    )
    # Different family (gravel).
    conn.execute(
        "INSERT INTO activity VALUES (5, 'cycling', 'gravel', '2024-06-29T08:00', 41000, 520, 6500)"
    )
    # Indoor cycling — same nominal distance but indoor family.
    conn.execute(
        "INSERT INTO activity VALUES (6, 'cycling', 'indoor_cycling', '2024-07-06T08:00', 40000, 0, 6300)"
    )
    # A run that should never match cycling.
    conn.execute(
        "INSERT INTO activity VALUES (7, 'running', 'street', '2024-07-13T08:00', 40000, 500, 6300)"
    )
    conn.commit()
    return conn


class TestScoreMatch:
    def test_identical_zero_score(self):
        t = {"distance": 40000, "elevation_gain": 500, "moving_time": 6300}
        score = score_match(t, t, tolerance=DEFAULT_TOLERANCE)
        assert score == 0.0

    def test_close_returns_low_score(self):
        t = {"distance": 40000, "elevation_gain": 500, "moving_time": 6300}
        c = {"distance": 41000, "elevation_gain": 520, "moving_time": 6400}
        score = score_match(t, c, tolerance=DEFAULT_TOLERANCE)
        assert 0 < score < 0.1

    def test_out_of_band_returns_inf(self):
        t = {"distance": 40000, "elevation_gain": 500, "moving_time": 6300}
        c = {"distance": 90000, "elevation_gain": 500, "moving_time": 6300}  # 125% longer
        score = score_match(t, c, tolerance=DEFAULT_TOLERANCE)
        assert score == float("inf")

    def test_flat_activities_skip_elevation(self):
        t = {"distance": 40000, "elevation_gain": 30, "moving_time": 6300}
        c = {"distance": 40000, "elevation_gain": 40, "moving_time": 6300}
        score = score_match(t, c, tolerance=DEFAULT_TOLERANCE)
        # Both under flat_elevation_m threshold → elevation delta ignored
        assert score == 0.0


class TestFindSimilar:
    def test_finds_same_family_matches(self, activity_db):
        results = find_similar_activities(activity_db, activity_id=1)
        ids = [r.id for r in results]
        # Same-family road rides 2 and 3 should match; gravel/indoor/running shouldn't.
        assert 2 in ids
        assert 3 in ids
        assert 5 not in ids  # gravel
        assert 6 not in ids  # indoor
        assert 7 not in ids  # running

    def test_ranks_closest_first(self, activity_db):
        results = find_similar_activities(activity_db, activity_id=1)
        # Activity 2 (39km, 480m, 1h43m) is closer than activity 3 (44km, 600m, 1h53m)
        assert results[0].id == 2
        assert results[1].id == 3
        assert results[0].score < results[1].score

    def test_excludes_target_activity(self, activity_db):
        results = find_similar_activities(activity_db, activity_id=1)
        assert all(r.id != 1 for r in results)

    def test_respects_max_results(self, activity_db):
        results = find_similar_activities(activity_db, activity_id=1, max_results=1)
        assert len(results) == 1

    def test_can_loosen_family_match(self, activity_db):
        # Without family matching, gravel ride (5) should also match.
        results = find_similar_activities(activity_db, activity_id=1, match_on_family=False)
        ids = [r.id for r in results]
        # Gravel ride is very similar in distance/elevation/duration.
        assert 5 in ids
        # Indoor ride has 0m elevation → outside elevation band when target=500m;
        # so still excluded by band check.
        assert 6 not in ids

    def test_loose_tolerance_includes_more(self, activity_db):
        loose = Tolerance(distance_pct=0.5, elevation_pct=1.0, duration_pct=0.5)
        results = find_similar_activities(activity_db, activity_id=1, tolerance=loose)
        ids = {r.id for r in results}
        # Activity 4 (60km, 900m, 2h30m) within loose bands should now match
        assert 4 in ids

    def test_unknown_activity_returns_empty(self, activity_db):
        assert find_similar_activities(activity_db, activity_id=99999) == []

    def test_no_activity_table_returns_empty(self):
        conn = sqlite3.connect(":memory:")
        assert find_similar_activities(conn, activity_id=1) == []
