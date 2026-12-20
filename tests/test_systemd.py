"""Generate timers in an isolated user config without invoking the real manager."""

from __future__ import annotations

import subprocess
import sys

import pytest

from garmin_analytics import systemd

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="systemd user units")


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / "settings.toml"
    cfg.write_text('[paths]\nbackup_dest="~/drive with spaces/Garmin"\n', encoding="utf-8")
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(cfg))
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, *, check: calls.append(cmd))
    return tmp_path / "systemd/user", calls


def test_install_only_rearms_neither_timer_and_preserves_other_units(manager):
    directory, calls = manager
    directory.mkdir(parents=True)
    unrelated = directory / "other.service"
    unrelated.write_text("custom", encoding="utf-8")
    assert systemd.main(["sync", "--install-only"]) == 0
    assert systemd.main(["sync", "--install-only"]) == 0
    assert calls == [["systemctl", "--user", "daemon-reload"]] * 2
    assert unrelated.read_text() == "custom"
    timer = (directory / "garmin-analytics-sync.timer").read_text()
    assert "OnCalendar=*-*-* 06:30:00" in timer and "Persistent=true" in timer


def test_backup_preserves_mount_guard_at_execution(manager, tmp_path, monkeypatch):
    directory, calls = manager
    mount = tmp_path / "drive with spaces"
    args = ["backup", "--require-mount", str(mount), "--after", "mount-provider.service"]
    assert systemd.main(args) != 0
    assert not calls and not directory.exists()
    monkeypatch.setattr(type(mount), "is_mount", lambda path: path == mount)
    assert systemd.main(args) == 0
    service = (directory / "garmin-analytics-backup.service").read_text()
    assert "After=mount-provider.service" in service
    assert f'"--require-mount" "{mount}"' in service
    assert "--include-tokens" not in service
    assert (
        "OnCalendar=Sun *-*-* 03:30:00" in (directory / "garmin-analytics-backup.timer").read_text()
    )
    assert calls[-1] == ["systemctl", "--user", "enable", "--now", "garmin-analytics-backup.timer"]
    assert systemd.main(["backup", "--install-only"]) == 0
    assert (directory / "garmin-analytics-backup.service").read_text() == service


def test_existing_unmanaged_timer_prevents_partial_install(manager):
    directory, calls = manager
    directory.mkdir(parents=True)
    timer = directory / "garmin-analytics-sync.timer"
    timer.write_text("not ours", encoding="utf-8")
    assert systemd.main(["sync", "--install-only"]) != 0
    assert not calls
    assert timer.read_text() == "not ours"
    assert not (directory / "garmin-analytics-sync.service").exists()
