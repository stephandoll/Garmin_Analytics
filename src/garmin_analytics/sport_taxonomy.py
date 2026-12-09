"""Sport / sub-sport classification into families.

Garmin tags activities with both a top-level `sport` and a more granular
`subSport`. Two rides with `sport='cycling'` can be a 90-minute road
race outdoors and a 45-minute Zwift workout indoors — comparing them
side-by-side as "similar activities" produces nonsense.

This module turns the (sport, subSport) pair into one of seven
**families** that the rest of the codebase uses for similarity matching,
weather skipping, and pace-vs-power decisions:

| Family               | Typical Garmin (sport, subSport) values     |
|----------------------|---------------------------------------------|
| road_cycling         | cycling/road, cycling/cyclocross            |
| gravel_cycling       | cycling/gravel, cycling/mountain            |
| indoor_cycling       | cycling/indoor_cycling, cycling/virtual_ride |
| road_running         | running/street, running/track               |
| trail_running        | running/trail                               |
| treadmill_running    | running/treadmill                           |
| other                | anything we don't have rules for            |

Indoor families have ``is_indoor=True`` so callers skip the weather
backfill and prefer power/HR drift over GPS pace when comparing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

__all__ = [
    "SPORT_FAMILIES",
    "Family",
    "FamilyInfo",
    "classify",
    "family_for",
    "is_indoor",
]


Family = Literal[
    "road_cycling",
    "gravel_cycling",
    "indoor_cycling",
    "road_running",
    "trail_running",
    "treadmill_running",
    "other",
]


@dataclass(frozen=True, slots=True)
class FamilyInfo:
    family: Family
    base_sport: str  # "cycling" | "running" | "other"
    is_indoor: bool


SPORT_FAMILIES: Final[dict[Family, FamilyInfo]] = {
    "road_cycling": FamilyInfo("road_cycling", "cycling", False),
    "gravel_cycling": FamilyInfo("gravel_cycling", "cycling", False),
    "indoor_cycling": FamilyInfo("indoor_cycling", "cycling", True),
    "road_running": FamilyInfo("road_running", "running", False),
    "trail_running": FamilyInfo("trail_running", "running", False),
    "treadmill_running": FamilyInfo("treadmill_running", "running", True),
    "other": FamilyInfo("other", "other", False),
}


# (sport_lower, subSport_lower) → family. Order matters only for
# completeness; lookups are O(1).
_RULES: Final[dict[tuple[str, str | None], Family]] = {
    # cycling
    ("cycling", "road"): "road_cycling",
    ("cycling", "cyclocross"): "road_cycling",
    ("cycling", "road_cycling"): "road_cycling",
    ("cycling", "gravel"): "gravel_cycling",
    ("cycling", "mountain"): "gravel_cycling",
    ("cycling", "gravel_cycling"): "gravel_cycling",
    ("cycling", "mountain_biking"): "gravel_cycling",
    ("cycling", "indoor_cycling"): "indoor_cycling",
    ("cycling", "virtual_ride"): "indoor_cycling",
    ("cycling", "spin"): "indoor_cycling",
    ("cycling", None): "road_cycling",  # default cycling → road
    # Garmin Connect's newer flattened "sport" labels (no sub_sport):
    # these activities arrive in the warehouse with sport like
    # "road_biking" instead of ("cycling", "road"). Treat as first-class.
    ("road_biking", None): "road_cycling",
    ("road_cycling", None): "road_cycling",
    ("mountain_biking", None): "gravel_cycling",
    ("gravel_cycling", None): "gravel_cycling",
    ("cyclocross", None): "road_cycling",
    ("indoor_cycling", None): "indoor_cycling",
    ("virtual_ride", None): "indoor_cycling",
    ("e_bike_mountain", None): "gravel_cycling",
    ("e_bike_fitness", None): "road_cycling",
    # running
    ("running", "street"): "road_running",
    ("running", "track"): "road_running",
    ("running", "road"): "road_running",
    ("running", "trail"): "trail_running",
    ("running", "trail_running"): "trail_running",
    ("running", "treadmill"): "treadmill_running",
    ("running", "indoor_running"): "treadmill_running",
    ("running", None): "road_running",  # default running → road
    # Garmin Connect flattened running sports.
    ("road_running", None): "road_running",
    ("trail_running", None): "trail_running",
    ("treadmill_running", None): "treadmill_running",
    ("street_running", None): "road_running",
    ("track_running", None): "road_running",
}


def family_for(sport: str | None, sub_sport: str | None = None) -> Family:
    """Return the family for a (sport, subSport) pair.

    Lookups are case-insensitive. Unknown sports fall back to ``"other"``.
    """
    if sport is None:
        return "other"
    sport_l = sport.strip().lower()
    sub_l = sub_sport.strip().lower() if sub_sport else None

    if (sport_l, sub_l) in _RULES:
        return _RULES[(sport_l, sub_l)]
    if (sport_l, None) in _RULES:
        return _RULES[(sport_l, None)]
    return "other"


def classify(sport: str | None, sub_sport: str | None = None) -> FamilyInfo:
    """Return the :class:`FamilyInfo` for a (sport, subSport) pair."""
    return SPORT_FAMILIES[family_for(sport, sub_sport)]


def is_indoor(sport: str | None, sub_sport: str | None = None) -> bool:
    """True when the family is indoor (skip weather, prefer power-based comparisons)."""
    return classify(sport, sub_sport).is_indoor
