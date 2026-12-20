"""Tests for ``garmin_analytics.diagnostics``."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

from garmin_analytics import diagnostics
from garmin_analytics.timeutil import UTC


def test_check_python_version_ok():
    c = diagnostics.check_python_version(min_version=(3, 8))
    assert c.status == "ok"
    assert c.name == "python"


def test_check_python_version_fail():
    c = diagnostics.check_python_version(min_version=(99, 99))
    assert c.status == "fail"


def test_check_sqlite_version_ok():
    c = diagnostics.check_sqlite_version(min_version=(3, 0, 0))
    assert c.status == "ok"


def test_check_sqlite_version_fail():
    c = diagnostics.check_sqlite_version(min_version=(99, 99, 99))
    assert c.status == "fail"


def test_check_venv_fail_when_missing(tmp_path):
    fake_repo = tmp_path / "Garmin_Analytics"
    fake_repo.mkdir()
    # no .venv inside fake_repo, so the expected path won't exist
    c = diagnostics.check_venv(repo_root=fake_repo)
    assert c.status == "fail"
    assert "venv not found" in c.message


def test_check_venv_ok_when_running_under_expected_venv(tmp_path, monkeypatch):
    fake_repo = tmp_path / "Garmin_Analytics"
    py = fake_repo / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py.parent.mkdir(parents=True)
    py.write_text("")  # presence only
    monkeypatch.setattr(sys, "executable", str(py))
    c = diagnostics.check_venv(repo_root=fake_repo)
    assert c.status == "ok", c.message


def test_check_imports_reports_missing():
    results = diagnostics.check_imports(modules=("definitely_not_a_real_module",))
    assert results[0].status == "fail"
    assert results[0].message.startswith("ModuleNotFoundError")


def test_check_imports_distinguishes_broken_from_missing(tmp_path, monkeypatch):
    """Installed-but-broken modules must be reported separately from absent ones.

    Regression test for the doctor / bootstrap reporting bug where a
    leftover orphan-file install (e.g. fastmcp half-upgraded with stale
    sibling .py files) was misreported as "Missing: fastmcp" instead of
    surfacing the real ImportError and pointing the user at a clean
    reinstall.
    """
    pkg_root = tmp_path / "broken_pkg_test"
    pkg_root.mkdir()
    (pkg_root / "__init__.py").write_text(
        "raise ImportError(\"cannot import name 'X' from 'broken_pkg_test.y'\")\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    results = diagnostics.check_imports(modules=("broken_pkg_test",))
    assert results[0].status == "fail"
    assert "installed but broken" in results[0].message
    assert "pip uninstall" in results[0].message
    assert "force-reinstall" in results[0].message
    assert "ModuleNotFoundError" not in results[0].message


def test_check_imports_surfaces_non_import_exceptions(tmp_path, monkeypatch):
    pkg_root = tmp_path / "runtime_err_pkg_test"
    pkg_root.mkdir()
    (pkg_root / "__init__.py").write_text("raise RuntimeError('boom')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    results = diagnostics.check_imports(modules=("runtime_err_pkg_test",))
    assert results[0].status == "fail"
    assert "RuntimeError" in results[0].message
    assert "boom" in results[0].message


def test_check_imports_ok_for_stdlib():
    results = diagnostics.check_imports(modules=("json",))
    assert results[0].status == "ok"


def test_check_training_plan_push_dependencies_uses_optional_imports():
    results = diagnostics.check_training_plan_push_dependencies(modules=("json",))
    assert results[0].name == "import:json"
    assert results[0].status == "ok"


def test_check_warehouse_warn_when_missing(tmp_path):
    c = diagnostics.check_warehouse(tmp_path / "nope.db")
    assert c.status == "warn"


def test_check_warehouse_warn_when_no_path():
    c = diagnostics.check_warehouse(None)
    assert c.status == "warn"


def test_check_warehouse_ok_for_real_db(tmp_path):
    db = tmp_path / "garmin.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    c = diagnostics.check_warehouse(db)
    assert c.status == "ok"
    assert "tables" in c.message


def test_check_warehouse_warn_when_empty(tmp_path):
    db = tmp_path / "empty.db"
    conn = sqlite3.connect(db)
    conn.close()
    c = diagnostics.check_warehouse(db)
    assert c.status == "warn"
    assert "no tables" in c.message


def test_check_oauth_tokens_warn_when_dir_missing(tmp_path):
    c = diagnostics.check_oauth_tokens(tokens_root=tmp_path / "missing")
    assert c.status == "warn"


def test_check_oauth_tokens_warn_when_no_tokens(tmp_path):
    (tmp_path / "subdir").mkdir()
    c = diagnostics.check_oauth_tokens(tokens_root=tmp_path)
    assert c.status == "warn"


def test_check_oauth_tokens_ok_when_present(tmp_path):
    user_dir = tmp_path / "user_id_123"
    user_dir.mkdir()
    (user_dir / "garmin_tokens.json").write_text("{}", encoding="utf-8")
    c = diagnostics.check_oauth_tokens(tokens_root=tmp_path)
    assert c.status == "ok"
    assert "1 token" in c.message


def test_check_last_sync_warn_when_no_file(tmp_path):
    c = diagnostics.check_last_sync(tmp_path)
    assert c.status == "warn"
    assert "not found" in c.message


def test_check_last_sync_ok_when_fresh(tmp_path):
    now = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    payload = {"ts": (now - timedelta(hours=2)).isoformat(), "status": "ok"}
    (tmp_path / "last_sync.json").write_text(json.dumps(payload), encoding="utf-8")
    c = diagnostics.check_last_sync(tmp_path, now=now)
    assert c.status == "ok"
    assert "2h ago" in c.message


def test_check_last_sync_warn_when_stale(tmp_path):
    now = datetime(2025, 6, 30, 12, 0, tzinfo=UTC)
    payload = {"ts": (now - timedelta(days=14)).isoformat(), "status": "ok"}
    (tmp_path / "last_sync.json").write_text(json.dumps(payload), encoding="utf-8")
    c = diagnostics.check_last_sync(tmp_path, now=now)
    assert c.status == "warn"
    assert "14d" in c.message


def test_check_last_sync_fail_when_status_not_ok(tmp_path):
    payload = {"ts": "2025-06-01T12:00:00+00:00", "status": "error"}
    (tmp_path / "last_sync.json").write_text(json.dumps(payload), encoding="utf-8")
    c = diagnostics.check_last_sync(tmp_path, now=datetime(2025, 6, 1, 13, 0, tzinfo=UTC))
    assert c.status == "fail"
    assert "status='error'" in c.message


def test_check_mcp_config_paths_warn_when_no_files(tmp_path):
    results = diagnostics.check_mcp_config_paths(
        clients=("copilot",),
        path_resolver=lambda c: tmp_path / "missing.json",
    )
    assert results[0].status == "warn"


def test_check_mcp_config_paths_fail_when_command_missing(tmp_path):
    cfg_path = tmp_path / "mcp-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "garmin-analytics": {
                        "type": "stdio",
                        "command": str(tmp_path / "ghost-python.exe"),
                        "args": ["-m", "garmin_mcp.server"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    results = diagnostics.check_mcp_config_paths(
        clients=("copilot",),
        path_resolver=lambda c: cfg_path,
    )
    assert results[0].status == "fail"
    assert "does not exist" in results[0].message


def test_check_mcp_config_paths_ok_when_command_exists(tmp_path):
    py = tmp_path / "python.exe"
    py.write_text("")
    cfg_path = tmp_path / "mcp-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "garmin-analytics": {
                        "type": "stdio",
                        "command": str(py),
                        "args": ["-m", "garmin_mcp.server"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    results = diagnostics.check_mcp_config_paths(
        clients=("copilot",),
        path_resolver=lambda c: cfg_path,
    )
    assert results[0].status == "ok"


def test_check_mcp_config_paths_warn_when_no_entry(tmp_path):
    cfg_path = tmp_path / "mcp-config.json"
    cfg_path.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    results = diagnostics.check_mcp_config_paths(
        clients=("copilot",),
        path_resolver=lambda c: cfg_path,
    )
    assert results[0].status == "warn"
    assert "garmin-analytics" in results[0].message


def test_check_mcp_server_responds_ok():
    # Use the real build_server with the live test environment (sample DB
    # not required for garmin_ping). This exercises asyncio.run + tool
    # dispatch end-to-end so a regression in either path fails fast.
    c = diagnostics.check_mcp_server_responds()
    assert c.status == "ok", c.message
    assert "garmin_ping" in c.message or "tools" in c.message


def test_render_report_includes_glyphs_and_summary():
    checks = [
        diagnostics.Check("a", "ok", "fine"),
        diagnostics.Check("b", "warn", "hmm"),
        diagnostics.Check("c", "fail", "broken"),
    ]
    out = diagnostics.render_report(checks)
    assert "OK  " in out and "WARN" in out and "FAIL" in out
    assert "3 checks: 1 failed, 1 warned." in out


def test_run_all_checks_returns_list(tmp_path):
    results = diagnostics.run_all_checks(
        db_path=tmp_path / "nope.db",
        data_dir=tmp_path,
        tokens_root=tmp_path / "no-tokens",
        skip_mcp_handshake=True,
        skip_subprocess=True,
    )
    assert isinstance(results, list)
    assert any(r.name == "python" for r in results)
    assert all(isinstance(r, diagnostics.Check) for r in results)


def test_run_all_checks_checks_push_dependency_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(
        diagnostics,
        "check_training_plan_push_dependencies",
        lambda: [diagnostics.Check("import:garminconnect", "ok", "imported")],
    )
    results = diagnostics.run_all_checks(
        db_path=tmp_path / "nope.db",
        data_dir=tmp_path,
        tokens_root=tmp_path / "no-tokens",
        garmin_push_enabled=True,
        skip_mcp_handshake=True,
        skip_subprocess=True,
    )
    assert any(r.name == "import:garminconnect" for r in results)


def test_cli_main_nonzero_on_failure(monkeypatch, capsys):
    fail_checks = [diagnostics.Check("synthetic", "fail", "boom")]
    monkeypatch.setattr(diagnostics, "run_all_checks", lambda **_: fail_checks)
    rc = diagnostics.main(["--skip-mcp", "--skip-subprocess"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "FAIL" in captured.out
    assert "synthetic" in captured.out


def test_cli_main_zero_when_only_ok(monkeypatch, capsys):
    monkeypatch.setattr(
        diagnostics, "run_all_checks", lambda **_: [diagnostics.Check("synthetic", "ok", "fine")]
    )
    rc = diagnostics.main(["--skip-mcp", "--skip-subprocess"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "OK" in captured.out
