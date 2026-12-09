"""Tests for the sport taxonomy classifier."""

from __future__ import annotations

import pytest

from garmin_analytics.sport_taxonomy import (
    SPORT_FAMILIES,
    classify,
    family_for,
    is_indoor,
)


class TestFamilyFor:
    @pytest.mark.parametrize(
        ("sport", "sub_sport", "expected"),
        [
            ("cycling", "road", "road_cycling"),
            ("cycling", "ROAD", "road_cycling"),
            ("Cycling", "Road", "road_cycling"),
            ("cycling", "cyclocross", "road_cycling"),
            ("cycling", "gravel", "gravel_cycling"),
            ("cycling", "mountain", "gravel_cycling"),
            ("cycling", "mountain_biking", "gravel_cycling"),
            ("cycling", "indoor_cycling", "indoor_cycling"),
            ("cycling", "virtual_ride", "indoor_cycling"),
            ("cycling", "spin", "indoor_cycling"),
            ("cycling", None, "road_cycling"),
            ("running", "street", "road_running"),
            ("running", "track", "road_running"),
            ("running", "trail", "trail_running"),
            ("running", "treadmill", "treadmill_running"),
            ("running", None, "road_running"),
            ("running", "some_unknown_subtype", "road_running"),
            ("walking", "casual", "other"),
            (None, None, "other"),
            ("yoga", None, "other"),
        ],
    )
    def test_known_pairs(self, sport, sub_sport, expected):
        assert family_for(sport, sub_sport) == expected


class TestClassify:
    def test_returns_family_info(self):
        info = classify("cycling", "road")
        assert info.family == "road_cycling"
        assert info.base_sport == "cycling"
        assert info.is_indoor is False

    def test_indoor_cycling_flagged(self):
        info = classify("cycling", "indoor_cycling")
        assert info.is_indoor is True
        assert info.base_sport == "cycling"

    def test_treadmill_running_flagged(self):
        info = classify("running", "treadmill")
        assert info.is_indoor is True


class TestIsIndoor:
    def test_outdoor_cycling(self):
        assert is_indoor("cycling", "road") is False
        assert is_indoor("cycling", "gravel") is False

    def test_indoor_cycling(self):
        assert is_indoor("cycling", "indoor_cycling") is True
        assert is_indoor("cycling", "virtual_ride") is True

    def test_treadmill(self):
        assert is_indoor("running", "treadmill") is True

    def test_outdoor_running(self):
        assert is_indoor("running", "street") is False
        assert is_indoor("running", "trail") is False

    def test_unknown_defaults_outdoor(self):
        assert is_indoor("yoga", None) is False


class TestSportFamiliesTable:
    def test_all_families_present(self):
        expected = {
            "road_cycling",
            "gravel_cycling",
            "indoor_cycling",
            "road_running",
            "trail_running",
            "treadmill_running",
            "other",
        }
        assert set(SPORT_FAMILIES.keys()) == expected

    def test_only_indoor_cycling_and_treadmill_are_indoor(self):
        indoor = {k for k, v in SPORT_FAMILIES.items() if v.is_indoor}
        assert indoor == {"indoor_cycling", "treadmill_running"}
