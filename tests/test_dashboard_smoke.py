"""Exercise dashboard navigation, reports and drill-downs through the real entry point."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from garmin_analytics.db import read_only_connection
from garmin_dashboard import _data
from garmin_dashboard.components import filters
from garmin_dashboard.components.navigation import (
    ACTIVITIES,
    DESTINATIONS,
    OVERVIEW,
    PERFORMANCE,
    PLANNING,
    RECOVERY,
    ROUTES,
    TRAINING,
    Destination,
)
from garmin_dashboard.reports.alerts import build_alerts, recent_average
from tests.fixtures.build_fixture import DAYS, START_DATE, build_fixture

HOME = Path(__file__).resolve().parents[1] / "src" / "garmin_dashboard" / "Home.py"


def _configure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str = "") -> None:
    toml = tmp_path / "garmin_analytics.toml"
    toml.write_text(
        f"""
[paths]
db_path       = "{(tmp_path / "garmin_data.db").as_posix()}"
raw_files_dir = "{(tmp_path / "garmin_files").as_posix()}"
backup_dest   = "{(tmp_path / "backups").as_posix()}"
log_dir       = "{(tmp_path / "logs").as_posix()}"

[training_plans]
output_dir = "{(tmp_path / "training_plans").as_posix()}"
{extra}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("GARMIN_ANALYTICS_CONFIG", str(toml))
    monkeypatch.chdir(tmp_path)
    # Pin both clocks so the default windows exercise populated reports.
    today = START_DATE + timedelta(days=DAYS - 1)
    monkeypatch.setattr(_data, "local_today", lambda cfg=None: today)
    monkeypatch.setattr(filters, "local_today", lambda: today)
    _data.get_config.clear()


@pytest.fixture
def dashboard_env(tmp_path: Path, sample_db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    shutil.copy2(sample_db_path, tmp_path / "garmin_data.db")
    _configure(tmp_path, monkeypatch)
    return tmp_path


def _open(destination: Destination = OVERVIEW) -> AppTest:
    app = AppTest.from_file(str(HOME), default_timeout=30).run()
    assert not app.exception
    if destination != OVERVIEW:
        app.switch_page(destination.path).run()
        assert not app.exception
    return app


def _select(app: AppTest, view: str) -> None:
    app.segmented_control[0].set_value(view).run()
    assert not app.exception
    assert app.segmented_control[0].value == view


def _traces(app: AppTest) -> list[str]:
    return [
        trace.get("name", "")
        for chart in app.get("plotly_chart")
        for trace in json.loads(chart.proto.spec)["data"]
    ]


@pytest.mark.parametrize("destination", DESTINATIONS, ids=lambda dest: dest.title)
def test_each_report_has_one_header_and_sync_control(
    destination: Destination, dashboard_env: Path
) -> None:
    app = _open(destination)
    for view in destination.views or (None,):
        if view is not None and app.segmented_control[0].value != view:
            _select(app, view)
        assert [h.value for h in app.title] == [destination.title]
        assert len([b for b in app.button if b.key == "run_sync_now_btn"]) == 1


def test_overview_and_training_separate_summary_from_history(
    dashboard_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_data, "local_today", lambda cfg=None: date(2024, 6, 26))
    app = _open()
    assert {"Sleep score", "Stress", "Resting HR"} <= {m.label for m in app.metric}
    assert not app.get("plotly_chart")
    assert any("2024-06-17" in c.value and "Ramp" in c.value for c in app.caption)
    _select(app, "Weekly review")
    assert any("2024-06-17" in h.value and "2024-06-23" in h.value for h in app.subheader)
    app.switch_page(TRAINING.path).run()
    assert _traces(app).count("CTL (fitness)") == 1
    assert any("Weekly distance" in h.value for h in app.subheader)
    _select(app, "Risk")
    assert {"Weekly load", "Ramp", "Monotony", "Strain"} <= set(_traces(app))
    assert next(m.value for m in app.metric if m.label == "Ramp") == "—"
    _select(app, "Zones")
    assert {"Avg sleep score", "Activities", "Z5"} <= set(_traces(app))


def test_alerts_prioritize_high_risk_and_use_available_readings() -> None:
    assert recent_average([90, None, 60, 60, 60, 60, None, 60, 60, 60]) == 60
    alerts = build_alerts(
        tsb=26,
        ramp_pct=31,
        monotony=2,
        sleep_score=65,
        stress=55,
        body_battery=35,
        resting_hr=60,
        z4z5_pct=25,
    )
    assert [(a.severity, a.view) for a in alerts] == [("High", "Risk"), ("Medium", "Load & volume")]


def test_clearing_week_does_not_crash_or_substitute_a_week(dashboard_env: Path) -> None:
    app = _open()
    _select(app, "Weekly review")
    app.date_input(key="review_week").set_value(None).run()
    assert not app.exception
    assert app.info and not app.metric
    app.date_input(key="review_week").set_value(date(2024, 6, 12)).run()
    assert any("2024-06-10" in heading.value for heading in app.subheader)


def test_performance_filters_are_local_and_peaks_are_lazy(
    dashboard_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    peaks = Mock(wraps=_data.load_peak_power_curve)
    monkeypatch.setattr(_data, "load_peak_power_curve", peaks)
    app = _open(PERFORMANCE)
    app.selectbox(key="pt_sport").select("running").run()
    assert any(h.value == "Adjusted pace" for h in app.subheader)
    assert "Weekly load" not in _traces(app)
    app.number_input[0].set_value(500.0).run()
    assert app.info and not app.metric
    assert "2024" in _traces(app)
    peaks.assert_not_called()
    _select(app, "Best efforts")
    assert app.selectbox(key="best_effort_sport").value == "cycling"
    peaks.assert_called_once()
    assert not app.date_input


def test_best_efforts_explains_unavailable_curves(dashboard_env: Path) -> None:
    with sqlite3.connect(dashboard_env / "garmin_data.db") as conn:
        conn.execute("DELETE FROM activity_ts_metric")
        conn.execute("UPDATE activity SET distance=1000")
    app = _open(PERFORMANCE)
    _select(app, "Best efforts")
    assert not _traces(app)
    messages = [
        annotation["text"]
        for chart in app.get("plotly_chart")
        for annotation in json.loads(chart.proto.spec)["layout"].get("annotations", [])
    ]
    assert any("power" in message.lower() for message in messages)
    assert any("distance" in message.lower() for message in messages)


def test_recovery_handles_missing_wake_and_nightly_stress(dashboard_env: Path) -> None:
    app = _open(RECOVERY)
    assert "Daily low" in _traces(app)
    _select(app, "Daily snapshot")
    assert app.date_input(key="snapshot_date").value == date(2024, 6, 29)
    _select(app, "Sleep")
    nights = app.dataframe[-1].value
    assert len(nights) == DAYS
    assert nights["Sleep stress"].isna().all()


def test_record_to_activity_to_comparison_and_reset(dashboard_env: Path) -> None:
    app = _open(PERFORMANCE)
    _select(app, "Records")
    app.button(key="open_pr_1").click().run()
    assert app.title[0].value == "Activities"
    assert "2024-06-03" in app.subheader[0].value
    app.button(key="compare_activity").click().run()
    assert not app.exception
    assert app.segmented_control[0].value == "Compare"
    assert app.dataframe[0].value.iloc[0]["ID"] == 1
    assert not app.selectbox
    app.button(key="reset_handoff").click().run()
    assert app.selectbox(key="cs_range_preset").value == "All time"
    _select(app, "Browse")
    assert len(app.dataframe[0].value) == 5


def test_deleted_linked_activity_does_not_select_another(dashboard_env: Path) -> None:
    app = _open(PERFORMANCE)
    _select(app, "Records")
    with sqlite3.connect(dashboard_env / "garmin_data.db") as conn:
        conn.execute("DELETE FROM activity WHERE id=1")
    app.button(key="open_pr_1").click().run()
    assert any("no longer available" in w.value for w in app.warning)
    assert not app.metric
    app.button(key="reset_handoff").click().run()
    assert len(app.dataframe[0].value) == 4


def test_activity_filters_clear_stale_row_selection_and_wait_for_both_dates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build_fixture(tmp_path / "garmin_data.db")
    _configure(tmp_path, monkeypatch, '[dashboard]\nmap_color_metric = "hr"')
    app = _open(ACTIVITIES)
    assert app.radio(key="ab_map_metric").value == "heart_rate"
    table = app.dataframe[0]
    app.session_state[table.key or table.proto.id] = {"selection": {"rows": [1]}}
    app.run()
    assert "2024-06-15" in app.subheader[0].value
    app.multiselect(key="ab_sports").set_value(["running"]).run()
    assert app.selectbox and "2024-06-10" in app.subheader[0].value
    app.date_input(key="ab_dates").set_value((date(2024, 6, 4),)).run()
    assert not app.exception
    assert app.info and not app.dataframe


def test_season_transfers_only_requested_windows(dashboard_env: Path) -> None:
    app = _open(PLANNING)
    assert "CTL (fitness)" not in _traces(app)
    assert "Weekly load" not in _traces(app)
    for action, view, carried, defaults in [
        ("season_load", "Load & volume", [365, 26], [180, 12]),
        ("season_risk", "Risk", [26], [16]),
    ]:
        app.button(key=action).click().run()
        assert app.title[0].value == TRAINING.title
        assert app.segmented_control[0].value == view
        assert [s.value for s in app.slider] == carried
        app.button(key="reset_handoff").click().run()
        assert [s.value for s in app.slider] == defaults
        app.switch_page(PLANNING.path).run()


def test_planning_uses_warehouse_schedule_and_preserves_event_across_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_fixture(tmp_path / "garmin_data.db")
    _configure(
        tmp_path,
        monkeypatch,
        """
[event_readiness]
event_group_gap_days = 30
active_day_min_distance_m = 1000000.0
match_distance_weight = 2.0
durability_warning_pct = 0.0
fresh_status_tsb_threshold = 150.0
""",
    )
    app = _open(PLANNING)
    assert next(m.value for m in app.metric if m.label == "Planned workouts") == "2"
    assert len(app.dataframe[-1].value) == 2
    _select(app, "Event readiness")
    assert any("2 planned workouts" in c.value for c in app.caption)
    assert app.slider(key="event_weeks").value == 16
    event = app.subheader[0].value
    assert "Fixture tour" in event
    assert not any("GPX" in b.label for b in app.download_button)
    app.button(key="event_to_tour").click().run()
    assert not app.exception
    assert app.subheader[0].value == event
    assert any(b.label == "Download combined GPX" for b in app.download_button)
    assert any(b.label == "Refresh forecast cache" for b in app.button)
    assert not (tmp_path / "logs").exists()
    with sqlite3.connect(tmp_path / "garmin_data.db") as conn:
        conn.execute("DELETE FROM garmin_calendar_event WHERE event_uid='event:1'")
    app.run()
    assert any("event block has changed" in warning.value for warning in app.warning)
    assert not app.download_button
    app.button(key="reset_handoff").click().run()
    assert app.slider(key="tour_weeks").value == 20


@pytest.mark.parametrize("invalid", ["90,not-a-day,0", "9999999999"])
def test_invalid_durability_windows_block_misleading_projections(
    dashboard_env: Path, invalid: str
) -> None:
    app = _open(PLANNING)
    _select(app, "Event readiness")
    field = next(w for w in app.text_input if w.label.startswith("Durability lookback"))
    field.set_value(invalid).run()
    assert not app.exception
    assert any("Durability" in error.value for error in app.error)
    assert not app.metric and not app.get("plotly_chart")


def test_tour_and_event_targets_only_follow_explicit_links(dashboard_env: Path) -> None:
    app = _open(PLANNING)
    _select(app, "Stages & forecast")
    app.text_input(key="tour_name").set_value("My fallback tour").run()
    assert not any(b.label == "Refresh forecast cache" for b in app.button)
    app.button(key="tour_to_event").click().run()
    assert app.subheader[0].value == "My fallback tour"
    app.button(key="reset_handoff").click().run()
    assert app.subheader[0].value == "Bike tour"


def test_map_and_rankings_follow_one_period(dashboard_env: Path) -> None:
    with sqlite3.connect(dashboard_env / "garmin_data.db") as conn:
        conn.execute("UPDATE activity SET start_ts='2023-05-01 12:00:00' WHERE id=3")
        conn.execute("CREATE TABLE activity_path (activity_id INTEGER PRIMARY KEY, path_json TEXT)")
        conn.executemany(
            "INSERT INTO activity_path VALUES (?, ?)",
            [(i, "[[-122.30,47.60],[-122.31,47.61]]") for i in (3, 4)],
        )
    app = _open(ROUTES)
    assert len(app.get("deck_gl_json_chart")) == 1
    assert app.dataframe[0].value.iloc[0]["Activities"] == 2
    app.selectbox[0].select("2023").run()
    assert len(app.get("deck_gl_json_chart")) == 1
    assert app.dataframe[0].value.iloc[0]["Activities"] == 1
    assert app.dataframe[0].value.iloc[0]["Sample"].endswith("/3")
    app.radio(key="routes_sport").set_value("Running").run()
    assert not app.dataframe
    assert any("GPS" in info.value for info in app.info)


def test_pages_handle_missing_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(tmp_path, monkeypatch)
    app = _open()
    assert app.subheader[0].value == "Data limited"
    for destination in (TRAINING, PERFORMANCE, RECOVERY, ACTIVITIES, ROUTES, PLANNING):
        app.switch_page(destination.path).run()
        assert not app.exception
        assert app.info
    assert not (tmp_path / "garmin_data.db").exists()


def test_dashboard_does_not_open_writes(dashboard_env: Path) -> None:
    # Initialize views first, then detect even commits that only touch the WAL.
    with read_only_connection(_data.get_config()) as conn:
        before = conn.execute("PRAGMA data_version").fetchone()[0]
        _open()
        assert conn.execute("PRAGMA data_version").fetchone()[0] == before
