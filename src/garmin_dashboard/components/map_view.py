"""GPS route renderer for the Activity Browser detail view.

Renders the line of an activity's GPS path as a coloured polyline on a
map. Color encodes a per-point metric (speed by default; user can
toggle to heart rate or power) so visual scans show pacing / effort
distribution at a glance.

The component is graceful by design:

* It works against the upstream ``activity_path`` table (with a
  ``path_json`` array of ``[lon, lat, ...]`` or ``[lat, lon, ...]`` records)
  when available.
* It falls back to the activity's ``start_lat`` / ``start_lon`` marker
  when there is no detailed path.
* For activities with no GPS at all (e.g. indoor cycling), it returns
  a plain "no GPS available" message and writes nothing to the page.

We deliberately use pydeck (bundled with Streamlit, no API key needed)
rather than folium so the dashboard runs out of the box on any
``pip install -e .[dashboard]`` install.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

try:  # pragma: no cover - pydeck is bundled with streamlit
    import pydeck as pdk
except ImportError:  # pragma: no cover
    pdk = None  # type: ignore[assignment]

import streamlit as st

__all__ = [
    "ROUTE_HEATMAP_AGGREGATION_VERSION",
    "ROUTE_HEATMAP_COORD_PRECISION",
    "ROUTE_HEATMAP_MAX_POINTS_PER_ACTIVITY",
    "MapData",
    "PathPoint",
    "RouteActivityPath",
    "RouteHeatmapData",
    "RouteHeatmapSegment",
    "build_route_heatmap_data",
    "load_activity_path",
    "render_activity_map",
    "render_combined_course_route_map",
    "render_course_route_map",
    "render_route_heatmap",
    "route_points_to_map_data",
]


ColorMetric = Literal["speed", "heart_rate", "power"]
_METRIC_LABELS: dict[ColorMetric, str] = {
    "speed": "Speed",
    "heart_rate": "Heart rate",
    "power": "Power",
}

# Bump when the segment aggregation shape changes so disk-persisted Streamlit
# caches rebuild. v2 added per-segment length and sample-activity metadata.
ROUTE_HEATMAP_AGGREGATION_VERSION = 2
ROUTE_HEATMAP_COORD_PRECISION = 4
ROUTE_HEATMAP_MAX_POINTS_PER_ACTIVITY = 1500

_SegmentKey = tuple[tuple[float, float], tuple[float, float]]
_SegmentSample = tuple[int | None, str | None, str | None]


@dataclass(frozen=True, slots=True)
class PathPoint:
    """A single recorded GPS sample for an activity."""

    lat: float
    lon: float
    speed_mps: float | None = None
    heart_rate: float | None = None
    power: float | None = None
    altitude_m: float | None = None


@dataclass(frozen=True, slots=True)
class MapData:
    """The shaped data the renderer needs to draw a route."""

    points: tuple[PathPoint, ...]
    start_lat: float | None
    start_lon: float | None
    has_path: bool


@dataclass(frozen=True, slots=True)
class RouteActivityPath:
    """One activity's GPS path plus the metadata a segment needs to cite it."""

    activity_id: int | None
    sport: str | None
    sub_sport: str | None
    path_json: Any


@dataclass(frozen=True, slots=True)
class RouteHeatmapSegment:
    """A quantized route segment with a frequency count."""

    start_lat: float
    start_lon: float
    end_lat: float
    end_lon: float
    count: int
    length_m: float = 0.0
    sample_activity_id: int | None = None
    sample_sport: str | None = None
    sample_sub_sport: str | None = None


@dataclass(frozen=True, slots=True)
class RouteHeatmapData:
    """Frequency-weighted route geometry for one sport and period."""

    sport: str
    period_label: str
    year: int | None
    segments: tuple[RouteHeatmapSegment, ...]
    activity_count: int
    gps_activity_count: int
    max_frequency: int

    @property
    def has_segments(self) -> bool:
        return bool(self.segments)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    found = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=? LIMIT 1",
            (name,),
        ).fetchone()
        is not None
    )
    if not found and name.startswith("v_"):
        try:
            from garmin_analytics.db_compat_views import ensure_compat_views

            ensure_compat_views(conn)
            found = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=? LIMIT 1",
                    (name,),
                ).fetchone()
                is not None
            )
        except Exception:
            pass
    return found


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1].lower() for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _parse_path_json(blob: Any) -> list[tuple[float, float]]:  # noqa: PLR0912 -- shape-tolerant parser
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

    out: list[tuple[float, float]] = []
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


def _start_lat_lon(conn: sqlite3.Connection, activity_id: int) -> tuple[float | None, float | None]:
    if not _has_table(conn, "v_activity"):
        return None, None
    row = conn.execute(
        "SELECT start_lat, start_lon FROM v_activity WHERE activity_id = ? LIMIT 1",
        (activity_id,),
    ).fetchone()
    if row is None:
        return None, None
    lat, lon = row[0], row[1]
    return (None if lat is None else float(lat), None if lon is None else float(lon))


def load_activity_path(conn: sqlite3.Connection, activity_id: int) -> MapData:
    """Build a :class:`MapData` for ``activity_id``.

    Reads ``activity_path.path_json`` when present, and merges per-point
    telemetry (heart_rate / power / speed) from ``activity_ts_metric``
    when both tables have matching row counts. When the path table is
    missing or empty, falls back to the activity's recorded start point.
    """
    points: list[PathPoint] = []
    start_lat, start_lon = _start_lat_lon(conn, activity_id)
    has_path = False

    if _has_table(conn, "activity_path"):
        cols = _columns(conn, "activity_path")
        path_col = next(
            (c for c in ("path_json", "points_json", "points") if c in cols),
            None,
        )
        if path_col:
            row = conn.execute(
                f'SELECT "{path_col}" FROM activity_path WHERE activity_id = ? LIMIT 1',
                (activity_id,),
            ).fetchone()
            if row is not None:
                latlon = _parse_path_json(row[0])
                if latlon:
                    has_path = True
                    telemetry = _read_telemetry(conn, activity_id, n=len(latlon))
                    for i, (lat, lon) in enumerate(latlon):
                        t = telemetry[i] if i < len(telemetry) else (None, None, None, None)
                        speed_mps, heart_rate, power, altitude_m = t
                        points.append(
                            PathPoint(
                                lat=lat,
                                lon=lon,
                                speed_mps=speed_mps,
                                heart_rate=heart_rate,
                                power=power,
                                altitude_m=altitude_m,
                            )
                        )

    if not points and start_lat is not None and start_lon is not None:
        points.append(PathPoint(lat=start_lat, lon=start_lon))

    return MapData(
        points=tuple(points),
        start_lat=start_lat,
        start_lon=start_lon,
        has_path=has_path,
    )


def _normalize_zero(value: float) -> float:
    return 0.0 if value == 0 else value


def _quantize_latlon(lat: float, lon: float, precision: int) -> tuple[float, float]:
    return (
        _normalize_zero(round(lat, precision)),
        _normalize_zero(round(lon, precision)),
    )


def _downsample_latlon(
    points: list[tuple[float, float]],
    *,
    max_points: int,
) -> list[tuple[float, float]]:
    if len(points) <= max_points:
        return points
    if max_points <= 2:
        return [points[0], points[-1]]

    step = math.ceil((len(points) - 1) / (max_points - 1))
    sampled = points[::step]
    if sampled[-1] != points[-1]:
        sampled.append(points[-1])
    return sampled


def _activity_segment_keys(
    points: list[tuple[float, float]],
    *,
    precision: int,
    max_points: int,
) -> set[tuple[tuple[float, float], tuple[float, float]]]:
    sampled = _downsample_latlon(points, max_points=max_points)
    keys: set[tuple[tuple[float, float], tuple[float, float]]] = set()
    prev: tuple[float, float] | None = None
    for lat, lon in sampled:
        cur = _quantize_latlon(lat, lon, precision)
        if prev is not None and cur != prev:
            a, b = (prev, cur) if prev <= cur else (cur, prev)
            keys.add((a, b))
        prev = cur
    return keys


def _segment_length_m(start: tuple[float, float], end: tuple[float, float]) -> float:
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


def _prefer_sample(current: _SegmentSample | None, candidate: _SegmentSample) -> bool:
    """Return True when ``candidate`` should replace ``current`` as the sample.

    The most recent contributor wins (Garmin activity ids increase over time);
    a candidate with no id never displaces one that has an id.
    """
    if current is None:
        return True
    cur_id, cand_id = current[0], candidate[0]
    if cand_id is None:
        return False
    if cur_id is None:
        return True
    return cand_id > cur_id


def _make_segment(
    key: _SegmentKey, count: int, sample: _SegmentSample | None
) -> RouteHeatmapSegment:
    (start, end) = key
    sample_id, sample_sport, sample_sub_sport = sample or (None, None, None)
    return RouteHeatmapSegment(
        start_lat=start[0],
        start_lon=start[1],
        end_lat=end[0],
        end_lon=end[1],
        count=count,
        length_m=_segment_length_m(start, end),
        sample_activity_id=sample_id,
        sample_sport=sample_sport,
        sample_sub_sport=sample_sub_sport,
    )


def build_route_heatmap_data(
    activity_paths: Sequence[RouteActivityPath],
    *,
    sport: str,
    period_label: str,
    year: int | None = None,
    precision: int = ROUTE_HEATMAP_COORD_PRECISION,
    max_points_per_activity: int = ROUTE_HEATMAP_MAX_POINTS_PER_ACTIVITY,
) -> RouteHeatmapData:
    """Aggregate activity paths into frequency-weighted route segments."""

    counts: dict[_SegmentKey, int] = {}
    samples: dict[_SegmentKey, _SegmentSample] = {}
    gps_activity_count = 0

    for record in activity_paths:
        latlon = _parse_path_json(record.path_json)
        if len(latlon) < 2:
            continue
        gps_activity_count += 1
        keys = _activity_segment_keys(
            latlon,
            precision=precision,
            max_points=max_points_per_activity,
        )
        sample: _SegmentSample = (record.activity_id, record.sport, record.sub_sport)
        for key in keys:
            counts[key] = counts.get(key, 0) + 1
            if _prefer_sample(samples.get(key), sample):
                samples[key] = sample

    segments = tuple(
        _make_segment(key, count, samples.get(key))
        for key, count in sorted(counts.items(), key=lambda item: (item[1], item[0]))
    )

    return RouteHeatmapData(
        sport=sport,
        period_label=period_label,
        year=year,
        segments=segments,
        activity_count=len(activity_paths),
        gps_activity_count=gps_activity_count,
        max_frequency=max(counts.values(), default=0),
    )


def _read_telemetry(
    conn: sqlite3.Connection,
    activity_id: int,
    *,
    n: int,
) -> list[tuple[float | None, float | None, float | None, float | None]]:
    """Read up to ``n`` activity-telemetry rows to align with a GPS path."""
    if not _has_table(conn, "v_activity_ts_metric") or n <= 0:
        return []
    cols = _columns(conn, "v_activity_ts_metric")
    speed_col = "speed" if "speed" in cols else None
    hr_col = "heart_rate" if "heart_rate" in cols else None
    power_col = "power" if "power" in cols else None
    alt_col = "altitude" if "altitude" in cols else None

    select_parts: list[str] = []
    for c in (speed_col, hr_col, power_col, alt_col):
        select_parts.append(f'"{c}"' if c else "NULL")

    sql = (
        f"SELECT {', '.join(select_parts)} FROM v_activity_ts_metric "
        "WHERE activity_id = ? ORDER BY ts ASC LIMIT ?"
    )
    rows = conn.execute(sql, (activity_id, n)).fetchall()
    out: list[tuple[float | None, float | None, float | None, float | None]] = []
    for r in rows:
        out.append(
            (
                None if r[0] is None else float(r[0]),
                None if r[1] is None else float(r[1]),
                None if r[2] is None else float(r[2]),
                None if r[3] is None else float(r[3]),
            )
        )
    return out


# ---------------------------------------------------------------------------
# Color ramping
# ---------------------------------------------------------------------------

# Viridis-ish ramp (low -> high): purple → teal → yellow.
_RAMP = (
    (68, 1, 84),
    (59, 82, 139),
    (33, 145, 140),
    (94, 201, 98),
    (253, 231, 37),
)


def _interpolate_color(t: float) -> tuple[int, int, int]:
    """Pick a color from ``_RAMP`` for ``t`` in [0, 1]."""
    if not math.isfinite(t):
        t = 0.0
    t = max(0.0, min(1.0, t))
    if len(_RAMP) == 1:
        return _RAMP[0]
    scaled = t * (len(_RAMP) - 1)
    lo = math.floor(scaled)
    hi = min(lo + 1, len(_RAMP) - 1)
    frac = scaled - lo
    lo_rgb = _RAMP[lo]
    hi_rgb = _RAMP[hi]
    return tuple(round(lo_rgb[i] + (hi_rgb[i] - lo_rgb[i]) * frac) for i in range(3))  # type: ignore[return-value]


def _pick_metric_values(points: tuple[PathPoint, ...], metric: ColorMetric) -> list[float | None]:
    return [getattr(p, _METRIC_ATTR[metric]) for p in points]


_METRIC_ATTR: dict[ColorMetric, str] = {
    "speed": "speed_mps",
    "heart_rate": "heart_rate",
    "power": "power",
}


def _build_segments(
    points: tuple[PathPoint, ...],
    metric: ColorMetric,
) -> list[dict[str, Any]]:
    """Build pydeck path segments colored by ``metric``."""
    if len(points) < 2:
        return []
    values = _pick_metric_values(points, metric)
    finite = [v for v in values if v is not None and math.isfinite(v)]
    if finite:
        lo = min(finite)
        hi = max(finite)
        span = hi - lo if hi > lo else 1.0
    else:
        lo = 0.0
        span = 1.0

    segments: list[dict[str, Any]] = []
    for i in range(len(points) - 1):
        a = points[i]
        b = points[i + 1]
        v_a = values[i]
        v_b = values[i + 1]
        # Use the average of the two endpoints when both are present;
        # fall back to either, then 0.
        v: float | None = None
        if v_a is not None and v_b is not None:
            v = (v_a + v_b) / 2.0
        elif v_a is not None:
            v = v_a
        elif v_b is not None:
            v = v_b
        normalized = 0.0 if v is None else (v - lo) / span
        color = list(_interpolate_color(normalized))
        segments.append(
            {
                "path": [[a.lon, a.lat], [b.lon, b.lat]],
                "color": color,
            }
        )
    return segments


def _bounds(points: tuple[PathPoint, ...]) -> tuple[float, float, float]:
    """Return ``(center_lat, center_lon, zoom)`` for the route."""
    lats = [p.lat for p in points]
    lons = [p.lon for p in points]
    center_lat = sum(lats) / len(lats)
    center_lon = sum(lons) / len(lons)
    lat_span = max(lats) - min(lats)
    lon_span = max(lons) - min(lons)
    span = max(lat_span, lon_span)
    if span < 0.005:
        zoom = 14.0
    elif span < 0.05:
        zoom = 12.0
    elif span < 0.5:
        zoom = 10.0
    elif span < 2.0:
        zoom = 8.0
    else:
        zoom = 5.0
    return center_lat, center_lon, zoom


def _route_heatmap_bounds(data: RouteHeatmapData) -> tuple[float, float, float]:
    points: list[PathPoint] = []
    for segment in data.segments:
        points.append(PathPoint(lat=segment.start_lat, lon=segment.start_lon))
        points.append(PathPoint(lat=segment.end_lat, lon=segment.end_lon))
    return _bounds(tuple(points))


def _route_heatmap_layer_rows(data: RouteHeatmapData) -> list[dict[str, Any]]:
    if not data.segments:
        return []
    max_frequency = max(data.max_frequency, 1)
    rows: list[dict[str, Any]] = []
    for segment in data.segments:
        normalized = 0.0 if max_frequency <= 1 else (segment.count - 1) / (max_frequency - 1)
        color = [*_interpolate_color(normalized), round(90 + normalized * 165)]
        rows.append(
            {
                "path": [
                    [segment.start_lon, segment.start_lat],
                    [segment.end_lon, segment.end_lat],
                ],
                "count": segment.count,
                "color": color,
                "width": 2.0 + normalized * 7.0,
            }
        )
    return rows


def render_activity_map(
    data: MapData,
    *,
    metric: ColorMetric = "speed",
    height: int = 420,
) -> None:
    """Render the route into the current Streamlit container."""
    if not data.points:
        st.info(
            "No GPS data for this activity (likely indoor or missing path). Route map unavailable."
        )
        return

    if pdk is None:  # pragma: no cover
        st.warning("pydeck is not installed; install `streamlit[deck]` to see route maps.")
        return

    center_lat, center_lon, zoom = _bounds(data.points)

    layers: list[Any] = []
    if data.has_path and len(data.points) >= 2:
        segments = _build_segments(data.points, metric)
        layers.append(
            pdk.Layer(
                "PathLayer",
                data=segments,
                get_path="path",
                get_color="color",
                width_scale=1,
                width_min_pixels=3,
                pickable=False,
            )
        )
        st.caption(
            f"Colored by **{_METRIC_LABELS[metric]}** (viridis ramp: purple = low → yellow = high)."
        )
    else:
        # Single start marker.
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=[{"lon": data.points[0].lon, "lat": data.points[0].lat}],
                get_position="[lon, lat]",
                get_radius=80,
                get_fill_color=[37, 99, 235],
                pickable=False,
            )
        )
        st.caption("Showing the activity's start location (no detailed GPS path available).")

    deck = pdk.Deck(
        initial_view_state=pdk.ViewState(
            latitude=center_lat,
            longitude=center_lon,
            zoom=zoom,
            pitch=0,
        ),
        layers=layers,
        map_style=None,  # None = OpenStreetMap-style basemap, no token required.
    )
    st.pydeck_chart(deck, width="stretch", height=height)


def render_route_heatmap(
    data: RouteHeatmapData,
    *,
    height: int = 520,
) -> None:
    """Render frequency-weighted route segments into the current Streamlit container."""

    if not data.segments:
        if data.activity_count:
            st.info(
                f"No detailed GPS route paths are available for {data.sport} ({data.period_label})."
            )
        else:
            st.info(f"No {data.sport} activities are available for {data.period_label}.")
        return

    if pdk is None:  # pragma: no cover
        st.warning("pydeck is not installed; install `streamlit[deck]` to see route maps.")
        return

    center_lat, center_lon, zoom = _route_heatmap_bounds(data)
    rows = _route_heatmap_layer_rows(data)
    layer = pdk.Layer(
        "PathLayer",
        data=rows,
        get_path="path",
        get_color="color",
        get_width="width",
        width_units="pixels",
        width_min_pixels=1,
        width_max_pixels=10,
        pickable=True,
    )
    deck = pdk.Deck(
        initial_view_state=pdk.ViewState(
            latitude=center_lat,
            longitude=center_lon,
            zoom=zoom,
            pitch=0,
        ),
        layers=[layer],
        map_style=None,
        tooltip={"text": "{count} activities"},
    )
    st.pydeck_chart(deck, width="stretch", height=height)
    st.caption(
        "Hotter and wider segments were used more often. "
        f"Max segment frequency: {data.max_frequency} activities."
    )


def route_points_to_map_data(points: Sequence[dict[str, Any]]) -> MapData:
    """Convert normalized course route points into map-renderable data."""

    parsed: list[PathPoint] = []
    for point in points:
        try:
            lat = float(point["lat"])
            lon = float(point["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        elevation = point.get("elevation_m")
        try:
            altitude_m = None if elevation is None else float(elevation)
        except (TypeError, ValueError):
            altitude_m = None
        parsed.append(
            PathPoint(
                lat=lat,
                lon=lon,
                altitude_m=altitude_m,
            )
        )
    start = parsed[0] if parsed else None
    return MapData(
        points=tuple(parsed),
        start_lat=None if start is None else start.lat,
        start_lon=None if start is None else start.lon,
        has_path=len(parsed) >= 2,
    )


def render_course_route_map(
    points: Sequence[dict[str, Any]],
    *,
    height: int = 360,
) -> None:
    """Render a Garmin course route into the current Streamlit container."""

    data = route_points_to_map_data(points)
    if not data.points:
        st.info("No route geometry is available for this course yet.")
        return
    if pdk is None:  # pragma: no cover
        st.warning("pydeck is not installed; install `streamlit[deck]` to see route maps.")
        return
    center_lat, center_lon, zoom = _bounds(data.points)
    layers: list[Any] = []
    if data.has_path:
        layers.append(
            pdk.Layer(
                "PathLayer",
                data=[{"path": [[point.lon, point.lat] for point in data.points]}],
                get_path="path",
                get_color=[37, 99, 235],
                width_scale=1,
                width_min_pixels=4,
                pickable=False,
            )
        )
    else:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=[{"lon": data.points[0].lon, "lat": data.points[0].lat}],
                get_position="[lon, lat]",
                get_radius=80,
                get_fill_color=[37, 99, 235],
                pickable=False,
            )
        )
    deck = pdk.Deck(
        initial_view_state=pdk.ViewState(
            latitude=center_lat,
            longitude=center_lon,
            zoom=zoom,
            pitch=0,
        ),
        layers=layers,
        map_style=None,
    )
    st.pydeck_chart(deck, width="stretch", height=height)


def render_combined_course_route_map(
    segments: Sequence[Mapping[str, Any]],
    *,
    height: int = 420,
) -> None:
    """Render multiple event-day course routes on one shared map.

    Each segment is drawn as its own colored path (no connector is drawn
    between a day's finish and the next day's start). ``segments`` is an
    iterable of mappings with ``label`` (str), ``color`` (``[r, g, b]``), and
    ``points`` (``[{"lat", "lon"}, ...]``).
    """

    rows: list[dict[str, Any]] = []
    all_points: list[PathPoint] = []
    for segment in segments:
        coords: list[list[float]] = []
        for point in segment.get("points") or []:
            try:
                lat = float(point["lat"])
                lon = float(point["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                continue
            coords.append([lon, lat])
            all_points.append(PathPoint(lat=lat, lon=lon))
        if len(coords) >= 2:
            color = list(segment.get("color") or [37, 99, 235])
            rows.append({"path": coords, "color": color, "label": str(segment.get("label") or "")})

    if not all_points:
        st.info("No route geometry is available for these courses yet.")
        return
    if pdk is None:  # pragma: no cover - pydeck is bundled with streamlit
        st.warning("pydeck is not installed; install `streamlit[deck]` to see route maps.")
        return

    center_lat, center_lon, zoom = _bounds(tuple(all_points))
    layers: list[Any] = []
    if rows:
        layers.append(
            pdk.Layer(
                "PathLayer",
                data=rows,
                get_path="path",
                get_color="color",
                width_scale=1,
                width_min_pixels=4,
                pickable=True,
            )
        )
    else:
        first = all_points[0]
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=[{"lon": first.lon, "lat": first.lat}],
                get_position="[lon, lat]",
                get_radius=80,
                get_fill_color=[37, 99, 235],
                pickable=False,
            )
        )
    deck = pdk.Deck(
        initial_view_state=pdk.ViewState(
            latitude=center_lat,
            longitude=center_lon,
            zoom=zoom,
            pitch=0,
        ),
        layers=layers,
        map_style=None,
        tooltip={"text": "{label}"},
    )
    st.pydeck_chart(deck, width="stretch", height=height)
