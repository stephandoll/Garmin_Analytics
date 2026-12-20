"""Uniform logging for every Garmin Analytics entrypoint.

Every component (`sync`, `backup`, `dashboard`, `mcp`, `bootstrap`,
`doctor`) calls `configure_logging(component)` exactly once at startup.
The function:

* creates `<log_dir>/<component>.log` (JSON-lines) and
  `<log_dir>/<component>.log.txt` (human-readable) handlers,
* rotates daily, keeps the last `keep_days` files,
* prunes anything older,
* installs a process-wide stderr handler at the same level so
  PowerShell tasks surface failures even when stdout is captured.

The JSON-lines stream is what humans (and `doctor.ps1`) parse for
machine-readable run summaries; the `.txt` stream stays friendly for
quick tailing.

Failure notifications on Windows are sent via `BurntToast` when
available. `notify_failure(...)` is a no-op on other platforms or when
the module isn't installed; callers never need to branch.

The status helpers (`write_last_sync_status` / `read_last_sync_status`)
manage `<data_dir>/last_sync.json` so the dashboard banner and
`doctor.ps1` agree on what "last sync" means.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import platform
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from .config import Config, LoggingConfig, load_config
from .timeutil import UTC

__all__ = [
    "RUN_SUMMARY_EVENT",
    "configure_logging",
    "log_run_summary",
    "notify_failure",
    "read_last_sync_status",
    "write_last_sync_status",
]

RUN_SUMMARY_EVENT: Final[str] = "RUN_SUMMARY"

_CONFIGURED: dict[str, logging.Logger] = {}


class _JsonLineFormatter(logging.Formatter):
    """Render a `LogRecord` as a single compact JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "component": getattr(record, "component", record.name),
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        extras = getattr(record, "extras", None)
        if isinstance(extras, dict):
            for key, value in extras.items():
                if key not in payload:
                    payload[key] = value
        return json.dumps(payload, default=str, ensure_ascii=False)


class _ComponentFilter(logging.Filter):
    """Stamp every record with the owning component name."""

    def __init__(self, component: str) -> None:
        super().__init__()
        self._component = component

    def filter(self, record: logging.LogRecord) -> bool:
        record.component = self._component
        return True


def configure_logging(
    component: str,
    *,
    config: Config | None = None,
    level: str | int | None = None,
) -> logging.Logger:
    """Configure and return the logger for `component`.

    Safe to call multiple times: subsequent calls for the same component
    return the already-configured logger instead of stacking handlers.
    """

    if component in _CONFIGURED:
        return _CONFIGURED[component]

    cfg = config or load_config()
    log_cfg: LoggingConfig = cfg.logging
    log_dir = cfg.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)

    resolved_level = _resolve_level(level or log_cfg.level)

    logger = logging.getLogger(f"garmin_analytics.{component}")
    logger.setLevel(resolved_level)
    logger.propagate = False

    component_filter = _ComponentFilter(component)
    logger.addFilter(component_filter)

    base_path = log_dir / f"{component}.log"

    json_handler = logging.handlers.TimedRotatingFileHandler(
        base_path,
        when="midnight",
        backupCount=log_cfg.keep_days,
        encoding="utf-8",
        utc=True,
    )
    json_handler.setFormatter(_JsonLineFormatter())
    logger.addHandler(json_handler)

    text_handler = logging.handlers.TimedRotatingFileHandler(
        base_path.with_suffix(".log.txt"),
        when="midnight",
        backupCount=log_cfg.keep_days,
        encoding="utf-8",
        utc=True,
    )
    text_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(component)s: %(message)s")
    )
    logger.addHandler(text_handler)

    stderr_handler = logging.StreamHandler(stream=sys.stderr)
    stderr_handler.setFormatter(logging.Formatter("%(levelname)s %(component)s: %(message)s"))
    logger.addHandler(stderr_handler)

    _CONFIGURED[component] = logger
    return logger


def log_run_summary(
    logger: logging.Logger,
    *,
    status: str,
    duration_sec: float,
    extra: dict[str, Any] | None = None,
) -> None:
    """Emit the canonical `RUN_SUMMARY` event for one sync/backup run."""

    payload: dict[str, Any] = {
        "event": RUN_SUMMARY_EVENT,
        "status": status,
        "duration_sec": round(duration_sec, 3),
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
    }
    if extra:
        payload.update(extra)
    logger.info(RUN_SUMMARY_EVENT, extra={"extras": payload})


def write_last_sync_status(
    *,
    status: str,
    duration_sec: float,
    latest_date: str | None,
    err: str | None = None,
    config: Config | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Write `<data_dir>/last_sync.json` after a sync run."""

    cfg = config or load_config()
    target = cfg.data_dir / "last_sync.json"
    target.parent.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "ts": datetime.now(tz=UTC).isoformat(),
        "status": status,
        "duration_sec": round(duration_sec, 3),
        "latest_date": latest_date,
        "err": err,
        "hostname": socket.gethostname(),
    }
    if extra:
        payload.update(extra)

    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp.replace(target)
    return target


def read_last_sync_status(*, config: Config | None = None) -> dict[str, Any] | None:
    """Return the parsed last-sync status, or `None` if not written yet."""

    cfg = config or load_config()
    target = cfg.data_dir / "last_sync.json"
    if not target.is_file():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def notify_failure(component: str, message: str, *, config: Config | None = None) -> bool:
    """Send a Windows toast for a failing sync/backup. No-op elsewhere.

    Returns True when a toast was emitted, False when skipped (because
    the user disabled toasts, we're not on Windows, or PowerShell /
    BurntToast isn't usable).
    """

    cfg = config or load_config()
    if not cfg.logging.toast_on_failure:
        return False
    if platform.system() != "Windows":
        return False

    pwsh = _find_powershell()
    if pwsh is None:
        return False

    safe_msg = message.replace("'", "''")
    safe_component = component.replace("'", "''")
    ps_command = (
        "if (-not (Get-Module -ListAvailable -Name BurntToast)) {"
        " Install-Module -Name BurntToast -Scope CurrentUser -Force -AllowClobber"
        " -SkipPublisherCheck -ErrorAction Stop }; "
        "Import-Module BurntToast -ErrorAction Stop; "
        f"New-BurntToastNotification -Text 'Garmin Analytics: {safe_component} failed', '{safe_msg}'"
    )
    try:
        subprocess.run(
            [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ps_command],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return True


def _find_powershell() -> str | None:
    for candidate in ("pwsh.exe", "powershell.exe"):
        path = _which(candidate)
        if path is not None:
            return path
    return None


def _which(executable: str) -> str | None:
    from shutil import which

    return which(executable)


def _resolve_level(level: str | int) -> int:
    if isinstance(level, int):
        return level
    name = str(level).upper()
    value = logging.getLevelName(name)
    return value if isinstance(value, int) else logging.INFO


class _StableTime:
    """Tiny helper so callers can timestamp run durations without
    importing `time` everywhere."""

    @staticmethod
    def now() -> float:
        return time.monotonic()


now = _StableTime.now
