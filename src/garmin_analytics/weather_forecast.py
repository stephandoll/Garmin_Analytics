"""Forecast cache for upcoming tour stages.

Forecasts are intentionally refreshed through explicit caller action. The
dashboard can read cached forecast rows without writing to the warehouse, and a
button-driven refresh can update the JSON cache when the user chooses.
"""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from .config import Config, load_config
from .timeutil import UTC

__all__ = [
    "ForecastFetcher",
    "ForecastReading",
    "ForecastStage",
    "OpenMeteoForecastFetcher",
    "forecast_cache_path",
    "forecast_stage_key",
    "load_forecast_cache",
    "refresh_stage_forecasts",
]

_OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
_USER_AGENT = "Garmin_Analytics/0.1"
_COORD_PRECISION = 3

# Open-Meteo's forecast endpoint only serves dates in roughly
# [today - 92 days, today + 16 days]; outside that window it returns HTTP 400.
_FORECAST_FUTURE_DAYS = 16
_FORECAST_PAST_DAYS = 92

# Beyond the forecast window, fall back to climatology averaged over the same
# calendar window across recent complete years (typical conditions for planning).
_CLIMATOLOGY_YEARS = 5
_CLIMATOLOGY_WINDOW_DAYS = 3
_WET_DAY_THRESHOLD_MM = 0.1

_FORECAST_DAILY_FIELDS = (
    "temperature_2m_min",
    "temperature_2m_max",
    "precipitation_probability_max",
    "precipitation_sum",
    "wind_speed_10m_max",
    "wind_gusts_10m_max",
    "wind_direction_10m_dominant",
)
# The historical archive does not provide precipitation probability.
_ARCHIVE_DAILY_FIELDS = (
    "temperature_2m_min",
    "temperature_2m_max",
    "precipitation_sum",
    "wind_speed_10m_max",
    "wind_gusts_10m_max",
    "wind_direction_10m_dominant",
)


def _today() -> date:
    """Current UTC date (seam for deterministic tests)."""
    return datetime.now(tz=UTC).date()


def _open_meteo_get(url: str, timeout: float) -> Mapping[str, Any]:
    """Fetch and decode a JSON document from Open-Meteo (seam for tests)."""
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


@dataclass(frozen=True, slots=True)
class ForecastStage:
    """A stage/location/date requiring a forecast."""

    stage_id: str
    title: str
    date: str
    lat: float
    lon: float


@dataclass(frozen=True, slots=True)
class ForecastReading:
    """One cached stage forecast."""

    stage_id: str
    title: str
    date: str
    lat: float
    lon: float
    temp_min_c: float | None = None
    temp_max_c: float | None = None
    precip_probability_pct: float | None = None
    precip_mm: float | None = None
    wind_speed_ms: float | None = None
    wind_gust_ms: float | None = None
    wind_dir_deg: float | None = None
    source: str = "open-meteo"
    fetched_at: str | None = None


class ForecastFetcher(Protocol):
    """Pluggable forecast fetcher for tests and alternate providers."""

    def fetch(self, stage: ForecastStage) -> ForecastReading | None: ...


class OpenMeteoForecastFetcher:
    """Fetch conditions from Open-Meteo for rounded stage coordinates.

    Stage dates within Open-Meteo's forecast window use the real daily forecast.
    Dates beyond that window (typical for tour planning) fall back to climatology
    averaged over the same calendar window across recent complete years.
    """

    def __init__(self, *, timeout: float = 10.0) -> None:
        self.timeout = timeout

    def fetch(self, stage: ForecastStage) -> ForecastReading | None:
        day = date.fromisoformat(stage.date)
        today = _today()
        if (
            today - timedelta(days=_FORECAST_PAST_DAYS)
            <= day
            <= today + timedelta(days=_FORECAST_FUTURE_DAYS)
        ):
            try:
                reading = self._fetch_forecast(stage, day)
            except urllib.error.HTTPError as exc:
                # The allowed window shifts with the provider clock/timezone, so an
                # edge-of-window date can still report "out of allowed range".
                if exc.code != 400:
                    raise
                reading = None
            if reading is not None:
                return reading
        return self._fetch_climatology(stage, day)

    def _fetch_forecast(self, stage: ForecastStage, day: date) -> ForecastReading | None:
        lat, lon = _rounded(stage)
        params = {
            "latitude": f"{lat:.{_COORD_PRECISION}f}",
            "longitude": f"{lon:.{_COORD_PRECISION}f}",
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
            "timezone": "auto",
            "wind_speed_unit": "ms",
            "daily": ",".join(_FORECAST_DAILY_FIELDS),
        }
        payload = _open_meteo_get(_build_url(_OPEN_METEO_FORECAST_URL, params), self.timeout)
        daily = payload.get("daily")
        if not isinstance(daily, Mapping):
            return None
        return ForecastReading(
            stage_id=stage.stage_id,
            title=stage.title,
            date=stage.date,
            lat=lat,
            lon=lon,
            temp_min_c=_first_float(daily.get("temperature_2m_min")),
            temp_max_c=_first_float(daily.get("temperature_2m_max")),
            precip_probability_pct=_first_float(daily.get("precipitation_probability_max")),
            precip_mm=_first_float(daily.get("precipitation_sum")),
            wind_speed_ms=_first_float(daily.get("wind_speed_10m_max")),
            wind_gust_ms=_first_float(daily.get("wind_gusts_10m_max")),
            wind_dir_deg=_first_float(daily.get("wind_direction_10m_dominant")),
            source="open-meteo",
            fetched_at=datetime.now(tz=UTC).isoformat(),
        )

    def _fetch_climatology(self, stage: ForecastStage, day: date) -> ForecastReading | None:
        lat, lon = _rounded(stage)
        temp_min: list[float] = []
        temp_max: list[float] = []
        precip: list[float] = []
        wind_speed: list[float] = []
        wind_gust: list[float] = []
        dir_sin: list[float] = []
        dir_cos: list[float] = []
        wet_days = 0
        precip_days = 0
        latest_year = _today().year - 1
        for year in range(latest_year - _CLIMATOLOGY_YEARS + 1, latest_year + 1):
            center = _shift_year(day, year)
            params = {
                "latitude": f"{lat:.{_COORD_PRECISION}f}",
                "longitude": f"{lon:.{_COORD_PRECISION}f}",
                "start_date": (center - timedelta(days=_CLIMATOLOGY_WINDOW_DAYS)).isoformat(),
                "end_date": (center + timedelta(days=_CLIMATOLOGY_WINDOW_DAYS)).isoformat(),
                "timezone": "auto",
                "wind_speed_unit": "ms",
                "daily": ",".join(_ARCHIVE_DAILY_FIELDS),
            }
            payload = _open_meteo_get(_build_url(_OPEN_METEO_ARCHIVE_URL, params), self.timeout)
            daily = payload.get("daily")
            if not isinstance(daily, Mapping):
                continue
            temp_min.extend(_as_floats(daily.get("temperature_2m_min")))
            temp_max.extend(_as_floats(daily.get("temperature_2m_max")))
            for value in _as_floats(daily.get("precipitation_sum")):
                precip.append(value)
                precip_days += 1
                if value >= _WET_DAY_THRESHOLD_MM:
                    wet_days += 1
            wind_speed.extend(_as_floats(daily.get("wind_speed_10m_max")))
            wind_gust.extend(_as_floats(daily.get("wind_gusts_10m_max")))
            for bearing in _as_floats(daily.get("wind_direction_10m_dominant")):
                dir_sin.append(math.sin(math.radians(bearing)))
                dir_cos.append(math.cos(math.radians(bearing)))
        if precip_days == 0 and not temp_max:
            return None
        return ForecastReading(
            stage_id=stage.stage_id,
            title=stage.title,
            date=stage.date,
            lat=lat,
            lon=lon,
            temp_min_c=_mean(temp_min),
            temp_max_c=_mean(temp_max),
            precip_probability_pct=(
                round(100.0 * wet_days / precip_days, 1) if precip_days else None
            ),
            precip_mm=_mean(precip),
            wind_speed_ms=_mean(wind_speed),
            wind_gust_ms=_mean(wind_gust),
            wind_dir_deg=_circular_mean(dir_sin, dir_cos),
            source="open-meteo-climatology",
            fetched_at=datetime.now(tz=UTC).isoformat(),
        )


def _rounded(stage: ForecastStage) -> tuple[float, float]:
    return round(stage.lat, _COORD_PRECISION), round(stage.lon, _COORD_PRECISION)


def _build_url(base: str, params: Mapping[str, Any]) -> str:
    return f"{base}?{urllib.parse.urlencode(params)}"


def _shift_year(day: date, year: int) -> date:
    try:
        return day.replace(year=year)
    except ValueError:
        # Feb 29 in a non-leap year -> use Feb 28 as the window center.
        return day.replace(year=year, day=day.day - 1)


def _first_float(value: Any) -> float | None:
    if isinstance(value, list) and value:
        value = value[0]
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _as_floats(value: Any) -> list[float]:
    if not isinstance(value, Sequence) or isinstance(value, str | bytes):
        return []
    result: list[float] = []
    for item in value:
        coerced = _first_float(item)
        if coerced is not None:
            result.append(coerced)
    return result


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 1)


def _circular_mean(sin_values: Sequence[float], cos_values: Sequence[float]) -> float | None:
    if not sin_values or not cos_values:
        return None
    bearing = math.degrees(
        math.atan2(sum(sin_values) / len(sin_values), sum(cos_values) / len(cos_values))
    )
    return round(bearing % 360.0, 1)


def forecast_cache_path(config: Config | None = None) -> Path:
    cfg = config or load_config()
    return cfg.log_dir / "tour_forecast_cache.json"


def forecast_stage_key(stage: ForecastStage) -> str:
    lat = round(stage.lat, _COORD_PRECISION)
    lon = round(stage.lon, _COORD_PRECISION)
    return f"{stage.stage_id}|{stage.date}|{lat:.{_COORD_PRECISION}f}|{lon:.{_COORD_PRECISION}f}"


def load_forecast_cache(config: Config | None = None) -> dict[str, dict[str, Any]]:
    path = forecast_cache_path(config)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    forecasts = payload.get("forecasts")
    if not isinstance(forecasts, dict):
        return {}
    return {
        str(key): value
        for key, value in forecasts.items()
        if isinstance(key, str) and isinstance(value, dict)
    }


@dataclass(frozen=True)
class ForecastRefresh(Mapping[str, dict[str, Any]]):
    forecasts: dict[str, dict[str, Any]]
    refreshed: int
    retained: int
    failures: tuple[str, ...]

    def __getitem__(self, key: str) -> dict[str, Any]:
        return self.forecasts[key]

    def __iter__(self):
        return iter(self.forecasts)

    def __len__(self) -> int:
        return len(self.forecasts)


def refresh_stage_forecasts(
    stages: Iterable[ForecastStage],
    *,
    config: Config | None = None,
    fetcher: ForecastFetcher | None = None,
) -> ForecastRefresh:
    cfg = config or load_config()
    path = forecast_cache_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    cache = load_forecast_cache(cfg)
    client = fetcher or OpenMeteoForecastFetcher()
    failures = []
    refreshed = retained = 0
    for stage in stages:
        key = forecast_stage_key(stage)
        try:
            reading = client.fetch(stage)
        except (OSError, ValueError, RuntimeError) as exc:
            failures.append(f"{stage.title}: {type(exc).__name__}")
        else:
            if reading is not None:
                cache[key] = asdict(reading)
                refreshed += 1
                continue
            failures.append(f"{stage.title}: no data")
        if key in cache:
            retained += 1
    result = ForecastRefresh(cache, refreshed, retained, tuple(failures))
    if not refreshed:
        return result
    payload = {
        "updated_at": datetime.now(tz=UTC).isoformat(),
        "provider": "open-meteo",
        "coordinate_precision": _COORD_PRECISION,
        "forecasts": cache,
    }
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    temp.replace(path)
    return result
