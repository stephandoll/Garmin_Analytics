"""Portable configuration loader for the Garmin Analytics stack.

Every component (sync, backup, dashboard, MCP server, bootstrap, doctor)
loads its settings through :func:`load_config`. Defaults come from
``garmin_analytics.toml.example`` (committed to git); user overrides live
in ``garmin_analytics.toml`` (git-ignored, kept separately from data ZIPs).

The config is intentionally a *single* source of truth: changing a
setting in one place propagates to every component on the next process
start. Components must NEVER read settings from environment variables or
sniff CLI flags for things that belong here — add to the schema instead.

Discovery order
---------------

1. Explicit path passed to :func:`load_config(path=...)` (used by tests).
2. ``$GARMIN_ANALYTICS_CONFIG`` env var (used by scheduled tasks).
3. ``<cwd>/garmin_analytics.toml``.
4. ``<repo root>/garmin_analytics.toml`` — auto-detected by walking up
   from ``__file__`` looking for ``pyproject.toml``.
5. Defaults from the bundled example template (read-only fallback so the
   package is usable before bootstrap).

The first hit wins; subsequent files are NOT merged. Bootstrap copies
the example to a real file on first run.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, fields, is_dataclass
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, TypeVar, cast, get_args, get_origin, get_type_hints
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - only exercised on 3.10
    import tomli as tomllib


__all__ = [
    "BackupConfig",
    "Config",
    "ConfigError",
    "DashboardConfig",
    "EventReadinessConfig",
    "LoggingConfig",
    "McpConfig",
    "PathsConfig",
    "SyncConfig",
    "TrainingPlansConfig",
    "UnitsConfig",
    "UserConfig",
    "WeatherConfig",
    "default_config_path",
    "example_config_path",
    "load_config",
]


class ConfigError(ValueError):
    """Raised for invalid TOML structure or out-of-range values."""


# ---------------------------------------------------------------------------
# Section dataclasses — each mirrors a [section] in garmin_analytics.toml.
# Defaults match garmin_analytics.toml.example.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UserConfig:
    timezone: str = "America/Los_Angeles"
    user_id: int | None = None

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ConfigError(f"Invalid timezone in [user] timezone: {self.timezone!r}") from exc
        if self.user_id is not None and (type(self.user_id) is not int or self.user_id <= 0):
            raise ConfigError("[user].user_id must be a positive integer")


@dataclass(frozen=True, slots=True)
class UnitsConfig:
    distance: Literal["mi", "km"] = "mi"
    elevation: Literal["ft", "m"] = "ft"
    temperature: Literal["F", "C"] = "F"
    weight: Literal["lb", "kg"] = "lb"
    pace: Literal["min/mi", "min/km"] = "min/mi"


@dataclass(frozen=True, slots=True)
class PathsConfig:
    db_path: str = "./garmin_data.db"
    raw_files_dir: str = "./garmin_files"
    backup_dest: str = "~/Backups/Garmin"
    log_dir: str = "./logs"
    insights_html: str = "./exports/garmin-fitness-insights.html"


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    keep_days: int = 14
    toast_on_failure: bool = True


@dataclass(frozen=True, slots=True)
class SyncConfig:
    retention_downsample_older_than: str = "12m"
    retention_downsample_grain: str = "60s"
    retention_prune_older_than: str = "12m"


@dataclass(frozen=True, slots=True)
class WeatherConfig:
    enabled: bool = True
    provider: Literal["open-meteo"] = "open-meteo"
    backfill_on_sync: bool = True


@dataclass(frozen=True, slots=True)
class DashboardConfig:
    default_rolling_window_samples: int = 5
    default_intraday_grain: str = "auto"
    map_color_metric: Literal["speed", "hr", "power"] = "speed"


@dataclass(frozen=True, slots=True)
class EventReadinessConfig:
    event_group_gap_days: int = 1
    active_day_min_distance_m: float = 40_000.0
    active_day_min_hours: float = 2.5
    match_distance_weight: float = 0.45
    match_elevation_weight: float = 0.30
    match_days_weight: float = 0.25
    historical_match_limit: int = 8
    durability_windows_days: str = "90,180,365"
    durability_block_days: str = "2,3,4,7"
    durability_warning_pct: float = 115.0
    fatigue_tsb_threshold: float = -20.0
    very_fresh_tsb_threshold: float = 20.0
    fresh_status_tsb_threshold: float = 25.0
    taper_tsb_min: float = -10.0
    building_ctl_delta: float = 2.0
    day1_load_spike_ratio: float = 1.4
    low_sleep_score: float = 65.0
    high_stress: float = 55.0
    low_body_battery: float = 25.0
    gpx_output_dir: str = "./exports/courses"


@dataclass(frozen=True, slots=True)
class McpConfig:
    max_rows_per_query: int = 10_000
    max_points_per_series: int = 500
    query_timeout_sec: int = 30

    def __post_init__(self) -> None:
        if min(self.max_rows_per_query, self.max_points_per_series, self.query_timeout_sec) < 1:
            raise ConfigError("MCP query and series limits must be positive")


@dataclass(frozen=True, slots=True)
class TrainingPlansConfig:
    output_dir: str = "./training_plans"
    garmin_push_enabled: bool = False
    default_dry_run: bool = True
    calendar_sync_enabled: bool = True
    event_sync_enabled: bool = True
    calendar_months_back: int = 1
    calendar_months_ahead: int = 6
    course_surface_osm_enabled: bool = False
    course_surface_osm_endpoint: str = "https://overpass-api.de/api/interpreter"
    course_surface_osm_radius_m: int = 30
    course_surface_osm_timeout_sec: int = 30


@dataclass(frozen=True, slots=True)
class BackupConfig:
    keep_last: int = 10
    include_tokens: bool = False
    schedule: Literal["daily", "weekly", "monthly"] = "weekly"


@dataclass(frozen=True, slots=True)
class Config:
    """Aggregated configuration loaded from ``garmin_analytics.toml``."""

    user: UserConfig = field(default_factory=UserConfig)
    units: UnitsConfig = field(default_factory=UnitsConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    weather: WeatherConfig = field(default_factory=WeatherConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    event_readiness: EventReadinessConfig = field(default_factory=EventReadinessConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    training_plans: TrainingPlansConfig = field(default_factory=TrainingPlansConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)

    source_path: Path | None = None
    """Where the loaded TOML came from; ``None`` when only defaults are in use."""

    repo_root: Path | None = None
    """Resolved repository root used to anchor relative paths in [paths]."""

    # ------------------------------------------------------------------
    # Path resolution helpers — anchor relative paths in [paths] to
    # repo_root (when known) so a script invoked from any cwd behaves the
    # same as one invoked from the repo root.
    # ------------------------------------------------------------------

    def resolve(self, raw_path: str | os.PathLike[str]) -> Path:
        """Resolve a ``[paths]`` entry to an absolute :class:`Path`."""
        if os.name != "nt" and PureWindowsPath(raw_path).drive:
            raise ConfigError(f"Replace Windows path {raw_path!r} with a local path in the TOML.")
        candidate = Path(raw_path).expanduser()
        if candidate.is_absolute():
            return candidate
        anchor = self.repo_root or Path.cwd()
        return (anchor / candidate).resolve()

    @property
    def db_path(self) -> Path:
        return self.resolve(self.paths.db_path)

    @property
    def raw_files_dir(self) -> Path:
        return self.resolve(self.paths.raw_files_dir)

    @property
    def backup_dest(self) -> Path:
        return self.resolve(self.paths.backup_dest)

    @property
    def log_dir(self) -> Path:
        return self.resolve(self.paths.log_dir)

    @property
    def event_readiness_gpx_output_dir(self) -> Path:
        return self.resolve(self.event_readiness.gpx_output_dir)

    @property
    def training_plans_output_dir(self) -> Path:
        root = self.resolve(self.training_plans.output_dir)
        return root / str(self.user.user_id) if self.user.user_id is not None else root

    @property
    def training_plan_calendar_cache_path(self) -> Path:
        return self.training_plans_output_dir / "garmin_connect_calendar.json"

    @property
    def data_dir(self) -> Path:
        """Directory that holds ``garmin_data.db`` and ``last_sync.json``."""
        return self.db_path.parent

    def validate_extraction_paths(self) -> None:
        """Upstream derives its lifecycle directory from --db-path."""
        expected = self.db_path.resolve().parent / "garmin_files"
        if self.raw_files_dir.resolve() != expected.resolve():
            raise ConfigError(f"[paths].raw_files_dir must point to {expected} for extraction.")


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def example_config_path() -> Path:
    """Return the bundled example TOML shipped with the repo."""
    return _find_repo_root(Path(__file__)) / "garmin_analytics.toml.example"


def default_config_path() -> Path:
    """Return the conventional user config path (``<repo>/garmin_analytics.toml``)."""
    return _find_repo_root(Path(__file__)) / "garmin_analytics.toml"


@lru_cache(maxsize=8)
def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Load and validate ``garmin_analytics.toml``.

    When ``path`` is ``None`` the discovery rules in the module docstring
    apply. Returns a frozen :class:`Config` populated entirely from
    defaults if no file is found anywhere — the package therefore works
    before bootstrap, just with example values.
    """
    resolved = _discover_path(path)
    repo_root = _find_repo_root(Path(__file__))

    raw: dict[str, Any] = {}
    source: Path | None = None
    if resolved is not None and resolved.is_file():
        try:
            with resolved.open("rb") as f:
                raw = tomllib.load(f)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Failed to parse {resolved}: {exc}") from exc
        source = resolved
    elif example_config_path().is_file():
        with example_config_path().open("rb") as f:
            raw = tomllib.load(f)
        # Defaults-only mode — record no source_path so callers can detect
        # "user hasn't created a real config yet".

    sections: dict[str, Any] = {}
    for f in fields(Config):
        if f.name in {"source_path", "repo_root"}:
            continue
        section_cls = f.default_factory  # type: ignore[union-attr]
        section_data = raw.get(f.name, {})
        if not isinstance(section_data, dict):
            raise ConfigError(f"[{f.name}] must be a TOML table, got {type(section_data).__name__}")
        sections[f.name] = _build_section(section_cls(), section_data, f.name)

    return Config(**sections, source_path=source, repo_root=repo_root)


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


T = TypeVar("T")


def _discover_path(explicit: str | os.PathLike[str] | None) -> Path | None:
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env_path = os.environ.get("GARMIN_ANALYTICS_CONFIG")
    if env_path:
        return Path(env_path).expanduser().resolve()
    cwd_candidate = Path.cwd() / "garmin_analytics.toml"
    if cwd_candidate.is_file():
        return cwd_candidate.resolve()
    repo_candidate = default_config_path()
    if repo_candidate.is_file():
        return repo_candidate.resolve()
    return None


def _find_repo_root(start: Path) -> Path:
    """Walk up from ``start`` until a ``pyproject.toml`` is found.

    Used to anchor relative paths in [paths] and to locate the example
    TOML at install time. Falls back to the start directory's parent if
    nothing is found (e.g. when the package is installed into site-packages
    rather than an editable repo).
    """
    for parent in (start, *start.parents):
        if (parent / "pyproject.toml").is_file():
            return parent
    return start.parent


def _build_section(default: T, overrides: dict[str, Any], section_name: str) -> T:
    """Apply ``overrides`` on top of ``default`` with strict type checks."""
    if not is_dataclass(default):  # pragma: no cover - defensive
        raise TypeError(f"{type(default).__name__} is not a dataclass")
    valid_fields = {f.name: f for f in fields(default)}
    # Resolve PEP 563 string annotations once per section so _coerce sees
    # real types (Literal["mi","km"], int, bool, ...).
    resolved_hints = get_type_hints(type(default))
    unknown = set(overrides) - set(valid_fields)
    if unknown:
        raise ConfigError(
            f"Unknown keys in [{section_name}]: {sorted(unknown)}. Valid: {sorted(valid_fields)}"
        )
    merged: dict[str, Any] = {}
    for name in valid_fields:
        if name in overrides:
            merged[name] = _coerce(
                overrides[name],
                resolved_hints.get(name, Any),
                f"{section_name}.{name}",
            )
        else:
            merged[name] = getattr(default, name)
    return cast(T, type(default)(**merged))


def _coerce(value: Any, annotation: Any, dotted_name: str) -> Any:
    """Best-effort coercion + validation against the dataclass annotation."""
    origin = get_origin(annotation)
    if origin is Literal:
        choices = get_args(annotation)
        if value not in choices:
            raise ConfigError(f"{dotted_name}={value!r} not in {list(choices)}")
        return value
    if annotation is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{dotted_name} must be a boolean, got {type(value).__name__}")
        return value
    if annotation is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{dotted_name} must be an int, got {type(value).__name__}")
        return value
    if annotation is str:
        if not isinstance(value, str):
            raise ConfigError(f"{dotted_name} must be a string, got {type(value).__name__}")
        return value
    return value
