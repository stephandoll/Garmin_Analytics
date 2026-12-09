"""Tests for garmin_analytics.timeutil."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from garmin_analytics import config as config_mod
from garmin_analytics.timeutil import (
    day_range,
    ensure_aware,
    iter_days,
    to_local,
    to_local_day,
    user_tz,
    week_bucket,
    week_range,
)


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch: pytest.MonkeyPatch):
    config_mod.load_config.cache_clear()
    monkeypatch.delenv("GARMIN_ANALYTICS_CONFIG", raising=False)
    yield


def _write_config(tmp_path: Path, *, tz: str = "America/Los_Angeles") -> Path:
    cfg = tmp_path / "garmin_analytics.toml"
    cfg.write_text(f'[user]\ntimezone = "{tz}"\n', encoding="utf-8")
    return cfg


def test_user_tz_returns_configured_zone(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="Europe/Berlin"))
    assert user_tz(cfg) == ZoneInfo("Europe/Berlin")


def test_user_tz_raises_on_invalid(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="Mars/Olympus"))
    with pytest.raises(ValueError, match="Invalid timezone"):
        user_tz(cfg)


def test_ensure_aware_adds_utc_to_naive():
    naive = datetime(2026, 1, 15, 12, 0, 0)
    aware = ensure_aware(naive)
    assert aware.tzinfo is not None
    assert aware == datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)


def test_ensure_aware_returns_aware_unchanged():
    aware = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
    assert ensure_aware(aware) is aware


def test_to_local_day_handles_utc_midnight_in_la(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="America/Los_Angeles"))
    # 2026-01-15 03:00 UTC is 2026-01-14 19:00 in LA (PST = UTC-8)
    utc_ts = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)
    assert to_local_day(utc_ts, cfg) == date(2026, 1, 14)


def test_to_local_day_around_dst_spring_forward(tmp_path: Path):
    """2026 US DST start: clocks jump from 2:00 to 3:00 on 2026-03-08.

    The instant 09:30 UTC on 2026-03-08 is 02:30 PST (the hour that
    technically doesn't exist locally — Python treats it as 02:30 PST
    then jumps). The local day must still be 2026-03-08.
    """
    cfg = config_mod.load_config(_write_config(tmp_path, tz="America/Los_Angeles"))
    utc_ts = datetime(2026, 3, 8, 9, 30, tzinfo=UTC)
    assert to_local_day(utc_ts, cfg) == date(2026, 3, 8)


def test_week_bucket_anchors_to_monday(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="UTC"))
    # 2026-01-14 is a Wednesday → bucket is 2026-01-12 (Mon).
    wed = datetime(2026, 1, 14, 10, 0, tzinfo=UTC)
    assert week_bucket(wed, cfg) == date(2026, 1, 12)


def test_week_bucket_anchors_to_sunday(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="UTC"))
    wed = datetime(2026, 1, 14, 10, 0, tzinfo=UTC)
    # Sunday before 2026-01-14 is 2026-01-11.
    assert week_bucket(wed, cfg, week_start="sunday") == date(2026, 1, 11)


def test_week_bucket_when_input_is_a_monday(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="UTC"))
    mon = datetime(2026, 1, 12, 10, 0, tzinfo=UTC)
    assert week_bucket(mon, cfg) == date(2026, 1, 12)


def test_week_bucket_when_input_is_a_sunday_with_monday_anchor(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="UTC"))
    sun = datetime(2026, 1, 18, 10, 0, tzinfo=UTC)
    # Sunday 1/18 → previous Monday is 1/12.
    assert week_bucket(sun, cfg) == date(2026, 1, 12)


def test_day_range_returns_utc_bounds_for_local_day(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="America/Los_Angeles"))
    start, end = day_range(date(2026, 1, 15), cfg)
    # 2026-01-15 00:00 PST = 2026-01-15 08:00 UTC
    assert start == datetime(2026, 1, 15, 8, 0, tzinfo=UTC)
    assert end == datetime(2026, 1, 16, 8, 0, tzinfo=UTC)


def test_week_range_spans_seven_days(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="UTC"))
    start, end = week_range(date(2026, 1, 14), cfg)
    # Week containing Wed 1/14 → Mon 1/12 .. Mon 1/19 UTC
    assert start == datetime(2026, 1, 12, 0, 0, tzinfo=UTC)
    assert end == datetime(2026, 1, 19, 0, 0, tzinfo=UTC)


def test_iter_days_yields_inclusive_range():
    days = list(iter_days(date(2026, 1, 1), date(2026, 1, 3)))
    assert days == [date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)]


def test_iter_days_rejects_inverted_range():
    with pytest.raises(ValueError, match="must be >="):
        list(iter_days(date(2026, 1, 10), date(2026, 1, 1)))


def test_to_local_uses_user_tz(tmp_path: Path):
    cfg = config_mod.load_config(_write_config(tmp_path, tz="Europe/Berlin"))
    utc = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)  # summer → CEST (UTC+2)
    local = to_local(utc, cfg)
    assert local.utcoffset().total_seconds() == 2 * 3600
    assert local.hour == 12
