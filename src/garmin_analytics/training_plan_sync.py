"""Pull Garmin Connect planned workouts and events into local storage."""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from . import db as db_mod
from .accounts import selected_account, tokenstore_path
from .config import Config, load_config
from .course_surface import (
    course_payload_has_surface_info,
    estimate_course_surface_from_osm,
    merge_surface_estimate,
)
from .timeutil import UTC, local_today, to_local_day

__all__ = [
    "CalendarEvent",
    "CourseDetail",
    "GarminPlanCalendarClient",
    "PlannedWorkout",
    "ensure_calendar_tables",
    "load_cached_plan_calendar",
    "load_calendar_events_from_db",
    "load_course_details_from_db",
    "load_planned_workouts_from_db",
    "main",
    "normalize_calendar_event",
    "normalize_course_detail",
    "normalize_planned_workout",
    "sync_training_plan_calendar",
]


class GarminPlanCalendarClient(Protocol):
    """Read surface needed for Garmin Connect scheduled workout sync."""

    def get_scheduled_workouts(self, year: int | str, month: int | str) -> dict[str, Any]:
        """Return scheduled workouts for a calendar month."""

    def get_training_plans(self) -> dict[str, Any]:
        """Return current Garmin Connect training-plan metadata."""

    def get_all_day_events(self, cdate: str) -> dict[str, Any]:
        """Return Garmin Connect all-day event/calendar items for YYYY-MM-DD."""

    def connectapi(self, path: str) -> dict[str, Any]:
        """Return raw Garmin Connect API payloads for detail endpoints."""


@dataclass(frozen=True, slots=True)
class PlannedWorkout:
    date: str
    sport: str | None = None
    title: str | None = None
    workout_type: str | None = None
    duration_sec: float | None = None
    distance_m: float | None = None
    planned_load: float | None = None
    workout_id: str | None = None
    scheduled_workout_id: str | None = None
    plan_id: str | None = None
    plan_name: str | None = None
    calendar_item_id: str | None = None
    intensity_target: str | None = None
    source: str = "garmin_connect"
    raw: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    date: str
    title: str | None = None
    event_type: str | None = None
    sport: str | None = None
    distance_m: float | None = None
    elevation_gain_m: float | None = None
    course_id: str | None = None
    course_name: str | None = None
    course_url: str | None = None
    event_id: str | None = None
    calendar_item_id: str | None = None
    source: str = "garmin_connect"
    raw: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class CourseDetail:
    course_id: str
    course_name: str | None = None
    distance_m: float | None = None
    elevation_gain_m: float | None = None
    elevation_loss_m: float | None = None
    route_points_json: str | None = None
    elevation_profile_json: str | None = None
    source: str = "garmin_connect"
    raw: dict[str, Any] | None = None


_DATE_KEYS = (
    "date",
    "calendarDate",
    "scheduledDate",
    "workoutDate",
    "startDate",
    "startDateLocal",
    "localDate",
)
_TITLE_KEYS = ("workoutName", "name", "title", "activityName")
_TYPE_KEYS = ("workoutType", "type", "category", "activityTypeKey")
_DURATION_KEYS = (
    "duration_sec",
    "durationSeconds",
    "durationInSeconds",
    "duration",
    "estimatedDurationInSecs",
    "estimateDurationInSecs",
    "estimatedDuration",
)
_DISTANCE_KEYS = (
    "distance_m",
    "distanceMeter",
    "distanceMeters",
    "distance",
    "estimatedDistanceInMeters",
    "targetDistance",
)
_LOAD_KEYS = ("planned_load", "trainingLoad", "estimatedLoad", "load")
_WORKOUT_ID_KEYS = ("workoutId", "workout_id", "id")
_SCHEDULED_ID_KEYS = ("scheduledWorkoutId", "scheduled_workout_id")
_PLAN_ID_KEYS = ("trainingPlanId", "adaptivePlanId", "planId")
_EVENT_TITLE_KEYS = (
    "eventName",
    "eventTitle",
    "name",
    "title",
    "displayName",
    "courseName",
    "activityName",
)
_EVENT_TYPE_KEYS = (
    "eventType",
    "eventTypeKey",
    "itemType",
    "type",
    "category",
    "calendarEventType",
    "eventCategory",
)
_EVENT_ID_KEYS = ("eventId", "event_id", "raceId", "id", "uuid", "eventUuid")
_CALENDAR_EVENT_ID_KEYS = (
    "calendarItemId",
    "calendarEventId",
    "calendar_event_id",
    "eventCalendarId",
)
_ELEVATION_KEYS = (
    "elevation_gain_m",
    "elevationGainMeter",
    "elevationGainMeters",
    "elevationGain",
    "totalElevationGain",
    "elevation",
    "elevationMeters",
    "ascent",
    "ascentMeters",
    "totalAscent",
)
_COURSE_ID_KEYS = ("courseId", "course_id", "coursePk", "courseUUID", "courseUuid")
_COURSE_NAME_KEYS = ("courseName", "course_name", "routeName")
_COURSE_URL_KEYS = ("courseUrl", "courseURL", "courseLink", "url", "webUrl", "link")
_ELEVATION_LOSS_KEYS = (
    "elevation_loss_m",
    "elevationLossMeter",
    "elevationLossMeters",
    "elevationLoss",
    "totalElevationLoss",
    "descent",
    "descentMeters",
    "totalDescent",
)
_ROUTE_CONTAINER_KEYS = (
    "geoPoints",
    "trackPoints",
    "routePoints",
    "coursePoints",
    "points",
    "path",
    "polyline",
)
_ELEVATION_PROFILE_CONTAINER_KEYS = (
    "elevationProfile",
    "elevation_profile",
    "elevationProfilePoints",
    "elevationCurve",
    "elevationPoints",
    "profile",
)


class _CalendarRateLimit(Exception):
    """Abort the entire calendar pull without publishing an incomplete snapshot."""


def _check_rate_limit(exc: Exception) -> None:
    response = getattr(exc, "response", None)
    if (
        getattr(response, "status_code", None) == 429
        or getattr(exc, "code", None) == 429
        or "TooManyRequests" in type(exc).__name__
        or re.search(r"\b(?:HTTP(?: Error)?\s*429|429 Too Many Requests)\b", str(exc), re.I)
    ):
        retry = getattr(response, "headers", {}).get("Retry-After")
        hint = f" Retry-After: {retry}." if retry else " Wait before trying again."
        raise _CalendarRateLimit("Calendar rate limited (HTTP 429)." + hint) from exc


def sync_training_plan_calendar(
    *,
    config: Config | None = None,
    client: GarminPlanCalendarClient | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    write_cache: bool = True,
    write_db: bool = True,
) -> dict[str, Any]:
    """Pull scheduled workouts/events and write normalized local artifacts."""

    cfg = config or load_config()
    try:
        return _sync_calendar(
            cfg,
            client=client,
            start_date=start_date,
            end_date=end_date,
            write_cache=write_cache,
            write_db=write_db,
        )
    except _CalendarRateLimit as exc:
        return _result(
            status="error",
            planned_workouts=[],
            calendar_events=[],
            training_plans=[],
            errors=[str(exc)],
            warnings=[],
            cache_path=str(cfg.training_plan_calendar_cache_path),
            start_date=start_date,
            end_date=end_date,
        )


def _sync_calendar(  # noqa: PLR0912, PLR0915 -- orchestration across Garmin APIs, DB, and cache
    cfg: Config,
    *,
    client: GarminPlanCalendarClient | None,
    start_date: date | None,
    end_date: date | None,
    write_cache: bool,
    write_db: bool,
) -> dict[str, Any]:
    if not cfg.training_plans.calendar_sync_enabled:
        return _result(
            status="disabled",
            planned_workouts=[],
            calendar_events=[],
            training_plans=[],
            errors=[],
            warnings=["training plan calendar sync is disabled in config"],
            cache_path=str(cfg.training_plan_calendar_cache_path),
        )

    today = local_today(cfg)
    start = start_date or _shift_month(today, -cfg.training_plans.calendar_months_back).replace(
        day=1
    )
    end = end_date or _end_of_month(_shift_month(today, cfg.training_plans.calendar_months_ahead))

    if client is None:
        client, client_error = _build_optional_client(cfg)
        if client_error is not None:
            return _result(
                status="unsupported",
                planned_workouts=[],
                calendar_events=[],
                training_plans=[],
                errors=[client_error],
                warnings=[],
                cache_path=str(cfg.training_plan_calendar_cache_path),
                start_date=start,
                end_date=end,
            )

    errors: list[str] = []
    warnings: list[str] = []
    training_plans: list[dict[str, Any]] = []
    event_snapshot_complete = cfg.training_plans.event_sync_enabled
    try:
        training_plans = _as_dict_list(client.get_training_plans())
    except Exception as exc:
        _check_rate_limit(exc)
        errors.append(f"get_training_plans: {type(exc).__name__}: {exc}")

    raw_items: list[dict[str, Any]] = []
    raw_events: list[dict[str, Any]] = []
    for year, month in _iter_year_months(start, end):
        try:
            month_payload = client.get_scheduled_workouts(year, month)
            raw_items.extend(_extract_scheduled_workout_items(month_payload))
            if cfg.training_plans.event_sync_enabled:
                raw_events.extend(_extract_calendar_event_items(month_payload))
        except Exception as exc:
            _check_rate_limit(exc)
            errors.append(f"get_scheduled_workouts({year}, {month}): {type(exc).__name__}: {exc}")
            event_snapshot_complete = False

    if cfg.training_plans.event_sync_enabled:
        get_all_day_events = getattr(client, "get_all_day_events", None)
        if callable(get_all_day_events):
            cur = start
            while cur <= end:
                try:
                    raw_events.extend(
                        _extract_calendar_event_items(
                            get_all_day_events(cur.isoformat()),
                            fallback_date=cur,
                        )
                    )
                except Exception as exc:
                    _check_rate_limit(exc)
                    event_snapshot_complete = False
                    errors.append(
                        f"get_all_day_events({cur.isoformat()}): {type(exc).__name__}: {exc}"
                    )
                cur += timedelta(days=1)
        else:
            event_snapshot_complete = False
            warnings.append("Garmin client does not expose get_all_day_events; event sync skipped.")
    else:
        event_snapshot_complete = False
        warnings.append("Garmin Connect event sync is disabled in config.")

    _enrich_workout_details(raw_items, client=client, warnings=warnings)
    course_details = _enrich_course_details(
        raw_events, client=client, config=cfg, warnings=warnings
    )

    planned = _dedupe_planned_workouts(
        workout
        for item in raw_items
        if (workout := normalize_planned_workout(item, training_plans=training_plans, config=cfg))
        is not None
        and start <= date.fromisoformat(workout.date) <= end
    )
    events = _dedupe_calendar_events(
        event
        for item in raw_events
        if (event := normalize_calendar_event(item, config=cfg)) is not None
        and start <= date.fromisoformat(event.date) <= end
    )

    status = "ok"
    if errors and (planned or events):
        status = "partial"
    elif errors:
        status = "error"

    synced_at = datetime.now(tz=UTC).isoformat()
    db_write_status = "skipped"
    if write_db and status in {"ok", "partial"}:
        try:
            with db_mod.open_writer(cfg.db_path) as conn:
                ensure_calendar_tables(conn)
                if not errors:
                    delete_calendar_window(
                        conn,
                        start_date=start,
                        end_date=end,
                        delete_events=event_snapshot_complete,
                    )
                upsert_planned_workouts(conn, planned, synced_at=synced_at)
                upsert_calendar_events(conn, events, synced_at=synced_at)
                upsert_course_details(conn, course_details, synced_at=synced_at)
            db_write_status = "ok"
        except Exception as exc:
            db_write_status = "error"
            errors.append(f"write calendar tables: {type(exc).__name__}: {exc}")
            status = "partial" if (planned or events) else "error"

    payload = _result(
        status=status,
        planned_workouts=[asdict(w) for w in planned],
        calendar_events=[asdict(e) for e in events],
        training_plans=training_plans,
        errors=errors,
        warnings=warnings,
        cache_path=str(cfg.training_plan_calendar_cache_path),
        start_date=start,
        end_date=end,
        synced_at=synced_at,
        db_write_status=db_write_status,
        course_detail_count=len(course_details),
    )
    if write_cache and status == "ok":
        _write_cache(payload, cfg)
    return payload


def normalize_planned_workout(
    raw: dict[str, Any],
    *,
    training_plans: list[dict[str, Any]] | None = None,
    config: Config | None = None,
) -> PlannedWorkout | None:
    """Normalize one Garmin Connect scheduled-workout payload."""

    if _has_explicit_activity_marker(raw) or _looks_like_calendar_event(raw):
        return None
    workout = _nested_dict(raw, "workout") or raw
    day = _coerce_date(_pick(raw, _DATE_KEYS) or _pick(workout, _DATE_KEYS), config)
    if day is None:
        return None

    plan_id = _to_str(_pick(raw, _PLAN_ID_KEYS) or _pick(workout, _PLAN_ID_KEYS))
    plan_name = _plan_name_for(plan_id, training_plans or [])
    sport = _coerce_sport(raw) or _coerce_sport(workout)
    title = _to_str(_pick(raw, _TITLE_KEYS) or _pick(workout, _TITLE_KEYS))
    duration_sec = _duration_seconds(raw)
    if duration_sec is None:
        duration_sec = _duration_seconds(workout)
    distance_m = _coerce_float(_pick(raw, _DISTANCE_KEYS) or _pick(workout, _DISTANCE_KEYS))
    planned_load = _coerce_float(_pick(raw, _LOAD_KEYS) or _pick(workout, _LOAD_KEYS))
    if planned_load is None and duration_sec is not None:
        planned_load = round(duration_sec / 60.0 * 0.7, 1)

    return PlannedWorkout(
        date=day.isoformat(),
        sport=sport,
        title=title,
        workout_type=_to_str(_pick(raw, _TYPE_KEYS) or _pick(workout, _TYPE_KEYS)),
        duration_sec=duration_sec,
        distance_m=distance_m,
        planned_load=planned_load,
        workout_id=_to_str(_pick(raw, _WORKOUT_ID_KEYS) or _pick(workout, _WORKOUT_ID_KEYS)),
        scheduled_workout_id=_to_str(_pick(raw, _SCHEDULED_ID_KEYS)),
        plan_id=plan_id,
        plan_name=plan_name,
        calendar_item_id=_to_str(_pick(raw, ("calendarItemId", "calendar_item_id"))),
        intensity_target=_to_str(_pick(raw, ("target", "intensityTarget", "targetType"))),
        raw=raw,
    )


def normalize_calendar_event(
    raw: dict[str, Any], *, config: Config | None = None
) -> CalendarEvent | None:
    """Normalize one Garmin Connect all-day event payload."""

    if _has_explicit_workout_marker(raw) or _has_explicit_activity_marker(raw):
        return None
    course = _nested_dict(raw, "course") or _nested_dict(raw, "route") or {}
    day = _coerce_date(_pick(raw, _DATE_KEYS) or _pick(course, _DATE_KEYS), config)
    if day is None:
        return None

    title = _to_str(_pick(raw, _EVENT_TITLE_KEYS) or _pick(course, _EVENT_TITLE_KEYS))
    event_type = _to_str(_pick(raw, _EVENT_TYPE_KEYS) or _pick(course, _EVENT_TYPE_KEYS))
    sport = _coerce_sport(raw) or _coerce_sport(course)
    distance_m = (
        _coerce_float(_pick(raw, _DISTANCE_KEYS) or _pick(course, _DISTANCE_KEYS))
        or _completion_target_distance_m(raw)
        or _completion_target_distance_m(course)
    )
    elevation_m = _coerce_float(_pick(raw, _ELEVATION_KEYS) or _pick(course, _ELEVATION_KEYS))
    course_id = _to_str(_pick(raw, _COURSE_ID_KEYS) or _pick(course, _COURSE_ID_KEYS))
    course_name = _to_str(_pick(raw, _COURSE_NAME_KEYS) or _pick(course, _COURSE_NAME_KEYS))
    course_url = _to_str(_pick(raw, _COURSE_URL_KEYS) or _pick(course, _COURSE_URL_KEYS))
    if course_url is None and course_id:
        course_url = f"https://connect.garmin.com/modern/course/{course_id}"

    if sport is None:
        sport = _infer_sport_from_text(raw, course)
    if title is None and course_name is not None:
        title = course_name
    if not any((title, event_type, distance_m, elevation_m, course_id, course_url)):
        return None

    return CalendarEvent(
        date=day.isoformat(),
        title=title,
        event_type=event_type,
        sport=sport,
        distance_m=distance_m,
        elevation_gain_m=elevation_m,
        course_id=course_id,
        course_name=course_name,
        course_url=course_url,
        event_id=_to_str(_pick(raw, _EVENT_ID_KEYS)),
        calendar_item_id=_to_str(_pick(raw, _CALENDAR_EVENT_ID_KEYS)),
        raw=raw,
    )


def load_cached_plan_calendar(*, config: Config | None = None) -> dict[str, Any]:
    """Load the last synced Garmin Connect plan/calendar cache."""

    cfg = config or load_config()
    path = cfg.training_plan_calendar_cache_path
    if not path.is_file():
        return {
            "status": "missing",
            "planned_workouts": [],
            "training_plans": [],
            "cache_path": str(path),
            "errors": [],
            "warnings": ["no Garmin Connect plan calendar cache has been written yet"],
        }
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {
            "status": "error",
            "planned_workouts": [],
            "training_plans": [],
            "cache_path": str(path),
            "errors": [f"invalid cache JSON: {exc}"],
            "warnings": [],
        }


def ensure_calendar_tables(conn: sqlite3.Connection) -> None:
    """Create analytics-owned calendar tables in the Garmin warehouse."""

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS garmin_planned_workout (
            planned_workout_uid TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            workout_date TEXT NOT NULL,
            sport TEXT,
            title TEXT,
            workout_type TEXT,
            duration_sec REAL,
            distance_m REAL,
            planned_load REAL,
            workout_id TEXT,
            scheduled_workout_id TEXT,
            plan_id TEXT,
            plan_name TEXT,
            calendar_item_id TEXT,
            intensity_target TEXT,
            raw_json TEXT,
            synced_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_garmin_planned_workout_date
            ON garmin_planned_workout(workout_date);

        CREATE INDEX IF NOT EXISTS idx_garmin_planned_workout_sport_date
            ON garmin_planned_workout(sport, workout_date);

        CREATE TABLE IF NOT EXISTS garmin_calendar_event (
            event_uid TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            event_date TEXT NOT NULL,
            title TEXT,
            event_type TEXT,
            sport TEXT,
            distance_m REAL,
            elevation_gain_m REAL,
            course_id TEXT,
            course_name TEXT,
            course_url TEXT,
            event_id TEXT,
            calendar_item_id TEXT,
            raw_json TEXT,
            synced_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_garmin_calendar_event_date
            ON garmin_calendar_event(event_date);

        CREATE INDEX IF NOT EXISTS idx_garmin_calendar_event_sport_date
            ON garmin_calendar_event(sport, event_date);

        CREATE TABLE IF NOT EXISTS garmin_course_detail (
            source TEXT NOT NULL,
            course_id TEXT NOT NULL,
            course_name TEXT,
            distance_m REAL,
            elevation_gain_m REAL,
            elevation_loss_m REAL,
            route_points_json TEXT,
            elevation_profile_json TEXT,
            raw_json TEXT,
            synced_at TEXT NOT NULL,
            PRIMARY KEY (source, course_id)
        );
        """
    )


def upsert_planned_workouts(
    conn: sqlite3.Connection,
    workouts: Iterable[PlannedWorkout],
    *,
    synced_at: str,
) -> int:
    """Upsert normalized scheduled workouts into ``garmin_planned_workout``."""

    rows = [
        (
            _planned_workout_uid(workout),
            workout.source,
            workout.date,
            workout.sport,
            workout.title,
            workout.workout_type,
            workout.duration_sec,
            workout.distance_m,
            workout.planned_load,
            workout.workout_id,
            workout.scheduled_workout_id,
            workout.plan_id,
            workout.plan_name,
            workout.calendar_item_id,
            workout.intensity_target,
            _json_dump(workout.raw),
            synced_at,
        )
        for workout in workouts
    ]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO garmin_planned_workout (
            planned_workout_uid, source, workout_date, sport, title, workout_type,
            duration_sec, distance_m, planned_load, workout_id, scheduled_workout_id,
            plan_id, plan_name, calendar_item_id, intensity_target, raw_json, synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(planned_workout_uid) DO UPDATE SET
            source = excluded.source,
            workout_date = excluded.workout_date,
            sport = excluded.sport,
            title = excluded.title,
            workout_type = excluded.workout_type,
            duration_sec = excluded.duration_sec,
            distance_m = excluded.distance_m,
            planned_load = excluded.planned_load,
            workout_id = excluded.workout_id,
            scheduled_workout_id = excluded.scheduled_workout_id,
            plan_id = excluded.plan_id,
            plan_name = excluded.plan_name,
            calendar_item_id = excluded.calendar_item_id,
            intensity_target = excluded.intensity_target,
            raw_json = excluded.raw_json,
            synced_at = excluded.synced_at
        """,
        rows,
    )
    return len(rows)


def delete_calendar_window(
    conn: sqlite3.Connection,
    *,
    start_date: date,
    end_date: date,
    source: str = "garmin_connect",
    delete_planned: bool = True,
    delete_events: bool = True,
) -> None:
    """Delete previously synced calendar rows for the inclusive date window."""

    if delete_planned:
        conn.execute(
            "DELETE FROM garmin_planned_workout "
            "WHERE source = ? AND workout_date >= ? AND workout_date <= ?",
            (source, start_date.isoformat(), end_date.isoformat()),
        )
    if delete_events:
        conn.execute(
            "DELETE FROM garmin_calendar_event "
            "WHERE source = ? AND event_date >= ? AND event_date <= ?",
            (source, start_date.isoformat(), end_date.isoformat()),
        )


def upsert_calendar_events(
    conn: sqlite3.Connection,
    events: Iterable[CalendarEvent],
    *,
    synced_at: str,
) -> int:
    """Upsert normalized Garmin calendar events into ``garmin_calendar_event``."""

    rows = [
        (
            _calendar_event_uid(event),
            event.source,
            event.date,
            event.title,
            event.event_type,
            event.sport,
            event.distance_m,
            event.elevation_gain_m,
            event.course_id,
            event.course_name,
            event.course_url,
            event.event_id,
            event.calendar_item_id,
            _json_dump(event.raw),
            synced_at,
        )
        for event in events
    ]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO garmin_calendar_event (
            event_uid, source, event_date, title, event_type, sport, distance_m,
            elevation_gain_m, course_id, course_name, course_url, event_id,
            calendar_item_id, raw_json, synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(event_uid) DO UPDATE SET
            source = excluded.source,
            event_date = excluded.event_date,
            title = excluded.title,
            event_type = excluded.event_type,
            sport = excluded.sport,
            distance_m = excluded.distance_m,
            elevation_gain_m = excluded.elevation_gain_m,
            course_id = excluded.course_id,
            course_name = excluded.course_name,
            course_url = excluded.course_url,
            event_id = excluded.event_id,
            calendar_item_id = excluded.calendar_item_id,
            raw_json = excluded.raw_json,
            synced_at = excluded.synced_at
        """,
        rows,
    )
    return len(rows)


def upsert_course_details(
    conn: sqlite3.Connection,
    courses: Iterable[CourseDetail],
    *,
    synced_at: str,
) -> int:
    """Upsert normalized Garmin course details into ``garmin_course_detail``."""

    rows = [
        (
            course.source,
            course.course_id,
            course.course_name,
            course.distance_m,
            course.elevation_gain_m,
            course.elevation_loss_m,
            course.route_points_json,
            course.elevation_profile_json,
            _json_dump(course.raw),
            synced_at,
        )
        for course in courses
    ]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO garmin_course_detail (
            source, course_id, course_name, distance_m, elevation_gain_m,
            elevation_loss_m, route_points_json, elevation_profile_json,
            raw_json, synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, course_id) DO UPDATE SET
            course_name = excluded.course_name,
            distance_m = excluded.distance_m,
            elevation_gain_m = excluded.elevation_gain_m,
            elevation_loss_m = excluded.elevation_loss_m,
            route_points_json = excluded.route_points_json,
            elevation_profile_json = excluded.elevation_profile_json,
            raw_json = excluded.raw_json,
            synced_at = excluded.synced_at
        """,
        rows,
    )
    return len(rows)


def load_planned_workouts_from_db(
    *,
    config: Config | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict[str, Any]]:
    """Read normalized planned workouts from the local warehouse."""

    return _load_calendar_rows(
        "garmin_planned_workout",
        "workout_date",
        config=config,
        start_date=start_date,
        end_date=end_date,
    )


def load_calendar_events_from_db(
    *,
    config: Config | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[dict[str, Any]]:
    """Read normalized Garmin Connect calendar events from the local warehouse."""

    return _load_calendar_rows(
        "garmin_calendar_event",
        "event_date",
        config=config,
        start_date=start_date,
        end_date=end_date,
    )


def load_course_details_from_db(
    *,
    config: Config | None = None,
    course_ids: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Read normalized Garmin course details keyed by ``course_id``."""

    cfg = config or load_config()
    if not cfg.db_path.is_file():
        return {}
    ids = sorted({str(course_id) for course_id in course_ids or [] if str(course_id).strip()})
    try:
        with db_mod.read_only_connection(cfg) as conn:
            if not _table_exists(conn, "garmin_course_detail"):
                return {}
            sql = 'SELECT * FROM "garmin_course_detail"'
            params: list[Any] = []
            if ids:
                placeholders = ", ".join("?" for _ in ids)
                sql += f' WHERE "course_id" IN ({placeholders})'
                params.extend(ids)
            sql += ' ORDER BY "course_id" ASC'
            return {str(row["course_id"]): dict(row) for row in conn.execute(sql, params)}
    except sqlite3.DatabaseError:
        return {}


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="garmin_analytics.training_plan_sync")
    parser.add_argument("--start-date", default=None, help="Inclusive YYYY-MM-DD start date.")
    parser.add_argument("--end-date", default=None, help="Inclusive YYYY-MM-DD end date.")
    parser.add_argument(
        "--surface-backfill",
        action="store_true",
        help="Backfill OSM surface estimates for existing course details instead of syncing Garmin.",
    )
    parser.add_argument(
        "--course-id", action="append", default=[], help="Course ID for surface backfill."
    )
    parser.add_argument(
        "--no-write", action="store_true", help="Fetch and print without writing cache."
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    start = date.fromisoformat(args.start_date) if args.start_date else None
    end = date.fromisoformat(args.end_date) if args.end_date else None
    if args.surface_backfill:
        from .course_surface import backfill_course_surfaces

        result = backfill_course_surfaces(
            start_date=start,
            end_date=end,
            course_ids=args.course_id,
            dry_run=args.no_write,
        )
        print(json.dumps(result, default=str))
        return 1 if result.get("status") == "error" else 0
    result = sync_training_plan_calendar(
        start_date=start, end_date=end, write_cache=not args.no_write, write_db=not args.no_write
    )
    print(json.dumps(result, default=str))
    return 1 if result.get("status") == "error" else 0


def _result(
    *,
    status: str,
    planned_workouts: list[dict[str, Any]],
    calendar_events: list[dict[str, Any]],
    training_plans: list[dict[str, Any]],
    errors: list[str],
    warnings: list[str],
    cache_path: str,
    start_date: date | None = None,
    end_date: date | None = None,
    synced_at: str | None = None,
    db_write_status: str = "skipped",
    course_detail_count: int = 0,
) -> dict[str, Any]:
    return {
        "status": status,
        "source": "garmin_connect",
        "synced_at": synced_at or datetime.now(tz=UTC).isoformat(),
        "start_date": start_date.isoformat() if start_date else None,
        "end_date": end_date.isoformat() if end_date else None,
        "planned_workouts": planned_workouts,
        "calendar_events": calendar_events,
        "training_plans": training_plans,
        "workout_count": len(planned_workouts),
        "event_count": len(calendar_events),
        "course_detail_count": course_detail_count,
        "db_write_status": db_write_status,
        "cache_path": cache_path,
        "errors": errors,
        "warnings": warnings,
    }


def _build_optional_client(cfg: Config) -> tuple[GarminPlanCalendarClient | None, str | None]:
    try:
        from garminconnect import Garmin  # type: ignore[import-not-found]
    except ImportError as exc:
        return None, f"garminconnect is not installed: {exc}"

    try:
        account = selected_account(cfg.db_path, cfg.user.user_id)
        store = tokenstore_path(account)
        if account is None or not (store / "garmin_tokens.json").is_file():
            return None, "Garmin login missing for the selected account"
        client = Garmin()
        client.login(str(store))
        return client, None
    except Exception as exc:
        _check_rate_limit(exc)
        return None, f"Garmin Connect client could not be initialized: {type(exc).__name__}: {exc}"


def _write_cache(payload: dict[str, Any], cfg: Config) -> None:
    path = cfg.training_plan_calendar_cache_path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")
    tmp.replace(path)


def _extract_scheduled_workout_items(payload: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[int] = set()

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
            return
        if not isinstance(value, dict):
            return
        ident = id(value)
        if ident in seen:
            return
        seen.add(ident)
        if _looks_like_scheduled_workout(value):
            found.append(value)
        for child in value.values():
            walk(child)

    walk(payload)
    return found


def _extract_calendar_event_items(
    payload: Any,
    *,
    fallback_date: date | None = None,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[int] = set()

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
            return
        if not isinstance(value, dict):
            return
        ident = id(value)
        if ident in seen:
            return
        seen.add(ident)
        if _looks_like_calendar_event(value):
            item = dict(value)
            if fallback_date is not None:
                item.setdefault("calendarDate", fallback_date.isoformat())
            found.append(item)
            return
        for child in value.values():
            walk(child)

    walk(payload)
    return found


def _enrich_workout_details(
    raw_items: list[dict[str, Any]],
    *,
    client: GarminPlanCalendarClient,
    warnings: list[str],
) -> None:
    get_workout_by_id = getattr(client, "get_workout_by_id", None)
    if not callable(get_workout_by_id):
        return
    cache: dict[str, dict[str, Any] | None] = {}
    for item in raw_items:
        workout = _nested_dict(item, "workout")
        if workout is not None and (
            _pick(workout, _DURATION_KEYS) is not None or _pick(workout, _DISTANCE_KEYS) is not None
        ):
            continue
        workout_id = _to_str(_pick(item, ("workoutId", "workout_id")))
        if workout_id is None and workout is not None:
            workout_id = _to_str(_pick(workout, ("workoutId", "workout_id")))
        if workout_id is None:
            continue
        if workout_id not in cache:
            try:
                payload = get_workout_by_id(workout_id)
                cache[workout_id] = payload if isinstance(payload, dict) else None
            except Exception as exc:
                _check_rate_limit(exc)
                warnings.append(f"workout {workout_id}: {type(exc).__name__}: {exc}")
                cache[workout_id] = None
        details = cache[workout_id]
        if details:
            item["workout"] = details


def _enrich_course_details(
    raw_events: list[dict[str, Any]],
    *,
    client: GarminPlanCalendarClient,
    config: Config,
    warnings: list[str],
) -> list[CourseDetail]:
    connectapi = getattr(client, "connectapi", None)
    if not callable(connectapi):
        return []
    cache: dict[str, dict[str, Any] | None] = {}
    for event in raw_events:
        course = _nested_dict(event, "course") or {}
        course_id = _to_str(_pick(event, _COURSE_ID_KEYS) or _pick(course, _COURSE_ID_KEYS))
        if course_id is None:
            continue
        if course_id not in cache:
            try:
                payload = connectapi(f"/course-service/course/{course_id}")
                cache[course_id] = payload if isinstance(payload, dict) else None
            except Exception as exc:
                _check_rate_limit(exc)
                warnings.append(f"course {course_id}: {type(exc).__name__}: {exc}")
                cache[course_id] = None
        details = cache[course_id]
        if not details:
            continue
        _enrich_course_surface(course_id, details, config=config, warnings=warnings)
        course_summary = _nested_dict(event, "course")
        if course_summary is None:
            course_summary = {}
            event["course"] = course_summary
        detail_summary = _course_detail_summary(details)
        for source_key, target_key in (
            ("courseId", "courseId"),
            ("courseName", "courseName"),
            ("distanceMeter", "distanceMeter"),
            ("elevationGainMeter", "elevationGainMeter"),
            ("elevationLossMeter", "elevationLossMeter"),
        ):
            value = detail_summary.get(source_key)
            if value is not None:
                course_summary[target_key] = value
    return [
        detail
        for course_id, payload in sorted(cache.items())
        if payload is not None
        and (detail := normalize_course_detail(course_id, payload)) is not None
    ]


def _enrich_course_surface(
    course_id: str,
    details: dict[str, Any],
    *,
    config: Config,
    warnings: list[str],
) -> None:
    if not config.training_plans.course_surface_osm_enabled:
        return
    if course_payload_has_surface_info(details):
        return
    try:
        estimate = estimate_course_surface_from_osm(
            details,
            endpoint=config.training_plans.course_surface_osm_endpoint,
            radius_m=config.training_plans.course_surface_osm_radius_m,
            timeout_sec=config.training_plans.course_surface_osm_timeout_sec,
        )
    except Exception as exc:
        warnings.append(
            f"course {course_id}: OSM surface estimate failed: {type(exc).__name__}: {exc}"
        )
        return
    if estimate is None:
        warnings.append(f"course {course_id}: OSM surface estimate unavailable")
        return
    merged = merge_surface_estimate(details, estimate)
    details.clear()
    details.update(merged)


def normalize_course_detail(course_id: str, raw: dict[str, Any]) -> CourseDetail | None:
    """Normalize one Garmin Connect course detail payload."""

    summary = _course_detail_summary(raw)
    normalized_id = _to_str(_pick(summary, _COURSE_ID_KEYS)) or _to_str(course_id)
    if normalized_id is None:
        return None
    route_points = _extract_route_points(raw)
    elevation_profile = _extract_elevation_profile(raw)
    return CourseDetail(
        course_id=normalized_id,
        course_name=_to_str(_pick(summary, _COURSE_NAME_KEYS)),
        distance_m=_coerce_float(_pick(summary, _DISTANCE_KEYS)),
        elevation_gain_m=_coerce_float(_pick(summary, _ELEVATION_KEYS)),
        elevation_loss_m=_coerce_float(_pick(summary, _ELEVATION_LOSS_KEYS)),
        route_points_json=_json_dump(route_points) if route_points else None,
        elevation_profile_json=_json_dump(elevation_profile) if elevation_profile else None,
        raw=raw,
    )


def _course_detail_summary(raw: dict[str, Any]) -> dict[str, Any]:
    for key in ("course", "courseDTO", "courseSummary", "summary"):
        nested = _nested_dict(raw, key)
        if nested is not None:
            return nested
    return raw


def _looks_like_scheduled_workout(value: dict[str, Any]) -> bool:
    if _has_explicit_activity_marker(value) or _looks_like_calendar_event(value):
        return False
    has_date = _pick(value, _DATE_KEYS) is not None
    has_workout_marker = any(
        _pick(value, keys) is not None
        for keys in (_TITLE_KEYS, _WORKOUT_ID_KEYS, _SCHEDULED_ID_KEYS, _DURATION_KEYS)
    ) or isinstance(value.get("workout"), dict)
    return has_date and has_workout_marker


def _looks_like_calendar_event(value: dict[str, Any]) -> bool:
    if _has_explicit_workout_marker(value) or _has_explicit_activity_marker(value):
        return False
    has_marker = any(
        _pick(value, keys) is not None
        for keys in (
            _EVENT_TITLE_KEYS,
            _EVENT_TYPE_KEYS,
            _EVENT_ID_KEYS,
            _CALENDAR_EVENT_ID_KEYS,
            _DISTANCE_KEYS,
            _ELEVATION_KEYS,
            _COURSE_ID_KEYS,
            _COURSE_URL_KEYS,
        )
    ) or isinstance(value.get("course"), dict)
    if not has_marker:
        return False
    if _pick(value, _SCHEDULED_ID_KEYS) is not None or isinstance(value.get("workout"), dict):
        return False
    text = " ".join(
        str(v).lower()
        for v in (
            _pick(value, _EVENT_TITLE_KEYS),
            _pick(value, _EVENT_TYPE_KEYS),
            _pick(value, _COURSE_NAME_KEYS),
        )
        if v is not None
    )
    eventish = any(token in text for token in ("event", "race", "tour", "course", "ride"))
    demandish = (
        _pick(value, _DISTANCE_KEYS) is not None or _pick(value, _ELEVATION_KEYS) is not None
    )
    routeish = (
        demandish
        or _completion_target_distance_m(value) is not None
        or _pick(value, _COURSE_ID_KEYS) is not None
        or _pick(value, _COURSE_URL_KEYS) is not None
    )
    return routeish and (eventish or _to_str(_pick(value, _EVENT_TYPE_KEYS)) is not None)


def _has_explicit_workout_marker(value: dict[str, Any]) -> bool:
    item_type = (_to_str(value.get("itemType")) or "").lower()
    return (
        item_type == "workout"
        or _pick(value, ("workoutId", "workout_id")) is not None
        or isinstance(value.get("workout"), dict)
    )


def _has_explicit_activity_marker(value: dict[str, Any]) -> bool:
    item_type = (_to_str(value.get("itemType")) or "").lower()
    event_type = (_to_str(_pick(value, _EVENT_TYPE_KEYS)) or "").lower()
    return item_type == "activity" or event_type == "activity"


def _as_dict_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("trainingPlans", "plans", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return [payload]
    return []


def _dedupe_planned_workouts(workouts: Iterable[PlannedWorkout]) -> list[PlannedWorkout]:
    out: list[PlannedWorkout] = []
    seen: set[tuple[str | None, str | None, str, str | None]] = set()
    for workout in workouts:
        key = (
            workout.scheduled_workout_id,
            workout.workout_id,
            workout.date,
            workout.title,
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(workout)
    return sorted(out, key=lambda w: (w.date, w.title or ""))


def _dedupe_calendar_events(events: Iterable[CalendarEvent]) -> list[CalendarEvent]:
    out: list[CalendarEvent] = []
    seen: set[tuple[str | None, str | None, str, str | None, str | None]] = set()
    for event in events:
        key = (
            event.event_id,
            event.calendar_item_id,
            event.date,
            event.title,
            event.course_id,
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(event)
    return sorted(out, key=lambda e: (e.date, e.title or ""))


def _iter_year_months(start: date, end: date):
    cur = start.replace(day=1)
    final = end.replace(day=1)
    while cur <= final:
        yield cur.year, cur.month
        cur = _shift_month(cur, 1)


def _shift_month(day: date, months: int) -> date:
    month_index = day.year * 12 + (day.month - 1) + months
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    max_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, max_day))


def _end_of_month(day: date) -> date:
    next_month = _shift_month(day.replace(day=1), 1)
    return next_month - timedelta(days=1)


def _pick(mapping: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _nested_dict(mapping: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = mapping.get(key)
    return value if isinstance(value, dict) else None


def _coerce_date(value: Any, config: Config | None = None) -> date | None:
    if isinstance(value, datetime):
        return to_local_day(value, config) if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        timestamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return to_local_day(timestamp, config) if timestamp.tzinfo else timestamp.date()
    except ValueError:
        return None


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _duration_seconds(item: dict[str, Any]) -> float | None:
    seconds = _coerce_float(_pick(item, _DURATION_KEYS))
    if seconds is not None:
        return seconds
    ms = _coerce_float(
        _pick(item, ("duration_ms", "durationMillis", "durationInMillis", "durationMilliseconds"))
    )
    return ms / 1000 if ms is not None else None


def _to_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _extract_route_points(payload: dict[str, Any]) -> list[dict[str, float]]:
    candidates: list[list[dict[str, float]]] = []
    for values in _iter_nested_lists(payload, _ROUTE_CONTAINER_KEYS):
        points = [_normalize_route_point(item) for item in values]
        clean = [point for point in points if point is not None]
        if len(clean) >= 2:
            candidates.append(clean)
    if not candidates:
        return []
    return max(candidates, key=len)


def _extract_elevation_profile(payload: dict[str, Any]) -> list[dict[str, float | None]]:
    candidates: list[list[dict[str, float | None]]] = []
    for rank, values in _iter_nested_lists_ranked(payload, _ELEVATION_PROFILE_CONTAINER_KEYS):
        points = [_normalize_elevation_point(item, allow_sequence=rank == 0) for item in values]
        clean = [point for point in points if point is not None]
        if len(clean) >= 2:
            candidates.append(clean)
    if candidates:
        return max(candidates, key=len)

    derived: list[dict[str, float | None]] = []
    for point in _extract_route_points(payload):
        elevation = point.get("elevation_m")
        if elevation is None:
            continue
        derived.append(
            {
                "distance_m": point.get("distance_m"),
                "elevation_m": elevation,
            }
        )
    return derived if len(derived) >= 2 else []


def _iter_nested_lists(payload: Any, preferred_keys: Iterable[str]) -> list[list[Any]]:
    return [values for _, values in _iter_nested_lists_ranked(payload, preferred_keys)]


def _iter_nested_lists_ranked(
    payload: Any, preferred_keys: Iterable[str]
) -> list[tuple[int, list[Any]]]:
    preferred = set(preferred_keys)
    lists: list[tuple[int, list[Any]]] = []
    seen: set[int] = set()

    def walk(value: Any, key: str | None = None) -> None:
        if isinstance(value, list):
            ident = id(value)
            if ident in seen:
                return
            seen.add(ident)
            lists.append((0 if key in preferred else 1, value))
            for item in value:
                walk(item)
            return
        if isinstance(value, dict):
            for child_key, child in value.items():
                walk(child, str(child_key))

    walk(payload)
    return sorted(lists, key=lambda item: item[0])


def _normalize_route_point(item: Any) -> dict[str, float] | None:  # noqa: PLR0911, PLR0912
    lat: float | None = None
    lon: float | None = None
    elevation: float | None = None
    distance_m: float | None = None
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        try:
            v0 = float(item[0])
            v1 = float(item[1])
        except (TypeError, ValueError):
            return None
        if -180.0 <= v0 <= 180.0 and -90.0 <= v1 <= 90.0:
            lon, lat = v0, v1
        elif -90.0 <= v0 <= 90.0 and -180.0 <= v1 <= 180.0:
            lat, lon = v0, v1
        else:
            return None
        if len(item) >= 3:
            elevation = _coerce_float(item[2])
    elif isinstance(item, dict):
        lat = _coerce_float(
            _pick(item, ("lat", "latitude", "latitudeInDegree", "latitudeInDegrees", "y"))
        )
        lon = _coerce_float(
            _pick(
                item,
                (
                    "lon",
                    "lng",
                    "long",
                    "longitude",
                    "longitudeInDegree",
                    "longitudeInDegrees",
                    "x",
                ),
            )
        )
        elevation = _coerce_float(
            _pick(
                item, ("elevation_m", "elevation", "elevationMeter", "altitude", "altitudeMeters")
            )
        )
        distance_m = _coerce_float(
            _pick(item, ("distance_m", "distance", "distanceMeter", "distanceMeters"))
        )
    else:
        return None
    if lat is None or lon is None:
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    out = {"lat": lat, "lon": lon}
    if elevation is not None and math.isfinite(elevation):
        out["elevation_m"] = elevation
    if distance_m is not None and math.isfinite(distance_m):
        out["distance_m"] = distance_m
    return out


def _normalize_elevation_point(
    item: Any,
    *,
    allow_sequence: bool,
) -> dict[str, float | None] | None:
    distance_m: float | None = None
    elevation_m: float | None = None
    if allow_sequence and isinstance(item, (list, tuple)) and len(item) >= 2:
        distance_m = _coerce_float(item[0])
        elevation_m = _coerce_float(item[1])
    elif isinstance(item, dict):
        distance_m = _coerce_float(
            _pick(item, ("distance_m", "distance", "distanceMeter", "distanceMeters", "x"))
        )
        elevation_m = _coerce_float(
            _pick(
                item,
                ("elevation_m", "elevation", "elevationMeter", "altitude", "altitudeMeters", "y"),
            )
        )
    if elevation_m is None or not math.isfinite(elevation_m):
        return None
    if distance_m is not None and not math.isfinite(distance_m):
        distance_m = None
    return {"distance_m": distance_m, "elevation_m": elevation_m}


def _json_dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, default=str)


def _stable_uid(prefix: str, parts: Iterable[Any]) -> str:
    text = "|".join("" if part is None else str(part) for part in parts)
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
    return f"{prefix}:{digest}"


def _planned_workout_uid(workout: PlannedWorkout) -> str:
    return _stable_uid(
        "workout",
        (
            workout.source,
            workout.scheduled_workout_id,
            workout.workout_id,
            workout.calendar_item_id,
            workout.date,
            workout.title,
        ),
    )


def _calendar_event_uid(event: CalendarEvent) -> str:
    if event.event_id is not None or event.calendar_item_id is not None:
        return _stable_uid(
            "event",
            (
                event.source,
                event.event_id,
                event.calendar_item_id,
                event.date,
            ),
        )
    return _stable_uid(
        "event",
        (
            event.source,
            event.course_id,
            event.date,
            event.title,
            event.distance_m,
            event.elevation_gain_m,
        ),
    )


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _load_calendar_rows(
    table: str,
    date_col: str,
    *,
    config: Config | None,
    start_date: date | None,
    end_date: date | None,
) -> list[dict[str, Any]]:
    cfg = config or load_config()
    if not cfg.db_path.is_file():
        return []
    try:
        with db_mod.read_only_connection(cfg) as conn:
            if not _table_exists(conn, table):
                return []
            sql = f'SELECT * FROM "{table}" WHERE 1=1'
            params: list[Any] = []
            if start_date is not None:
                sql += f' AND "{date_col}" >= ?'
                params.append(start_date.isoformat())
            if end_date is not None:
                sql += f' AND "{date_col}" <= ?'
                params.append(end_date.isoformat())
            sql += f' ORDER BY "{date_col}" ASC'
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
    except sqlite3.DatabaseError:
        return []


def _completion_target_distance_m(mapping: dict[str, Any]) -> float | None:
    target = _nested_dict(mapping, "completionTarget")
    if target is None:
        return None
    if str(target.get("unitType") or "").lower() != "distance":
        return None
    value = _coerce_float(target.get("value"))
    if value is None:
        return None
    unit = str(target.get("unit") or "").lower()
    multipliers = {
        "mile": 1609.344,
        "miles": 1609.344,
        "mi": 1609.344,
        "kilometer": 1000.0,
        "kilometers": 1000.0,
        "km": 1000.0,
        "meter": 1.0,
        "meters": 1.0,
        "m": 1.0,
    }
    multiplier = multipliers.get(unit)
    return None if multiplier is None else value * multiplier


def _infer_sport_from_text(*mappings: dict[str, Any]) -> str | None:
    activity_type_ids = {_to_str(m.get("activityTypeId")) for m in mappings}
    if activity_type_ids & {"2", "10", "143"}:
        return "cycling"
    if activity_type_ids & {"1", "6"}:
        return "running"
    text = " ".join(
        str(m.get(key) or "").lower()
        for m in mappings
        for key in ("title", "eventName", "eventType", "courseName", "raw_json")
    )
    if any(token in text for token in ("bike", "bik", "cycl", "ride", "tour", "gravel")):
        return "cycling"
    if "run" in text:
        return "running"
    return None


def _coerce_sport(mapping: dict[str, Any]) -> str | None:
    direct = _to_str(_pick(mapping, ("sport", "sportTypeKey", "activityTypeKey")))
    if direct:
        return direct.lower()
    for key in ("sportType", "activityType"):
        nested = _nested_dict(mapping, key)
        if nested:
            sport = _to_str(_pick(nested, ("sportTypeKey", "typeKey", "activityTypeKey", "key")))
            if sport:
                return sport.lower()
    return None


def _plan_name_for(plan_id: str | None, training_plans: list[dict[str, Any]]) -> str | None:
    if plan_id is None:
        return None
    for plan in training_plans:
        candidate = _to_str(_pick(plan, _PLAN_ID_KEYS))
        if candidate == plan_id:
            return _to_str(_pick(plan, ("planName", "name", "title")))
    return None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
