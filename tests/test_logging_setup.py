"""Tests for garmin_analytics.logging_setup."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from garmin_analytics import config as config_mod
from garmin_analytics import logging_setup
from garmin_analytics.logging_setup import (
    RUN_SUMMARY_EVENT,
    configure_logging,
    log_run_summary,
    notify_failure,
    read_last_sync_status,
    write_last_sync_status,
)


@pytest.fixture(autouse=True)
def _reset_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config_mod.load_config.cache_clear()
    # Clear handlers between tests so each test starts with a fresh logger.
    for logger in logging_setup._CONFIGURED.values():
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
    logging_setup._CONFIGURED.clear()
    monkeypatch.delenv("GARMIN_ANALYTICS_CONFIG", raising=False)
    yield


def _write_config(
    tmp_path: Path, *, log_dir: str | None = None, db_path: str | None = None, toast: bool = True
) -> Path:
    cfg = tmp_path / "garmin_analytics.toml"
    log_dir = log_dir or str(tmp_path / "logs").replace("\\", "/")
    db_path = db_path or str(tmp_path / "garmin_data.db").replace("\\", "/")
    cfg.write_text(
        f'[paths]\nlog_dir = "{log_dir}"\ndb_path = "{db_path}"\n'
        f"[logging]\ntoast_on_failure = {'true' if toast else 'false'}\n",
        encoding="utf-8",
    )
    return cfg


def test_configure_logging_creates_handlers_and_files(tmp_path: Path):
    cfg_file = _write_config(tmp_path)
    cfg = config_mod.load_config(cfg_file)

    logger = configure_logging("sync", config=cfg)

    assert logger.name == "garmin_analytics.sync"
    # 3 handlers: JSON file, text file, stderr
    file_handlers = [h for h in logger.handlers if hasattr(h, "baseFilename")]
    assert len(file_handlers) == 2

    logger.info("hello", extra={"extras": {"foo": 42}})
    for handler in logger.handlers:
        handler.flush()

    json_path = cfg.log_dir / "sync.log"
    text_path = cfg.log_dir / "sync.log.txt"
    assert json_path.exists()
    assert text_path.exists()

    line = json_path.read_text(encoding="utf-8").strip().splitlines()[-1]
    payload = json.loads(line)
    assert payload["msg"] == "hello"
    assert payload["component"] == "sync"
    assert payload["level"] == "INFO"
    assert payload["foo"] == 42


def test_configure_logging_is_idempotent(tmp_path: Path):
    cfg_file = _write_config(tmp_path)
    cfg = config_mod.load_config(cfg_file)

    first = configure_logging("backup", config=cfg)
    second = configure_logging("backup", config=cfg)

    assert first is second
    # 2 file handlers + 1 stderr
    file_handlers = [h for h in first.handlers if hasattr(h, "baseFilename")]
    assert len(file_handlers) == 2


def test_log_run_summary_emits_canonical_event(tmp_path: Path):
    cfg_file = _write_config(tmp_path)
    cfg = config_mod.load_config(cfg_file)

    logger = configure_logging("sync", config=cfg)
    log_run_summary(
        logger,
        status="ok",
        duration_sec=12.345,
        extra={"rows_added": 7, "files_added": 2, "errors": 0},
    )
    for handler in logger.handlers:
        handler.flush()

    lines = (cfg.log_dir / "sync.log").read_text(encoding="utf-8").strip().splitlines()
    payload = json.loads(lines[-1])
    assert payload["msg"] == RUN_SUMMARY_EVENT
    assert payload["event"] == RUN_SUMMARY_EVENT
    assert payload["status"] == "ok"
    assert payload["duration_sec"] == 12.345
    assert payload["rows_added"] == 7


def test_write_and_read_last_sync_status_round_trip(tmp_path: Path):
    cfg_file = _write_config(tmp_path)
    cfg = config_mod.load_config(cfg_file)

    target = write_last_sync_status(
        status="ok",
        duration_sec=4.2,
        latest_date="2026-01-15",
        config=cfg,
        extra={"rows_added": 100},
    )
    assert target == cfg.data_dir / "last_sync.json"

    parsed = read_last_sync_status(config=cfg)
    assert parsed is not None
    assert parsed["status"] == "ok"
    assert parsed["latest_date"] == "2026-01-15"
    assert parsed["duration_sec"] == 4.2
    assert parsed["rows_added"] == 100


def test_read_last_sync_status_returns_none_when_missing(tmp_path: Path):
    cfg_file = _write_config(tmp_path)
    cfg = config_mod.load_config(cfg_file)

    assert read_last_sync_status(config=cfg) is None


def test_notify_failure_respects_toast_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_file = _write_config(tmp_path, toast=False)
    cfg = config_mod.load_config(cfg_file)

    # Sentinel — _find_powershell would normally be invoked; assert we
    # short-circuit BEFORE touching it.
    def boom():
        raise AssertionError("should not look for PowerShell when toast disabled")

    monkeypatch.setattr(logging_setup, "_find_powershell", boom)
    assert notify_failure("sync", "anything", config=cfg) is False


def test_notify_failure_skips_when_powershell_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_file = _write_config(tmp_path, toast=True)
    cfg = config_mod.load_config(cfg_file)
    monkeypatch.setattr(logging_setup.platform, "system", lambda: "Windows")
    monkeypatch.setattr(logging_setup, "_find_powershell", lambda: None)

    assert notify_failure("sync", "boom", config=cfg) is False


def test_data_dir_property_points_at_db_parent(tmp_path: Path):
    custom_db = str(tmp_path / "warehouse" / "garmin_data.db").replace("\\", "/")
    cfg_file = _write_config(tmp_path, db_path=custom_db)
    cfg = config_mod.load_config(cfg_file)
    assert cfg.data_dir.name == "warehouse"


def test_log_level_can_be_overridden(tmp_path: Path):
    cfg_file = _write_config(tmp_path)
    cfg = config_mod.load_config(cfg_file)

    logger = configure_logging("dashboard", config=cfg, level="DEBUG")
    assert logger.level == logging.DEBUG
