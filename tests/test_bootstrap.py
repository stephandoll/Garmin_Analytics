"""Unit tests for the bootstrap wizard core (``garmin_analytics.bootstrap``).

Every step is exercised with injectable IO so no real PowerShell, pip,
sync or scheduled-task call happens. Tests live entirely in memory.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from garmin_analytics import bootstrap, diagnostics
from garmin_analytics import config as config_mod

# ---------------------------------------------------------------------------
# _powershell_exe helper
# ---------------------------------------------------------------------------


def test_powershell_exe_prefers_pwsh_when_available(monkeypatch) -> None:
    """When pwsh is on PATH, the helper must return the discovered path."""
    monkeypatch.setattr(
        bootstrap.shutil,
        "which",
        lambda name: r"C:\fake\pwsh.exe" if name == "pwsh" else None,
    )
    assert bootstrap._powershell_exe() == r"C:\fake\pwsh.exe"


def test_powershell_exe_falls_back_to_powershell_when_pwsh_missing(monkeypatch) -> None:
    """When pwsh is absent, the helper must fall back to ``powershell``."""
    monkeypatch.setattr(bootstrap.shutil, "which", lambda _name: None)
    assert bootstrap._powershell_exe() == "powershell"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Build a minimal repo layout the wizard can walk."""
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Windows")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    (tmp_path / "garmin_analytics.toml.example").write_text(
        '[paths]\ndb_path = "./garmin_data.db"\n', encoding="utf-8"
    )
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in (
        "sync.ps1",
        "backfill.ps1",
        "restore.ps1",
        "install-scheduled-task.ps1",
        "install-backup-task.ps1",
    ):
        (scripts / name).write_text("# stub", encoding="utf-8")
    return tmp_path


@pytest.fixture
def linux_repo(fake_repo, monkeypatch):
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Linux")
    monkeypatch.setattr(Path, "home", lambda: fake_repo)
    monkeypatch.chdir(fake_repo)
    return fake_repo


class _Recorder:
    """Drop-in replacement for the subprocess runner."""

    def __init__(self, return_codes: list[int] | None = None) -> None:
        self.calls: list[list[str]] = []
        self._queued = list(return_codes or [])

    def __call__(self, cmd: list[str]) -> int:
        self.calls.append(list(cmd))
        if self._queued:
            return self._queued.pop(0)
        return 0


def _ctx(
    repo: Path,
    *,
    non_interactive: bool = True,
    runner: Callable[[list[str]], int] | None = None,
    **overrides,
) -> bootstrap.BootstrapContext:
    return bootstrap.BootstrapContext(
        repo_root=repo,
        non_interactive=non_interactive,
        runner=runner or _Recorder(),
        log=lambda _msg: None,
        prompt=lambda _q, default: default or "",
        confirm=lambda _q, default: default,
        **overrides,
    )


# ---------------------------------------------------------------------------
# ensure_config_file
# ---------------------------------------------------------------------------


def test_ensure_config_file_creates_when_missing(fake_repo: Path) -> None:
    target = bootstrap.ensure_config_file(fake_repo)
    assert target.exists()
    assert target.read_text(encoding="utf-8").startswith("[paths]")


def test_ensure_config_file_leaves_existing_alone(fake_repo: Path) -> None:
    target = fake_repo / "garmin_analytics.toml"
    target.write_text("# user edits", encoding="utf-8")
    bootstrap.ensure_config_file(fake_repo)
    assert target.read_text(encoding="utf-8") == "# user edits"


def test_ensure_config_file_force_overwrites(fake_repo: Path) -> None:
    target = fake_repo / "garmin_analytics.toml"
    target.write_text("# stale", encoding="utf-8")
    bootstrap.ensure_config_file(fake_repo, force=True)
    assert target.read_text(encoding="utf-8").startswith("[paths]")


def test_ensure_config_file_missing_example(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        bootstrap.ensure_config_file(tmp_path)


# ---------------------------------------------------------------------------
# step_config_file
# ---------------------------------------------------------------------------


def test_step_config_file_creates(fake_repo: Path) -> None:
    result = bootstrap.step_config_file(_ctx(fake_repo))
    assert result.status == "ok"
    assert (fake_repo / "garmin_analytics.toml").exists()


def test_step_config_file_skips_when_present(fake_repo: Path) -> None:
    (fake_repo / "garmin_analytics.toml").write_text("[paths]\n", encoding="utf-8")
    result = bootstrap.step_config_file(_ctx(fake_repo))
    assert result.status == "skip"


# ---------------------------------------------------------------------------
# step_restore_backup
# ---------------------------------------------------------------------------


def test_step_restore_skips_when_no_path(fake_repo: Path) -> None:
    result = bootstrap.step_restore_backup(_ctx(fake_repo))
    assert result.status == "skip"


def test_step_restore_runs_powershell_with_zip(fake_repo: Path, monkeypatch) -> None:
    config_mod.load_config.cache_clear()
    monkeypatch.chdir(fake_repo)
    runner = _Recorder([0])
    ctx = _ctx(fake_repo, runner=runner, restore_from=fake_repo / "backup.zip")
    result = bootstrap.step_restore_backup(ctx)
    assert result.status == "ok"
    assert any("restore.ps1" in arg for arg in runner.calls[0])
    assert "-ZipPath" in runner.calls[0]


def test_step_restore_propagates_failure(fake_repo: Path, monkeypatch) -> None:
    config_mod.load_config.cache_clear()
    monkeypatch.chdir(fake_repo)
    runner = _Recorder([5])
    ctx = _ctx(fake_repo, runner=runner, restore_from=fake_repo / "backup.zip")
    result = bootstrap.step_restore_backup(ctx)
    assert result.status == "fail"
    assert "code 5" in result.message


def test_linux_offline_restore_skips_login_and_initial_sync(linux_repo):
    runner = _Recorder()
    archive = linux_repo / "old machine.zip"
    ctx = _ctx(linux_repo, runner=runner, restore_from=archive)
    assert bootstrap.step_restore_backup(ctx).status == "ok"
    assert bootstrap.step_auth(ctx).status == "warn"
    assert bootstrap.step_initial_sync(ctx).status == "skip"
    assert runner.calls == [
        ["bash", str(linux_repo / "scripts/bash/restore.sh"), "--zip", str(archive)]
    ]


def test_linux_auth_only_prompts_in_interactive_setup(linux_repo):
    runner = _Recorder()
    ctx = _ctx(linux_repo, runner=runner)
    assert bootstrap.step_auth(ctx).status == "fail"
    assert runner.calls == []
    ctx = _ctx(linux_repo, runner=runner, non_interactive=False)
    assert bootstrap.step_auth(ctx).status == "ok"
    assert runner.calls == [["bash", str(linux_repo / "scripts/bash/auth.sh")]]


@pytest.mark.parametrize(
    ("mode", "command"),
    [("quick30", ["sync.sh", "--days", "30"]), ("full", ["backfill.sh", "--start-year", "2018"])],
)
def test_linux_initial_sync_uses_bash(linux_repo, mode, command):
    runner = _Recorder()
    result = bootstrap.step_initial_sync(_ctx(linux_repo, runner=runner, initial_mode=mode))
    assert result.status == "ok"
    assert runner.calls == [["bash", str(linux_repo / "scripts/bash" / command[0]), *command[1:]]]


# ---------------------------------------------------------------------------
# step_initial_sync
# ---------------------------------------------------------------------------


def test_step_initial_sync_skip_mode(fake_repo: Path) -> None:
    ctx = _ctx(fake_repo, initial_mode="skip")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "skip"


def test_step_initial_sync_skipped_after_restore(fake_repo: Path) -> None:
    ctx = _ctx(fake_repo, restore_from=fake_repo / "backup.zip")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "skip"


def test_step_initial_sync_quick30_calls_sync_script(fake_repo: Path) -> None:
    runner = _Recorder([0])
    ctx = _ctx(fake_repo, runner=runner, initial_mode="quick30")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "ok"
    assert any("sync.ps1" in arg for arg in runner.calls[0])
    assert "30" in runner.calls[0]


def test_step_initial_sync_full_calls_backfill_script(fake_repo: Path) -> None:
    runner = _Recorder([0])
    ctx = _ctx(fake_repo, runner=runner, initial_mode="full")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "ok"
    assert any("backfill.ps1" in arg for arg in runner.calls[0])
    assert "2018" in runner.calls[0]


def test_step_initial_sync_propagates_nonzero(fake_repo: Path) -> None:
    runner = _Recorder([7])
    ctx = _ctx(fake_repo, runner=runner, initial_mode="quick30")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "fail"


def test_step_initial_sync_full_partial_success_is_warn(fake_repo: Path) -> None:
    """Backfill exit code 3 means partial success -- warehouse is usable,
    so the wizard should warn rather than abort the whole bootstrap."""
    runner = _Recorder([3])
    ctx = _ctx(fake_repo, runner=runner, initial_mode="full")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "warn"
    assert "partial" in result.message.lower()
    assert "-RetryFailed" in result.message


def test_step_initial_sync_full_partial_includes_sidecar_when_present(
    fake_repo: Path,
) -> None:
    """When a backfill-failures-*.json sidecar exists, the warn message
    should name the most recent one so the user can copy-paste it into
    the retry command."""
    log_dir = fake_repo / "logs"
    log_dir.mkdir()
    older = log_dir / "backfill-failures-20250101T000000Z.json"
    newer = log_dir / "backfill-failures-20260531T120000Z.json"
    older.write_text("{}", encoding="utf-8")
    newer.write_text("{}", encoding="utf-8")
    runner = _Recorder([3])
    ctx = _ctx(fake_repo, runner=runner, initial_mode="full")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "warn"
    assert "Sidecar:" in result.message
    assert newer.name in result.message
    assert older.name not in result.message


def test_step_initial_sync_full_partial_only_for_full_mode(fake_repo: Path) -> None:
    """quick30 syncs don't emit exit code 3; a non-zero quick30 rc should
    still be a hard fail."""
    runner = _Recorder([3])
    ctx = _ctx(fake_repo, runner=runner, initial_mode="quick30")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "fail"


def test_step_initial_sync_full_catastrophic_failure_is_fail(fake_repo: Path) -> None:
    """Backfill exit code 1 means every chunk failed (likely auth) --
    must still hard-fail the wizard so the user fixes credentials."""
    runner = _Recorder([1])
    ctx = _ctx(fake_repo, runner=runner, initial_mode="full")
    result = bootstrap.step_initial_sync(ctx)
    assert result.status == "fail"


# ---------------------------------------------------------------------------
# step_mcp_clients
# ---------------------------------------------------------------------------


def test_step_mcp_clients_empty_skips(fake_repo: Path) -> None:
    ctx = _ctx(fake_repo, install_clients=())
    result = bootstrap.step_mcp_clients(ctx)
    assert result.status == "skip"


def test_step_mcp_clients_calls_configgen_per_client(fake_repo: Path) -> None:
    runner = _Recorder([0, 0])
    ctx = _ctx(fake_repo, runner=runner, install_clients=("copilot", "vscode"))
    result = bootstrap.step_mcp_clients(ctx)
    assert result.status == "ok"
    assert len(runner.calls) == 2
    assert any("copilot" in arg for arg in runner.calls[0])
    assert any("vscode" in arg for arg in runner.calls[1])
    assert all("garmin_mcp.configgen" in cmd for cmd in [" ".join(c) for c in runner.calls])


def test_step_mcp_clients_partial_failure_warns(fake_repo: Path) -> None:
    runner = _Recorder([0, 2])
    ctx = _ctx(fake_repo, runner=runner, install_clients=("copilot", "vscode"))
    result = bootstrap.step_mcp_clients(ctx)
    assert result.status == "warn"
    assert "copilot" in result.message
    assert "vscode" in result.message


def test_step_mcp_clients_total_failure(fake_repo: Path) -> None:
    runner = _Recorder([1, 1])
    ctx = _ctx(fake_repo, runner=runner, install_clients=("copilot", "vscode"))
    result = bootstrap.step_mcp_clients(ctx)
    assert result.status == "fail"


# ---------------------------------------------------------------------------
# step_scheduled_tasks
# ---------------------------------------------------------------------------


def test_step_scheduled_skip_when_none_requested(fake_repo: Path) -> None:
    result = bootstrap.step_scheduled_tasks(_ctx(fake_repo))
    assert result.status == "skip"


def test_step_scheduled_sync_only(fake_repo: Path) -> None:
    runner = _Recorder([0])
    ctx = _ctx(fake_repo, runner=runner, register_scheduled_sync=True)
    result = bootstrap.step_scheduled_tasks(ctx)
    assert result.status == "ok"
    assert any("install-scheduled-task.ps1" in arg for arg in runner.calls[0])


def test_step_scheduled_backup_requires_dest(fake_repo: Path) -> None:
    runner = _Recorder()
    ctx = _ctx(fake_repo, runner=runner, register_backup_task=True)
    result = bootstrap.step_scheduled_tasks(ctx)
    assert result.status == "fail"
    assert "BackupDest" in result.message or "no -BackupDest" in result.message


def test_step_scheduled_backup_uses_dest(fake_repo: Path) -> None:
    runner = _Recorder([0])
    ctx = _ctx(
        fake_repo,
        runner=runner,
        register_backup_task=True,
        backup_dest=fake_repo / "backups",
    )
    result = bootstrap.step_scheduled_tasks(ctx)
    assert result.status == "ok"
    assert any("install-backup-task.ps1" in arg for arg in runner.calls[0])
    assert any(str(fake_repo / "backups") in arg for arg in runner.calls[0])


def test_linux_scheduled_tasks_use_native_installers(linux_repo):
    runner = _Recorder()
    ctx = _ctx(linux_repo, runner=runner, register_scheduled_sync=True, register_backup_task=True)
    assert bootstrap.step_scheduled_tasks(ctx).status == "ok"
    assert runner.calls == [
        ["bash", str(linux_repo / f"scripts/bash/{name}.sh")]
        for name in ("install-scheduled-task", "install-backup-task")
    ]


def test_step_scheduled_skipped_on_mac(fake_repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Darwin")
    ctx = _ctx(fake_repo, register_scheduled_sync=True, register_backup_task=True)
    result = bootstrap.step_scheduled_tasks(ctx)
    assert result.status == "skip"


# ---------------------------------------------------------------------------
# step_verify
# ---------------------------------------------------------------------------


def test_step_verify_uses_doctor(monkeypatch, fake_repo: Path) -> None:
    monkeypatch.setattr(
        diagnostics,
        "run_all_checks",
        lambda **_kwargs: [diagnostics.Check("python", "ok", "fine")],
    )
    result = bootstrap.step_verify(_ctx(fake_repo))
    assert result.status == "ok"


def test_step_verify_surfaces_failures(monkeypatch, fake_repo: Path) -> None:
    monkeypatch.setattr(
        diagnostics,
        "run_all_checks",
        lambda **_kwargs: [diagnostics.Check("warehouse", "fail", "no db")],
    )
    result = bootstrap.step_verify(_ctx(fake_repo))
    assert result.status == "fail"


def test_step_verify_catches_exception(monkeypatch, fake_repo: Path) -> None:
    def boom(**_kwargs):
        raise RuntimeError("doctor crashed")

    monkeypatch.setattr(diagnostics, "run_all_checks", boom)
    result = bootstrap.step_verify(_ctx(fake_repo))
    assert result.status == "fail"
    assert "doctor crashed" in result.message


# ---------------------------------------------------------------------------
# step_check_prereqs / venv / imports
# ---------------------------------------------------------------------------


def test_step_check_prereqs_ok(monkeypatch, fake_repo: Path) -> None:
    monkeypatch.setattr(
        diagnostics, "check_python_version", lambda **_kw: diagnostics.Check("python", "ok", "3.12")
    )
    monkeypatch.setattr(
        diagnostics, "check_sqlite_version", lambda **_kw: diagnostics.Check("sqlite", "ok", "3.40")
    )
    result = bootstrap.step_check_prereqs(_ctx(fake_repo))
    assert result.status == "ok"


def test_step_check_prereqs_failure(monkeypatch, fake_repo: Path) -> None:
    monkeypatch.setattr(
        diagnostics,
        "check_python_version",
        lambda **_kw: diagnostics.Check("python", "fail", "3.9 too old"),
    )
    monkeypatch.setattr(
        diagnostics, "check_sqlite_version", lambda **_kw: diagnostics.Check("sqlite", "ok", "3.40")
    )
    result = bootstrap.step_check_prereqs(_ctx(fake_repo))
    assert result.status == "fail"


def test_step_check_imports_lists_missing(monkeypatch, fake_repo: Path) -> None:
    monkeypatch.setattr(
        diagnostics,
        "check_imports",
        lambda: [
            diagnostics.Check("import:pandas", "ok", "ok"),
            diagnostics.Check(
                "import:streamlit",
                "fail",
                "ModuleNotFoundError: No module named 'streamlit'",
            ),
        ],
    )
    result = bootstrap.step_check_imports(_ctx(fake_repo))
    assert result.status == "fail"
    assert "Missing packages: streamlit" in result.message
    assert "pip install -e .[all]" in result.message


def test_step_check_imports_distinguishes_broken_internal_import(
    monkeypatch, fake_repo: Path
) -> None:
    """Broken-but-installed packages must direct the user to a clean reinstall.

    Regression test for the original report: the user saw
    ``[XX] imports: Missing: fastmcp`` even though fastmcp was on disk
    -- the real failure was an internal ImportError from orphan files.
    """
    monkeypatch.setattr(
        diagnostics,
        "check_imports",
        lambda: [
            diagnostics.Check(
                "import:fastmcp",
                "fail",
                (
                    "ImportError (installed but broken): cannot import name "
                    "'PrivateKeyJWTClientAuthenticator' from "
                    "'fastmcp.server.auth.auth'. This usually means orphan "
                    "files from a previous install. Try: pip uninstall -y "
                    "fastmcp && pip install --force-reinstall --no-cache-dir "
                    "fastmcp"
                ),
            ),
        ],
    )
    result = bootstrap.step_check_imports(_ctx(fake_repo))
    assert result.status == "fail"
    assert "fastmcp:" in result.message
    assert "Missing packages:" not in result.message
    assert "pip uninstall -y fastmcp" in result.message
    assert "force-reinstall" in result.message


def test_step_check_imports_combines_missing_and_broken(monkeypatch, fake_repo: Path) -> None:
    monkeypatch.setattr(
        diagnostics,
        "check_imports",
        lambda: [
            diagnostics.Check(
                "import:streamlit",
                "fail",
                "ModuleNotFoundError: No module named 'streamlit'",
            ),
            diagnostics.Check(
                "import:fastmcp",
                "fail",
                "ImportError (installed but broken): cannot import name 'X'",
            ),
        ],
    )
    result = bootstrap.step_check_imports(_ctx(fake_repo))
    assert result.status == "fail"
    assert "Missing packages: streamlit" in result.message
    assert "fastmcp:" in result.message


# ---------------------------------------------------------------------------
# run_wizard end-to-end
# ---------------------------------------------------------------------------


def test_run_wizard_stops_on_first_failure(fake_repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        diagnostics,
        "check_python_version",
        lambda **_kw: diagnostics.Check("python", "fail", "old"),
    )
    monkeypatch.setattr(
        diagnostics, "check_sqlite_version", lambda **_kw: diagnostics.Check("sqlite", "ok", "ok")
    )
    result = bootstrap.run_wizard(_ctx(fake_repo))
    assert not result.succeeded
    assert result.steps[0].name == "prereqs"
    assert result.steps[0].status == "fail"
    assert len(result.steps) == 1


def test_run_wizard_happy_path_runs_all_steps(fake_repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        diagnostics, "check_python_version", lambda **_kw: diagnostics.Check("python", "ok", "3.12")
    )
    monkeypatch.setattr(
        diagnostics, "check_sqlite_version", lambda **_kw: diagnostics.Check("sqlite", "ok", "3.40")
    )
    monkeypatch.setattr(
        diagnostics, "check_venv", lambda **_kw: diagnostics.Check("venv", "ok", "ok")
    )
    monkeypatch.setattr(
        diagnostics, "check_imports", lambda: [diagnostics.Check("import:pandas", "ok", "ok")]
    )
    monkeypatch.setattr(
        diagnostics, "run_all_checks", lambda **_kw: [diagnostics.Check("python", "ok", "ok")]
    )
    runner = _Recorder([0, 0, 0])  # sync, copilot, vscode
    ctx = _ctx(
        fake_repo,
        runner=runner,
        initial_mode="quick30",
        install_clients=("copilot", "vscode"),
    )
    result = bootstrap.run_wizard(ctx)
    assert result.succeeded
    names = [s.name for s in result.steps]
    assert names == [
        "prereqs",
        "venv",
        "imports",
        "config",
        "restore",
        "auth",
        "initial_sync",
        "mcp_clients",
        "scheduled",
        "verify",
    ]


# ---------------------------------------------------------------------------
# CLI args
# ---------------------------------------------------------------------------


def test_parse_clients_filters_unknown() -> None:
    assert bootstrap._parse_clients("copilot,vscode,nope") == ("copilot", "vscode")


def test_parse_clients_empty() -> None:
    assert bootstrap._parse_clients("") == ()
    assert bootstrap._parse_clients(None) == ()


def test_main_exits_zero_on_success(monkeypatch, fake_repo: Path) -> None:
    monkeypatch.chdir(fake_repo)
    monkeypatch.setattr(
        bootstrap,
        "run_wizard",
        lambda _ctx: bootstrap.BootstrapResult(steps=(bootstrap.StepResult("x", "ok", ""),)),
    )
    rc = bootstrap.main(["--non-interactive", "--repo-root", str(fake_repo)])
    assert rc == 0


def test_main_exits_nonzero_on_failure(monkeypatch, fake_repo: Path) -> None:
    monkeypatch.chdir(fake_repo)
    monkeypatch.setattr(
        bootstrap,
        "run_wizard",
        lambda _ctx: bootstrap.BootstrapResult(steps=(bootstrap.StepResult("x", "fail", ""),)),
    )
    rc = bootstrap.main(["--non-interactive", "--repo-root", str(fake_repo)])
    assert rc == 1
