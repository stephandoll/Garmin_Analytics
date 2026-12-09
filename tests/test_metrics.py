"""Tests for src/garmin_analytics/metrics.py."""

from __future__ import annotations

import math
import sqlite3
from datetime import date, timedelta

import pytest

from garmin_analytics.metrics import (
    aerobic_decoupling,
    compute_ctl_atl_tsb,
    normalized_power,
    polarization_zones,
    power_duration_curve,
    power_summary,
    training_load_series,
    trimp_for_activity,
    tss_from_power,
    weekly_distance_by_sport,
)
from garmin_analytics.zones import default_hr_zones


class TestCTLATLTSB:
    def test_zero_load_returns_zero_curves(self):
        s = compute_ctl_atl_tsb({}, start=date(2024, 1, 1), end=date(2024, 1, 10))
        assert len(s.dates) == 10
        assert all(v == 0.0 for v in s.ctl)
        assert all(v == 0.0 for v in s.atl)

    def test_single_pulse_decays_correctly(self):
        loads = {date(2024, 1, 1): 100.0}
        s = compute_ctl_atl_tsb(loads, start=date(2024, 1, 1), end=date(2024, 1, 10))
        assert len(s.dates) == 10
        # First day: CTL = alpha_c * 100. With tau=42, alpha_c = 1 - exp(-1/42)
        alpha_c = 1.0 - math.exp(-1.0 / 42)
        alpha_a = 1.0 - math.exp(-1.0 / 7)
        assert s.ctl[0] == pytest.approx(alpha_c * 100.0, rel=1e-6)
        assert s.atl[0] == pytest.approx(alpha_a * 100.0, rel=1e-6)
        # CTL should decay slowly, ATL faster
        assert s.ctl[-1] > s.ctl[0] * 0.5  # 42-day decay → most of value persists
        assert s.atl[-1] < s.atl[0] * 0.4  # 7-day decay → significant fade

    def test_tsb_uses_yesterday_values(self):
        loads = {date(2024, 1, 1): 100.0, date(2024, 1, 2): 100.0}
        s = compute_ctl_atl_tsb(loads, start=date(2024, 1, 1), end=date(2024, 1, 3))
        # Day 0 TSB should be 0 (no prior history)
        assert s.tsb[0] == 0.0
        # Day 1 TSB = day 0 CTL - day 0 ATL
        assert s.tsb[1] == pytest.approx(s.ctl[0] - s.atl[0], rel=1e-6)

    def test_steady_high_load_atl_above_ctl(self):
        loads = {date(2024, 1, d): 100.0 for d in range(1, 31)}
        s = compute_ctl_atl_tsb(loads, start=date(2024, 1, 1), end=date(2024, 1, 30))
        # ATL responds faster than CTL → after several days ATL > CTL
        assert s.atl[10] > s.ctl[10]


class TestTrainingLoadSeriesDB:
    def test_no_table_returns_empty(self):
        conn = sqlite3.connect(":memory:")
        s = training_load_series(conn, start=date(2024, 1, 1), end=date(2024, 1, 10))
        assert s.dates == ()

    def test_aggregates_daily_loads(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE activity (id INTEGER, start_ts TEXT, training_load REAL)")
        conn.execute("INSERT INTO activity VALUES (1, '2024-01-02T08:00:00', 100)")
        conn.execute("INSERT INTO activity VALUES (2, '2024-01-02T18:00:00', 50)")
        conn.execute("INSERT INTO activity VALUES (3, '2024-01-04T10:00:00', 75)")
        conn.commit()
        s = training_load_series(conn, start=date(2024, 1, 1), end=date(2024, 1, 5))
        assert len(s.dates) == 5
        # Day 2 (index 1) had load 150, day 4 (index 3) had load 75.
        # ATL bumps on day 2, again on day 4.
        assert s.atl[1] > s.atl[0]
        assert s.atl[3] > s.atl[2]

    def test_buckets_load_by_configured_local_day(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE activity (id INTEGER, start_ts TEXT, training_load REAL)")
        # 07:30 UTC is still the prior local day in America/Los_Angeles during winter.
        conn.execute("INSERT INTO activity VALUES (1, '2024-01-02 07:30:00', 100)")
        conn.commit()

        s = training_load_series(conn, start=date(2024, 1, 1), end=date(2024, 1, 2))

        assert s.atl[0] > 0
        assert s.atl[1] < s.atl[0]

    @staticmethod
    def _seed_constant_load(conn: sqlite3.Connection, end: date, span: int, load: float) -> None:
        conn.execute("CREATE TABLE activity (id INTEGER, start_ts TEXT, training_load REAL)")
        rows = [
            (i, f"{(end - timedelta(days=span - 1 - i)).isoformat()} 12:00:00", load)
            for i in range(span)
        ]
        conn.executemany("INSERT INTO activity VALUES (?, ?, ?)", rows)
        conn.commit()

    def test_warmup_makes_latest_window_independent(self):
        # Regression: a short window (e.g. weekly review) and a long window
        # (e.g. fitness chart) must report the SAME CTL/ATL/TSB for the same
        # day -- the EWMA warm-up removes the cold-seed bias that previously
        # made different pages disagree.
        conn = sqlite3.connect(":memory:")
        end = date(2024, 12, 31)
        self._seed_constant_load(conn, end, span=600, load=50.0)

        short = training_load_series(conn, start=end - timedelta(days=9), end=end)
        long = training_load_series(conn, start=end - timedelta(days=179), end=end)

        assert short.dates[-1] == long.dates[-1] == end
        assert short.ctl[-1] == pytest.approx(long.ctl[-1], rel=1e-9)
        assert short.atl[-1] == pytest.approx(long.atl[-1], rel=1e-9)
        assert short.tsb[-1] == pytest.approx(long.tsb[-1], rel=1e-9)
        # Constant 50/day load → both EWMAs converge to ~50.
        assert short.ctl[-1] == pytest.approx(50.0, rel=1e-3)

    def test_cold_seed_underreports_short_window(self):
        conn = sqlite3.connect(":memory:")
        end = date(2024, 12, 31)
        self._seed_constant_load(conn, end, span=600, load=50.0)

        warm = training_load_series(conn, start=end - timedelta(days=9), end=end)
        cold = training_load_series(conn, start=end - timedelta(days=9), end=end, warmup_days=0)

        # Without warm-up the 42-day CTL has only 10 days to charge from zero,
        # so it badly under-reports current fitness.
        assert cold.ctl[-1] < warm.ctl[-1] * 0.5


class TestTrimp:
    def test_zero_when_max_le_rest(self):
        assert trimp_for_activity(140, 30, rest_hr=190, max_hr=180) == 0.0

    def test_value_matches_banister(self):
        # avg_hr=140, rest=60, max=190, 60min, male
        # hrr = (140-60)/(190-60) = 80/130 = 0.6154
        # TRIMP = 60 * 0.6154 * 0.64 * exp(1.92*0.6154)
        hrr = (140 - 60) / (190 - 60)
        expected = 60 * hrr * 0.64 * math.exp(1.92 * hrr)
        assert trimp_for_activity(140, 60, rest_hr=60, max_hr=190) == pytest.approx(
            expected, rel=1e-6
        )

    def test_clamps_above_max(self):
        # avg_hr above max → hrr clamped to 1.0
        t1 = trimp_for_activity(220, 30, rest_hr=60, max_hr=190)
        t2 = trimp_for_activity(190, 30, rest_hr=60, max_hr=190)
        assert t1 == t2

    def test_female_coefficient(self):
        male = trimp_for_activity(140, 60, rest_hr=60, max_hr=190, sex="male")
        female = trimp_for_activity(140, 60, rest_hr=60, max_hr=190, sex="female")
        # Female coefficient (1.67) is smaller → female TRIMP lower
        assert female < male


class TestAerobicDecoupling:
    def test_steady_effort_returns_low_decoupling(self):
        # HR rises slightly, power stays steady → EF drops a little → positive decoupling.
        samples = [(140 + i * 0.1, 200) for i in range(60)]
        r = aerobic_decoupling(samples)
        assert r.decoupling_pct > 0  # second-half HR higher → EF drops
        assert r.first_half_ef > r.second_half_ef

    def test_perfect_steady_returns_zero(self):
        samples = [(150, 200)] * 100
        r = aerobic_decoupling(samples)
        assert r.decoupling_pct == 0.0

    def test_too_few_samples_returns_zero(self):
        r = aerobic_decoupling([(150, 200), (150, 200)])
        assert r.decoupling_pct == 0.0


class TestPolarization:
    def test_explicit_zones(self):
        zones = default_hr_zones(max_hr=190, lthr=170)
        # 50 samples in Z1-Z2, 30 in Z3, 20 in Z4-Z5.
        samples = [100] * 50 + [157] * 30 + [175] * 20
        result = polarization_zones(samples, zones=zones)
        assert result["low"] == pytest.approx(50.0)
        assert result["mid"] == pytest.approx(30.0)
        assert result["high"] == pytest.approx(20.0)

    def test_derive_zones_from_max_lthr(self):
        result = polarization_zones([150] * 10, max_hr=190, lthr=170)
        assert sum(result.values()) == pytest.approx(100.0)

    def test_zero_samples(self):
        result = polarization_zones([], max_hr=190, lthr=170)
        assert result == {"low": 0.0, "mid": 0.0, "high": 0.0}

    def test_missing_zones_raises(self):
        with pytest.raises(ValueError):
            polarization_zones([150])


class TestPower:
    def test_normalized_power_constant_equals_value(self):
        np_val = normalized_power([200] * 600, sample_seconds=1)
        assert np_val == pytest.approx(200.0)

    def test_normalized_power_short_input(self):
        np_val = normalized_power([100, 200, 300], sample_seconds=1)
        assert np_val == pytest.approx(200.0)

    def test_normalized_power_variable_above_average(self):
        # 5 minutes at 200W, then 5 minutes at 400W
        watts = [200] * 300 + [400] * 300
        np_val = normalized_power(watts, sample_seconds=1)
        avg = sum(watts) / len(watts)
        assert np_val > avg

    def test_tss_known_value(self):
        intensity, tss = tss_from_power(np_watts=250, duration_sec=3600, ftp_watts=250)
        assert intensity == pytest.approx(1.0)
        assert tss == pytest.approx(100.0, rel=1e-2)

    def test_power_summary_full(self):
        watts = [200] * 1800  # 30 minutes constant
        s = power_summary(watts, ftp_watts=250)
        assert s.duration_sec == 1800
        assert s.avg_power == pytest.approx(200.0)
        assert s.np == pytest.approx(200.0)
        assert s.if_ == pytest.approx(200 / 250)
        # TSS: 0.5h * IF^2 * 100
        assert s.tss == pytest.approx(0.5 * (200 / 250) ** 2 * 100, rel=1e-2)
        # Work: 200W * 1800s = 360 kJ
        assert s.work_kj == pytest.approx(360.0)

    def test_power_summary_empty(self):
        s = power_summary([], ftp_watts=250)
        assert s.duration_sec == 0
        assert s.np == 0.0

    def test_pd_curve_basic(self):
        watts = [100, 200, 300, 400, 500, 400, 300, 200, 100]
        curve = power_duration_curve(watts, durations_sec=(1, 3, 5))
        assert curve.watts[0] == pytest.approx(500.0)  # best 1-second
        # Best rolling-3-second avg: max of (300+400+500)/3=400 and (400+500+400)/3=433.3
        assert curve.watts[1] == pytest.approx(433.3333, rel=1e-3)
        # Best rolling-5-second avg: (300+400+500+400+300)/5 = 380
        assert curve.watts[2] == pytest.approx(380.0, rel=1e-3)

    def test_pd_curve_short_input_zeros(self):
        curve = power_duration_curve([100, 200], durations_sec=(60, 300))
        assert curve.watts == (0.0, 0.0)


class TestWeeklyDistance:
    def test_groups_by_iso_week_monday(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE activity (id INTEGER, sport TEXT, start_ts TEXT, distance REAL)")
        # 2024-06-15 is a Saturday → week start Monday 2024-06-10
        # 2024-06-17 is a Monday → same week as Saturday? No — week start 2024-06-17
        conn.execute("INSERT INTO activity VALUES (1, 'cycling', '2024-06-15T08:00', 30000)")
        conn.execute("INSERT INTO activity VALUES (2, 'cycling', '2024-06-17T18:00', 20000)")
        conn.execute("INSERT INTO activity VALUES (3, 'running', '2024-06-17T07:00', 10000)")
        conn.commit()
        out = weekly_distance_by_sport(conn, start=date(2024, 6, 1), end=date(2024, 6, 30))
        # 2024-06-15 (Sat) belongs to week of 2024-06-10
        assert out.get((date(2024, 6, 10), "cycling")) == 30000.0
        # 2024-06-17 (Mon) is its own week start
        assert out.get((date(2024, 6, 17), "cycling")) == 20000.0
        assert out.get((date(2024, 6, 17), "running")) == 10000.0

    def test_no_table_returns_empty(self):
        conn = sqlite3.connect(":memory:")
        assert weekly_distance_by_sport(conn, start=date(2024, 6, 1), end=date(2024, 6, 30)) == {}
