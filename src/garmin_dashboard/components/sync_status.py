"""Sync-health banner shown at the top of every page.

Reads ``<data_dir>/last_sync.json`` via :func:`read_last_sync_status`
and renders a colored Streamlit banner per plan.md:

* green  -- synced <= 24h ago
* amber  -- synced 24h-7d ago
* red    -- synced > 7d ago, or last run failed, or status file missing

The banner also exposes a "Run sync now" button. The button shells out
to ``scripts/sync.ps1`` (or ``scripts/bash/sync.sh`` on non-Windows)
in a non-blocking ``Popen`` so the dashboard stays responsive while the
sync runs in the background. Stdout/stderr from the launched process
are tee'd to ``logs/sync_launch_<ts>.log`` so silent failures (e.g.,
a PowerShell parse error before the script can write
``last_sync.json``) can still be diagnosed.
"""

from __future__ import annotations

import contextlib
import os
import platform
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import streamlit as st

from garmin_analytics.config import Config, load_config
from garmin_analytics.diagnostics import check_oauth_tokens
from garmin_analytics.logging_setup import read_last_sync_status
from garmin_analytics.sync_lock import sync_lock
from garmin_analytics.timeutil import UTC

__all__ = ["render_sync_banner", "trigger_sync"]


def _parse_ts(payload: dict[str, Any]) -> datetime | None:
    raw = payload.get("ts")
    if not isinstance(raw, str):
        return None
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _humanize_delta(delta: timedelta) -> str:
    total_sec = int(delta.total_seconds())
    if total_sec < 60:
        return f"{total_sec} seconds ago"
    if total_sec < 3600:
        return f"{total_sec // 60} minutes ago"
    if total_sec < 86400:
        hours = total_sec // 3600
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = total_sec // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"


def _repo_root() -> Path:
    # src/garmin_dashboard/components/sync_status.py -> repo root is 4 levels up.
    return Path(__file__).resolve().parents[3]


def _sync_script_path() -> Path:
    root = _repo_root()
    if platform.system() == "Windows":
        return root / "scripts" / "sync.ps1"
    return root / "scripts" / "bash" / "sync.sh"


def _sync_lock_path() -> Path:
    return load_config().raw_files_dir / ".sync.lock"


def _sync_lock_held(lock_path: Path | None = None) -> bool:
    path = lock_path or _sync_lock_path()
    if not path.exists():
        return False
    try:
        if platform.system() != "Windows":
            with sync_lock(path) as acquired:
                return not acquired
        with path.open("a+b"):
            return False
    except OSError:
        return True


def trigger_sync(
    *,
    days: int = 7,
    script_path: Path | None = None,
    spawner=subprocess.Popen,  # type: ignore[assignment]
) -> tuple[bool, str]:
    """Launch the sync script in the background.

    Returns ``(ok, message)``. The caller is responsible for surfacing
    the message to the user. ``spawner`` is injected for testing.

    Stdout/stderr from the launched process are written to a timestamped
    file under ``<log_dir>/sync_launch_<ts>.log`` so that silent failures
    of the wrapper script (e.g., a PowerShell parse error before the
    script can write ``last_sync.json``) are still diagnosable. The path
    of that log is returned in the success message.
    """
    path = script_path or _sync_script_path()
    if not path.exists():
        return False, f"Sync script not found at {path}"
    if _sync_lock_held():
        return False, "A Garmin sync is already running. Wait for it to finish, then refresh."

    log_path = _launch_log_path()
    log_handle: Any = subprocess.DEVNULL
    if log_path is not None:
        try:
            log_handle = log_path.open("wb")
        except OSError:
            # Falling back to DEVNULL means we lose the launch log this run,
            # but the sync itself can still proceed.
            log_handle = subprocess.DEVNULL

    try:
        if platform.system() == "Windows":
            # Prefer pwsh.exe (PowerShell 7+) when installed -- the script
            # uses PS 7-only syntax in places. Fall back to powershell.exe
            # (Windows PowerShell 5.1) only when pwsh isn't available.
            shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            cmd = [
                shell,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(path),
                "-Days",
                str(days),
            ]
        else:
            cmd = ["bash", str(path), "--days", str(days)]
        # When stdout is redirected to a file, Python on Windows defaults
        # to cp1252 for the child's streams. The garmin-health-data CLI
        # writes emoji to stdout and crashes under cp1252, so force UTF-8.
        child_env = os.environ.copy()
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env["PYTHONUTF8"] = "1"
        spawner(
            cmd,
            cwd=str(_repo_root()),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=child_env,
        )
    except OSError as exc:
        if log_handle is not subprocess.DEVNULL:
            with contextlib.suppress(OSError):
                log_handle.close()
        return False, f"Failed to launch sync: {exc}"

    # subprocess.Popen duplicates the file descriptor for the child, so the
    # parent's handle can be released immediately. This avoids leaking an
    # open file handle for the lifetime of the dashboard process.
    if log_handle is not subprocess.DEVNULL:
        with contextlib.suppress(OSError):
            log_handle.close()

    log_hint = f" Launch log: {log_path.name}" if log_path is not None else ""
    return (
        True,
        f"Sync started in the background ({path.name}, last {days} days)." + log_hint,
    )


def _launch_log_path() -> Path | None:
    """Pick a per-launch log file under the configured log dir, if possible."""
    log_dir = load_config().log_dir
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    ts = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    return log_dir / f"sync_launch_{ts}.log"


def render_sync_banner(config: Config | None = None) -> None:
    """Render the sync-health banner. Returns nothing; writes to Streamlit."""
    status = read_last_sync_status(config=config)
    now = datetime.now(tz=UTC)
    needs_login = platform.system() != "Windows" and check_oauth_tokens().status != "ok"

    cols = st.columns([5, 1])

    with cols[0]:
        if needs_login:
            st.warning(
                "Showing local data. To enable sync, run `./scripts/bash/auth.sh` "
                "in a terminal from the repository root, then refresh."
            )
        elif status is None:
            st.error(
                "No sync history yet. Click *Run sync now* or wait for the "
                "scheduled task to populate the warehouse.",
                icon="🚫",
            )
        else:
            ts = _parse_ts(status)
            age = now - ts if ts else None
            err = status.get("err")
            run_status = str(status.get("status", "unknown")).lower()

            if run_status == "ok" and age is not None and age <= timedelta(hours=24):
                st.success(f"Warehouse synced {_humanize_delta(age)}.", icon="✅")
            elif run_status == "ok" and age is not None and age <= timedelta(days=7):
                st.warning(
                    f"Last sync was {_humanize_delta(age)} — consider clicking "
                    "*Run sync now* to refresh.",
                    icon="⚠️",
                )
            elif err:
                st.error(f"Last sync failed: {err}", icon="❌")
            else:
                age_text = _humanize_delta(age) if age is not None else "unknown time"
                st.error(
                    f"Last sync was {age_text} — data is stale. Click *Run sync now*.",
                    icon="❌",
                )

    with cols[1]:
        if st.button("Run sync now", width="stretch", key="run_sync_now_btn", disabled=needs_login):
            ok, message = trigger_sync()
            if ok:
                st.toast(message, icon="🔄")
            else:
                st.toast(message, icon="⚠️")
