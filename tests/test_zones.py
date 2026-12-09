"""Tests for the historical-zones resolver."""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest

from garmin_analytics.zones import (
    default_hr_zones,
    default_power_zones,
    zones_at,
)


@pytest.fixture
def zones_db():
    """An in-memory DB with user_profile + (optional) training_load history."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE user_profile (
            user_id INTEGER PRIMARY KEY,
            max_hr INTEGER,
            lthr INTEGER,
            resting_hr INTEGER,
            ftp INTEGER
        );
        INSERT INTO user_profile VALUES (1, 190, 170, 50, 250);

        CREATE TABLE training_load (
            user_id INTEGER,
            date    TEXT,
            lthr    INTEGER,
            ftp     INTEGER
        );
        INSERT INTO training_load VALUES (1, '2023-01-01', 165, 230);
        INSERT INTO training_load VALUES (1, '2024-06-15', 170, 245);
        INSERT INTO training_load VALUES (1, '2025-03-01', 175, 260);
        """
    )
    return conn


class TestDefaults:
    def test_hr_zone_bounds_match_garmin_percentages(self):
        z = default_hr_zones(max_hr=190, lthr=170)
        # 85%, 89%, 94%, 100%, 105% of 170 = 144, 151, 160, 170, 178
        assert z.bounds == (144, 151, 160, 170, 178)

    def test_hr_zone_for_bpm(self):
        z = default_hr_zones(max_hr=190, lthr=170)
        assert z.zone_for(120) == 1
        assert z.zone_for(150) == 2
        assert z.zone_for(158) == 3
        assert z.zone_for(168) == 4
        assert z.zone_for(175) == 5
        assert z.zone_for(200) == 5

    def test_power_zone_bounds(self):
        z = default_power_zones(ftp=250)
        # 55, 75, 90, 105, 120, 150 of 250 → 138, 188, 225, 262, 300, 375
        assert z.bounds[:6] == (138, 188, 225, 262, 300, 375)
        # The neuromuscular ceiling should be >> FTP
        assert z.bounds[6] >= 250 * 4

    def test_power_zone_for_watts(self):
        z = default_power_zones(ftp=250)
        assert z.zone_for(100) == 1
        assert z.zone_for(140) == 2
        assert z.zone_for(220) == 3
        assert z.zone_for(245) == 4
        assert z.zone_for(280) == 5
        assert z.zone_for(360) == 6
        assert z.zone_for(700) == 7


class TestZonesAt:
    def test_uses_most_recent_history(self, zones_db):
        z = zones_at(zones_db, on_date=date(2024, 12, 1))
        assert z.hr is not None
        # Most recent <= 2024-12-01 is 2024-06-15 → lthr=170
        assert z.hr.lthr == 170
        assert z.power is not None
        assert z.power.ftp == 245

    def test_falls_back_to_user_profile_when_no_history(self, zones_db):
        # Use a date before any history rows.
        z = zones_at(zones_db, on_date=date(2022, 1, 1))
        assert z.hr is not None
        assert z.hr.lthr == 170  # from user_profile
        assert z.power is not None
        assert z.power.ftp == 250

    def test_picks_latest_history_row(self, zones_db):
        z = zones_at(zones_db, on_date=date(2025, 12, 1))
        assert z.hr.lthr == 175
        assert z.power.ftp == 260

    def test_no_user_profile_returns_none(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        z = zones_at(conn, date(2024, 1, 1))
        assert z.hr is None
        assert z.power is None

    def test_user_profile_without_ftp_returns_only_hr(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE user_profile (
                user_id INTEGER, max_hr INTEGER, lthr INTEGER,
                resting_hr INTEGER, ftp INTEGER
            );
            INSERT INTO user_profile VALUES (1, 195, 175, 55, NULL);
            """
        )
        z = zones_at(conn, date(2024, 1, 1))
        assert z.hr is not None
        assert z.power is None

    def test_user_profile_without_lthr_returns_only_power(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE user_profile (
                user_id INTEGER, max_hr INTEGER, lthr INTEGER,
                resting_hr INTEGER, ftp INTEGER
            );
            INSERT INTO user_profile VALUES (1, NULL, NULL, 60, 240);
            """
        )
        z = zones_at(conn, date(2024, 1, 1))
        assert z.hr is None
        assert z.power is not None
        assert z.power.ftp == 240
