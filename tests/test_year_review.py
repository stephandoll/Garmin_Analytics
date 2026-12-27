"""The year-in-review page: the numbers and sentences behind it, and the file it writes."""

from __future__ import annotations

import json
import re
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

import pytest

from garmin_analytics.config import Config, UnitsConfig
from garmin_analytics.db import open_read_only
from garmin_dashboard.year_review.__main__ import main
from garmin_dashboard.year_review.data import (
    Totals,
    best_metrics,
    find_tours,
    load_activities,
    longest_streak,
    resample,
)
from garmin_dashboard.year_review.render import render_page, write_page
from garmin_dashboard.year_review.story import NothingRecorded, build_page_data

# Every place, date and distance here is made up.
HOME, OFFICE = (45.00, -110.00), (45.06, -109.80)
LAKE, RIDGE = (44.00, -108.50), (44.40, -108.55)
MILE = 1609.344
CONFIG = Config()


class Warehouse:
    """An empty warehouse with Garmin's real column names."""

    def __init__(self, path):
        self.path = path
        self.count = 0
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(
                """
                CREATE TABLE activity(
                    activity_id INTEGER PRIMARY KEY, activity_type_key TEXT, activity_name TEXT,
                    location_name TEXT, start_ts TEXT, end_ts TEXT, duration REAL, distance REAL,
                    start_latitude REAL, start_longitude REAL, end_latitude REAL, end_longitude REAL
                );
                CREATE TABLE supplemental_activity_metric(
                    activity_id INTEGER, metric TEXT, value REAL, PRIMARY KEY(activity_id, metric)
                );
                CREATE TABLE activity_path(activity_id INTEGER PRIMARY KEY, path_json TEXT);
                CREATE TABLE activity_ts_metric(
                    activity_id INTEGER, timestamp TEXT, name TEXT, value REAL, units TEXT
                );
                """
            )

    def add(
        self,
        sport,
        start,
        miles,
        *,
        hours=1.0,
        name=None,
        place="Springfield",
        route=(HOME, HOME),
        climb_m=100,
        heights=(),
    ):
        self.count += 1
        begin = datetime.fromisoformat(start)
        end = begin + timedelta(hours=hours)
        (lat0, lon0), (lat1, lon1) = route[0], route[-1]
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT INTO activity VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    *(self.count, sport, name or f"{place} {sport.title()}", place),
                    *(str(begin), str(end), hours * 3600, miles * MILE, lat0, lon0, lat1, lon1),
                ),
            )
            conn.execute(
                "INSERT INTO supplemental_activity_metric VALUES (?,'elevation_gain',?)",
                (self.count, climb_m),
            )
            conn.execute(
                "INSERT INTO activity_path VALUES (?,?)",
                (self.count, json.dumps([[lon, lat] for lat, lon in route])),
            )
            for i, height in enumerate(heights):
                moment = str(begin + timedelta(minutes=i))
                share = i / (len(heights) - 1)
                conn.executemany(
                    "INSERT INTO activity_ts_metric VALUES (?,?,?,?,'m')",
                    [
                        (self.count, moment, "distance", miles * MILE * share),
                        (self.count, moment, "altitude", height),
                    ],
                )

    def activities(self):
        with closing(open_read_only(self.path)) as conn:
            return load_activities(conn, CONFIG)

    def page(self, year, *, config=CONFIG, today=date(2014, 11, 30), synced=None):
        with closing(open_read_only(self.path)) as conn:
            return build_page_data(conn, year, config, today=today, synced=synced)


@pytest.fixture
def warehouse(tmp_path):
    return Warehouse(tmp_path / "garmin_data.db")


# ---------------------------------------------------------------------------
# Which activities count, and on which day
# ---------------------------------------------------------------------------


def test_activities_use_local_days_and_only_the_four_sports(warehouse):
    warehouse.add("casual_walking", "2014-01-01 07:30:00", 1)  # 23:30 on New Year's Eve
    warehouse.add("trail_running", "2014-01-01 08:30:00", 5)
    warehouse.add("resort_skiing", "2014-01-02 20:00:00", 9)
    assert [(a.sport, a.day) for a in warehouse.activities()] == [
        ("walking", date(2013, 12, 31)),
        ("running", date(2014, 1, 1)),
    ]


def test_a_ride_recorded_twice_counts_once(warehouse):
    warehouse.add("indoor_cycling", "2014-02-11 20:00:00", 0, hours=1.5)
    warehouse.add("road_biking", "2014-02-11 20:05:00", 20, hours=1.4)
    warehouse.add("walking", "2014-02-11 21:20:00", 1, hours=1)  # Overlaps by a few minutes only.
    assert [round(a.distance_m / MILE, 1) for a in warehouse.activities()] == [20.0, 1.0]


# ---------------------------------------------------------------------------
# Streaks, records and tours
# ---------------------------------------------------------------------------


def test_longest_streak_crosses_months_and_ignores_repeats():
    days = [date(2014, 4, 29), date(2014, 4, 30), date(2014, 4, 30), date(2014, 5, 1)]
    assert longest_streak([*days, date(2014, 1, 5)]) == (date(2014, 4, 29), date(2014, 5, 1))
    assert longest_streak([]) is None


def test_records_need_history_and_survive_later_years():
    def totals(distance, count):
        return Totals(count=count, distance_m=distance, seconds=0, climb_m=0, days=0)

    years = {2011: totals(10, 5), 2012: totals(30, 9), 2013: totals(20, 12)}
    assert best_metrics(years, 2012) == ["distance_m"]
    assert best_metrics(years, 2013) == ["count"]
    assert best_metrics({2012: totals(1, 1), 2013: totals(9, 9)}, 2013) == []


def test_tours_join_days_away_from_home_but_not_commutes(warehouse):
    for day in ("06", "07"):
        warehouse.add("cycling", f"2014-05-{day} 15:00:00", 60, route=(HOME, OFFICE))
        warehouse.add("cycling", f"2014-05-{day} 23:00:00", 60, route=(OFFICE, HOME))
    warehouse.add("road_biking", "2014-08-11 15:00:00", 75, route=(HOME, LAKE))
    warehouse.add("cycling", "2014-08-12 01:00:00", 2, route=(LAKE, LAKE))  # Out for dinner.
    warehouse.add("road_biking", "2014-08-12 15:00:00", 35, route=(LAKE, RIDGE))
    warehouse.add("road_biking", "2014-08-14 15:00:00", 70, route=(RIDGE, HOME))
    [tour] = find_tours(warehouse.activities())
    assert [round(ride.distance_m / MILE) for ride in tour] == [75, 35, 70]


def test_resample_interpolates_between_samples():
    assert resample([(0, 100), (100, 200), (300, 200)], 50) == [100, 150, 200, 200, 200, 200, 200]
    assert resample([(0, 100)], 50) == []


# ---------------------------------------------------------------------------
# What the page says
# ---------------------------------------------------------------------------


def test_page_celebrates_records_and_stays_quiet_about_declines(warehouse):
    for year, ridden, hiked in ((2011, 50, 12), (2012, 80, 4), (2013, 60, 4)):
        warehouse.add("cycling", f"{year}-06-01 18:00:00", ridden, climb_m=900)
        warehouse.add("running", f"{year}-06-02 18:00:00", 20)
        warehouse.add("hiking", f"{year}-06-03 18:00:00", hiked, climb_m=1200)
    warehouse.add("cycling", "2014-03-01 18:00:00", 70)
    warehouse.add("cycling", "2014-03-02 18:00:00", 30)
    warehouse.add("running", "2014-03-03 18:00:00", 6)
    warehouse.add("hiking", "2014-03-10 18:00:00", 8, climb_m=1000)

    page = warehouse.page(2014)
    assert page["totals"]["cycling"]["distance"] == 100
    assert page["text"] == {
        "cycling": "The most miles, hours and rides of any year on record, going back to 2011.",
        "running": "1 run, 6.0 miles in Springfield on March 3.",
        "hiking": "2 times as many miles as 2013. "
        "1 hike, 8.0 miles and 3,281 ft of climbing in Springfield on March 10.",
        "year": "Out of 334 so far. The longest streak was 3 days, March 1 to 3. "
        "March was the biggest month, with 114 miles.",
    }
    assert [line["year"] for line in page["race"]["years"]] == [2011, 2012, 2013, 2014]
    assert page["race"]["passed"] == {"year": 2012, "distance": 80.0, "day": 60}  # March 2

    # Earlier years stay off the chart when the year does not hold the record.
    assert [line["year"] for line in warehouse.page(2013)["race"]["years"]] == [2013]


def test_page_uses_the_configured_units(warehouse):
    warehouse.add("running", "2014-03-03 18:00:00", 10, hours=1.5)
    metric = Config(units=UnitsConfig(distance="km", elevation="m", pace="min/km"))
    page = warehouse.page(2014, config=metric)
    assert page["text"]["running"] == "1 run, 16.1 km in Springfield on March 3."
    assert page["activities"][0]["climb"] == 100
    assert page["activities"][0]["pace"] == 336  # 5:36 per kilometer


def test_unsynced_days_do_not_count_as_days_off(warehouse):
    warehouse.add("walking", "2014-03-10 20:00:00", 1)
    assert warehouse.page(2014, synced=date(2014, 3, 31))["through"] == "2014-03-31"
    # A stale sync record never hides an activity that is already in the warehouse.
    assert warehouse.page(2014, synced=date(2014, 3, 1))["through"] == "2014-03-10"
    finished = warehouse.page(2014, today=date(2015, 1, 5), synced=date(2015, 1, 5))
    assert finished["through"] == "2014-12-31"
    assert finished["text"]["year"].startswith("Out of 365. ")
    with pytest.raises(NothingRecorded, match="2010"):
        warehouse.page(2010)


def test_titles_prefer_your_name_then_the_trip_then_the_place(warehouse):
    warehouse.add("road_biking", "2014-06-10 15:00:00", 40, name="Around the Lake")
    warehouse.add("road_biking", "2014-06-11 15:00:00", 20, name="Springfield - Hill repeats")
    warehouse.add("walking", "2014-06-12 15:00:00", 1, place="Shelbyville", route=(LAKE, LAKE))
    warehouse.add(
        "road_biking",
        "2014-06-13 15:00:00",
        75,
        name="Springfield Road Cycling",
        route=(HOME, LAKE),
    )
    warehouse.add("road_biking", "2014-06-20 15:00:00", 10, name="Springfield Road Cycling")
    assert [a["title"] for a in warehouse.page(2014)["activities"]] == [
        "Around the Lake",
        "Hill repeats",
        "Shelbyville walk",
        "Springfield to Shelbyville",
        "Springfield ride",
    ]


def test_overnight_hikes_join_into_one_mountain(warehouse):
    camp = (44.50, -108.70)
    warehouse.add(
        "hiking", "2014-09-06 15:00:00", 10, route=(RIDGE, camp), heights=(500, 1400, 1200)
    )
    warehouse.add("hiking", "2014-09-07 15:00:00", 5, route=(camp, RIDGE), heights=(1200, 700, 500))
    warehouse.add("hiking", "2014-09-08 15:00:00", 3, heights=(10, 60, 10))
    hikes = warehouse.page(2014)["hikes"]["profiles"]
    assert [hike["joins"] for hike in hikes] == [False, True, False]
    assert hikes[0]["heights"][-1] == hikes[1]["heights"][0] == round(1200 * 3.28084)
    # One spacing for every hike keeps them to scale: half the miles, half the samples.
    assert len(hikes[0]["heights"]) == pytest.approx(2 * len(hikes[1]["heights"]), abs=1)


def test_tour_profile_runs_on_across_days(warehouse):
    warehouse.add(
        "road_biking", "2014-08-11 15:00:00", 75, route=(HOME, LAKE), heights=(0, 800, 200)
    )
    warehouse.add(
        "road_biking",
        "2014-08-12 15:00:00",
        25,
        place="Shelbyville",
        route=(LAKE, RIDGE),
        heights=(200, 450, 400),
    )
    [tour] = warehouse.page(2014)["tours"]
    assert (tour["title"], tour["days"]) == ("Bike trip from Springfield", 2)
    assert tour["distance"] == 100
    assert tour["text"] == "2 days, August 11 to 12, with 656 ft of climbing."
    quarter = len(tour["profile"]) // 4
    assert tour["profile"][3 * quarter] == pytest.approx(200 * 3.28084, abs=5)
    assert tour["step"] * (len(tour["profile"]) - 1) == pytest.approx(100, abs=0.2)


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------


def test_page_is_self_contained_and_survives_hostile_names(warehouse):
    name = "</script><script>alert(1)</script> {{style}} <!-- Übung"
    warehouse.add("walking", "2014-03-10 20:00:00", 1, name=name)
    html = render_page(warehouse.page(2014))

    embedded = re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.S)
    assert json.loads(embedded[1])["activities"][0]["title"] == name
    assert html.count("<script") == 2
    assert re.findall(r"\{\{(?!style\}\} \\u003c)\w+\}\}", html) == []
    addresses = set(re.findall(r"https?://[^\s\"'`)]+", html))
    assert addresses == {"http://www.w3.org/2000/svg"}  # An XML name, not a request.
    assert "default-src 'none'" in html


def test_write_page_replaces_the_old_file_and_keeps_it_private(tmp_path):
    target = tmp_path / "exports" / "page.html"
    write_page("old", target)
    write_page("new", target)
    assert target.read_text(encoding="utf-8") == "new"
    assert [path.name for path in target.parent.iterdir()] == ["page.html"]
    if sys.platform != "win32":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_command_writes_to_the_configured_folder(warehouse, tmp_path, monkeypatch, capsys):
    warehouse.add("walking", "2014-03-10 20:00:00", 1)
    config = tmp_path / "custom.toml"
    config.write_text(
        f'[paths]\ndb_path = "{warehouse.path.as_posix()}"\n'
        f'year_review_dir = "{(tmp_path / "pages").as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(config))
    assert main(["--year", "2014"]) == 0
    assert (tmp_path / "pages" / "year-in-review-2014.html").is_file()
    assert "Keep it private" in capsys.readouterr().out

    assert main(["--year", str(datetime.now(UTC).year + 5)]) == 1
    assert "No rides, runs, hikes or walks found" in capsys.readouterr().err
