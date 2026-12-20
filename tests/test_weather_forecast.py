"""Tests for explicit tour forecast cache support."""

from __future__ import annotations

import json
import urllib.error
from datetime import date, timedelta
from pathlib import Path

import pytest

import garmin_analytics.weather_forecast as wf
from garmin_analytics.config import Config, PathsConfig
from garmin_analytics.weather_forecast import (
    ForecastReading,
    ForecastStage,
    OpenMeteoForecastFetcher,
    forecast_cache_path,
    forecast_stage_key,
    load_forecast_cache,
    refresh_stage_forecasts,
)


class FakeFetcher:
    def fetch(self, stage: ForecastStage) -> ForecastReading:
        return ForecastReading(
            stage_id=stage.stage_id,
            title=stage.title,
            date=stage.date,
            lat=round(stage.lat, 3),
            lon=round(stage.lon, 3),
            temp_min_c=8.0,
            temp_max_c=18.0,
            precip_probability_pct=30.0,
            wind_speed_ms=4.2,
            fetched_at="2026-06-08T00:00:00+00:00",
        )


def _config(tmp_path: Path) -> Config:
    return Config(paths=PathsConfig(log_dir=str(tmp_path / "logs")))


def test_refresh_stage_forecasts_writes_rounded_cache(tmp_path: Path):
    cfg = _config(tmp_path)
    stage = ForecastStage(
        stage_id="stage-1",
        title="Gravel day",
        date="2026-07-01",
        lat=47.612345,
        lon=-122.334567,
    )

    cache = refresh_stage_forecasts([stage], config=cfg, fetcher=FakeFetcher())

    key = forecast_stage_key(stage)
    assert key in cache
    assert cache[key]["lat"] == 47.612
    assert cache[key]["lon"] == -122.335
    assert forecast_cache_path(cfg).exists()

    payload = json.loads(forecast_cache_path(cfg).read_text(encoding="utf-8"))
    assert payload["coordinate_precision"] == 3
    assert payload["provider"] == "open-meteo"


def test_load_forecast_cache_returns_empty_for_missing_or_bad_file(tmp_path: Path):
    cfg = _config(tmp_path)
    assert load_forecast_cache(cfg) == {}

    path = forecast_cache_path(cfg)
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")
    assert load_forecast_cache(cfg) == {}


_FORECAST_PAYLOAD = {
    "daily": {
        "temperature_2m_min": [8.0],
        "temperature_2m_max": [18.0],
        "precipitation_probability_max": [30.0],
        "precipitation_sum": [1.2],
        "wind_speed_10m_max": [3.1],
        "wind_gusts_10m_max": [6.5],
        "wind_direction_10m_dominant": [200.0],
    }
}

_ARCHIVE_PAYLOAD = {
    "daily": {
        "temperature_2m_min": [5.0, 6.0, 7.0],
        "temperature_2m_max": [15.0, 16.0, 17.0],
        "precipitation_sum": [0.0, 0.5, 2.0],
        "wind_speed_10m_max": [2.0, 3.0, 4.0],
        "wind_gusts_10m_max": [5.0, 6.0, 7.0],
        "wind_direction_10m_dominant": [180.0, 180.0, 180.0],
    }
}


def _stage(stage_date: date) -> ForecastStage:
    return ForecastStage(
        stage_id="stage-1",
        title="Gravel day",
        date=stage_date.isoformat(),
        lat=47.612345,
        lon=-122.334567,
    )


def test_fetch_uses_real_forecast_within_horizon(monkeypatch: pytest.MonkeyPatch):
    today = date(2026, 6, 1)
    monkeypatch.setattr(wf, "_today", lambda: today)
    calls: list[str] = []

    def fake_get(url: str, timeout: float):
        calls.append(url)
        return _FORECAST_PAYLOAD

    monkeypatch.setattr(wf, "_open_meteo_get", fake_get)

    reading = OpenMeteoForecastFetcher().fetch(_stage(today + timedelta(days=3)))

    assert reading is not None
    assert reading.source == "open-meteo"
    assert reading.temp_min_c == 8.0
    assert reading.temp_max_c == 18.0
    assert reading.precip_probability_pct == 30.0
    assert reading.wind_speed_ms == 3.1
    assert len(calls) == 1
    assert calls[0].startswith(wf._OPEN_METEO_FORECAST_URL)
    assert "wind_speed_unit=ms" in calls[0]


def test_fetch_uses_climatology_beyond_horizon(monkeypatch: pytest.MonkeyPatch):
    today = date(2026, 6, 1)
    monkeypatch.setattr(wf, "_today", lambda: today)
    calls: list[str] = []

    def fake_get(url: str, timeout: float):
        calls.append(url)
        return _ARCHIVE_PAYLOAD

    monkeypatch.setattr(wf, "_open_meteo_get", fake_get)

    reading = OpenMeteoForecastFetcher().fetch(_stage(today + timedelta(days=200)))

    assert reading is not None
    assert reading.source == "open-meteo-climatology"
    assert len(calls) == wf._CLIMATOLOGY_YEARS
    assert all(url.startswith(wf._OPEN_METEO_ARCHIVE_URL) for url in calls)
    assert reading.temp_min_c == 6.0
    assert reading.temp_max_c == 16.0
    assert reading.wind_speed_ms == 3.0
    assert reading.wind_gust_ms == 6.0
    assert reading.wind_dir_deg == 180.0
    # Two of every three sampled days are wet (0.5 and 2.0 mm >= 0.1 mm threshold).
    assert reading.precip_probability_pct == pytest.approx(66.7, abs=0.1)
    assert reading.precip_mm == pytest.approx(0.8, abs=0.1)


def test_fetch_falls_back_to_climatology_on_http_400(monkeypatch: pytest.MonkeyPatch):
    today = date(2026, 6, 1)
    monkeypatch.setattr(wf, "_today", lambda: today)

    def fake_get(url: str, timeout: float):
        if url.startswith(wf._OPEN_METEO_FORECAST_URL):
            raise urllib.error.HTTPError(url, 400, "Bad Request", hdrs=None, fp=None)
        return _ARCHIVE_PAYLOAD

    monkeypatch.setattr(wf, "_open_meteo_get", fake_get)

    reading = OpenMeteoForecastFetcher().fetch(_stage(today + timedelta(days=5)))

    assert reading is not None
    assert reading.source == "open-meteo-climatology"


def test_refresh_skips_failed_stage(tmp_path: Path):
    cfg = _config(tmp_path)
    good = ForecastStage("good", "Good", "2026-07-01", 47.6, -122.3)
    bad = ForecastStage("bad", "Bad", "2026-07-02", 47.7, -122.4)

    class FlakyFetcher:
        def fetch(self, stage: ForecastStage) -> ForecastReading:
            if stage.stage_id == "bad":
                raise RuntimeError("provider exploded")
            return ForecastReading(
                stage_id=stage.stage_id,
                title=stage.title,
                date=stage.date,
                lat=round(stage.lat, 3),
                lon=round(stage.lon, 3),
                temp_min_c=8.0,
                temp_max_c=18.0,
            )

    cache = refresh_stage_forecasts([good, bad], config=cfg, fetcher=FlakyFetcher())

    assert forecast_stage_key(good) in cache
    assert forecast_stage_key(bad) not in cache
    assert cache.refreshed == 1 and len(cache.failures) == 1
    before = forecast_cache_path(cfg).read_bytes()

    class Unavailable:
        def fetch(self, stage):
            return None

    failed = refresh_stage_forecasts([good], config=cfg, fetcher=Unavailable())
    assert failed.refreshed == 0 and failed.retained == 1 and len(failed.failures) == 1
    assert forecast_cache_path(cfg).read_bytes() == before
