"""Tests for garmin_analytics.queries."""

from __future__ import annotations

from datetime import datetime

import pytest

from garmin_analytics.db import open_read_only
from garmin_analytics.queries import (
    QueryError,
    activities_in_range,
    get_activity_summary,
    list_recent_activities,
    run_select,
)
from garmin_analytics.timeutil import UTC


def test_run_select_returns_rows(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        rows = run_select(
            conn, "SELECT id, sport FROM activity ORDER BY id", config=warehouse_config
        )
        assert len(rows) == 6
        assert rows[0]["sport"] == "cycling"
    finally:
        conn.close()


def test_run_select_rejects_non_select(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        with pytest.raises(QueryError, match="Only SELECT/WITH"):
            run_select(conn, "DELETE FROM activity", config=warehouse_config)
        with pytest.raises(QueryError, match="Only SELECT/WITH"):
            run_select(conn, "DROP TABLE activity", config=warehouse_config)
    finally:
        conn.close()


def test_run_select_rejects_piggyback_semicolon(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        with pytest.raises(QueryError, match="Only SELECT/WITH"):
            run_select(
                conn,
                "SELECT 1; DROP TABLE activity",
                config=warehouse_config,
            )
    finally:
        conn.close()


def test_run_select_enforces_row_cap(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        with pytest.raises(QueryError, match="more than 2 rows"):
            run_select(conn, "SELECT * FROM activity", max_rows=2, config=warehouse_config)
    finally:
        conn.close()


def test_run_select_with_clause_is_allowed(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        rows = run_select(
            conn,
            "WITH t AS (SELECT sport, COUNT(*) AS n FROM activity GROUP BY sport) SELECT * FROM t",
            config=warehouse_config,
        )
        sports = {row["sport"] for row in rows}
        assert sports == {"cycling", "running"}
    finally:
        conn.close()


def test_list_recent_activities_all_sports(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        rows = list_recent_activities(conn, limit=3, config=warehouse_config)
        assert len(rows) == 3
        # Newest first.
        timestamps = [r["start_ts"] for r in rows]
        assert timestamps == sorted(timestamps, reverse=True)
    finally:
        conn.close()


def test_list_recent_activities_by_sport(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        rows = list_recent_activities(conn, sport="running", limit=10, config=warehouse_config)
        assert {r["sport"] for r in rows} == {"running"}
    finally:
        conn.close()


def test_get_activity_summary_hit_and_miss(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        hit = get_activity_summary(conn, 1, config=warehouse_config)
        assert hit is not None
        assert hit["activity_id"] == 1

        miss = get_activity_summary(conn, 9999, config=warehouse_config)
        assert miss is None
    finally:
        conn.close()


def test_activities_in_range_inclusive_start_exclusive_end(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        start = datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
        end = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
        rows = activities_in_range(
            conn,
            start=start,
            end=end,
            config=warehouse_config,
        )
        # Activities seeded on 2026-01-01 .. 2026-01-06 at 09:00 UTC.
        # Window 2026-01-02 .. 2026-01-05 should pick days 2, 3, 4.
        ids = sorted(r["activity_id"] for r in rows)
        assert ids == [2, 3, 4]
    finally:
        conn.close()


def test_activities_in_range_filters_by_sport(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        end = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
        rows = activities_in_range(
            conn,
            start=start,
            end=end,
            sports=["running"],
            config=warehouse_config,
        )
        assert {r["sport"] for r in rows} == {"running"}
    finally:
        conn.close()


def test_activities_in_range_empty_sports_returns_empty(warehouse_config, warehouse_db):
    conn = open_read_only(warehouse_db)
    try:
        start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        end = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
        rows = activities_in_range(
            conn,
            start=start,
            end=end,
            sports=[],
            config=warehouse_config,
        )
        assert rows == []
    finally:
        conn.close()
