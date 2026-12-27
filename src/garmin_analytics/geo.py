"""Route geometry shared by the dashboard maps and the year-in-review page.

Points are ``(lat, lon)`` tuples in degrees; lengths and tolerances are metres.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from itertools import pairwise
from typing import Any

__all__ = [
    "LatLon",
    "parse_path_json",
    "segment_length_m",
    "simplify_path",
    "split_at_gaps",
]

LatLon = tuple[float, float]

_METERS_PER_DEGREE = 111_195.0


def parse_path_json(blob: Any) -> list[LatLon]:  # noqa: PLR0912 -- shape-tolerant parser
    """Parse the upstream ``activity_path.path_json`` value.

    Garmin-health-data writes one of these shapes here:

    * a JSON list of ``[lon, lat]`` pairs,
    * a JSON list of ``[lat, lon]`` pairs, or
    * a JSON list of dicts like ``[{"lat": ..., "lon": ...}, ...]``.

    We accept either, plus dicts that use ``latitude`` / ``longitude``
    spelled out. Returns an empty list on any parse failure.
    """
    if blob is None:
        return []
    try:
        data = json.loads(blob) if isinstance(blob, (str, bytes, bytearray)) else blob
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []

    out: list[LatLon] = []
    for item in data:
        lat: float | None = None
        lon: float | None = None
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                v0 = float(item[0])
                v1 = float(item[1])
            except (TypeError, ValueError):
                continue
            # garmin-health-data writes [lon, lat] (GeoJSON convention).
            # Try that first; fall back to [lat, lon] if v0 is outside lat range.
            if -180.0 <= v0 <= 180.0 and -90.0 <= v1 <= 90.0:
                lon, lat = v0, v1
            elif -90.0 <= v0 <= 90.0 and -180.0 <= v1 <= 180.0:
                lat, lon = v0, v1
            else:
                continue
        elif isinstance(item, dict):
            for k in ("lat", "latitude"):
                if k in item and item[k] is not None:
                    try:
                        lat = float(item[k])
                    except (TypeError, ValueError):
                        lat = None
                    break
            for k in ("lon", "lng", "longitude"):
                if k in item and item[k] is not None:
                    try:
                        lon = float(item[k])
                    except (TypeError, ValueError):
                        lon = None
                    break
        if lat is None or lon is None:
            continue
        if not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        out.append((lat, lon))
    return out


def segment_length_m(start: LatLon, end: LatLon) -> float:
    """Great-circle distance in metres between a segment's two endpoints."""
    lat1, lon1 = start
    lat2, lon2 = end
    radius_m = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * radius_m * math.asin(min(1.0, math.sqrt(a)))


def split_at_gaps(points: Sequence[LatLon], *, max_gap_m: float) -> list[list[LatLon]]:
    """Break a path wherever GPS dropped out, so no straight line bridges the gap.

    Pieces left with a single point cannot be drawn and are dropped.
    """
    if not points:
        return []
    pieces = [[points[0]]]
    for previous, current in pairwise(points):
        if segment_length_m(previous, current) > max_gap_m:
            pieces.append([])
        pieces[-1].append(current)
    return [piece for piece in pieces if len(piece) > 1]


def simplify_path(points: Sequence[LatLon], *, tolerance_m: float) -> list[LatLon]:
    """Drop points that sit within about ``tolerance_m`` of the line (Douglas-Peucker)."""
    if len(points) <= 2:
        return list(points)
    lon_scale = _METERS_PER_DEGREE * math.cos(math.radians(points[0][0]))
    xy = [(lon * lon_scale, lat * _METERS_PER_DEGREE) for lat, lon in points]

    # Recordings hold one point per second. Thinning first keeps long stops and
    # slow climbs from dominating the quadratic worst case below.
    kept = [0]
    for i in range(1, len(xy) - 1):
        if math.dist(xy[i], xy[kept[-1]]) >= tolerance_m / 2:
            kept.append(i)
    kept.append(len(xy) - 1)

    wanted = {kept[0], kept[-1]}
    pending = [(0, len(kept) - 1)]
    while pending:
        first, last = pending.pop()
        worst, worst_at = tolerance_m, None
        for i in range(first + 1, last):
            offset = _distance_to_line(xy[kept[i]], xy[kept[first]], xy[kept[last]])
            if offset > worst:
                worst, worst_at = offset, i
        if worst_at is not None:
            wanted.add(kept[worst_at])
            pending += [(first, worst_at), (worst_at, last)]
    return [points[i] for i in sorted(wanted)]


def _distance_to_line(
    point: tuple[float, float], start: tuple[float, float], end: tuple[float, float]
) -> float:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if length == 0:  # A loop back to the same spot has no line to measure against.
        return math.dist(point, start)
    return abs((point[0] - start[0]) * dy - (point[1] - start[1]) * dx) / length
