"""Unit tests for the sync-status banner + trigger_sync helper."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from garmin_analytics.sync_lock import sync_lock
from garmin_dashboard.components import sync_status


def test_trigger_sync_missing_script_returns_error(tmp_path: Path):
    missing = tmp_path / "nope.ps1"
    ok, msg = sync_status.trigger_sync(script_path=missing)
    assert not ok
    assert "not found" in msg.lower()


def test_trigger_sync_uses_injected_spawner(tmp_path: Path):
    script = tmp_path / "sync.ps1"
    script.write_text("# stub", encoding="utf-8")

    calls: list[dict] = []

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            calls.append({"cmd": cmd, "kwargs": kwargs})

    ok, msg = sync_status.trigger_sync(script_path=script, spawner=FakePopen)
    assert ok
    assert "background" in msg.lower()
    assert len(calls) == 1
    # First arg of the command line should be a shell/interpreter,
    # and the script path must appear somewhere in the args.
    cmd = calls[0]["cmd"]
    assert any(str(script) == c for c in cmd)
    assert calls[0]["kwargs"]["cwd"] == str(sync_status._repo_root())


@pytest.mark.skipif(os.name == "nt", reason="POSIX advisory locks")
def test_sync_probe_distinguishes_active_and_stale_locks(tmp_path: Path):
    path = tmp_path / ".sync.lock"
    with sync_lock(path):
        assert sync_status._sync_lock_held(path)
    assert path.exists() and not sync_status._sync_lock_held(path)


def test_trigger_sync_refuses_when_lock_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / "sync.ps1"
    script.write_text("# stub", encoding="utf-8")
    calls = []

    monkeypatch.setattr(sync_status, "_sync_lock_held", lambda: True)

    ok, msg = sync_status.trigger_sync(script_path=script, spawner=lambda *a, **k: calls.append(a))

    assert not ok
    assert "already running" in msg.lower()
    assert calls == []


def test_trigger_sync_handles_spawner_oserror(tmp_path: Path):
    script = tmp_path / "sync.ps1"
    script.write_text("# stub", encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("nope")

    ok, msg = sync_status.trigger_sync(script_path=script, spawner=boom)
    assert not ok
    assert "failed to launch" in msg.lower()


def test_parse_ts_handles_z_suffix():
    payload = {"ts": "2024-01-15T10:30:00Z"}
    parsed = sync_status._parse_ts(payload)
    assert parsed is not None
    assert parsed.tzinfo is not None


def test_parse_ts_returns_none_for_garbage():
    assert sync_status._parse_ts({"ts": "not a timestamp"}) is None
    assert sync_status._parse_ts({"ts": None}) is None
    assert sync_status._parse_ts({}) is None


@pytest.mark.parametrize(
    ("seconds", "expected_substr"),
    [
        (5, "seconds"),
        (120, "minutes"),
        (3700, "hour"),
        (86400 * 3, "days"),
    ],
)
def test_humanize_delta(seconds: int, expected_substr: str):
    from datetime import timedelta

    assert expected_substr in sync_status._humanize_delta(timedelta(seconds=seconds))
