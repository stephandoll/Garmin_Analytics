"""Tests for the MCP SQL safety layer."""

from __future__ import annotations

import sqlite3
import time

import pytest

from garmin_mcp.safety import (
    DEFAULT_MAX_ROWS,
    SafetyError,
    ensure_select_only,
    limited_select,
    validate_params,
)


class TestEnsureSelectOnly:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1",
            "select * from activity",
            "  SELECT * FROM activity WHERE id = ?  ",
            "WITH x AS (SELECT 1) SELECT * FROM x",
            "select id from activity;",  # single trailing semicolon allowed
            "-- a comment\nSELECT id FROM activity",
            "/* a comment */ SELECT id FROM activity",
        ],
    )
    def test_accepts_select(self, sql):
        cleaned = ensure_select_only(sql)
        assert cleaned.lower().lstrip().startswith(("select", "with"))

    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO activity VALUES (1)",
            "UPDATE activity SET sport = 'x'",
            "DELETE FROM activity",
            "DROP TABLE activity",
            "ALTER TABLE activity ADD COLUMN x INTEGER",
            "CREATE TABLE foo (x INT)",
            "REPLACE INTO activity VALUES (1)",
            "VACUUM",
            "ATTACH DATABASE 'foo.db' AS foo",
            "PRAGMA journal_mode",
            "REINDEX activity",
            "ANALYZE",
            "TRUNCATE activity",
        ],
    )
    def test_rejects_writes_and_ddl(self, sql):
        with pytest.raises(SafetyError):
            ensure_select_only(sql)

    def test_rejects_multistatement(self):
        with pytest.raises(SafetyError, match="multiple statements"):
            ensure_select_only("SELECT 1; SELECT 2")

    def test_rejects_smuggled_drop_in_comment(self):
        # /* DROP TABLE */ SELECT — comment is stripped first, the
        # DROP token survives as a real word, banned-keyword check fires.
        with pytest.raises(SafetyError):
            ensure_select_only("/* harmless */ DROP TABLE activity")

    def test_rejects_drop_inside_a_select(self):
        with pytest.raises(SafetyError):
            ensure_select_only("SELECT * FROM activity WHERE 1=1; DROP TABLE activity")

    def test_rejects_empty(self):
        with pytest.raises(SafetyError):
            ensure_select_only("")
        with pytest.raises(SafetyError):
            ensure_select_only("   ")


class TestValidateParams:
    def test_accepts_none(self):
        assert validate_params(None) == ()

    def test_accepts_basic_types(self):
        out = validate_params([1, "two", 3.0, True, None, b"bytes"])
        assert list(out) == [1, "two", 3.0, True, None, b"bytes"]

    def test_accepts_dict_params(self):
        out = validate_params({"a": 1, "b": "two"})
        assert out == {"a": 1, "b": "two"}

    def test_rejects_complex_types(self):
        with pytest.raises(SafetyError):
            validate_params([object()])
        with pytest.raises(SafetyError):
            validate_params([{"nested": "dict"}])

    def test_rejects_non_string_dict_keys(self):
        with pytest.raises(SafetyError):
            validate_params({1: "value"})


class TestLimitedSelect:
    def _conn_with(self, n_rows: int) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(n_rows)])
        conn.commit()
        return conn

    def test_returns_rows_under_cap(self):
        conn = self._conn_with(5)
        rows, truncated = limited_select(conn, "SELECT x FROM t", max_rows=10)
        assert len(rows) == 5
        assert truncated is False

    def test_truncates_over_cap(self):
        conn = self._conn_with(20)
        rows, truncated = limited_select(conn, "SELECT x FROM t", max_rows=5)
        assert len(rows) == 5
        assert truncated is True

    def test_rejects_writes(self):
        conn = self._conn_with(1)
        with pytest.raises(SafetyError):
            limited_select(conn, "INSERT INTO t VALUES (99)")

    def test_passes_params(self):
        conn = self._conn_with(5)
        rows, _ = limited_select(conn, "SELECT x FROM t WHERE x = ?", (3,))
        assert len(rows) == 1
        assert rows[0]["x"] == 3

    def test_default_max_rows_is_reasonable(self):
        assert DEFAULT_MAX_ROWS >= 1000

    def test_timeout_fires(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        # A correlated cartesian-like product so the query takes time.
        conn.execute("CREATE TABLE big (x INTEGER)")
        conn.executemany("INSERT INTO big VALUES (?)", [(i,) for i in range(2000)])
        sql = "SELECT a.x FROM big a, big b, big c WHERE a.x + b.x + c.x < 5"
        start = time.monotonic()
        with pytest.raises(SafetyError, match="timeout"):
            limited_select(conn, sql, timeout_sec=0.2)
        elapsed = time.monotonic() - start
        # The watchdog should have fired well under 2s.
        assert elapsed < 2.0
