"""Estimate Garmin course paved/unpaved distance from OpenStreetMap."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime
from itertools import pairwise
from typing import Any

from . import db as db_mod
from .config import Config, load_config
from .timeutil import UTC

__all__ = [
    "SurfaceEstimate",
    "backfill_course_surfaces",
    "course_payload_has_surface_info",
    "estimate_course_surface_from_osm",
    "main",
    "merge_surface_estimate",
]

_DEFAULT_ENDPOINT = "https://overpass-api.de/api/interpreter"
_USER_AGENT = "Garmin_Analytics/0.1 course-surface-backfill"
_MAX_OVERPASS_POINTS_PER_REQUEST = 80
_MAX_ROUTE_INTERVALS = 80
_MIN_INTERVAL_SPACING_M = 500.0
_PAVED_SURFACES = {
    "asphalt",
    "chipseal",
    "concrete",
    "concrete:lanes",
    "concrete:plates",
    "paved",
    "paving_stones",
    "sett",
}
_UNPAVED_SURFACES = {
    "compacted",
    "dirt",
    "earth",
    "fine_gravel",
    "grass",
    "gravel",
    "ground",
    "mud",
    "pebblestone",
    "sand",
    "unpaved",
    "woodchips",
}
_PAVED_HIGHWAYS = {
    "cycleway",
    "living_street",
    "motorway",
    "primary",
    "residential",
    "secondary",
    "service",
    "tertiary",
    "trunk",
    "unclassified",
}
_UNPAVED_HIGHWAYS = {"bridleway", "track"}
_SURFACE_KEYS = {
    "unpavedpercentage",
    "unpavedpercent",
    "unpavedpct",
    "percentunpaved",
    "pavedpercentage",
    "pavedpercent",
    "pavedpct",
    "percentpaved",
    "unpaveddistance",
    "unpaveddistancem",
    "unpaveddistancemeter",
    "unpaveddistancemeters",
    "paveddistance",
    "paveddistancem",
    "paveddistancemeter",
    "paveddistancemeters",
    "osmsurfaceestimate",
}


@dataclass(frozen=True, slots=True)
class SurfaceEstimate:
    """Paved/unpaved distance estimate for a course."""

    unpaved_distance_m: float
    paved_distance_m: float
    unknown_distance_m: float
    unpaved_pct: float
    paved_pct: float
    unknown_pct: float
    sample_count: int
    classified_sample_count: int
    radius_m: float
    source: str = "osm_overpass"


def course_payload_has_surface_info(raw: dict[str, Any]) -> bool:
    """Return true when a Garmin course payload already has surface fields."""
    return _payload_has_surface_key(raw)


def estimate_course_surface_from_osm(
    raw: dict[str, Any],
    *,
    endpoint: str = _DEFAULT_ENDPOINT,
    radius_m: int = 30,
    timeout_sec: int = 30,
    fetcher: Callable[[str, str, int], dict[str, Any]] | None = None,
) -> SurfaceEstimate | None:
    """Estimate course surface by matching route samples to nearby OSM ways."""

    route = _extract_route_points(raw)
    intervals = _route_intervals(route)
    if not intervals:
        return None

    ways = _fetch_osm_ways(
        intervals,
        endpoint=endpoint,
        radius_m=radius_m,
        timeout_sec=timeout_sec,
        fetcher=fetcher,
    )
    if not ways:
        return None

    unpaved = 0.0
    paved = 0.0
    unknown = 0.0
    classified = 0
    for interval in intervals:
        surface = _nearest_way_surface(interval, ways, radius_m=float(radius_m))
        distance = float(interval["distance_m"])
        if surface == "unpaved":
            unpaved += distance
            classified += 1
        elif surface == "paved":
            paved += distance
            classified += 1
        else:
            unknown += distance

    total = unpaved + paved + unknown
    if total <= 0:
        return None
    return SurfaceEstimate(
        unpaved_distance_m=unpaved,
        paved_distance_m=paved,
        unknown_distance_m=unknown,
        unpaved_pct=100.0 * unpaved / total,
        paved_pct=100.0 * paved / total,
        unknown_pct=100.0 * unknown / total,
        sample_count=len(intervals),
        classified_sample_count=classified,
        radius_m=float(radius_m),
    )


def merge_surface_estimate(raw: dict[str, Any], estimate: SurfaceEstimate) -> dict[str, Any]:
    """Return a copy of raw course JSON with OSM surface fields attached."""

    merged = dict(raw)
    estimated_at = datetime.now(tz=UTC).isoformat()
    merged["unpavedPercentage"] = round(estimate.unpaved_pct, 3)
    merged["pavedPercentage"] = round(estimate.paved_pct, 3)
    merged["unpavedDistanceMeter"] = round(estimate.unpaved_distance_m, 3)
    merged["pavedDistanceMeter"] = round(estimate.paved_distance_m, 3)
    merged["surfaceSource"] = estimate.source
    merged["surfaceEstimatedAt"] = estimated_at
    merged["osmSurfaceEstimate"] = {
        **asdict(estimate),
        "estimated_at": estimated_at,
    }
    return merged


def backfill_course_surfaces(
    *,
    config: Config | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    course_ids: Iterable[str] | None = None,
    dry_run: bool = False,
    estimator: Callable[..., SurfaceEstimate | None] = estimate_course_surface_from_osm,
) -> dict[str, Any]:
    """Estimate and persist missing OSM surface data for existing courses."""

    cfg = config or load_config()
    ids = sorted({str(course_id) for course_id in course_ids or [] if str(course_id).strip()})
    if not cfg.db_path.is_file():
        return _backfill_result("missing_db", [], [], [], [f"database not found: {cfg.db_path}"])

    updated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    unavailable: list[dict[str, Any]] = []
    errors: list[str] = []

    with db_mod.open_writer(cfg.db_path) as conn:
        if not _table_exists(conn, "garmin_course_detail"):
            return _backfill_result("missing_table", [], [], [], ["garmin_course_detail missing"])
        rows = _select_course_rows(conn, start_date=start_date, end_date=end_date, course_ids=ids)
        for row in rows:
            course_id = str(row["course_id"])
            raw = _json_dict(row["raw_json"])
            if course_payload_has_surface_info(raw):
                skipped.append({"course_id": course_id, "reason": "already_has_surface"})
                continue
            try:
                estimate = estimator(
                    raw,
                    endpoint=cfg.training_plans.course_surface_osm_endpoint,
                    radius_m=cfg.training_plans.course_surface_osm_radius_m,
                    timeout_sec=cfg.training_plans.course_surface_osm_timeout_sec,
                )
            except Exception as exc:
                errors.append(f"course {course_id}: {type(exc).__name__}: {exc}")
                continue
            if estimate is None:
                unavailable.append({"course_id": course_id, "reason": "no_osm_match"})
                continue
            if not dry_run:
                conn.execute(
                    """
                    UPDATE garmin_course_detail
                    SET raw_json = ?
                    WHERE source = ? AND course_id = ?
                    """,
                    (
                        json.dumps(
                            merge_surface_estimate(raw, estimate), sort_keys=True, default=str
                        ),
                        row["source"],
                        course_id,
                    ),
                )
            updated.append({"course_id": course_id, **asdict(estimate)})

    status = "ok" if not errors else "partial" if updated else "error"
    if dry_run and status == "ok":
        status = "dry_run"
    return _backfill_result(status, updated, skipped, unavailable, errors)


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="garmin-course-surface-backfill",
        description=(
            "Estimate missing surfaces using OpenStreetMap contributors' data "
            "(https://www.openstreetmap.org/copyright). This manual command can send "
            "sampled coordinates to Overpass even when automatic lookup is disabled."
        ),
    )
    parser.add_argument("--start-date", default=None, help="Inclusive event date YYYY-MM-DD.")
    parser.add_argument("--end-date", default=None, help="Inclusive event date YYYY-MM-DD.")
    parser.add_argument("--course-id", action="append", default=[], help="Course ID to backfill.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Skip saving estimates, not the Overpass requests."
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    start = date.fromisoformat(args.start_date) if args.start_date else None
    end = date.fromisoformat(args.end_date) if args.end_date else None
    result = backfill_course_surfaces(
        start_date=start,
        end_date=end,
        course_ids=args.course_id,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 1 if result.get("status") == "error" else 0


def _backfill_result(
    status: str,
    updated: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    unavailable: list[dict[str, Any]],
    errors: list[str],
) -> dict[str, Any]:
    return {
        "status": status,
        "updated_count": len(updated),
        "skipped_count": len(skipped),
        "unavailable_count": len(unavailable),
        "updated": updated,
        "skipped": skipped,
        "unavailable": unavailable,
        "errors": errors,
    }


def _select_course_rows(
    conn: sqlite3.Connection,
    *,
    start_date: date | None,
    end_date: date | None,
    course_ids: list[str],
) -> list[sqlite3.Row]:
    params: list[Any] = []
    if start_date is not None or end_date is not None:
        sql = """
            SELECT DISTINCT c.*
            FROM garmin_course_detail c
            JOIN garmin_calendar_event e
              ON e.source = c.source AND e.course_id = c.course_id
            WHERE 1=1
        """
        if start_date is not None:
            sql += " AND e.event_date >= ?"
            params.append(start_date.isoformat())
        if end_date is not None:
            sql += " AND e.event_date <= ?"
            params.append(end_date.isoformat())
    else:
        sql = "SELECT c.* FROM garmin_course_detail c WHERE 1=1"
    if course_ids:
        placeholders = ", ".join("?" for _ in course_ids)
        sql += f" AND c.course_id IN ({placeholders})"
        params.extend(course_ids)
    sql += " ORDER BY c.course_id"
    return list(conn.execute(sql, params))


def _fetch_osm_ways(
    intervals: list[dict[str, float]],
    *,
    endpoint: str,
    radius_m: int,
    timeout_sec: int,
    fetcher: Callable[[str, str, int], dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    fetch = fetcher or _post_overpass
    ways: dict[int, dict[str, Any]] = {}
    for idx in range(0, len(intervals), _MAX_OVERPASS_POINTS_PER_REQUEST):
        chunk = intervals[idx : idx + _MAX_OVERPASS_POINTS_PER_REQUEST]
        query = _overpass_query(chunk, radius_m=radius_m, timeout_sec=timeout_sec)
        payload = fetch(endpoint, query, timeout_sec)
        for element in payload.get("elements", []):
            if isinstance(element, dict) and element.get("type") == "way" and "geometry" in element:
                way_id = int(element.get("id") or 0)
                if way_id:
                    ways[way_id] = element
        if idx + _MAX_OVERPASS_POINTS_PER_REQUEST < len(intervals):
            time.sleep(1.0)
    return list(ways.values())


def _overpass_query(points: list[dict[str, float]], *, radius_m: int, timeout_sec: int) -> str:
    around = "\n".join(
        f'  way(around:{int(radius_m)},{point["lat"]:.7f},{point["lon"]:.7f})["highway"];'
        for point in points
    )
    return f"[out:json][timeout:{int(timeout_sec)}];\n(\n{around}\n);\nout tags geom;"


def _post_overpass(endpoint: str, query: str, timeout_sec: int) -> dict[str, Any]:
    data = urllib.parse.urlencode({"data": query}).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=data,
        headers={"User-Agent": _USER_AGENT},
        method="POST",
    )
    attempts = 3
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=timeout_sec) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == attempts - 1:
                raise
            retry_after = _retry_after_seconds(exc, attempt)
            time.sleep(retry_after)
    raise RuntimeError("unreachable Overpass retry state")


def _retry_after_seconds(exc: urllib.error.HTTPError, attempt: int) -> float:
    raw = exc.headers.get("Retry-After") if exc.headers else None
    if raw is not None:
        try:
            return min(60.0, max(1.0, float(raw)))
        except ValueError:
            pass
    return float(10 * (attempt + 1))


def _nearest_way_surface(
    point: dict[str, float],
    ways: list[dict[str, Any]],
    *,
    radius_m: float,
) -> str | None:
    best: tuple[float, str | None] | None = None
    for way in ways:
        surface = _classify_way_surface(way.get("tags") or {})
        geometry = way.get("geometry")
        if not isinstance(geometry, list) or len(geometry) < 2:
            continue
        for a, b in pairwise(geometry):
            dist = _point_segment_distance_m(point, a, b)
            if dist is None:
                continue
            if best is None or dist < best[0]:
                best = (dist, surface)
    if best is None or best[0] > radius_m:
        return None
    return best[1]


def _classify_way_surface(tags: dict[str, Any]) -> str | None:
    surface = str(tags.get("surface") or "").strip().lower()
    result: str | None = None
    if surface in _PAVED_SURFACES:
        result = "paved"
    elif surface in _UNPAVED_SURFACES:
        result = "unpaved"
    else:
        tracktype = str(tags.get("tracktype") or "").strip().lower()
        if tracktype == "grade1":
            result = "paved"
        elif tracktype in {"grade2", "grade3", "grade4", "grade5"}:
            result = "unpaved"
        else:
            highway = str(tags.get("highway") or "").strip().lower()
            if highway in _PAVED_HIGHWAYS:
                result = "paved"
            elif highway in _UNPAVED_HIGHWAYS:
                result = "unpaved"
    return result


def _extract_route_points(payload: dict[str, Any]) -> list[dict[str, float]]:
    candidates: list[list[dict[str, float]]] = []
    for values in _iter_nested_lists(
        payload, {"geoPoints", "trackPoints", "routePoints", "points"}
    ):
        points = [_normalize_route_point(item) for item in values]
        clean = [point for point in points if point is not None]
        if len(clean) >= 3:
            candidates.append(_ensure_route_distances(clean))
    return max(candidates, key=len) if candidates else []


def _iter_nested_lists(payload: Any, preferred_keys: set[str]) -> list[list[Any]]:
    out: list[tuple[int, list[Any]]] = []
    seen: set[int] = set()

    def walk(value: Any, key: str | None = None) -> None:
        if isinstance(value, list):
            ident = id(value)
            if ident in seen:
                return
            seen.add(ident)
            out.append((0 if key in preferred_keys else 1, value))
            for child in value:
                walk(child)
        elif isinstance(value, dict):
            for child_key, child in value.items():
                walk(child, str(child_key))

    walk(payload)
    return [values for _, values in sorted(out, key=lambda item: item[0])]


def _normalize_route_point(item: Any) -> dict[str, float] | None:
    if isinstance(item, dict):
        lat = _maybe_float(
            _pick(item, ("lat", "latitude", "latitudeInDegree", "latitudeInDegrees"))
        )
        lon = _maybe_float(
            _pick(item, ("lon", "lng", "longitude", "longitudeInDegree", "longitudeInDegrees"))
        )
        distance_m = _maybe_float(_pick(item, ("distance_m", "distance", "distanceMeter")))
    elif isinstance(item, (list, tuple)) and len(item) >= 2:
        first = _maybe_float(item[0])
        second = _maybe_float(item[1])
        if first is None or second is None:
            return None
        if -180.0 <= first <= 180.0 and -90.0 <= second <= 90.0:
            lon, lat = first, second
        else:
            lat, lon = first, second
        distance_m = _maybe_float(item[3]) if len(item) >= 4 else None
    else:
        return None
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    out = {"lat": float(lat), "lon": float(lon)}
    if distance_m is not None and math.isfinite(distance_m):
        out["distance_m"] = float(distance_m)
    return out


def _ensure_route_distances(points: list[dict[str, float]]) -> list[dict[str, float]]:
    if all("distance_m" in point for point in points):
        return points
    out: list[dict[str, float]] = []
    distance = 0.0
    previous: dict[str, float] | None = None
    for point in points:
        item = dict(point)
        if previous is not None:
            distance += _haversine_m(previous["lat"], previous["lon"], point["lat"], point["lon"])
        item["distance_m"] = distance
        out.append(item)
        previous = point
    return out


def _route_intervals(points: list[dict[str, float]]) -> list[dict[str, float]]:
    if len(points) < 3:
        return []
    total_distance = max(point.get("distance_m", 0.0) for point in points)
    spacing = max(_MIN_INTERVAL_SPACING_M, total_distance / max(1, _MAX_ROUTE_INTERVALS))
    sampled = [points[0]]
    last_distance = points[0].get("distance_m", 0.0)
    for point in points[1:]:
        distance = point.get("distance_m", 0.0)
        if distance - last_distance >= spacing:
            sampled.append(point)
            last_distance = distance
    if sampled[-1] is not points[-1]:
        sampled.append(points[-1])

    intervals: list[dict[str, float]] = []
    for a, b in pairwise(sampled):
        distance = max(0.0, b.get("distance_m", 0.0) - a.get("distance_m", 0.0))
        if distance <= 0:
            continue
        intervals.append(
            {
                "lat": (a["lat"] + b["lat"]) / 2.0,
                "lon": (a["lon"] + b["lon"]) / 2.0,
                "distance_m": distance,
            }
        )
    return intervals


def _point_segment_distance_m(
    point: dict[str, float],
    a: dict[str, Any],
    b: dict[str, Any],
) -> float | None:
    alat = _maybe_float(a.get("lat"))
    alon = _maybe_float(a.get("lon"))
    blat = _maybe_float(b.get("lat"))
    blon = _maybe_float(b.get("lon"))
    if None in (alat, alon, blat, blon):
        return None
    lat0 = point["lat"]
    meters_per_lat = 111_320.0
    meters_per_lon = 111_320.0 * math.cos(math.radians(lat0))
    px, py = point["lon"] * meters_per_lon, point["lat"] * meters_per_lat
    ax, ay = float(alon) * meters_per_lon, float(alat) * meters_per_lat
    bx, by = float(blon) * meters_per_lon, float(blat) * meters_per_lat
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom <= 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    closest_x = ax + t * dx
    closest_y = ay + t * dy
    return math.hypot(px - closest_x, py - closest_y)


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def _payload_has_surface_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, child in value.items():
            if _normalized_key(str(key)) in _SURFACE_KEYS:
                return True
            if _payload_has_surface_key(child):
                return True
    elif isinstance(value, list):
        return any(_payload_has_surface_key(child) for child in value)
    return False


def _json_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _pick(mapping: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _maybe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalized_key(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
