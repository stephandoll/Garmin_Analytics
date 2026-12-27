"""Read a year of riding, running, hiking and walking from the warehouse.

Values stay in warehouse units (metres, seconds) with local calendar days.
``story.py`` turns them into display units and sentences.
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final

from garmin_analytics.config import Config
from garmin_analytics.geo import (
    LatLon,
    parse_path_json,
    segment_length_m,
    simplify_path,
    split_at_gaps,
)
from garmin_analytics.intraday import IntradayUnavailable, activity_intraday
from garmin_analytics.sport_taxonomy import classify
from garmin_analytics.timeutil import parse_instant, to_local_day

__all__ = [
    "SPORTS",
    "Activity",
    "Totals",
    "best_metrics",
    "find_tours",
    "is_point_to_point",
    "load_activities",
    "longest_streak",
    "place_near",
    "read_profile",
    "read_route",
    "resample",
    "sport_group",
    "totals_by_year",
]

SPORTS: Final = ("cycling", "running", "hiking", "walking")

_GPS_DROPOUT_M: Final = 2_000.0
_NEARBY_M: Final = 15_000.0
_PLACE_RADIUS_M: Final = 8_000.0
_TOUR_MIN_RIDE_M: Final = 16_000.0
_TOUR_MIN_TOTAL_M: Final = 160_000.0


@dataclass(frozen=True, slots=True)
class Activity:
    activity_id: int
    sport: str
    name: str | None
    place: str | None
    start: datetime
    end: datetime
    day: date
    distance_m: float
    seconds: float
    climb_m: float | None
    start_at: LatLon | None
    end_at: LatLon | None


@dataclass(frozen=True, slots=True)
class Totals:
    count: int
    distance_m: float
    seconds: float
    climb_m: float
    days: int

    @classmethod
    def of(cls, activities: Sequence[Activity]) -> Totals:
        return cls(
            count=len(activities),
            distance_m=sum(a.distance_m for a in activities),
            seconds=sum(a.seconds for a in activities),
            climb_m=sum(a.climb_m or 0.0 for a in activities),
            days=len({a.day for a in activities}),
        )


def sport_group(sport: str | None, sub_sport: str | None = None) -> str | None:
    """Map a Garmin activity type to one of :data:`SPORTS`, or None for anything else."""
    base = classify(sport, sub_sport).base_sport
    if base in SPORTS:
        return base
    label = (sport or "").lower()
    return next((group for group in ("hiking", "walking") if group in label), None)


def load_activities(conn: sqlite3.Connection, config: Config) -> list[Activity]:
    """Return every ride, run, hike and walk in start order, without double recordings."""
    rows = conn.execute(
        "SELECT activity_id, sport, sub_sport, activity_name, location_name, start_ts, end_ts, "
        "duration, distance, elevation_gain, start_lat, start_lon, end_lat, end_lon "
        "FROM v_activity WHERE start_ts IS NOT NULL ORDER BY start_ts"
    )
    found = []
    for row in rows:
        sport = sport_group(row["sport"], row["sub_sport"])
        if sport is None:
            continue
        start = parse_instant(row["start_ts"])
        seconds = float(row["duration"] or 0.0)
        found.append(
            Activity(
                activity_id=row["activity_id"],
                sport=sport,
                name=row["activity_name"],
                place=row["location_name"],
                start=start,
                end=parse_instant(row["end_ts"])
                if row["end_ts"]
                else start + timedelta(seconds=seconds),
                day=to_local_day(start, config),
                distance_m=float(row["distance"] or 0.0),
                seconds=seconds,
                climb_m=row["elevation_gain"],
                start_at=_point(row["start_lat"], row["start_lon"]),
                end_at=_point(row["end_lat"], row["end_lon"]),
            )
        )
    return _without_double_recordings(found)


def totals_by_year(activities: Iterable[Activity]) -> dict[int, Totals]:
    years: dict[int, list[Activity]] = {}
    for activity in activities:
        years.setdefault(activity.day.year, []).append(activity)
    return {year: Totals.of(group) for year, group in sorted(years.items())}


def best_metrics(by_year: Mapping[int, Totals], year: int) -> list[str]:
    """Name the totals where ``year`` beats every other year on file.

    Later years count too, so a page about a past year never claims a record
    that has since fallen. A record needs two other years to mean anything.
    """
    others = [totals for other, totals in by_year.items() if other != year]
    if len(others) < 2 or year not in by_year:
        return []
    return [
        metric
        for metric in ("distance_m", "seconds", "count", "climb_m")
        if getattr(by_year[year], metric) > max(getattr(totals, metric) for totals in others)
    ]


def longest_streak(days: Iterable[date]) -> tuple[date, date] | None:
    """Return the first and last day of the longest run of consecutive days."""
    best: tuple[date, date] | None = None
    first = last = None
    for day in sorted(set(days)):
        if last is None or day - last > timedelta(days=1):
            first = day
        last = day
        if best is None or last - first > best[1] - best[0]:
            best = (first, last)
    return best


def is_point_to_point(activity: Activity) -> bool:
    return (
        activity.start_at is not None
        and activity.end_at is not None
        and segment_length_m(activity.start_at, activity.end_at) > _NEARBY_M
    )


def place_near(point: LatLon | None, activities: Iterable[Activity]) -> str | None:
    """Name a spot after the most common place among activities that started nearby."""
    if point is None:
        return None
    names = Counter(
        activity.place
        for activity in activities
        if activity.place
        and activity.start_at is not None
        and abs(activity.start_at[0] - point[0]) < 0.1
        and segment_length_m(activity.start_at, point) < _PLACE_RADIUS_M
    )
    return names.most_common(1)[0][0] if names else None


def find_tours(activities: Iterable[Activity]) -> list[list[Activity]]:
    """Find multi-day bike trips, where each ride continues from the last finish.

    Up to one rest day is allowed. Commutes do not count, because they are back
    at their first start by the next morning.
    """
    trips: list[list[Activity]] = []
    for ride in activities:
        if (
            ride.sport != "cycling"
            or ride.distance_m < _TOUR_MIN_RIDE_M
            or ride.start_at is None
            or ride.end_at is None
        ):
            continue
        if trips and _continues(trips[-1], ride):
            trips[-1].append(ride)
        else:
            trips.append([ride])
    return [
        trip
        for trip in trips
        if trip[-1].day > trip[0].day and sum(r.distance_m for r in trip) >= _TOUR_MIN_TOTAL_M
    ]


def read_route(conn: sqlite3.Connection, activity: Activity) -> list[list[LatLon]]:
    """Return the GPS trace as drawable pieces, or an empty list without GPS."""
    if "path_json" not in {row[1] for row in conn.execute("PRAGMA table_info(activity_path)")}:
        return []
    row = conn.execute(
        "SELECT path_json FROM activity_path WHERE activity_id = ?", (activity.activity_id,)
    ).fetchone()
    pieces = split_at_gaps(parse_path_json(row[0] if row else None), max_gap_m=_GPS_DROPOUT_M)
    # Walks are drawn far larger than rides, so they need a finer line.
    tolerance_m = 12.0 if activity.sport == "cycling" else 5.0
    return [simplify_path(piece, tolerance_m=tolerance_m) for piece in pieces]


def read_profile(conn: sqlite3.Connection, activity_id: int) -> list[tuple[float, float]]:
    """Return ``(distance_m, altitude_m)`` samples, using the 60-second table once raw is pruned."""
    try:
        series = activity_intraday(
            conn,
            activity_id,
            ["distance", "altitude"],
            grain_seconds=20,
            target_points=2_500,
        )
    except IntradayUnavailable:
        return []
    altitude = {row[0]: row[1] for row in series["altitude"].rows}
    profile: list[tuple[float, float]] = []
    for row in series["distance"].rows:
        if row[0] in altitude and (not profile or row[1] > profile[-1][0]):
            profile.append((row[1], altitude[row[0]]))
    return profile


def resample(profile: Sequence[tuple[float, float]], step_m: float) -> list[float]:
    """Return the altitude at every ``step_m`` metres along a profile."""
    if len(profile) < 2:
        return []
    distances = [distance for distance, _ in profile]
    heights = []
    for i in range(int(distances[-1] // step_m) + 1):
        target = max(i * step_m, distances[0])
        after = min(max(bisect_right(distances, target), 1), len(profile) - 1)
        (d0, h0), (d1, h1) = profile[after - 1], profile[after]
        heights.append(h0 + (h1 - h0) * (target - d0) / (d1 - d0))
    return heights


def _point(lat: float | None, lon: float | None) -> LatLon | None:
    return None if lat is None or lon is None else (float(lat), float(lon))


def _continues(trip: Sequence[Activity], ride: Activity) -> bool:
    return (
        ride.day - trip[-1].day <= timedelta(days=2)
        and segment_length_m(trip[-1].end_at, ride.start_at) < _NEARBY_M
        and segment_length_m(trip[0].start_at, ride.start_at) > _NEARBY_M
    )


def _without_double_recordings(activities: Sequence[Activity]) -> list[Activity]:
    """Drop the shorter-distance copy when two recordings mostly cover the same time."""
    dropped: set[int] = set()
    running: list[Activity] = []
    for current in activities:
        running = [other for other in running if other.end > current.start]
        for other in running:
            overlap = min(other.end, current.end) - current.start
            shorter = min(other.end - other.start, current.end - current.start)
            if overlap > shorter / 2:
                loser = min((other, current), key=lambda a: a.distance_m)
                dropped.add(loser.activity_id)
        running.append(current)
    return [a for a in activities if a.activity_id not in dropped]
