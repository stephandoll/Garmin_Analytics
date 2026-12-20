"""Interactive setup wizard for Garmin Analytics.

Pure-Python core for ``scripts/bootstrap.ps1`` (Windows) and
``scripts/bash/bootstrap.sh`` (Linux/macOS). Keeping the logic in
Python rather than PowerShell makes it:

* testable (every step is a callable with injectable IO),
* portable (single source of truth for both wrappers),
* idempotent (each step inspects the current state and short-circuits
  when there is nothing to do).

The wrapper scripts are thin: they ensure a venv exists, install
``garmin_analytics`` into it, then exec ``python -m garmin_analytics.bootstrap``.
"""

from __future__ import annotations

import argparse
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tzlocal import get_localzone_name

from . import config as config_mod
from . import diagnostics

__all__ = [
    "BootstrapContext",
    "BootstrapResult",
    "StepResult",
    "build_steps",
    "ensure_config_file",
    "main",
    "run_wizard",
]


def _powershell_exe() -> str:
    """Return the best PowerShell interpreter to invoke .ps1 scripts with.

    Prefers ``pwsh.exe`` (PowerShell 7+, UTF-8 native) when available so that
    .ps1 files containing non-ASCII characters do not silently mojibake under
    Windows PowerShell 5.1's ANSI-codepage reader. Falls back to
    ``powershell.exe`` (PS 5.1) on machines without PS 7 installed -- the
    repo's .ps1 files are kept ASCII-only so this fallback is safe.
    """
    return shutil.which("pwsh") or "powershell"


def _script(ctx: BootstrapContext, name: str, *args: str) -> list[str]:
    scripts = ctx.repo_root / "scripts"
    if platform.system() == "Windows":
        return [
            _powershell_exe(),
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(scripts / f"{name}.ps1"),
            *args,
        ]
    return ["bash", str(scripts / "bash" / f"{name}.sh"), *args]


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StepResult:
    """The outcome of a single bootstrap step."""

    name: str
    status: str  # "ok" | "skip" | "warn" | "fail"
    message: str
    details: dict[str, Any] | None = None


@dataclass(slots=True)
class BootstrapContext:
    """Shared state passed to every step."""

    repo_root: Path
    non_interactive: bool
    restore_from: Path | None = None
    skip_initial_sync: bool = False
    initial_mode: str = "quick30"  # "full" | "quick30" | "skip"
    install_clients: tuple[str, ...] = ("copilot", "vscode")
    register_scheduled_sync: bool = False
    register_backup_task: bool = False
    backup_dest: Path | None = None

    # Injectable IO so tests can drive the wizard without stdin/stdout.
    prompt: Callable[[str, str | None], str] = field(
        default=lambda q, default: input(q) or (default or "")
    )
    confirm: Callable[[str, bool], bool] = field(
        default=lambda q, default: _default_confirm(q, default)
    )
    log: Callable[[str], None] = field(default=lambda msg: print(msg))
    runner: Callable[[list[str]], int] = field(default=lambda cmd: subprocess.call(cmd))


def _default_confirm(question: str, default: bool) -> bool:
    suffix = " [Y/n] " if default else " [y/N] "
    answer = input(question + suffix).strip().lower()
    if not answer:
        return default
    return answer in {"y", "yes"}


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    steps: tuple[StepResult, ...]

    @property
    def succeeded(self) -> bool:
        return not any(s.status == "fail" for s in self.steps)


# ---------------------------------------------------------------------------
# Individual steps
# ---------------------------------------------------------------------------


def step_check_prereqs(ctx: BootstrapContext) -> StepResult:
    py_check = diagnostics.check_python_version()
    sqlite_check = diagnostics.check_sqlite_version()
    if py_check.status == "fail" or sqlite_check.status == "fail":
        return StepResult(
            name="prereqs",
            status="fail",
            message=f"{py_check.message}; {sqlite_check.message}",
        )
    if py_check.status == "warn" or sqlite_check.status == "warn":
        return StepResult(
            name="prereqs",
            status="warn",
            message=f"{py_check.message}; {sqlite_check.message}",
        )
    return StepResult(
        name="prereqs",
        status="ok",
        message=f"{py_check.message}; {sqlite_check.message}",
    )


def step_check_venv(ctx: BootstrapContext) -> StepResult:
    """Confirm we're running inside the project's .venv (the wrappers ensure this)."""
    venv_check = diagnostics.check_venv(repo_root=ctx.repo_root)
    return StepResult(
        name="venv",
        status="ok" if venv_check.status == "ok" else venv_check.status,
        message=venv_check.message,
    )


def step_check_imports(ctx: BootstrapContext) -> StepResult:
    """Verify every required runtime import succeeds.

    Splits failures into "truly missing" (ModuleNotFoundError) vs
    "installed but broken" (other ImportError, usually orphan files from
    a previous in-place upgrade) so the user gets the right fix.
    """
    checks = diagnostics.check_imports()
    fails = [c for c in checks if c.status == "fail"]
    if not fails:
        return StepResult(
            name="imports",
            status="ok",
            message=f"All {len(checks)} required modules import cleanly.",
        )

    missing = [c for c in fails if c.message.startswith("ModuleNotFoundError")]
    broken = [c for c in fails if c not in missing]

    pip = r".venv\Scripts\pip" if platform.system() == "Windows" else ".venv/bin/pip"
    lines: list[str] = []
    if missing:
        names = ", ".join(c.name.removeprefix("import:") for c in missing)
        lines.append(f"Missing packages: {names}. Run `{pip} install -e .[all]`.")
    for c in broken:
        mod = c.name.removeprefix("import:")
        lines.append(
            f"{mod}: {c.message} "
            f"-> try `{pip} uninstall -y {mod} && "
            f"{pip} install --force-reinstall --no-cache-dir {mod}`."
        )
    return StepResult(name="imports", status="fail", message=" | ".join(lines))


def ensure_config_file(repo_root: Path, *, force: bool = False) -> Path:
    """Create ``garmin_analytics.toml`` from the example if missing."""
    target = repo_root / "garmin_analytics.toml"
    example = repo_root / "garmin_analytics.toml.example"
    if target.exists() and not force:
        return target
    if not example.exists():
        raise FileNotFoundError(f"Example config not found at {example}")
    template = example.read_text(encoding="utf-8")
    template = re.sub(
        r'^timezone\s*=\s*"[^"]+"',
        f'timezone = "{get_localzone_name()}"',
        template,
        count=1,
        flags=re.MULTILINE,
    )
    target.write_text(template, encoding="utf-8")
    return target


def step_config_file(ctx: BootstrapContext) -> StepResult:
    target = ctx.repo_root / "garmin_analytics.toml"
    existed = target.exists()
    try:
        created = ensure_config_file(ctx.repo_root)
        config_mod.load_config.cache_clear()
        config_mod.load_config()
    except (OSError, config_mod.ConfigError) as exc:
        return StepResult("config", "fail", str(exc))
    if existed:
        return StepResult("config", "skip", f"{target.name} already exists; left untouched.")
    return StepResult(
        "config",
        "ok",
        f"Created {created.name} from the bundled example. Edit it to set timezone, units, and paths.",
    )


def step_restore_backup(ctx: BootstrapContext) -> StepResult:
    if ctx.restore_from is None:
        return StepResult("restore", "skip", "No --restore-from given.")
    cfg = config_mod.load_config()
    archive = str(ctx.restore_from.expanduser())
    if platform.system() == "Windows":
        cmd = _script(ctx, "restore", "-ZipPath", archive)
    else:
        cmd = _script(ctx, "restore", "--zip", archive)
    rc = ctx.runner(cmd)
    if rc != 0:
        return StepResult("restore", "fail", f"Restore exited with code {rc}.")
    return StepResult("restore", "ok", f"Restored backup {archive} to {cfg.data_dir}.")


def step_auth(ctx: BootstrapContext) -> StepResult:
    if platform.system() == "Windows":
        return StepResult("auth", "skip", "Use garmin auth in the activated venv to sign in.")
    if diagnostics.check_oauth_tokens().status == "ok":
        return StepResult("auth", "skip", "Garmin credentials already configured.")
    if not ctx.non_interactive and ctx.confirm("Sign in to Garmin Connect in this terminal?", True):
        rc = ctx.runner(_script(ctx, "auth"))
        if rc != 0:
            return StepResult(
                "auth", "fail", f"Login exited with code {rc}. See docs/auth.md before retrying."
            )
        return StepResult("auth", "ok", "Garmin login complete.")
    needs_login = ctx.register_scheduled_sync or (
        ctx.non_interactive
        and not ctx.restore_from
        and not ctx.skip_initial_sync
        and ctx.initial_mode != "skip"
    )
    ctx.skip_initial_sync = True
    return StepResult(
        "auth",
        "fail" if needs_login else "warn",
        "Run ./scripts/bash/auth.sh in a terminal before syncing. Use --initial-mode skip for offline setup.",
    )


def step_initial_sync(ctx: BootstrapContext) -> StepResult:
    if ctx.skip_initial_sync or ctx.initial_mode == "skip":
        return StepResult("initial_sync", "skip", "Skipped initial sync (per flags).")
    if ctx.restore_from is not None:
        return StepResult(
            "initial_sync",
            "skip",
            "Skipped initial sync because a backup was restored.",
        )

    windows = platform.system() == "Windows"
    if ctx.initial_mode == "full":
        cmd = _script(ctx, "backfill", "-StartYear" if windows else "--start-year", "2018")
        message = "Completed multi-year backfill."
    else:  # quick30
        cmd = _script(ctx, "sync", "-Days" if windows else "--days", "30")
        message = "Synced the last 30 days into the warehouse."

    rc = ctx.runner(cmd)
    if rc == 0:
        return StepResult("initial_sync", "ok", message)
    # Backfill convention: exit 3 = partial success (some chunks failed, some
    # succeeded -- warehouse is usable). Surface as a warning so the wizard
    # continues to MCP / scheduled-task setup, and point the user at the
    # sidecar log + -RetryFailed mode for filling the gaps later.
    if rc == 3 and ctx.initial_mode == "full":
        log_dir = ctx.repo_root / "logs" if windows else config_mod.load_config().log_dir
        retry = (
            r".\scripts\backfill.ps1 -RetryFailed"
            if windows
            else "./scripts/bash/backfill.sh --retry-failed"
        )
        latest = ""
        if log_dir.is_dir():
            sidecars = sorted(log_dir.glob("backfill-failures-*.json"))
            if sidecars:
                latest = f" Sidecar: {sidecars[-1]}."
        return StepResult(
            "initial_sync",
            "warn",
            (
                "Partial backfill: at least one chunk failed but the warehouse "
                "is populated and usable. Re-run "
                f"`{retry} <sidecar>` to fill the "
                f"gaps when you're back online.{latest}"
            ),
        )
    return StepResult("initial_sync", "fail", f"sync exited with code {rc}")


def step_mcp_clients(ctx: BootstrapContext) -> StepResult:
    if not ctx.install_clients:
        return StepResult("mcp_clients", "skip", "No MCP clients requested.")
    installed: list[str] = []
    failures: list[str] = []
    for client in ctx.install_clients:
        cmd = [
            sys.executable,
            "-m",
            "garmin_mcp.configgen",
            "--client",
            client,
            "--repo-root",
            str(ctx.repo_root),
            "--write",
        ]
        rc = ctx.runner(cmd)
        if rc == 0:
            installed.append(client)
        else:
            failures.append(f"{client} (rc={rc})")
    if not installed:
        return StepResult(
            "mcp_clients", "fail", f"All client installs failed: {', '.join(failures)}"
        )
    if failures:
        return StepResult(
            "mcp_clients",
            "warn",
            f"Installed: {', '.join(installed)}; failed: {', '.join(failures)}",
        )
    return StepResult("mcp_clients", "ok", f"Wrote MCP configs for: {', '.join(installed)}")


def step_scheduled_tasks(ctx: BootstrapContext) -> StepResult:
    if not ctx.register_scheduled_sync and not ctx.register_backup_task:
        return StepResult("scheduled", "skip", "No scheduled tasks requested.")
    system = platform.system()
    if system not in {"Windows", "Linux"}:
        return StepResult(
            "scheduled",
            "skip",
            "No scheduler installer for this OS; use cron/launchd.",
        )
    jobs: dict[str, list[str]] = {}
    failures: list[str] = []
    if ctx.register_scheduled_sync:
        jobs["daily sync"] = _script(ctx, "install-scheduled-task")
    if ctx.register_backup_task:
        if system == "Windows" and ctx.backup_dest is None:
            failures.append("backup task (no -BackupDest)")
        else:
            args = []
            if ctx.backup_dest is not None:
                args = ["-Dest" if system == "Windows" else "--dest", str(ctx.backup_dest)]
            jobs["backup"] = _script(ctx, "install-backup-task", *args)
    registered: list[str] = []
    for label, cmd in jobs.items():
        rc = ctx.runner(cmd)
        if rc == 0:
            registered.append(label)
        else:
            failures.append(f"{label} (rc={rc})")
    if registered and not failures:
        return StepResult("scheduled", "ok", f"Registered: {', '.join(registered)}")
    if registered:
        return StepResult(
            "scheduled",
            "warn",
            f"Registered: {', '.join(registered)}; failed: {', '.join(failures)}",
        )
    return StepResult("scheduled", "fail", f"All tasks failed: {', '.join(failures)}")


def step_verify(ctx: BootstrapContext) -> StepResult:
    """Run the doctor and surface fail/warn counts as the final check."""
    try:
        cfg = config_mod.load_config()
        report = diagnostics.run_all_checks(
            repo_root=ctx.repo_root,
            db_path=cfg.db_path,
            data_dir=cfg.data_dir,
            garmin_push_enabled=cfg.training_plans.garmin_push_enabled,
        )
    except Exception as exc:
        return StepResult("verify", "fail", f"doctor crashed: {exc}")
    fails = sum(1 for c in report if c.status == "fail")
    warns = sum(1 for c in report if c.status == "warn")
    if fails:
        doctor = (
            "scripts/doctor.ps1" if platform.system() == "Windows" else "./scripts/bash/doctor.sh"
        )
        return StepResult(
            "verify",
            "fail",
            f"{fails} doctor check(s) failed (warn: {warns}). Run {doctor} for the full report.",
        )
    return StepResult(
        "verify",
        "ok",
        f"Doctor passed ({len(report)} checks, {warns} warn).",
    )


def build_steps() -> tuple[tuple[str, Callable[[BootstrapContext], StepResult]], ...]:
    return (
        ("prereqs", step_check_prereqs),
        ("venv", step_check_venv),
        ("imports", step_check_imports),
        ("config", step_config_file),
        ("restore", step_restore_backup),
        ("auth", step_auth),
        ("initial_sync", step_initial_sync),
        ("mcp_clients", step_mcp_clients),
        ("scheduled", step_scheduled_tasks),
        ("verify", step_verify),
    )


# ---------------------------------------------------------------------------
# Wizard driver
# ---------------------------------------------------------------------------


def _interactive_fill(ctx: BootstrapContext) -> BootstrapContext:
    """Prompt for any choices not pre-supplied on the CLI."""
    if ctx.initial_mode == "quick30" and not ctx.restore_from:
        ctx.log("\n--- Initial data ---")
        ctx.log("  [1] Full multi-year backfill (~30 min)")
        ctx.log("  [2] Quick start: last 30 days (default)")
        ctx.log("  [3] Skip; I'll run sync later")
        choice = ctx.prompt("Choose [1/2/3]: ", "2")
        ctx.initial_mode = {"1": "full", "2": "quick30", "3": "skip"}.get(choice, "quick30")

    if not ctx.install_clients:
        ctx.log("\n--- MCP client wiring ---")
        if ctx.confirm("Register the MCP server with GitHub Copilot CLI?", True):
            new_clients = ["copilot"]
        else:
            new_clients = []
        if ctx.confirm("Register with VS Code (.vscode/mcp.json)?", True):
            new_clients.append("vscode")
        if ctx.confirm("Register with Claude Desktop?", False):
            new_clients.append("claude")
        ctx.install_clients = tuple(new_clients)

    system = platform.system()
    if system not in {"Windows", "Linux"}:
        return ctx
    scheduler = "a Windows scheduled task" if system == "Windows" else "a systemd user timer"
    if not ctx.register_scheduled_sync:
        ctx.log("\n--- Scheduled tasks ---")
        ctx.register_scheduled_sync = ctx.confirm(
            f"Register a daily sync as {scheduler}?", system == "Windows"
        )

    if not ctx.register_backup_task and ctx.confirm(f"Register backups as {scheduler}?", False):
        ctx.register_backup_task = True
        if ctx.backup_dest is None:
            answer = ctx.prompt("Backup destination folder (Linux: blank uses TOML): ", "")
            if answer.strip():
                ctx.backup_dest = Path(answer).expanduser().resolve()

    return ctx


def run_wizard(ctx: BootstrapContext) -> BootstrapResult:
    if not ctx.non_interactive:
        ctx = _interactive_fill(ctx)
    results: list[StepResult] = []
    for _name, step in build_steps():
        result = step(ctx)
        results.append(result)
        symbol = {"ok": "[OK]", "skip": "[--]", "warn": "[!!]", "fail": "[XX]"}.get(
            result.status, "[??]"
        )
        ctx.log(f"{symbol} {result.name}: {result.message}")
        if result.status == "fail":
            break  # Stop on first hard failure; rerun after fixing.
    return BootstrapResult(steps=tuple(results))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_clients(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    raw = [v.strip() for v in value.split(",") if v.strip()]
    return tuple(v for v in raw if v in {"copilot", "vscode", "claude"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Garmin Analytics setup wizard.")
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Accept every default and don't prompt (for headless / scripted reinstalls).",
    )
    parser.add_argument(
        "--restore-from",
        type=Path,
        default=None,
        help="Path to a backup ZIP. When given, the warehouse is restored before any sync.",
    )
    parser.add_argument(
        "--initial-mode",
        choices=("full", "quick30", "skip"),
        default="quick30",
        help="Initial data load: full multi-year backfill, last 30 days, or skip.",
    )
    parser.add_argument(
        "--clients",
        default="copilot,vscode" if platform.system() == "Windows" else "",
        help="Comma list of MCP clients to register (copilot,vscode,claude).",
    )
    parser.add_argument(
        "--register-sync",
        action="store_true",
        help="Register daily sync with Task Scheduler or systemd --user.",
    )
    parser.add_argument(
        "--register-backup",
        action="store_true",
        help="Register backups with Task Scheduler (requires --backup-dest) or systemd --user.",
    )
    parser.add_argument(
        "--backup-dest",
        type=Path,
        default=None,
        help="Destination folder for the scheduled backup task.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Override repo root (defaults to the parent of garmin_analytics.toml.example).",
    )
    args = parser.parse_args(argv)

    repo_root = (args.repo_root or config_mod._find_repo_root(Path(__file__))).resolve()

    ctx = BootstrapContext(
        repo_root=repo_root,
        non_interactive=args.non_interactive,
        restore_from=args.restore_from,
        skip_initial_sync=(args.initial_mode == "skip"),
        initial_mode=args.initial_mode,
        install_clients=_parse_clients(args.clients),
        register_scheduled_sync=args.register_sync,
        register_backup_task=args.register_backup,
        backup_dest=args.backup_dest,
    )

    result = run_wizard(ctx)
    return 0 if result.succeeded else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
