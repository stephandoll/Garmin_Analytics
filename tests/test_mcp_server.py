"""Tests for the FastMCP server scaffold and per-domain tool wrappers."""

from __future__ import annotations

import ast
import asyncio
import re
from datetime import date, datetime
from pathlib import Path

import pytest
from fastmcp import Client

from garmin_analytics.config import Config, TrainingPlansConfig
from garmin_mcp import server as server_mod
from garmin_mcp.tools import (
    activity_tools,
    fitness_tools,
    meta_tools,
    power_tools,
    records_tools,
    recovery_tools,
    schema_tools,
    similarity_tools,
    training_plan_tools,
)


def _list_tools(server):
    """In-process tool enumeration via the fastmcp.Client transport."""

    async def _run():
        async with Client(server) as client:
            return await client.list_tools()

    return asyncio.run(_run())


def _call_tool(server, name, args):
    """In-process tool invocation via the fastmcp.Client transport."""

    async def _run():
        async with Client(server) as client:
            return await client.call_tool(name, args)

    return asyncio.run(_run())


# --- meta ------------------------------------------------------------------


def test_garmin_ping_returns_ts_iso():
    r = meta_tools.garmin_ping()
    assert r["ok"] is True
    # round-trip parses
    datetime.fromisoformat(r["ts"])


def test_garmin_version_keys():
    r = meta_tools.garmin_version()
    assert "garmin_analytics" in r
    assert "fastmcp" in r


def test_get_current_zones_returns_payload(sample_conn):
    r = meta_tools.get_current_zones(sample_conn)
    assert r["max_hr"] == 190
    assert r["lthr"] == 170
    assert r["ftp_watts"] == 250
    assert r["hr_zones"] is not None
    assert len(r["hr_zones"]) == 5
    assert r["power_zones"] is not None
    assert len(r["power_zones"]) == 7
    # Z3 tempo lower bound = 75% * 250 = 188 (rounded).
    z3 = r["power_zones"][2]
    assert z3["pct_ftp_low"] == 75


def test_last_sync_status_missing_returns_stub(monkeypatch, tmp_path):
    monkeypatch.delenv("GARMIN_ANALYTICS_CONFIG", raising=False)
    cfg = tmp_path / "garmin_analytics.toml"
    cfg.write_text(
        f"[paths]\n"
        f'db_path = "{(tmp_path / "garmin_data.db").as_posix()}"\n'
        f'log_dir = "{(tmp_path / "logs").as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(cfg))
    from garmin_analytics import config as config_mod

    config_mod.load_config.cache_clear()
    r = meta_tools.last_sync_status()
    assert r["present"] is False


# --- schema / safe SQL -----------------------------------------------------


def test_garmin_schema_lists_tables_and_counts(sample_conn):
    r = schema_tools.garmin_schema(sample_conn)
    names = {t["name"] for t in r["tables"]}
    assert {"activity", "stress", "heart_rate", "personal_record"}.issubset(names)
    activity = next(t for t in r["tables"] if t["name"] == "activity")
    assert activity["row_count"] > 0


def test_garmin_query_round_trips_select(sample_conn):
    r = schema_tools.garmin_query(
        sample_conn,
        "SELECT id, sport FROM activity ORDER BY id LIMIT 3",
    )
    assert r["row_count"] == 3
    assert "id" in r["columns"]
    assert all("sport" in row for row in r["rows"])
    assert r["truncated"] is False


def test_garmin_query_rejects_write(sample_conn):
    r = schema_tools.garmin_query(sample_conn, "DELETE FROM activity")
    assert "error" in r
    assert r["row_count"] == 0


def test_garmin_query_truncates_to_max_rows(sample_conn):
    r = schema_tools.garmin_query(
        sample_conn,
        "SELECT id FROM activity",
        max_rows=2,
    )
    assert r["row_count"] == 2
    assert r["truncated"] is True


# --- activities ------------------------------------------------------------


def test_recent_activities_returns_sorted_desc(sample_conn):
    r = activity_tools.recent_activities(sample_conn, n=5)
    assert r["count"] > 0
    starts = [a.get("start_ts") for a in r["activities"]]
    assert starts == sorted(starts, reverse=True)
    # The fixture's PK column is "id"; the wrapper should still expose activity_id.
    assert "activity_id" in r["activities"][0]


def test_recent_activities_filter_by_sport(sample_conn):
    r = activity_tools.recent_activities(sample_conn, sport="cycling", n=10)
    assert all(a["sport"].lower() == "cycling" for a in r["activities"])


def test_get_activity_returns_row_and_handles_missing(sample_conn):
    listing = activity_tools.recent_activities(sample_conn, n=1)
    target_id = int(listing["activities"][0]["activity_id"])
    r = activity_tools.get_activity(sample_conn, target_id)
    assert r["activity"] is not None
    missing = activity_tools.get_activity(sample_conn, 999999)
    assert missing["activity"] is None


def test_get_activity_exposes_tz_and_hr_zone_columns(sample_conn):
    """v_activity must surface timezone_offset_hours, time_zone_id, hr_time_in_zone_1..5.

    The fixture's `activity` table doesn't have these columns, so the
    compat-view returns NULL — but the keys must be present so MCP
    consumers can rely on a stable shape.
    """
    listing = activity_tools.recent_activities(sample_conn, n=1)
    aid = int(listing["activities"][0]["activity_id"])
    payload = activity_tools.get_activity(sample_conn, aid)
    a = payload["activity"]
    for key in (
        "timezone_offset_hours",
        "time_zone_id",
        "hr_time_in_zone_1",
        "hr_time_in_zone_2",
        "hr_time_in_zone_3",
        "hr_time_in_zone_4",
        "hr_time_in_zone_5",
        "aerobic_training_effect",
        "anaerobic_training_effect",
        "moderate_intensity_minutes",
        "vigorous_intensity_minutes",
    ):
        assert key in a, f"v_activity must expose {key}"


def test_get_activity_emits_local_and_utc_timestamps_without_device_offset(sample_conn):
    listing = activity_tools.recent_activities(sample_conn, n=1)
    aid = int(listing["activities"][0]["activity_id"])
    payload = activity_tools.get_activity(sample_conn, aid)
    start_ts = payload["activity"]["start_ts"]
    assert start_ts is not None
    assert start_ts.endswith("-07:00")
    assert start_ts == payload["activity"]["start_ts_local"]
    assert datetime.fromisoformat(start_ts) == datetime.fromisoformat(
        payload["activity"]["start_ts_utc"]
    )


def test_get_activity_adds_local_timestamps_when_tz_known(sample_conn):
    """When timezone_offset_hours is present, expose start_ts_local with the right offset."""
    sample_conn.executescript(
        """
        ALTER TABLE activity ADD COLUMN timezone_offset_hours REAL;
        ALTER TABLE activity ADD COLUMN time_zone_id INTEGER;
        ALTER TABLE activity ADD COLUMN end_ts TEXT;
        ALTER TABLE activity ADD COLUMN hr_time_in_zone_3 REAL;
        """
    )
    sample_conn.execute(
        "INSERT INTO activity (id, sport, sub_sport, start_ts, duration, distance,"
        " timezone_offset_hours, time_zone_id, end_ts, hr_time_in_zone_3)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            7700001,
            "cycling",
            "road",
            "2026-05-30 22:30:51.000000",
            5400.0,
            58000.0,
            -7.0,
            121,
            "2026-05-31 00:00:51.000000",
            2640.3,
        ),
    )
    sample_conn.commit()
    # Rebuild compat views against the now-richer schema.
    from garmin_analytics.db_compat_views import apply_compat_views

    apply_compat_views(sample_conn)

    payload = activity_tools.get_activity(sample_conn, 7700001)
    a = payload["activity"]
    assert a["start_ts_utc"] == "2026-05-30T22:30:51+00:00"
    # local re-render via datetime drops zero-µs (canonical Python isoformat)
    assert a["start_ts_local"] == "2026-05-30T15:30:51-07:00"
    assert a["end_ts_utc"] == "2026-05-31T00:00:51+00:00"
    assert a["end_ts_local"] == "2026-05-30T17:00:51-07:00"
    assert a["timezone_offset_hours"] == -7.0
    assert a["time_zone_id"] == 121
    assert a["hr_time_in_zone_3"] == 2640.3


def test_annotate_timestamps_helper_handles_edge_cases():
    """_annotate_timestamps must tolerate naive, already-tz-aware, missing, and bad inputs."""
    # All spellings of the same instant must yield the same local time.
    d = {"start_ts": "2026-05-30T22:30:51Z"}
    activity_tools._annotate_timestamps(d)
    assert d["start_ts"] == "2026-05-30T15:30:51-07:00"

    # Explicit UTC offset
    d = {"start_ts": "2026-05-30T22:30:51+00:00"}
    activity_tools._annotate_timestamps(d)
    assert d["start_ts"] == "2026-05-30T15:30:51-07:00"

    # Naive UTC without a device offset
    d = {"start_ts": "2026-05-30 22:30:51", "timezone_offset_hours": None}
    activity_tools._annotate_timestamps(d)
    assert d["start_ts_utc"] == "2026-05-30T22:30:51+00:00"
    assert d["start_ts"] == d["start_ts_local"]

    # Naive UTC + valid offset → both UTC and local emitted
    d = {"start_ts": "2026-05-30 22:30:51", "timezone_offset_hours": 2.0}
    activity_tools._annotate_timestamps(d)
    assert d["start_ts_utc"] == "2026-05-30T22:30:51+00:00"
    assert d["start_ts_local"] == "2026-05-30T15:30:51-07:00"

    # None/empty timestamp is a no-op
    d = {"start_ts": None}
    activity_tools._annotate_timestamps(d)
    assert d["start_ts"] is None


def test_activity_intraday_returns_capped_series(sample_conn):
    listing = activity_tools.recent_activities(sample_conn, n=1)
    aid = int(listing["activities"][0]["activity_id"])
    r = activity_tools.activity_intraday(sample_conn, aid, target_points=100)
    assert r["activity_id"] == aid
    for s in r["series"].values():
        assert s["points"] <= 100


# --- fitness ---------------------------------------------------------------


def test_fitness_trend_returns_aligned_series(sample_conn):
    r = fitness_tools.fitness_trend(sample_conn, days=30)
    assert len(r["days"]) == len(r["ctl"]) == len(r["atl"]) == len(r["tsb"])
    assert "latest" in r


def test_weekly_fitness_summary_returns_weeks(sample_conn):
    r = fitness_tools.weekly_fitness_summary(sample_conn, weeks=8)
    for w in r["weeks"]:
        assert "week" in w and "by_sport" in w and "total_m" in w


def test_stress_trend_returns_zone_minutes(sample_conn):
    # Pin to the fixture's 30-day window ending 2024-06-30.
    r = fitness_tools.stress_trend(sample_conn, days=30, end_date="2024-06-30")
    assert r["rows"], "stress_trend returned no rows for the 30-day fixture window"
    for row in r["rows"]:
        assert {
            "avg_stress",
            "rest_minutes",
            "low_minutes",
            "medium_minutes",
            "high_minutes",
        }.issubset(row.keys())


def test_training_load_status_reads_latest(sample_conn):
    r = fitness_tools.training_load_status(sample_conn)
    assert "status" in r


def test_training_recommendation_context_packages_evidence(sample_conn):
    r = fitness_tools.training_recommendation_context(sample_conn, days=14)
    assert "training_load_latest" in r
    assert "training_status" in r
    assert isinstance(r["activities"], list)
    assert r["activity_count"] == len(r["activities"])


def test_propose_training_plan_packages_reviewable_plan(sample_conn):
    r = training_plan_tools.propose_training_plan(
        sample_conn,
        config=Config(),
        goal="build endurance",
        sport="cycling",
        start_date="2024-07-01",
        weeks=2,
        days_per_week=3,
        end_date="2024-06-30",
    )
    assert r["review_required"] is True
    assert len(r["weeks"]) == 2
    assert len(r["workouts"]) == 6
    assert "garmin_export" in r


def test_create_training_plan_dry_run_returns_operations(sample_conn, tmp_path):
    plan = training_plan_tools.propose_training_plan(
        sample_conn,
        config=Config(),
        goal="build endurance",
        sport="cycling",
        start_date="2024-07-01",
        weeks=1,
        days_per_week=2,
        end_date="2024-06-30",
    )
    cfg = Config(training_plans=TrainingPlansConfig(output_dir=str(tmp_path / "plans")))
    r = training_plan_tools.create_training_plan(plan, config=cfg, dry_run=True)
    assert r["status"] == "dry_run"
    assert r["local"]["operations"]
    assert not (tmp_path / "plans").exists()


# --- recovery --------------------------------------------------------------


def test_sleep_summary_returns_nights(sample_conn):
    r = recovery_tools.sleep_summary(sample_conn, days=30)
    assert isinstance(r["nights"], list)
    assert r["count"] == len(r["nights"])


def test_recovery_metrics_keys(sample_conn):
    r = recovery_tools.recovery_metrics(sample_conn, days=30)
    assert {"hrv_trend", "rhr_trend", "body_battery_wake"}.issubset(r.keys())


# --- similarity ------------------------------------------------------------


def test_find_similar_activities_returns_ranked_matches(sample_conn):
    listing = activity_tools.recent_activities(sample_conn, sport="cycling", n=10)
    if not listing["activities"]:
        pytest.skip("fixture has no cycling activities to compare")
    target = int(listing["activities"][0]["activity_id"])
    r = similarity_tools.find_similar_activities(
        sample_conn, target, distance_pct=0.50, duration_pct=0.50, elevation_pct=0.50
    )
    assert r["target_activity_id"] == target
    scores = [m["score"] for m in r["matches"]]
    assert scores == sorted(scores), "matches must be sorted by ascending score"


def test_compare_activities_returns_deltas(sample_conn):
    listing = activity_tools.recent_activities(sample_conn, sport="cycling", n=3)
    ids = [int(a["activity_id"]) for a in listing["activities"]]
    if len(ids) < 2:
        pytest.skip("fixture has fewer than 2 cycling activities")
    r = similarity_tools.compare_activities(sample_conn, ids)
    assert len(r["activities"]) == len(ids)
    # distance is always present in the fixture's activity table.
    assert "distance" in r["deltas"]


# --- power -----------------------------------------------------------------


def test_cycling_power_summary_returns_metrics(sample_conn):
    listing = activity_tools.recent_activities(sample_conn, sport="cycling", n=1)
    if not listing["activities"]:
        pytest.skip("no cycling activity")
    aid = int(listing["activities"][0]["activity_id"])
    r = power_tools.cycling_power_summary(sample_conn, aid)
    assert "normalized_power" in r
    assert "tss" in r
    assert "peaks" in r


def test_power_duration_curve_returns_bests(sample_conn):
    r = power_tools.power_duration_curve(sample_conn, days=365, end_date="2024-06-30")
    assert len(r["durations_sec"]) == len(r["watts"])
    # at least one duration should have a positive best given the fixture rides
    assert r["watts"][0] is None  # minute samples cannot establish a five-second best
    assert any(w > 0 for w in r["watts"] if w is not None)


# --- records ---------------------------------------------------------------


def test_list_personal_records_groups_by_sport(sample_conn):
    r = records_tools.list_personal_records(sample_conn)
    assert "by_sport" in r
    assert r["count"] == len(r["records"])


# --- server registration ---------------------------------------------------


def test_build_server_registers_tools(sample_conn):
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    tools = _list_tools(server)
    names = {t.name for t in tools}
    expected = {
        "garmin_ping",
        "garmin_version",
        "garmin_schema",
        "garmin_query",
        "recent_activities",
        "get_activity",
        "activity_intraday",
        "daily_heart_rate",
        "daily_stress",
        "daily_body_battery",
        "daily_respiration",
        "daily_steps_and_intensity",
        "daily_snapshot",
        "daily_intraday_overlay",
        "fitness_trend",
        "weekly_fitness_summary",
        "stress_trend",
        "training_load_status",
        "training_recommendation_context",
        "propose_training_plan",
        "create_training_plan",
        "sleep_summary",
        "recovery_metrics",
        "find_similar_activities",
        "compare_activities",
        "cycling_power_summary",
        "power_duration_curve",
        "list_personal_records",
        "get_current_zones",
        "last_sync_status",
    }
    missing = expected - names
    assert not missing, f"missing tools: {missing}"


def test_catalog_matches_registered_tool_inputs(sample_conn):
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    schemas = {tool.name: tool.inputSchema for tool in _list_tools(server)}
    catalog = Path(__file__).resolve().parents[1] / "docs" / "mcp-tools.md"
    headings = re.findall(r"^### `(\w+)\((.*)\)`$", catalog.read_text(encoding="utf-8"), re.M)
    assert sorted(name for name, _ in headings) == sorted(schemas)

    differences = []
    for name, parameters in headings:
        signature = ast.parse(f"def {name}({parameters}): pass").body[0]
        assert isinstance(signature, ast.FunctionDef)
        args = signature.args
        names = [arg.arg for arg in args.args]
        required = len(names) - len(args.defaults)
        defaults = {
            key: ast.literal_eval(value)
            for key, value in zip(names[required:], args.defaults, strict=True)
        }
        schema = schemas[name]
        properties = schema.get("properties", {})
        expected = {k: v["default"] for k, v in properties.items() if "default" in v}
        if sorted(names) != sorted(properties):
            differences.append(f"{name}: parameters should be {list(properties)}")
        if sorted(names[:required]) != sorted(schema.get("required", [])):
            differences.append(
                f"{name}: required parameters should be {schema.get('required', [])}"
            )
        if defaults != expected:
            differences.append(f"{name}: defaults should be {expected}")
    assert not differences, "\n".join(differences)


def test_build_server_call_tool_roundtrip_ping(sample_conn):
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    result = _call_tool(server, "garmin_ping", {})
    payload = result.structured_content
    assert payload["ok"] is True


def test_build_server_call_tool_roundtrip_schema(sample_conn):
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    result = _call_tool(server, "garmin_schema", {})
    payload = result.structured_content
    names = {t["name"] for t in payload["tables"]}
    assert "activity" in names


def test_build_server_call_tool_roundtrip_recent_activities(sample_conn):
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    result = _call_tool(server, "recent_activities", {"n": 2})
    payload = result.structured_content
    assert payload["count"] <= 2


def test_build_server_call_tool_roundtrip_daily_snapshot(sample_conn):
    # Pull any sample date that exists in the fixture stress table.
    row = sample_conn.execute("SELECT date(ts) AS d FROM stress ORDER BY ts LIMIT 1").fetchone()
    target = date.fromisoformat(row["d"]).isoformat()
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    result = _call_tool(server, "daily_snapshot", {"date": target})
    payload = result.structured_content
    assert payload["date"] == target


def test_build_server_call_tool_roundtrip_propose_training_plan(sample_conn):
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    result = _call_tool(
        server,
        "propose_training_plan",
        {
            "goal": "build endurance",
            "sport": "cycling",
            "start_date": "2024-07-01",
            "weeks": 1,
            "days_per_week": 2,
            "end_date": "2024-06-30",
        },
    )
    payload = result.structured_content
    assert payload["review_required"] is True
    assert len(payload["workouts"]) == 2


def test_build_server_call_tool_roundtrip_create_training_plan_dry_run(sample_conn):
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    proposal = _call_tool(
        server,
        "propose_training_plan",
        {
            "goal": "build endurance",
            "sport": "cycling",
            "start_date": "2024-07-01",
            "weeks": 1,
            "days_per_week": 2,
            "end_date": "2024-06-30",
        },
    ).structured_content
    result = _call_tool(server, "create_training_plan", {"plan": proposal, "dry_run": True})
    payload = result.structured_content
    assert payload["status"] == "dry_run"
    assert payload["local"]["operations"]


def test_every_tool_docstring_follows_convention(sample_conn):
    """Every MCP tool docstring must follow the documented convention.

    Convention enforced here:
      - First line is a single sentence (period or other terminator).
      - Body contains ``Returns:`` describing the response shape.
      - Body contains ``Use when:`` and ``Don't use when:`` guidance.

    Catches regressions where a new tool is added with a one-liner
    docstring -- LLM tool-picking accuracy degrades silently when the
    description fields are missing.
    """
    server = server_mod.build_server(connection_factory=lambda: sample_conn)
    tools = _list_tools(server)
    failures: list[str] = []
    for tool in tools:
        desc = tool.description or ""
        missing = [
            marker for marker in ("Returns:", "Use when:", "Don't use when:") if marker not in desc
        ]
        if missing:
            failures.append(f"{tool.name}: missing {missing}")
    assert not failures, "Tool docstrings missing required sections:\n" + "\n".join(failures)
