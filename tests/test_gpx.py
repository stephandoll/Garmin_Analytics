"""Unit tests for the core GPX serializer (``garmin_analytics.gpx``)."""

from __future__ import annotations

from xml.dom import minidom

from garmin_analytics.gpx import GpxPoint, build_course_gpx, coerce_points


def _parse(gpx: str) -> minidom.Document:
    return minidom.parseString(gpx)


def test_build_course_gpx_single_track_single_segment() -> None:
    gpx = build_course_gpx(
        "Test Tour",
        [
            (
                "Day 1",
                [
                    {"lat": 47.6, "lon": -122.3, "elevation_m": 12.5},
                    {"lat": 47.61, "lon": -122.31},
                ],
            ),
            ("Day 2", [{"lat": 47.7, "lon": -122.4}, {"lat": 47.71, "lon": -122.41}]),
        ],
    )
    doc = _parse(gpx)
    assert doc.documentElement.tagName == "gpx"
    # One track + one segment: Garmin Connect imports only the first segment, so
    # every day's points must be concatenated into a single <trkseg>.
    assert gpx.count("<trk>") == 1
    assert gpx.count("<trkseg>") == 1
    assert gpx.count("<trkpt") == 4
    assert "<name>Test Tour</name>" in gpx


def test_build_course_gpx_elevation_only_when_present() -> None:
    gpx = build_course_gpx(
        "T",
        [("d", [{"lat": 1.0, "lon": 2.0, "elevation_m": 100.0}, {"lat": 1.1, "lon": 2.1}])],
    )
    assert "<ele>100.00</ele>" in gpx
    assert gpx.count("<ele>") == 1
    assert gpx.count("<trkpt") == 2


def test_build_course_gpx_drops_empty_and_invalid_segments() -> None:
    gpx = build_course_gpx(
        "T",
        [
            ("empty", []),
            ("bad", [{"lat": None, "lon": 2.0}, {"lat": 200.0, "lon": 2.0}]),
            ("ok", [{"lat": 1.0, "lon": 2.0}, {"lat": 1.1, "lon": 2.1}]),
        ],
    )
    assert gpx.count("<trk>") == 1
    assert gpx.count("<trkseg>") == 1
    assert gpx.count("<trkpt") == 2


def test_build_course_gpx_escapes_xml_metacharacters() -> None:
    gpx = build_course_gpx(
        'Tour & "<X>"',
        [("Day", [{"lat": 1.0, "lon": 2.0}, {"lat": 1.1, "lon": 2.1}])],
    )
    _parse(gpx)  # must not raise
    assert "&amp;" in gpx
    assert "&lt;X&gt;" in gpx
    assert "Tour & " not in gpx  # raw ampersand must be escaped


def test_build_course_gpx_handles_no_segments() -> None:
    gpx = build_course_gpx("Empty", [])
    doc = _parse(gpx)
    assert doc.documentElement.tagName == "gpx"
    assert "<trkseg>" not in gpx
    assert "<name>Empty</name>" in gpx


def test_coerce_points_accepts_sequences_dataclasses_and_aliases() -> None:
    points = coerce_points(
        [
            (47.6, -122.3, 10.0),
            GpxPoint(47.7, -122.4),
            {"latitude": 47.8, "longitude": -122.5, "altitude": 30.0},
            {"lat": None, "lon": -122.0},  # dropped
            {"lat": 91.0, "lon": 0.0},  # out of range -> dropped
        ]
    )
    assert len(points) == 3
    assert points[0].elevation_m == 10.0
    assert points[1].elevation_m is None
    assert points[2].lat == 47.8
    assert points[2].elevation_m == 30.0
