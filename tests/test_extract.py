"""Exercise the actual upstream import pipeline using synthetic, offline files."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest
from garmin_health_data import cli as upstream_cli

from garmin_analytics.extract import main

OPTIONAL_OBJECTS = [
    ("wellnessSpO2SleepSummaryDTO",),
    ("dailySleepDTO", "sleepScores"),
    ("dailySleepDTO", "sleepNeed"),
    ("dailySleepDTO", "nextSleepNeed"),
    *[
        ("dailySleepDTO", "sleepScores", key)
        for key in (
            "totalDuration",
            "stress",
            "awakeCount",
            "restlessness",
            "overall",
            "lightPercentage",
            "deepPercentage",
            "remPercentage",
        )
    ],
]


@pytest.fixture
def offline(monkeypatch):
    def no_auth():
        pytest.fail("Offline processing must not contact Garmin")

    monkeypatch.setattr(upstream_cli, "ensure_authenticated", no_auth)


def sleep_payload():
    return {
        "dailySleepDTO": {
            "sleepStartTimestampGMT": 1793232000000,
            "sleepEndTimestampGMT": 1793260800000,
            "sleepStartTimestampLocal": 1793206800000,
            "sleepTimeSeconds": 28800,
        }
    }


def write_sleep(tmp_path: Path, payload: dict, day: int = 29) -> Path:
    ingest = tmp_path / "garmin_files" / "ingest"
    ingest.mkdir(parents=True, exist_ok=True)
    path = ingest / f"1_SLEEP_2026-10-{day}T12-00-00Z.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def read_sleep(db: Path):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM sleep").fetchall()


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize("path", OPTIONAL_OBJECTS, ids=lambda path: ".".join(path))
def test_null_optional_sleep_objects_import(tmp_path, path):
    payload = sleep_payload()
    target = payload
    for key in path[:-1]:
        target = target.setdefault(key, {})
    target[path[-1]] = None
    source = write_sleep(tmp_path, payload)
    db = tmp_path / "garmin_data.db"

    assert main(["--process-only", "--db-path", str(db)]) == 0
    rows = read_sleep(db)
    assert len(rows) == 1
    assert rows[0]["sleep_time_seconds"] == 28800
    stored = tmp_path / "garmin_files" / "storage" / source.name
    assert json.loads(stored.read_text(encoding="utf-8")) == payload
    assert not list((tmp_path / "garmin_files" / "quarantine").iterdir())


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize("daily", [None, {}])
def test_absent_sleep_session_keeps_upstream_skip_behavior(tmp_path, daily):
    write_sleep(tmp_path, {"dailySleepDTO": daily})
    db = tmp_path / "garmin_data.db"

    assert main(["--process-only", "--db-path", str(db)]) == 0
    assert read_sleep(db) == []


@pytest.mark.usefixtures("offline")
def test_missing_optional_objects_and_valid_zero_values_are_preserved(tmp_path):
    payload = sleep_payload()
    payload["dailySleepDTO"]["sleepScores"] = {"overall": {"value": 0}}
    payload["dailySleepDTO"]["sleepNeed"] = {"baseline": 0, "actual": 480}
    payload["wellnessSpO2SleepSummaryDTO"] = {"numberOfEventsBelowThreshold": 0}
    write_sleep(tmp_path, payload)
    db = tmp_path / "garmin_data.db"

    assert main(["--process-only", "--db-path", str(db)]) == 0
    row = read_sleep(db)[0]
    assert row["score_overall_value"] == 0
    assert row["sleep_need_baseline"] == 0
    assert row["sleep_need_actual"] == 480
    assert row["number_of_events_below_threshold"] == 0
    assert row["next_sleep_need_baseline"] is None


@pytest.mark.usefixtures("offline")
def test_actual_null_combination_imports_without_fabricated_values(tmp_path):
    payload = sleep_payload()
    for key in ("sleepScores", "sleepNeed", "nextSleepNeed"):
        payload["dailySleepDTO"][key] = None
    payload["wellnessSpO2SleepSummaryDTO"] = None
    write_sleep(tmp_path, payload)
    db = tmp_path / "garmin_data.db"

    assert main(["--process-only", "--db-path", str(db)]) == 0
    row = read_sleep(db)[0]
    for key in (
        "sleep_need_baseline",
        "next_sleep_need_baseline",
        "score_overall_value",
        "number_of_events_below_threshold",
    ):
        assert row[key] is None


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize("partial", [False, True])
def test_invalid_nonnull_object_fails_even_when_other_days_succeed(tmp_path, capsys, partial):
    if partial:
        write_sleep(tmp_path, sleep_payload(), day=28)
    payload = sleep_payload()
    payload["dailySleepDTO"]["sleepNeed"] = "invalid"
    source = write_sleep(tmp_path, payload)
    db = tmp_path / "garmin_data.db"
    original_processor = upstream_cli.GarminProcessor
    original_session = upstream_cli.get_session

    assert main(["--process-only", "--db-path", str(db)]) == 1
    assert "1 database batch(es) failed" in capsys.readouterr().err
    assert len(read_sleep(db)) == int(partial)
    assert (tmp_path / "garmin_files" / "quarantine" / source.name).exists()
    assert upstream_cli.GarminProcessor is original_processor
    assert upstream_cli.get_session is original_session


def test_commit_failure_is_not_reported_as_success(monkeypatch, capsys):
    @contextmanager
    def broken_commit(_db_path):
        yield object()
        raise RuntimeError("commit failed")

    def upstream_main(**_kwargs):
        try:
            with upstream_cli.get_session("unused"):
                pass
        except RuntimeError:
            pass  # Simulate upstream quarantining and suppressing the failure.

    monkeypatch.setattr(upstream_cli, "get_session", broken_commit)
    monkeypatch.setattr(upstream_cli.extract, "main", upstream_main)
    assert main([]) == 1
    assert "commit failed" in capsys.readouterr().err
    assert upstream_cli.get_session is broken_commit


def test_invalid_arguments_preserve_failure_and_restore_upstream(capsys):
    original = upstream_cli.GarminProcessor
    assert main(["--not-a-real-option"]) == 2
    assert "No such option" in capsys.readouterr().err
    assert upstream_cli.GarminProcessor is original


@pytest.mark.parametrize("key", ["failures", "failed_accounts"])
def test_incomplete_download_stops_before_retention(tmp_path, monkeypatch, capsys, key):
    def download(**_):
        return {key: ["offline failure"], "garmin_files": int(key == "failures")}

    monkeypatch.setattr(upstream_cli, "ensure_authenticated", lambda: None)
    monkeypatch.setattr(upstream_cli, "extract_data", download)
    monkeypatch.setattr(upstream_cli, "prune_ts_metrics", lambda *a, **kw: pytest.fail("pruned"))
    assert main(["--db-path", str(tmp_path / "test.db"), "--prune-older-than", "12m"]) == 1
    assert "retention skipped" in capsys.readouterr().err
    assert upstream_cli.extract_data is download
