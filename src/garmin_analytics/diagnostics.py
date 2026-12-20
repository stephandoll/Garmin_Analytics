"""Environment and warehouse health checks for the Garmin Analytics stack.

This module is the pure-Python core behind ``scripts/doctor.ps1``. Each
check returns a :class:`Check` describing what was examined, the status,
and a one-line human-readable message. The PowerShell wrapper formats
the results into a table and exits non-zero if any check failed.

Design notes:

* **Pure.** Every check is a callable that takes optional dependencies
  and returns a :class:`Check`. No global state. Tests inject overrides
  via ``run_all_checks(*, ...)`` so the entire pipeline can be exercised
  without touching the real warehouse, OAuth tokens, or MCP configs.
* **Warn vs fail.** Missing OAuth tokens, missing scheduled tasks, and
  stale ``last_sync.json`` are warnings — they don't break the stack,
  they just signal "something to look at". Missing venv, broken imports,
  unreachable warehouse, and a broken MCP server are failures.
* **Self-contained.** No third-party deps; everything uses stdlib. The
  MCP handshake reuses our own ``garmin_mcp.server.build_server`` rather
  than spawning a subprocess so the test runs in milliseconds.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import platform
import sqlite3
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from garmin_mcp import configgen

from .timeutil import UTC

__all__ = [
    "REQUIRED_PYTHON",
    "REQUIRED_SQLITE",
    "STALE_SYNC_DAYS",
    "Check",
    "CheckStatus",
    "check_imports",
    "check_last_sync",
    "check_mcp_config_paths",
    "check_mcp_server_responds",
    "check_oauth_tokens",
    "check_python_version",
    "check_sqlite_version",
    "check_training_plan_push_dependencies",
    "check_venv",
    "check_warehouse",
    "render_report",
    "run_all_checks",
]


CheckStatus = Literal["ok", "warn", "fail"]

REQUIRED_PYTHON: tuple[int, int] = (3, 10)
REQUIRED_SQLITE: tuple[int, int, int] = (3, 35, 0)
STALE_SYNC_DAYS: int = 7

_REQUIRED_IMPORTS: tuple[str, ...] = (
    "garmin_analytics",
    "garmin_health_data",
    "garmin_mcp",
    "pandas",
    "fastmcp",
    "streamlit",
    "plotly",
)
_PUSH_IMPORTS: tuple[str, ...] = ("garminconnect",)


@dataclass(frozen=True)
class Check:
    """The result of a single diagnostic probe.

    Attributes:
        name: Short identifier shown in the doctor output (e.g. "venv").
        status: ``"ok"`` (everything fine), ``"warn"`` (non-fatal),
            or ``"fail"`` (something the user must address).
        message: One-line human-readable explanation. Include the
            observed value when relevant ("found Python 3.10.12").
    """

    name: str
    status: CheckStatus
    message: str

    @property
    def is_failure(self) -> bool:
        return self.status == "fail"


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def check_python_version(min_version: tuple[int, int] = REQUIRED_PYTHON) -> Check:
    actual = sys.version_info[:2]
    label = f"{actual[0]}.{actual[1]}"
    if actual >= min_version:
        return Check("python", "ok", f"Python {label} (>= {min_version[0]}.{min_version[1]})")
    return Check(
        "python",
        "fail",
        f"Python {label} < required {min_version[0]}.{min_version[1]}",
    )


def check_sqlite_version(min_version: tuple[int, int, int] = REQUIRED_SQLITE) -> Check:
    parts = tuple(int(p) for p in sqlite3.sqlite_version.split(".")[:3])
    if parts >= min_version:
        return Check("sqlite", "ok", f"SQLite {sqlite3.sqlite_version}")
    label = ".".join(str(p) for p in min_version)
    return Check("sqlite", "fail", f"SQLite {sqlite3.sqlite_version} < required {label}")


def check_venv(repo_root: Path | None = None) -> Check:
    """Confirm the running interpreter is the project venv, not system Python."""
    repo = (repo_root or _default_repo_root()).resolve()
    if platform.system() == "Windows":
        expected = repo / ".venv" / "Scripts" / "python.exe"
    else:
        expected = repo / ".venv" / "bin" / "python"
    actual = Path(sys.executable).absolute()
    if not expected.is_file():
        return Check("venv", "fail", f"venv not found at {expected}; run {_script('bootstrap')}")
    if (
        actual.parent.resolve() == expected.parent.resolve()
        and actual.resolve() == expected.resolve()
    ):
        return Check("venv", "ok", f"using {actual}")
    return Check(
        "venv",
        "fail",
        f"running {actual}; expected the project venv at {expected}",
    )


def _script(name: str) -> str:
    if platform.system() == "Windows":
        return f"scripts\\{name}.ps1"
    return f"./scripts/bash/{name}.sh"


def check_imports(modules: Iterable[str] = _REQUIRED_IMPORTS) -> list[Check]:
    """Verify every required Python module can be imported.

    Distinguishes three failure modes:

    * ``ModuleNotFoundError`` -- the package isn't installed at all.
      The fix is ``pip install``.
    * ``ImportError`` other than ``ModuleNotFoundError`` -- the package
      is on disk but an internal import fails. This commonly means a
      half-completed in-place upgrade left orphan files (sibling .py
      modules from an older version coexisting with a new package
      layout, or stale ``.pyc`` files). The fix is a clean
      uninstall + reinstall, *not* another ``pip install`` over the
      top.
    * Anything else raised at import time (RuntimeError, AttributeError,
      etc.) is surfaced as a ``fail`` so the user sees the real cause.

    The full exception message is always included in ``Check.message``
    so the doctor / bootstrap output is actionable.
    """
    results: list[Check] = []
    for mod in modules:
        try:
            importlib.import_module(mod)
        except ModuleNotFoundError as exc:
            results.append(Check(f"import:{mod}", "fail", f"ModuleNotFoundError: {exc}"))
        except ImportError as exc:
            results.append(
                Check(
                    f"import:{mod}",
                    "fail",
                    (
                        f"ImportError (installed but broken): {exc}. "
                        "This usually means orphan files from a previous "
                        f"install. Try: pip uninstall -y {mod} && "
                        f"pip install --force-reinstall --no-cache-dir {mod}"
                    ),
                )
            )
        except Exception as exc:  # surface unexpected import-time crashes
            results.append(
                Check(
                    f"import:{mod}",
                    "fail",
                    f"{type(exc).__name__} at import time: {exc}",
                )
            )
        else:
            results.append(Check(f"import:{mod}", "ok", "imported"))
    return results


def check_training_plan_push_dependencies(
    modules: Iterable[str] = _PUSH_IMPORTS,
) -> list[Check]:
    """Verify optional Garmin Connect push dependencies import cleanly."""

    return check_imports(modules)


def check_warehouse(db_path: Path | None) -> Check:
    """Probe the SQLite warehouse for presence + readability."""
    if db_path is None:
        return Check(
            "warehouse",
            "warn",
            f"no db_path configured; run {_script('bootstrap')}",
        )
    if not Path(db_path).is_file():
        return Check(
            "warehouse",
            "warn",
            f"{db_path} not found; restore a backup or run {_script('sync')}",
        )
    try:
        uri = f"file:{Path(db_path).as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            (count,) = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return Check("warehouse", "fail", f"cannot open {db_path}: {exc}")
    if count == 0:
        return Check(
            "warehouse",
            "warn",
            f"{db_path} contains no tables; run {_script('sync')}",
        )
    return Check("warehouse", "ok", f"{db_path} has {count} tables")


def check_oauth_tokens(tokens_root: Path | None = None) -> Check:
    """Require an unambiguous account, checking file presence only."""
    from .config import load_config

    root = tokens_root or (Path.home() / ".garminconnect")
    auth = "garmin auth" if platform.system() == "Windows" else _script("auth")
    if not root.is_dir():
        return Check(
            "oauth",
            "warn",
            f"{root} does not exist; run `{auth}` to authenticate",
        )
    user_id = load_config().user.user_id
    pattern = f"{user_id}/garmin_tokens.json" if user_id is not None else "*/garmin_tokens.json"
    token_files = [p for p in root.glob(pattern) if p.is_file()]
    if user_id is None and (
        len(token_files) > 1 or (token_files and (root / "garmin_tokens.json").is_file())
    ):
        return Check(
            "oauth", "fail", "Multiple Garmin logins found. Set [user].user_id to select one."
        )
    if not token_files:
        return Check("oauth", "warn", f"no garmin_tokens.json under {root}; run `{auth}`")
    return Check("oauth", "ok", f"found {len(token_files)} token file(s) under {root}")


def check_last_sync(  # noqa: PLR0911 -- each failure mode produces a different Check
    data_dir: Path | None,
    *,
    now: datetime | None = None,
    stale_days: int = STALE_SYNC_DAYS,
) -> Check:
    """Read ``<data_dir>/last_sync.json`` and warn if too old or absent."""
    if data_dir is None:
        return Check("last_sync", "warn", "no data_dir configured")
    path = Path(data_dir) / "last_sync.json"
    if not path.is_file():
        return Check("last_sync", "warn", f"{path} not found; no sync has run yet")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return Check("last_sync", "fail", f"{path} unreadable: {exc}")

    ts_raw = payload.get("ts") or payload.get("timestamp")
    status = payload.get("status", "unknown")
    if not ts_raw:
        return Check("last_sync", "warn", f"{path} missing ts field")
    try:
        ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
    except ValueError as exc:
        return Check("last_sync", "warn", f"unparseable ts {ts_raw!r}: {exc}")
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)

    current = (now or datetime.now(UTC)).astimezone(UTC)
    age = current - ts
    age_h = age.total_seconds() / 3600.0
    if status != "ok":
        return Check(
            "last_sync",
            "fail",
            f"last sync at {ts.isoformat()} reported status={status!r}",
        )
    if age > timedelta(days=stale_days):
        return Check(
            "last_sync",
            "warn",
            f"last sync was {age.days}d {int(age_h) % 24}h ago (> {stale_days}d threshold)",
        )
    return Check("last_sync", "ok", f"last sync {int(age_h)}h ago, status=ok")


def check_mcp_config_paths(
    clients: Iterable[str] = ("copilot", "vscode", "claude"),
    *,
    name: str = "garmin-analytics",
    path_resolver: Any = None,
) -> list[Check]:
    """For each MCP client, verify our entry's ``command`` exists on disk.

    Only reports on configs that already exist. A missing config is a
    "warn" (the user may not use that client). A present config whose
    ``command`` doesn't exist on disk is a "fail" (stale path, repo was
    moved, etc.).
    """
    resolver = path_resolver or configgen.default_config_path
    results: list[Check] = []
    for client in clients:
        flags = (
            f"-Client {client} -Write"
            if platform.system() == "Windows"
            else f"--client {client} --write"
        )
        install = f"{_script('install-mcp-configs')} {flags}"
        try:
            config_path = resolver(client)
        except ValueError as exc:
            results.append(Check(f"mcp:{client}", "fail", str(exc)))
            continue
        if not config_path.is_file():
            results.append(
                Check(
                    f"mcp:{client}",
                    "warn",
                    f"no config at {config_path}; run {install}",
                )
            )
            continue
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            results.append(Check(f"mcp:{client}", "fail", f"{config_path} not JSON: {exc}"))
            continue
        spec = configgen.CLIENTS.get(client)
        if spec is None:
            results.append(Check(f"mcp:{client}", "fail", f"unknown client {client!r}"))
            continue
        servers = cfg.get(spec.root_key, {})
        entry = servers.get(name)
        if entry is None:
            results.append(
                Check(
                    f"mcp:{client}",
                    "warn",
                    f"no {name!r} entry in {config_path}; run {install}",
                )
            )
            continue
        cmd = entry.get("command")
        if not cmd or not Path(cmd).is_file():
            results.append(
                Check(
                    f"mcp:{client}",
                    "fail",
                    f"entry command {cmd!r} in {config_path} does not exist",
                )
            )
            continue
        results.append(Check(f"mcp:{client}", "ok", f"{config_path} points at {cmd}"))
    return results


def check_mcp_server_responds(server_builder: Any = None) -> Check:
    """Build the MCP server in-process and invoke ``garmin_ping``."""
    try:
        from garmin_mcp import server as server_mod
    except Exception as exc:  # pragma: no cover - import failure already caught upstream
        return Check("mcp:handshake", "fail", f"cannot import garmin_mcp.server: {exc}")

    builder = server_builder or server_mod.build_server
    try:
        mcp = builder()
    except Exception as exc:
        return Check("mcp:handshake", "fail", f"build_server failed: {exc}")

    async def _exercise() -> tuple[list[str], dict[str, Any]]:
        # fastmcp 2.14+ removed public list_tools()/call_tool() from the
        # server object; the in-process testing surface is fastmcp.Client.
        from fastmcp import Client

        async with Client(mcp) as client:
            tools = await client.list_tools()
            names = [t.name for t in tools]
            result = await client.call_tool("garmin_ping", {})
            return names, dict(result.structured_content or {})

    try:
        names, payload = asyncio.run(_exercise())
    except Exception as exc:
        return Check("mcp:handshake", "fail", f"server roundtrip failed: {exc}")
    if "garmin_ping" not in names:
        return Check("mcp:handshake", "fail", "garmin_ping tool not registered")
    if not payload.get("ok"):
        return Check("mcp:handshake", "fail", f"garmin_ping returned {payload!r}")
    return Check("mcp:handshake", "ok", f"server returned {len(names)} tools and garmin_ping=ok")


def check_subprocess_can_import(
    python_executable: Path | None = None,
    *,
    timeout_sec: float = 10.0,
) -> Check:
    """Spawn the configured Python interpreter and import garmin_mcp.

    This is what Copilot CLI / VS Code actually do when they launch the
    MCP server — so if this fails the LLM will never reach a tool call.
    """
    py = python_executable or Path(sys.executable)
    if not py.is_file():
        return Check("subprocess", "fail", f"interpreter {py} not found")
    try:
        completed = subprocess.run(
            [str(py), "-c", "import garmin_mcp.server"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return Check("subprocess", "fail", f"could not spawn {py}: {exc}")
    if completed.returncode != 0:
        stderr_tail = (completed.stderr or "").strip().splitlines()[-1:] or [""]
        return Check(
            "subprocess",
            "fail",
            f"{py} -c 'import garmin_mcp.server' exited {completed.returncode}: {stderr_tail[0]}",
        )
    return Check("subprocess", "ok", f"{py} can import garmin_mcp.server")


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


def run_all_checks(
    *,
    db_path: Path | None = None,
    data_dir: Path | None = None,
    tokens_root: Path | None = None,
    repo_root: Path | None = None,
    garmin_push_enabled: bool | None = None,
    skip_mcp_handshake: bool = False,
    skip_subprocess: bool = False,
) -> list[Check]:
    """Run every diagnostic check and return them in display order.

    Parameters mirror :class:`garmin_analytics.config.Config` so the
    PowerShell wrapper can pass values loaded from
    ``garmin_analytics.toml``. Each parameter is optional; defaults
    come from the loaded config when the wrapper is the caller.
    """
    results: list[Check] = []
    results.append(check_python_version())
    results.append(check_sqlite_version())
    results.append(check_venv(repo_root=repo_root))
    results.extend(check_imports())
    if garmin_push_enabled is None:
        garmin_push_enabled = _config_push_enabled()
    if garmin_push_enabled:
        results.extend(check_training_plan_push_dependencies())
    results.append(check_warehouse(db_path))
    results.append(check_oauth_tokens(tokens_root))
    results.append(check_last_sync(data_dir))
    results.extend(check_mcp_config_paths())
    if not skip_mcp_handshake:
        results.append(check_mcp_server_responds())
    if not skip_subprocess:
        results.append(check_subprocess_can_import())
    return results


def _config_push_enabled() -> bool:
    try:
        from garmin_analytics.config import load_config

        return load_config().training_plans.garmin_push_enabled
    except Exception:
        return False


_STATUS_GLYPH: dict[CheckStatus, str] = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}


def render_report(checks: list[Check]) -> str:
    """Format a list of :class:`Check` as a human-readable table."""
    lines: list[str] = []
    width = max((len(c.name) for c in checks), default=4) + 2
    for c in checks:
        glyph = _STATUS_GLYPH[c.status]
        lines.append(f"  {glyph}  {c.name.ljust(width)}{c.message}")
    fails = sum(1 for c in checks if c.status == "fail")
    warns = sum(1 for c in checks if c.status == "warn")
    summary = f"\n{len(checks)} checks: {fails} failed, {warns} warned."
    return "\n".join(lines) + summary


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: print the report and return non-zero on any failure."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m garmin_analytics.diagnostics",
        description="Run Garmin Analytics environment health checks.",
    )
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--tokens-root", type=Path, default=None)
    parser.add_argument("--skip-mcp", action="store_true", help="Skip MCP handshake check.")
    parser.add_argument(
        "--skip-subprocess",
        action="store_true",
        help="Skip the subprocess-import check.",
    )
    args = parser.parse_args(argv)

    db_path = args.db_path
    data_dir = args.data_dir
    garmin_push_enabled = None
    if db_path is None or data_dir is None:
        try:
            from garmin_analytics.config import load_config

            cfg = load_config()
            db_path = db_path or cfg.db_path
            data_dir = data_dir or cfg.data_dir
            garmin_push_enabled = cfg.training_plans.garmin_push_enabled
        except (OSError, ValueError) as exc:
            print(f"Cannot load warehouse settings: {exc}", file=sys.stderr)
            return 1

    checks = run_all_checks(
        db_path=db_path,
        data_dir=data_dir,
        tokens_root=args.tokens_root,
        garmin_push_enabled=garmin_push_enabled,
        skip_mcp_handshake=args.skip_mcp,
        skip_subprocess=args.skip_subprocess,
    )
    print(render_report(checks))
    if platform.system() == "Windows":
        print(f"\nPython: {sys.executable}")
    return 1 if any(c.is_failure for c in checks) else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
