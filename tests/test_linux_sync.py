"""Exercise the POSIX sync pipeline without contacting Garmin or weather providers."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path

import click
import pytest
from garmin_health_data.garmin_client import GarminAuthenticationError, GarminTooManyRequestsError

from garmin_analytics import _auth_cli, sync
from garmin_analytics.sync_lock import sync_lock

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Bash and POSIX locks")
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts/bash"


@pytest.fixture
def device(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    tokens = tmp_path / ".garminconnect/1/garmin_tokens.json"
    tokens.parent.mkdir(parents=True)
    tokens.touch()
    cfg = tmp_path / "settings.toml"
    cfg.write_text(
        f'[paths]\ndb_path="{tmp_path}/data/home.db"\n'
        f'raw_files_dir="{tmp_path}/data/garmin_files"\nlog_dir="{tmp_path}/logs"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(cfg))
    monkeypatch.setattr(sync, "local_today", lambda _cfg: date(2025, 1, 2))
    monkeypatch.setattr(sync, "configure_logging", lambda *a, **kw: logging.getLogger("test"))
    config = sync.load_config()
    config.log_dir.mkdir()
    return config


def test_launcher_uses_repo_interpreter_outside_checkout(tmp_path):
    root = tmp_path / "repo with spaces"
    scripts = root / "scripts/bash"
    scripts.mkdir(parents=True)
    for file in ("sync.sh", "common.bash"):
        shutil.copy2(SCRIPTS / file, scripts / file)
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD" "$@"\nexit 7\n', encoding="ascii")
    python.chmod(0o700)
    result = subprocess.run(
        [scripts / "sync.sh", "--days", "4"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 7
    assert result.stdout.splitlines() == [
        str(root),
        "-m",
        "garmin_analytics.sync",
        "sync",
        "--days",
        "4",
    ]


def test_unattended_login_and_unauthenticated_sync_do_not_prompt(device, tmp_path):
    result = subprocess.run(
        [SCRIPTS / "auth.sh"], stdin=subprocess.DEVNULL, capture_output=True, check=False
    )
    assert result.returncode != 0 and b"interactive terminal" in result.stderr
    (tmp_path / ".garminconnect/1/garmin_tokens.json").unlink()
    assert sync.main(["sync"]) != 0
    assert not device.db_path.exists()
    assert not device.raw_files_dir.exists()


@pytest.mark.parametrize(
    ("error", "expected"),
    [(GarminTooManyRequestsError("limit"), 75), (GarminAuthenticationError("invalid"), 1)],
)
def test_login_distinguishes_throttling_without_retrying(error, expected, monkeypatch, capsys):
    calls = []

    def failed_login(*, args, prog_name, standalone_mode):
        calls.append(args)
        try:
            raise error
        except (GarminTooManyRequestsError, GarminAuthenticationError):
            raise click.ClickException("Authentication failed") from error

    monkeypatch.setattr(_auth_cli.cli, "main", failed_login)
    assert _auth_cli.main() == expected
    assert calls == [["auth"]]
    stderr = capsys.readouterr().err
    if expected == 75:
        assert "HTTP 429" in stderr and "Do not retry" in stderr
    else:
        assert "Authentication failed" in stderr and "429" not in stderr


def test_sync_retries_then_records_optional_failures_and_suppresses_duplicates(device, monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["stdin"] == subprocess.DEVNULL
        if cmd[2] == "garmin_analytics.extract":
            return subprocess.CompletedProcess(cmd, 1 if len(calls) == 1 else 0)
        if cmd[2] == "garmin_analytics.training_plan_sync":
            return subprocess.CompletedProcess(cmd, 0, '{"status":"ok","event_count":3}')
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(sync.subprocess, "run", run)
    assert sync.main(["sync", "--days", "4", "--retry-backoff-seconds", "0"]) == 0
    assert calls[0] == calls[1]
    assert calls[0][1:] == [
        "-m",
        "garmin_analytics.extract",
        "--db-path",
        str(device.db_path),
        "--start-date",
        "2024-12-30",
        "--end-date",
        "2025-01-03",
        "--downsample-older-than",
        "12m",
        "--downsample-grain",
        "60s",
        "--prune-older-than",
        "12m",
    ]
    assert calls[-1][2] == "garmin_analytics.weather"
    status = sync.read_last_sync_status(config=device)
    assert status["status"] == "ok" and status["latest_date"] == "2025-01-02"
    assert status["training_plan_sync"]["event_count"] == 3
    assert status["weather"] == "error"
    assert sync.main(["sync"]) == 0
    assert len(calls) == 4
    assert (
        sync.main(["sync", "--force", "--skip-retention", "--skip-training-plan", "--skip-weather"])
        == 0
    )
    assert len(calls) == 5
    assert "--prune-older-than" not in calls[-1] and "--downsample-grain" not in calls[-1]


def test_active_lock_skips_and_failed_extract_is_not_reported_as_success(device, monkeypatch):
    calls = []

    def fail(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(sync.subprocess, "run", fail)
    with sync_lock(device.raw_files_dir / ".sync.lock"):
        assert sync.main(["sync"]) == 0
    assert not calls and sync.read_last_sync_status(config=device) is None
    assert sync.main(["sync", "--max-extract-attempts", "1"]) != 0
    assert len(calls) == 1
    assert sync.read_last_sync_status(config=device)["status"] == "error"


def test_backfill_retries_only_failed_inclusive_ranges(device, monkeypatch):
    ranges = []

    def run(cmd, **kwargs):
        assert cmd[2] == "garmin_analytics.extract"
        ranges.append((cmd[cmd.index("--start-date") + 1], cmd[cmd.index("--end-date") + 1]))
        return subprocess.CompletedProcess(cmd, 1 if len(ranges) == 1 else 0)

    monkeypatch.setattr(sync.subprocess, "run", run)
    assert (
        sync.main(["backfill", "--start-year", "2024", "--end-year", "2024", "--retry-count", "0"])
        == 3
    )
    assert ranges == [("2024-01-01", "2024-07-01"), ("2024-07-01", "2025-01-01")]
    path = next(device.log_dir.glob("backfill-failures-*.json"))
    assert json.loads(path.read_text())["failed_chunks"][0]["end"] == "2024-06-30"
    assert sync.main(["backfill", "--retry-failed", str(path)]) == 0
    assert ranges[2:] == [ranges[0]]
