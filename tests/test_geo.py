"""Route geometry used by the maps and the year-in-review page."""

from __future__ import annotations

from garmin_analytics.geo import simplify_path, split_at_gaps


def test_split_at_gaps_never_bridges_a_gps_dropout():
    start = [(45.00, -110.00), (45.001, -110.00)]
    after_tunnel = [(45.10, -110.20), (45.101, -110.20)]
    stray = [(46.50, -110.20)]
    assert split_at_gaps(start + after_tunnel + stray, max_gap_m=2_000) == [start, after_tunnel]
    assert split_at_gaps([], max_gap_m=2_000) == []


def test_simplify_path_keeps_corners_and_closed_loops():
    # About 1.1 km north, then 800 m east, with a point at least every 11 m.
    north = [(45.00 + i * 0.0001, -110.00) for i in range(101)]
    east = [(45.01, -110.00 + i * 0.0001) for i in range(1, 101)]
    assert simplify_path(north + east, tolerance_m=10) == [north[0], north[-1], east[-1]]

    loop = [(45.00, -110.00), (45.01, -110.00), (45.01, -109.99), (45.00, -110.00)]
    assert simplify_path(loop, tolerance_m=10) == loop
