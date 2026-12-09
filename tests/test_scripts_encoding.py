"""Repo-wide invariant: ``scripts/*.ps1`` must be ASCII-only.

Why: ``garmin_analytics.bootstrap`` invokes the .ps1 wrappers via
``powershell`` (Windows PowerShell 5.1) which reads .ps1 files in the
system ANSI codepage, not UTF-8. Non-ASCII characters like the em-dash
(U+2014) become mojibake (``â€”``), break unterminated strings, and the
parser fails the entire script with a confusing error.

The fix is to keep the scripts pure-ASCII so they survive both
``powershell.exe`` (PS 5.1, ANSI) and ``pwsh.exe`` (PS 7+, UTF-8).
This test guards against accidental regressions where someone pastes a
smart quote, em-dash, or unicode arrow into a .ps1 file.

If you genuinely need Unicode in a .ps1 file, save it with a UTF-8 BOM
*and* require PS 7+; both are friction the maintainers have chosen to
avoid.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

NON_ASCII = re.compile(r"[^\x00-\x7F]")


@pytest.mark.parametrize("ps1", sorted(SCRIPTS_DIR.glob("*.ps1")), ids=lambda p: p.name)
def test_ps1_file_is_ascii_only(ps1: Path) -> None:
    """Every scripts/*.ps1 file must be pure ASCII."""
    text = ps1.read_text(encoding="utf-8")
    offenders: list[str] = []
    for i, line in enumerate(text.splitlines(), start=1):
        match = NON_ASCII.search(line)
        if match:
            ch = match.group(0)
            codepoint = f"U+{ord(ch):04X}"
            offenders.append(
                f"  {ps1.name}:{i}:{match.start() + 1}  {codepoint} ({ch!r})  in: {line.strip()!r}"
            )
    assert not offenders, (
        f"{ps1.name} contains non-ASCII characters that will mojibake under "
        f"Windows PowerShell 5.1 (ANSI codepage reader). Replace with ASCII "
        f"equivalents (-, --, ->, '...', etc.):\n" + "\n".join(offenders)
    )


def test_backfill_passes_exclusive_end_date_to_garmin_cli() -> None:
    """garmin extract's --end-date is exclusive, so chunk.End must be incremented."""
    text = (SCRIPTS_DIR / "backfill.ps1").read_text(encoding="utf-8")
    assert "$endExclusive" in text
    assert '.AddDays(1).ToString("yyyy-MM-dd")' in text
    assert "--end-date $endExclusive" in text


def test_sync_script_uses_cross_process_lock() -> None:
    """Windows garmin-health-data advisory locking is a no-op, so sync.ps1 must guard itself."""
    text = (SCRIPTS_DIR / "sync.ps1").read_text(encoding="utf-8")
    assert ".sync.lock" in text
    assert "[System.IO.FileShare]::None" in text
    assert "Another sync is already running" in text


def test_sync_script_retries_and_captures_extract() -> None:
    """A single transient garmin extract blip must not fail the whole daily sync.

    The 06:30 scheduled run regularly fails fast (network not ready / a one-off
    Garmin 5xx) and a later run succeeds, so the extract step must retry with
    backoff. It must also capture its output to a log file because Task Scheduler
    discards the console, leaving only the opaque "exited with code 1".
    """
    text = (SCRIPTS_DIR / "sync.ps1").read_text(encoding="utf-8")
    assert "$MaxExtractAttempts" in text
    assert "$RetryBackoffSeconds" in text
    assert "Start-Sleep" in text  # backoff between attempts
    assert "sync_extract.log" in text  # extract output captured for diagnosis


def test_sync_script_captures_extract_without_stderr_pipeline() -> None:
    """The extract call must not pipe stderr through PowerShell (no 2>&1).

    Windows PowerShell 5.1 promotes the first stderr line a native command
    writes in a 2>&1 pipeline to a *terminating* error and corrupts
    $LASTEXITCODE. garmin extract writes to stderr even on a successful (exit 0)
    run -- the Windows "Concurrency lock unavailable" notice and INFO logs -- so
    a 2>&1 pipeline would misreport a healthy extract as a failure and burn every
    retry. sync.ps1 must capture via all-stream file redirection (*>) and trust
    $LASTEXITCODE instead.
    """
    text = (SCRIPTS_DIR / "sync.ps1").read_text(encoding="utf-8")
    extract_line = next((ln for ln in text.splitlines() if "-m garmin_analytics.extract" in ln), "")
    assert extract_line, "expected the project extraction entrypoint in sync.ps1"
    assert "2>&1" not in extract_line  # no stderr-merge pipeline on the extract call
    assert "*>" in extract_line  # all-stream redirect to a capture file
    assert "$LASTEXITCODE" in text


@pytest.mark.parametrize("script", ["sync.ps1", "backfill.ps1", "bash/sync.sh"])
def test_extract_scripts_use_null_safe_entrypoint(script: str) -> None:
    text = (SCRIPTS_DIR / script).read_text(encoding="utf-8")
    assert "-m garmin_analytics.extract" in text


def test_sync_script_anchors_working_directory() -> None:
    """sync.ps1 must set its own CWD to the repo root.

    The 06:30 scheduled task is registered with an empty "Start in" directory,
    so it runs from the Windows system directory. garmin-health-data resolves
    its db-path default ("garmin_data.db") and the sibling garmin_files\\
    lifecycle relative to the CWD, so without anchoring the working directory
    the scheduled run dies with "unable to open database file".
    """
    text = (SCRIPTS_DIR / "sync.ps1").read_text(encoding="utf-8")
    assert "Set-Location" in text
    assert "$RepoRoot" in text


def test_install_task_sets_working_directory() -> None:
    """The daily-sync task must register with an explicit working directory.

    Otherwise the scheduled run inherits the Windows system directory as its
    CWD and garmin extract cannot open the CWD-relative warehouse.
    """
    text = (SCRIPTS_DIR / "install-scheduled-task.ps1").read_text(encoding="utf-8")
    assert "-WorkingDirectory" in text


def test_sync_script_applies_configured_retention() -> None:
    """sync.ps1 must forward the configured retention policy to garmin extract.

    The retention horizons live in garmin_analytics.toml ([sync] retention_*),
    but they only take effect if sync.ps1 passes the matching
    --downsample-older-than/--downsample-grain/--prune-older-than flags. Without
    the wiring the warehouse grows unbounded (the policy is silently ignored).
    """
    text = (SCRIPTS_DIR / "sync.ps1").read_text(encoding="utf-8")
    assert "retention_prune_older_than" in text
    assert "--prune-older-than" in text
    assert "--downsample-older-than" in text
    assert "--downsample-grain" in text
    assert "$SkipRetention" in text  # escape hatch to skip retention for a run
    assert "@retentionArgs" in text  # splatted into the garmin extract call


def test_sync_script_marshals_run_summary_as_json() -> None:
    """The run-summary handoff must not rely on positional argv with empties.

    Windows PowerShell 5.1 drops empty-string arguments to native commands, so
    passing the run summary as positional args (several of which are optional
    and frequently empty) shifts the remaining positions and crashes the logger
    with an IndexError. sync.ps1 must marshal the summary through a JSON file.
    """
    text = (SCRIPTS_DIR / "sync.ps1").read_text(encoding="utf-8")
    assert "ConvertTo-Json" in text  # PowerShell side writes the summary as JSON
    assert "json.load" in text  # Python side reads it back from the file


def test_dashboard_script_uses_streamlit_launcher() -> None:
    """dashboard.ps1 must use the wrapper that handles Windows asyncio noise."""
    text = (SCRIPTS_DIR / "dashboard.ps1").read_text(encoding="utf-8")
    assert '"-m", "garmin_dashboard.launcher", "run", $HomePy' in text
