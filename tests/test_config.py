"""Tests for :mod:`garmin_analytics.config`."""

from __future__ import annotations

from pathlib import Path

import pytest

from garmin_analytics.config import (
    Config,
    ConfigError,
    example_config_path,
    load_config,
)


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    load_config.cache_clear()


def test_defaults_only_when_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GARMIN_ANALYTICS_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    # Shadow the repo-level fallback so this test is deterministic regardless
    # of whether the developer's working tree happens to have a real
    # ``garmin_analytics.toml`` checked out (e.g. created by ``bootstrap.ps1``).
    import garmin_analytics.config as _cfg_mod

    monkeypatch.setattr(_cfg_mod, "default_config_path", lambda: tmp_path / "nope.toml")
    cfg = load_config()
    assert cfg.user.timezone == "America/Los_Angeles"
    assert cfg.units.distance == "mi"
    assert cfg.mcp.max_points_per_series == 500
    assert cfg.training_plans.output_dir == "./training_plans"
    assert cfg.training_plans.garmin_push_enabled is False
    assert cfg.training_plans.default_dry_run is True
    assert cfg.training_plans.calendar_sync_enabled is True
    assert cfg.training_plans.event_sync_enabled is True
    assert cfg.training_plans.calendar_months_back == 1
    assert cfg.training_plans.calendar_months_ahead == 6
    assert cfg.training_plans.course_surface_osm_enabled is False
    assert cfg.training_plans.course_surface_osm_radius_m == 30
    # source_path is None when only defaults are used.
    assert cfg.source_path is None


def test_loads_example_file_when_present_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    example = example_config_path()
    assert example.is_file(), "example TOML must ship with the repo"
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(example))
    load_config.cache_clear()
    cfg = load_config()
    assert cfg.source_path == example.resolve()
    assert cfg.units.distance == "mi"
    assert cfg.backup.keep_last == 10


def test_partial_overrides_keep_other_defaults(tmp_path: Path) -> None:
    cfg_file = tmp_path / "garmin_analytics.toml"
    cfg_file.write_text(
        """
        [units]
        distance = "km"
        temperature = "C"

        [mcp]
        max_points_per_series = 250

        [training_plans]
        output_dir = "./plans"
        garmin_push_enabled = true
        """,
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.units.distance == "km"
    assert cfg.units.temperature == "C"
    # Unchanged defaults still apply.
    assert cfg.units.elevation == "ft"
    assert cfg.mcp.max_points_per_series == 250
    assert cfg.mcp.max_rows_per_query == 10_000
    assert cfg.training_plans.output_dir == "./plans"
    assert cfg.training_plans.garmin_push_enabled is True
    assert cfg.training_plans.default_dry_run is True
    assert cfg.training_plans.calendar_sync_enabled is True
    assert cfg.training_plans.event_sync_enabled is True
    assert cfg.training_plans.calendar_months_back == 1
    assert cfg.training_plans.calendar_months_ahead == 6
    assert cfg.training_plans.course_surface_osm_enabled is False


def test_rejects_unknown_key(tmp_path: Path) -> None:
    cfg_file = tmp_path / "garmin_analytics.toml"
    cfg_file.write_text(
        """
        [units]
        distance = "mi"
        oops = true
        """,
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Unknown keys in \\[units\\]"):
        load_config(cfg_file)


def test_rejects_invalid_literal(tmp_path: Path) -> None:
    cfg_file = tmp_path / "garmin_analytics.toml"
    cfg_file.write_text(
        """
        [units]
        distance = "leagues"
        """,
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=r"units\.distance"):
        load_config(cfg_file)


def test_rejects_wrong_type(tmp_path: Path) -> None:
    cfg_file = tmp_path / "garmin_analytics.toml"
    cfg_file.write_text(
        """
        [mcp]
        max_points_per_series = "lots"
        """,
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=r"mcp\.max_points_per_series"):
        load_config(cfg_file)


def test_resolve_path_uses_repo_root_for_relative(tmp_path: Path) -> None:
    cfg_file = tmp_path / "garmin_analytics.toml"
    cfg_file.write_text('[paths]\ndb_path = "./garmin_data.db"\n', encoding="utf-8")
    cfg = load_config(cfg_file)
    # repo_root is detected from the package, not the cfg file, so we just
    # check the resolved path is absolute and ends with the right name.
    resolved = cfg.db_path
    assert resolved.is_absolute()
    assert resolved.name == "garmin_data.db"


def test_resolve_path_passes_absolute_through(tmp_path: Path) -> None:
    abs_db = tmp_path / "elsewhere.db"
    cfg_file = tmp_path / "garmin_analytics.toml"
    cfg_file.write_text(f'[paths]\ndb_path = "{abs_db.as_posix()}"\n', encoding="utf-8")
    cfg = load_config(cfg_file)
    assert cfg.db_path == abs_db


def test_explicit_path_wins_over_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / "env.toml"
    env_file.write_text('[units]\ndistance = "km"\n', encoding="utf-8")
    explicit_file = tmp_path / "explicit.toml"
    explicit_file.write_text('[units]\ndistance = "mi"\n', encoding="utf-8")
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(env_file))
    cfg = load_config(explicit_file)
    assert cfg.units.distance == "mi"
    assert cfg.source_path == explicit_file.resolve()


def test_config_is_frozen() -> None:
    cfg = Config()
    with pytest.raises(AttributeError):
        cfg.user = "anything"  # type: ignore[misc]


def test_malformed_toml_raises_config_error(tmp_path: Path) -> None:
    cfg_file = tmp_path / "broken.toml"
    cfg_file.write_text("[units\ndistance = mi", encoding="utf-8")
    with pytest.raises(ConfigError, match="Failed to parse"):
        load_config(cfg_file)
