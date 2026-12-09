"""Pure GPX 1.1 serialization for Garmin course routes.

Dependency-light by design: standard library only, with no Streamlit, DB,
or pandas imports. This keeps GPX building in the core ``garmin_analytics``
package where the dashboard (and any future consumer) can reuse it, and lets
tests exercise it without a warehouse or Streamlit runtime.

The combined Event Readiness course is written as a single GPX track with a
single ``<trkseg>`` holding every day's points in order. Garmin Connect (and
many devices) import only the first track segment, so all days must live in one
segment; the days therefore join into one continuous route (a short straight
connector links each day's finish to the next day's start).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from xml.sax.saxutils import escape, quoteattr

__all__ = [
    "GpxPoint",
    "GpxSegment",
    "build_course_gpx",
    "coerce_points",
]

GPX_CREATOR = "Garmin Analytics"
GPX_MIME_TYPE = "application/gpx+xml"

_LAT_KEYS = ("lat", "latitude", "latitudeInDegree", "latitudeInDegrees", "y")
_LON_KEYS = ("lon", "lng", "long", "longitude", "longitudeInDegree", "longitudeInDegrees", "x")
_ELEVATION_KEYS = (
    "elevation_m",
    "elevation",
    "ele",
    "altitude",
    "altitudeMeters",
    "elevationMeter",
)


@dataclass(frozen=True, slots=True)
class GpxPoint:
    """A single track point. ``elevation_m`` is optional."""

    lat: float
    lon: float
    elevation_m: float | None = None


@dataclass(frozen=True, slots=True)
class GpxSegment:
    """A named run of track points (one event day)."""

    name: str | None
    points: tuple[GpxPoint, ...]


def _coerce_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _pick(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _coerce_point(item: Any) -> GpxPoint | None:
    """Normalize a mapping / sequence / :class:`GpxPoint` into a valid point.

    Sequence inputs are read as ``[lat, lon, elevation?]`` (GPX coordinate
    order). Returns ``None`` when latitude/longitude are missing or out of
    range so callers can drop bad points without raising.
    """

    if isinstance(item, GpxPoint):
        lat: float | None = item.lat
        lon: float | None = item.lon
        elevation = item.elevation_m
    elif isinstance(item, Mapping):
        lat = _coerce_float(_pick(item, _LAT_KEYS))
        lon = _coerce_float(_pick(item, _LON_KEYS))
        elevation = _coerce_float(_pick(item, _ELEVATION_KEYS))
    elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)) and len(item) >= 2:
        lat = _coerce_float(item[0])
        lon = _coerce_float(item[1])
        elevation = _coerce_float(item[2]) if len(item) >= 3 else None
    else:
        return None

    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if elevation is not None and not math.isfinite(elevation):
        elevation = None
    return GpxPoint(lat=lat, lon=lon, elevation_m=elevation)


def coerce_points(raw: Iterable[Any]) -> tuple[GpxPoint, ...]:
    """Normalize an iterable of loose points into valid :class:`GpxPoint`s."""

    out: list[GpxPoint] = []
    for item in raw:
        point = _coerce_point(item)
        if point is not None:
            out.append(point)
    return tuple(out)


def _coerce_segment(segment: Any) -> GpxSegment:
    if isinstance(segment, GpxSegment):
        return GpxSegment(name=segment.name, points=coerce_points(segment.points))
    if isinstance(segment, Mapping):
        return GpxSegment(
            name=segment.get("name"),
            points=coerce_points(segment.get("points") or ()),
        )
    if (
        isinstance(segment, Sequence)
        and not isinstance(segment, (str, bytes))
        and len(segment) == 2
    ):
        name, raw_points = segment
        return GpxSegment(name=name, points=coerce_points(raw_points or ()))
    raise TypeError(f"Unsupported GPX segment: {segment!r}")


def _fmt_coord(value: float) -> str:
    return f"{value:.7f}"


def _fmt_elevation(value: float) -> str:
    return f"{value:.2f}"


def build_course_gpx(
    track_name: str,
    segments: Iterable[Any],
    *,
    creator: str = GPX_CREATOR,
    description: str | None = None,
) -> str:
    """Serialize event-day course segments into a GPX 1.1 document.

    Args:
        track_name: Human-readable name written to ``<metadata>`` and used as a
            fallback per-track name.
        segments: Iterable of :class:`GpxSegment`, ``{"name", "points"}``
            mappings, or ``(name, points)`` pairs. ``points`` may be
            :class:`GpxPoint`s, ``{"lat","lon","elevation_m"}`` mappings, or
            ``[lat, lon, elevation?]`` sequences. Empty segments are dropped.
        creator: Value for the ``creator`` attribute on ``<gpx>``.
        description: Optional ``<metadata><desc>`` text.

    Returns:
        A GPX 1.1 XML string with a single ``<trk>`` (named ``track_name``) and
        a single ``<trkseg>`` containing every segment's points in order;
        ``<ele>`` is emitted only when a point carries elevation. One track and
        one segment keep Garmin Connect (and any importer that reads only the
        first track/segment) from dropping later days.
    """

    normalized = [_coerce_segment(seg) for seg in segments]
    safe_track_name = (track_name or "Course").strip() or "Course"

    lines: list[str] = ['<?xml version="1.0" encoding="UTF-8"?>']
    lines.append(
        f'<gpx version="1.1" creator={quoteattr(creator)} '
        'xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:schemaLocation="http://www.topografix.com/GPX/1/1 '
        'http://www.topografix.com/GPX/1/1/gpx.xsd">'
    )
    lines.append("  <metadata>")
    lines.append(f"    <name>{escape(safe_track_name)}</name>")
    if description:
        lines.append(f"    <desc>{escape(description)}</desc>")
    lines.append("  </metadata>")

    points = [point for segment in normalized for point in segment.points]
    if points:
        lines.append("  <trk>")
        lines.append(f"    <name>{escape(safe_track_name)}</name>")
        lines.append("    <trkseg>")
        for point in points:
            attrs = f'lat="{_fmt_coord(point.lat)}" lon="{_fmt_coord(point.lon)}"'
            if point.elevation_m is None:
                lines.append(f"      <trkpt {attrs}></trkpt>")
            else:
                lines.append(
                    f"      <trkpt {attrs}><ele>{_fmt_elevation(point.elevation_m)}</ele></trkpt>"
                )
        lines.append("    </trkseg>")
        lines.append("  </trk>")

    lines.append("</gpx>")
    return "\n".join(lines) + "\n"
