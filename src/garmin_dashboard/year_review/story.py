"""Turn a year of activities into display units and plain sentences for the page.

Earlier years appear only where the reviewed year stands out: a record across
every year on file, or well above the year before.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from itertools import accumulate
from typing import Any, Final

from garmin_analytics.config import Config
from garmin_analytics.geo import LatLon, segment_length_m
from garmin_analytics.units import meters_to, meters_to_elev, seconds_per_distance

from .data import (
    SPORTS,
    Activity,
    Totals,
    best_metrics,
    find_tours,
    is_point_to_point,
    load_activities,
    longest_streak,
    place_near,
    read_profile,
    read_route,
    resample,
    totals_by_year,
)

__all__ = ["NothingRecorded", "build_page_data"]

_NOUN: Final = {"cycling": "ride", "running": "run", "hiking": "hike", "walking": "walk"}
_GARMIN_DEFAULT_ENDINGS: Final = ("Cycling", "Running", "Hiking", "Walking")
_STANDOUT_RATIO: Final = 1.5
_TOUR_SAMPLES: Final = 1_400
_LONGEST_HIKE_SAMPLES: Final = 220
_SAME_SPOT_M: Final = 500.0


class NothingRecorded(LookupError):
    """The warehouse holds no matching activities for the requested year."""


def build_page_data(
    conn: sqlite3.Connection, year: int, config: Config, *, today: date, synced: date | None = None
) -> dict[str, Any]:
    """Collect everything the page draws, ready for JSON.

    ``synced`` is the last day the warehouse covers. It keeps an unfinished year
    from counting days that have not been downloaded yet as days off.
    """
    through = min(date(year, 12, 31), today)
    history = load_activities(conn, config)
    activities = [a for a in history if a.day.year == year and a.day <= through]
    if not activities:
        raise NothingRecorded(f"No rides, runs, hikes or walks found in {year}.")
    if synced:
        through = min(through, max(synced, activities[-1].day))

    show = _Display(config)
    by_sport = {s: [a for a in activities if a.sport == s] for s in SPORTS}
    by_sport = {sport: group for sport, group in by_sport.items() if group}
    index = {a.activity_id: i for i, a in enumerate(activities)}
    tours = [_tour(conn, trip, history, index, show) for trip in _by_length(find_tours(activities))]
    text = {sport: _sport_text(sport, group, history, show) for sport, group in by_sport.items()}
    text["year"] = _year_text(activities, through, show)
    other_tours = [trip for trip in find_tours(history) if trip[0].day.year != year]
    for position, tour in enumerate(tours):
        tour["text"] = _tour_text(tour, other_tours, show, headline=position == 0)

    streak = longest_streak(a.day for a in activities)
    return {
        "year": year,
        "through": through.isoformat(),
        "units": show.labels,
        "totals": {
            "all": show.totals(Totals.of(activities)),
            **{sport: show.totals(Totals.of(group)) for sport, group in by_sport.items()},
        },
        "activities": [_activity(conn, a, history, show) for a in activities],
        "streak": {"start": streak[0].isoformat(), "end": streak[1].isoformat()},
        "race": _race(history, year, through, show),
        "tours": tours,
        "hikes": _hikes(conn, by_sport.get("hiking", []), index, show),
        "text": text,
    }


class _Display:
    """Format warehouse values in the configured units."""

    def __init__(self, config: Config) -> None:
        self._units = config.units
        self.labels = {
            "distance": self._units.distance,
            "distanceWord": "miles" if self._units.distance == "mi" else "km",
            "elevation": self._units.elevation,
            "pace": self._units.pace,
            "speed": "mph" if self._units.distance == "mi" else "km/h",
        }

    def distance(self, meters: float, places: int = 3) -> float:
        return round(meters_to(meters, self._units.distance), places)

    def climb(self, meters: float) -> float:
        return round(meters_to_elev(meters, self._units.elevation), 1)

    def pace_seconds(self, meters: float, seconds: float) -> int | None:
        if meters <= 0 or seconds <= 0:
            return None
        return round(seconds_per_distance(meters / seconds, self._units.pace))

    def totals(self, totals: Totals) -> dict[str, float]:
        return {
            "count": totals.count,
            "distance": self.distance(totals.distance_m),
            "climb": self.climb(totals.climb_m),
            "hours": round(totals.seconds / 3600, 4),
            "days": totals.days,
        }

    def distance_text(self, meters: float, places: int = 0) -> str:
        return f"{self.distance(meters):,.{places}f} {self.labels['distanceWord']}"

    def climb_text(self, meters: float) -> str:
        return f"{self.climb(meters):,.0f} {self.labels['elevation']}"


# ---------------------------------------------------------------------------
# Activities
# ---------------------------------------------------------------------------


def _activity(
    conn: sqlite3.Connection, activity: Activity, history: Sequence[Activity], show: _Display
) -> dict[str, Any]:
    return {
        "sport": activity.sport,
        "date": activity.day.isoformat(),
        "title": _title(activity, history),
        "place": activity.place,
        "distance": show.distance(activity.distance_m),
        "climb": None if activity.climb_m is None else show.climb(activity.climb_m),
        "hours": round(activity.seconds / 3600, 3),
        "pace": show.pace_seconds(activity.distance_m, activity.seconds),
        "route": [_encode(piece) for piece in read_route(conn, activity)],
    }


def _title(activity: Activity, history: Sequence[Activity]) -> str:
    """Prefer the owner's own name for it, then "A to B", then "Springfield ride"."""
    name, place = (activity.name or "").strip(), activity.place
    if name and not (place and name.startswith(place)):
        return name
    finish = place_near(activity.end_at, history) if is_point_to_point(activity) else None
    if place and finish and finish != place:
        return f"{place} to {finish}"
    custom = name.removeprefix(place or "").strip(" -")
    if custom and not custom.endswith(_GARMIN_DEFAULT_ENDINGS):
        return custom
    return f"{place} {_NOUN[activity.sport]}" if place else _NOUN[activity.sport].capitalize()


def _encode(piece: Sequence[LatLon]) -> list[int]:
    """Flatten a path to ``[lon, lat, dlon, dlat, ...]`` in 1e-5 degrees (about a metre)."""
    flat: list[int] = []
    last = (0, 0)
    for lat, lon in piece:
        here = (round(lon * 1e5), round(lat * 1e5))
        flat += (here[0] - last[0], here[1] - last[1])
        last = here
    return flat


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------


def _race(history: Sequence[Activity], year: int, through: date, show: _Display) -> dict[str, Any]:
    """Running cycling totals by day. Earlier years join in only when ``year`` holds the record."""
    rides = [a for a in history if a.sport == "cycling"]
    by_year = totals_by_year(rides)
    if year not in by_year:
        return {"years": [], "passed": None}
    earlier = [other for other in by_year if other < year]
    if "distance_m" not in best_metrics(by_year, year):
        earlier = []
    lines = {other: _running_total(rides, other) for other in (*earlier, year)}
    lines[year] = lines[year][: _day_index(through) + 1]

    passed = None
    if earlier:
        rival = max(earlier, key=lambda other: by_year[other].distance_m)
        target = by_year[rival].distance_m
        crossing = next(i for i, meters in enumerate(lines[year]) if meters > target)
        passed = {"year": rival, "distance": show.distance(target), "day": crossing}
    return {
        "years": [
            {"year": other, "values": [round(show.distance(meters), 1) for meters in values]}
            for other, values in lines.items()
        ],
        "passed": passed,
    }


def _running_total(rides: Iterable[Activity], year: int) -> list[float]:
    daily = [0.0] * 365
    for ride in rides:
        if ride.day.year == year:
            daily[_day_index(ride.day)] += ride.distance_m
    return list(accumulate(daily))


def _day_index(day: date) -> int:
    """Position in a 365-day year, so leap years line up with the rest."""
    if (day.month, day.day) == (2, 29):
        day = day.replace(day=28)
    return (day.replace(year=2001) - date(2001, 1, 1)).days


def _tour(
    conn: sqlite3.Connection,
    trip: Sequence[Activity],
    history: Sequence[Activity],
    index: dict[int, int],
    show: _Display,
) -> dict[str, Any]:
    days = sorted({ride.day for ride in trip})
    stages = [[ride for ride in trip if ride.day == day] for day in days]
    finish = place_near(trip[-1].end_at, history)
    starts = [stage[0].place for stage in stages]

    profile: list[tuple[float, float]] = []
    offset = 0.0
    for ride in trip:
        profile += [
            (offset + distance, height) for distance, height in read_profile(conn, ride.activity_id)
        ]
        offset += ride.distance_m
    step_m = offset / _TOUR_SAMPLES
    return {
        "title": _tour_title(starts[0], finish),
        "start": days[0].isoformat(),
        "end": days[-1].isoformat(),
        **show.totals(Totals.of(trip)),
        "stages": [
            {
                "date": day.isoformat(),
                "from": place,
                "to": arrival,
                "rides": [index[ride.activity_id] for ride in stage],
                **show.totals(Totals.of(stage)),
            }
            for day, stage, place, arrival in zip(
                days, stages, starts, [*starts[1:], finish], strict=True
            )
        ],
        "profile": [round(show.climb(height)) for height in resample(profile, step_m)],
        "step": show.distance(step_m, places=7),
    }


def _hikes(
    conn: sqlite3.Connection, hikes: Sequence[Activity], index: dict[int, int], show: _Display
) -> dict[str, Any]:
    """Elevation along every hike, all sampled at one spacing so they share a scale.

    ``joins`` marks a hike that continues from the last one, such as day two of
    an overnight trip, so both can be drawn as one mountain.
    """
    if not hikes:
        return {"step": 0, "profiles": []}
    step_m = max(hike.distance_m for hike in hikes) / _LONGEST_HIKE_SAMPLES
    profiles: list[dict[str, Any]] = []
    previous: Activity | None = None
    for hike in hikes:
        heights = resample(read_profile(conn, hike.activity_id), step_m) if step_m else []
        if not heights:
            continue
        profiles.append(
            {
                "activity": index[hike.activity_id],
                "heights": [round(show.climb(height)) for height in heights],
                "joins": previous is not None and _picks_up(previous, hike),
            }
        )
        previous = hike
    return {"step": show.distance(step_m, places=7), "profiles": profiles}


def _picks_up(earlier: Activity, later: Activity) -> bool:
    return (
        later.day - earlier.day <= timedelta(days=1)
        and earlier.end_at is not None
        and later.start_at is not None
        and segment_length_m(earlier.end_at, later.start_at) < _SAME_SPOT_M
    )


# ---------------------------------------------------------------------------
# Sentences
# ---------------------------------------------------------------------------


def _year_text(activities: Sequence[Activity], through: date, show: _Display) -> str:
    elapsed = (through - date(through.year, 1, 1)).days + 1
    finished = through == date(through.year, 12, 31)
    first, last = longest_streak(a.day for a in activities)
    monthly: Counter[int] = Counter()
    for activity in activities:
        monthly[activity.day.month] += activity.distance_m
    month, meters = monthly.most_common(1)[0]
    sentences = [f"Out of {elapsed}{'' if finished else ' so far'}."]
    if last > first:
        sentences.append(
            f"The longest streak was {(last - first).days + 1} days, {_span(first, last)}."
        )
    sentences.append(
        f"{date(2001, month, 1):%B} was the biggest month, with {show.distance_text(meters)}."
    )
    return " ".join(sentences)


def _sport_text(
    sport: str, group: Sequence[Activity], history: Sequence[Activity], show: _Display
) -> str:
    by_year = totals_by_year(a for a in history if a.sport == sport)
    sentences = _milestone(sport, by_year, group[0].day.year, show)
    if sport == "cycling":
        return sentences
    longest = max(group, key=lambda a: a.distance_m)
    size = show.distance_text(longest.distance_m, 1)
    if sport == "hiking" and longest.climb_m:
        size += f" and {show.climb_text(longest.climb_m)} of climbing"
    if longest.place:
        size += f" in {longest.place}"
    count = f"{_count(len(group), _NOUN[sport])}, "
    superlative = "" if len(group) == 1 else "the longest "
    return f"{sentences} {count}{superlative}{size} on {_date(longest.day)}.".strip()


def _milestone(sport: str, by_year: dict[int, Totals], year: int, show: _Display) -> str:
    miles = show.labels["distanceWord"]
    words = {
        "distance_m": miles,
        "seconds": "hours",
        "count": f"{_NOUN[sport]}s",
        "climb_m": "climbing",
    }
    best = [words[metric] for metric in best_metrics(by_year, year)]
    if best:
        return f"The most {_join(best)} of any year on record, going back to {min(by_year)}."
    before = by_year.get(year - 1)
    if before and before.distance_m:
        ratio = by_year[year].distance_m / before.distance_m
        if ratio >= _STANDOUT_RATIO:
            return f"{f'{ratio:.1f}'.removesuffix('.0')} times as many {miles} as {year - 1}."
    return ""


def _tour_title(start: str | None, finish: str | None) -> str:
    if start and finish and start != finish:
        return f"{start} to {finish}"
    return f"Bike trip from {start or finish}" if start or finish else "Bike trip"


def _tour_text(
    tour: dict[str, Any],
    others: Sequence[Sequence[Activity]],
    show: _Display,
    *,
    headline: bool,
) -> str:
    """Describe a tour. The headline tour already shows its distance in large type."""
    dates = _span(date.fromisoformat(tour["start"]), date.fromisoformat(tour["end"]))
    climbing = f"{tour['climb']:,.0f} {show.labels['elevation']} of climbing"
    if headline:
        sentence = f"{tour['days']} days, {dates}, with {climbing}."
        longest_other = max((sum(r.distance_m for r in trip) for trip in others), default=0)
        if len(others) >= 2 and tour["distance"] > show.distance(longest_other):
            sentence += " It's your longest bike trip on record."
        return sentence
    stops = [stage["from"] for stage in tour["stages"][1:]]
    stops = [stop for stop in dict.fromkeys(stops) if stop and stop not in tour["title"]]
    via = f", by way of {_join(stops)}" if stops else ""
    miles = f"{tour['distance']:,.0f} {show.labels['distanceWord']}"
    return f"{miles} in {tour['days']} days, {dates}{via}, with {climbing}."


def _by_length(trips: Sequence[Sequence[Activity]]) -> list[Sequence[Activity]]:
    return sorted(trips, key=lambda trip: -sum(ride.distance_m for ride in trip))


def _date(day: date) -> str:
    return f"{day:%B} {day.day}"


def _span(first: date, last: date) -> str:
    return f"{_date(first)} to {last.day if first.month == last.month else _date(last)}"


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _join(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"
