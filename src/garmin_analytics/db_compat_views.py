"""Adapter SQL views that normalize column names across schema flavours.

The warehouse can be either:

* the real ``garmin-health-data`` schema (``activity_id``,
  ``activity_type_key``, ``start_latitude``, ``activity_training_load``,
  intraday tables with a ``timestamp`` column, ``activity_ts_metric``
  in long/EAV format), or
* the synthetic test fixture (``id``, ``sport``, ``start_lat``,
  ``training_load``, intraday tables with ``ts``, ``activity_ts_metric``
  in wide format).

To keep the analytics, dashboard, and MCP layers from having to branch
on which flavour is in play, this module installs read-only
``CREATE VIEW IF NOT EXISTS v_*`` shims that present a single canonical
shape. Queries throughout the codebase should select ``FROM v_activity``
/ ``FROM v_intraday_<metric>`` / ``FROM v_activity_ts_metric`` rather
than the raw tables.

``apply_compat_views(conn)`` is idempotent and called once per
warehouse from :func:`garmin_analytics.db.ensure_warehouse_initialized`.

Canonical columns
-----------------

``v_activity``
    activity_id, sport, sub_sport, start_ts, end_ts,
    duration, moving_time, distance, elevation_gain,
    avg_hr, max_hr, avg_power, training_load,
    start_lat, start_lon, user_id, activity_name,
    activity_type_id, calories

``v_intraday_heart_rate`` / ``_stress`` / ``_body_battery`` /
``_respiration``
    user_id, ts, value
    (``v_intraday_body_battery`` also exposes ``level`` as an alias
    for ``value`` because some code paths use that name.)

``v_activity_ts_metric``
    activity_id, ts, heart_rate, power, cadence, speed, altitude,
    position_lat, position_long, distance, temperature
    (real EAV is pivoted via MAX(CASE WHEN name=...)).

``v_personal_record``
    record_id, user_id, sport, category, value, unit, activity_id,
    achieved_ts, type_id, latest
    (real schema infers ``sport`` via JOIN ``v_activity`` and ``label``
    prefix; ``unit`` via per-type-id lookup with label-keyword
    fallback. Only ``latest=1`` rows are surfaced.)
"""

from __future__ import annotations

import contextlib
import sqlite3

__all__ = ["apply_compat_views", "drop_compat_views", "ensure_compat_views"]


# Canonical view names; also serves as the drop-list for refresh after schema
# migrations.
_VIEW_NAMES = (
    "v_activity",
    "v_intraday_heart_rate",
    "v_intraday_stress",
    "v_intraday_body_battery",
    "v_intraday_respiration",
    "v_activity_ts_metric",
    "v_personal_record",
)


def ensure_compat_views(conn: sqlite3.Connection) -> None:
    """Best-effort lazy install of compat views.

    Use this from any entry-point reader that may receive a raw
    :class:`sqlite3.Connection` (e.g., tests opening ``:memory:``)
    that hasn't been through :func:`db.ensure_warehouse_initialized`.

    Silently no-ops on a read-only connection or if anything goes wrong;
    the caller's own ``has_table`` check will then surface the missing
    view as a meaningful error.
    """
    with contextlib.suppress(sqlite3.DatabaseError):
        if not conn.execute("PRAGMA query_only").fetchone()[0]:
            apply_compat_views(conn)


def _install_view(conn: sqlite3.Connection, name: str, sql: str) -> None:
    current = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='view' AND name=?", (name,)
    ).fetchone()
    # SQLite omits IF NOT EXISTS when recording the definition.
    if current and current[0] == sql.replace(" IF NOT EXISTS", "", 1):
        return
    conn.execute(f"DROP VIEW IF EXISTS {name}")
    conn.execute(sql)


def apply_compat_views(conn: sqlite3.Connection) -> list[str]:
    """Install the ``v_*`` compat views; return the list of view names created."""

    created: list[str] = []
    existing = _existing_objects(conn)

    if "activity" in existing:
        sql = _build_v_activity(conn, existing)
        if sql is not None:
            _install_view(conn, "v_activity", sql)
            created.append("v_activity")

    for metric, table in (
        ("heart_rate", "heart_rate"),
        ("stress", "stress"),
        ("body_battery", "body_battery"),
        ("respiration", "respiration"),
    ):
        if table in existing:
            sql = _build_v_intraday(conn, table, metric)
            if sql is not None:
                _install_view(conn, f"v_intraday_{metric}", sql)
                created.append(f"v_intraday_{metric}")

    if "activity_ts_metric" in existing:
        sql = _build_v_activity_ts_metric(conn)
        if sql is not None:
            _install_view(conn, "v_activity_ts_metric", sql)
            created.append("v_activity_ts_metric")

    if "personal_record" in existing:
        # Re-snapshot after the v_activity view (if any) has been created
        # above, so the personal-record builder can JOIN against it.
        sql = _build_v_personal_record(conn, _existing_objects(conn))
        if sql is not None:
            _install_view(conn, "v_personal_record", sql)
            created.append("v_personal_record")

    conn.commit()
    return created


def drop_compat_views(conn: sqlite3.Connection) -> None:
    """Drop every compat view (used in tests / before re-applying)."""
    for name in _VIEW_NAMES:
        conn.execute(f"DROP VIEW IF EXISTS {name}")
    conn.commit()


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _existing_objects(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
    }


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _build_v_activity(conn: sqlite3.Connection, existing: set[str]) -> str | None:
    """Compose a SELECT for ``v_activity`` that adapts to the live schema.

    Always exposes the canonical columns; values default to ``NULL`` when the
    underlying schema doesn't carry them.
    """
    cols = _cols(conn, "activity")
    if not cols:
        return None

    has_cycling = "cycling_agg_metrics" in existing
    has_running = "running_agg_metrics" in existing
    has_supplemental = "supplemental_activity_metric" in existing
    path_lat: str | None = None
    path_lon: str | None = None
    if "activity_path" in existing:
        path_cols = _cols(conn, "activity_path")
        path_lat = next((c for c in ("start_lat", "start_latitude") if c in path_cols), None)
        path_lon = next((c for c in ("start_lon", "start_longitude") if c in path_cols), None)
    has_path_join = path_lat is not None or path_lon is not None

    select_parts: list[str] = []

    # PK
    if "activity_id" in cols:
        select_parts += ["a.activity_id AS activity_id"]
        activity_id_col = "activity_id"
    elif "id" in cols:
        select_parts += ["a.id AS activity_id"]
        activity_id_col = "id"
    else:
        return None  # cannot key off this table

    # Sport / activity-type label.
    if "activity_type_key" in cols:
        select_parts += ["a.activity_type_key AS sport"]
    elif "sport" in cols:
        select_parts += ["a.sport AS sport"]
    else:
        select_parts += ["NULL AS sport"]

    # Sub-sport (only exists in the test fixture).
    if "sub_sport" in cols:
        select_parts += ["a.sub_sport AS sub_sport"]
    else:
        select_parts += ["NULL AS sub_sport"]

    # Timestamps.
    select_parts += [
        "a.start_ts AS start_ts" if "start_ts" in cols else "NULL AS start_ts",
        "a.end_ts AS end_ts" if "end_ts" in cols else "NULL AS end_ts",
    ]

    # Duration / moving time.
    if "duration" in cols:
        select_parts += ["a.duration AS duration"]
    elif "duration_sec" in cols:
        select_parts += ["a.duration_sec AS duration"]
    else:
        select_parts += ["NULL AS duration"]

    if "moving_duration" in cols:
        select_parts += ["a.moving_duration AS moving_time"]
    elif "moving_time" in cols:
        select_parts += ["a.moving_time AS moving_time"]
    else:
        select_parts += ["NULL AS moving_time"]

    # Distance.
    if "distance" in cols:
        select_parts += ["a.distance AS distance"]
    elif "distance_m" in cols:
        select_parts += ["a.distance_m AS distance"]
    else:
        select_parts += ["NULL AS distance"]

    # Heart rate.
    if "average_hr" in cols:
        select_parts += ["a.average_hr AS avg_hr"]
    elif "avg_hr" in cols:
        select_parts += ["a.avg_hr AS avg_hr"]
    else:
        select_parts += ["NULL AS avg_hr"]

    if "max_hr" in cols:
        select_parts += ["a.max_hr AS max_hr"]
    else:
        select_parts += ["NULL AS max_hr"]

    # Power & elevation: real schema keeps these in *_agg_metrics; fixture
    # carries them inline.
    avg_power_parts: list[str] = []
    elev_parts: list[str] = []
    if has_cycling:
        avg_power_parts.append("c.avg_power")
        elev_parts.append("c.elevation_gain")
    if has_running:
        avg_power_parts.append("r.avg_power")
        elev_parts.append("r.elevation_gain")
    if "avg_power" in cols:
        avg_power_parts.append("a.avg_power")
    if "elevation_gain" in cols:
        elev_parts.append("a.elevation_gain")
    if "elevation_gain_m" in cols:
        elev_parts.append("a.elevation_gain_m")
    # Hikes, walks and trail runs have no *_agg_metrics gain; Garmin's value
    # arrives as a supplemental metric instead.
    if has_supplemental:
        elev_parts.append("s.value")

    def _coalesce_or_plain(parts: list[str], alias: str) -> str:
        if not parts:
            return f"NULL AS {alias}"
        if len(parts) == 1:
            return f"{parts[0]} AS {alias}"
        return f"COALESCE({', '.join(parts)}) AS {alias}"

    select_parts += [
        _coalesce_or_plain(avg_power_parts, "avg_power"),
        _coalesce_or_plain(elev_parts, "elevation_gain"),
    ]

    # Training load.
    if "activity_training_load" in cols:
        select_parts += ["a.activity_training_load AS training_load"]
    elif "training_load" in cols:
        select_parts += ["a.training_load AS training_load"]
    else:
        select_parts += ["NULL AS training_load"]

    # Start lat / lon. Real schema and fixture sometimes carry lat/lon on
    # ``activity_path`` instead of ``activity``; fall back to that table.
    lat_parts: list[str] = []
    if "start_latitude" in cols:
        lat_parts.append("a.start_latitude")
    if "start_lat" in cols:
        lat_parts.append("a.start_lat")
    if path_lat:
        lat_parts.append(f"p.{path_lat}")
    select_parts += [_coalesce_or_plain(lat_parts, "start_lat")]

    lon_parts: list[str] = []
    if "start_longitude" in cols:
        lon_parts.append("a.start_longitude")
    if "start_lon" in cols:
        lon_parts.append("a.start_lon")
    if path_lon:
        lon_parts.append(f"p.{path_lon}")
    select_parts += [_coalesce_or_plain(lon_parts, "start_lon")]

    # End lat/lon (real schema only).
    select_parts += [
        "a.end_latitude AS end_lat" if "end_latitude" in cols else "NULL AS end_lat",
        "a.end_longitude AS end_lon" if "end_longitude" in cols else "NULL AS end_lon",
    ]

    # Misc passthroughs (NULL-tolerant).
    for canon, candidates in [
        ("user_id", ("user_id",)),
        ("activity_name", ("activity_name",)),
        ("activity_type_id", ("activity_type_id",)),
        ("calories", ("calories",)),
        ("location_name", ("location_name",)),
        # Timezone metadata. Garmin Connect stores start_ts/end_ts as naive
        # UTC; these columns locate the activity in user-local time. Consumers
        # (LLMs especially) need them to render correct local timestamps.
        ("timezone_offset_hours", ("timezone_offset_hours",)),
        ("time_zone_id", ("time_zone_id",)),
        # HR time-in-zone seconds (Garmin Connect reports these on the row).
        # Without these the LLM has to drop into raw SQL for zone analysis.
        ("hr_time_in_zone_1", ("hr_time_in_zone_1",)),
        ("hr_time_in_zone_2", ("hr_time_in_zone_2",)),
        ("hr_time_in_zone_3", ("hr_time_in_zone_3",)),
        ("hr_time_in_zone_4", ("hr_time_in_zone_4",)),
        ("hr_time_in_zone_5", ("hr_time_in_zone_5",)),
        # Training-effect and intensity-minute summaries.
        ("aerobic_training_effect", ("aerobic_training_effect",)),
        ("anaerobic_training_effect", ("anaerobic_training_effect",)),
        ("moderate_intensity_minutes", ("moderate_intensity_minutes",)),
        ("vigorous_intensity_minutes", ("vigorous_intensity_minutes",)),
    ]:
        match = next((c for c in candidates if c in cols), None)
        select_parts += [f"a.{match} AS {canon}" if match else f"NULL AS {canon}"]

    joins = ""
    if has_cycling:
        joins += f" LEFT JOIN cycling_agg_metrics c ON c.activity_id = a.{activity_id_col}"
    if has_running:
        joins += f" LEFT JOIN running_agg_metrics r ON r.activity_id = a.{activity_id_col}"
    if has_supplemental:
        joins += (
            " LEFT JOIN supplemental_activity_metric s"
            f" ON s.activity_id = a.{activity_id_col} AND s.metric = 'elevation_gain'"
        )
    if has_path_join:
        joins += f" LEFT JOIN activity_path p ON p.activity_id = a.{activity_id_col}"

    return (
        f"CREATE VIEW IF NOT EXISTS v_activity AS\n"
        f"SELECT {', '.join(select_parts)}\n"
        f"FROM activity a{joins}"
    )


def _build_v_intraday(conn: sqlite3.Connection, table: str, metric: str) -> str | None:
    """Compose ``v_intraday_<metric>`` exposing (user_id, ts, value)."""
    cols = _cols(conn, table)
    if not cols:
        return None

    ts_col = "timestamp" if "timestamp" in cols else ("ts" if "ts" in cols else None)
    if ts_col is None:
        return None

    # Pick the value column heuristically. Real schema is always `value`.
    # Fixture tables historically used the metric name (`bpm`, `score`,
    # `value`, `rpm`).
    value_candidates = ("value", metric, "bpm", "score", "rpm", "level")
    value_col = next((c for c in value_candidates if c in cols), None)
    if value_col is None:
        # Fall back to first non-key/non-ts column.
        leftover = sorted(cols - {ts_col, "user_id", "create_ts"})
        if not leftover:
            return None
        value_col = leftover[0]

    user_col = "user_id" if "user_id" in cols else None
    user_select = f"{user_col} AS user_id" if user_col else "NULL AS user_id"

    extra = ""
    if metric == "body_battery":
        # body_battery callers may use `level` as a synonym for `value`.
        extra = f", {value_col} AS level"

    return (
        f"CREATE VIEW IF NOT EXISTS v_intraday_{metric} AS "
        f"SELECT {user_select}, {ts_col} AS ts, {value_col} AS value{extra} "
        f'FROM "{table}"'
    )


EAV_NAME_MAP: dict[str, tuple[str, ...]] = {
    # canonical wide column -> the EAV `name` values that map to it.
    "heart_rate": ("heart_rate", "heartRate"),
    "power": ("power",),
    "cadence": ("cadence",),
    "speed": ("enhanced_speed", "speed"),
    "altitude": ("enhanced_altitude", "altitude"),
    "position_lat": ("position_lat",),
    "position_long": ("position_long", "position_lng"),
    "distance": ("distance",),
    "temperature": ("temperature",),
}


def _build_v_activity_ts_metric(conn: sqlite3.Connection) -> str | None:
    """Compose ``v_activity_ts_metric``.

    The real garmin-health-data schema stores activity time-series in long /
    EAV form: ``(activity_id, timestamp, name, value, units)``. The test
    fixture uses a wide schema with one column per metric. Either way the
    view exposes ``(activity_id, ts, heart_rate, power, cadence, speed,
    altitude, position_lat, position_long, distance, temperature)`` so
    callers see a single shape.
    """
    cols = _cols(conn, "activity_ts_metric")
    if not cols:
        return None

    eav = {"name", "value"}.issubset(cols)
    ts_col = "timestamp" if "timestamp" in cols else ("ts" if "ts" in cols else None)
    if ts_col is None:
        return None

    if eav:
        pivot_parts: list[str] = ["activity_id", f"{ts_col} AS ts"]
        for canon, name_variants in EAV_NAME_MAP.items():
            when = " OR ".join(f"name = '{n}'" for n in name_variants)
            pivot_parts.append(f"MAX(CASE WHEN {when} THEN value END) AS {canon}")
        return (
            "CREATE VIEW IF NOT EXISTS v_activity_ts_metric AS "
            f"SELECT {', '.join(pivot_parts)} "
            f"FROM activity_ts_metric GROUP BY activity_id, {ts_col}"
        )

    # Wide schema (fixture). Alias each known column to its canonical name when
    # they differ; otherwise pass through.
    alias_map = {
        "heart_rate": ("heart_rate", "hr", "heartRate"),
        "power": ("power",),
        "cadence": ("cadence",),
        "speed": ("speed", "speed_mps", "enhanced_speed"),
        "altitude": ("altitude", "altitude_m", "enhanced_altitude"),
        "position_lat": ("position_lat", "lat"),
        "position_long": ("position_long", "lon", "lng"),
        "distance": ("distance", "distance_m"),
        "temperature": ("temperature", "temperature_c"),
    }
    select_parts = ["activity_id", f"{ts_col} AS ts"]
    for canon, candidates in alias_map.items():
        match = next((c for c in candidates if c in cols), None)
        select_parts.append(f"{match} AS {canon}" if match else f"NULL AS {canon}")

    return (
        "CREATE VIEW IF NOT EXISTS v_activity_ts_metric AS "
        f"SELECT {', '.join(select_parts)} FROM activity_ts_metric"
    )


# Known Garmin PR type IDs and their unit semantics. Sources: empirical
# inspection of garmin-health-data outputs + Garmin Connect type catalog.
_PR_TYPE_UNITS: dict[int, str] = {
    1: "sec",  # Run: 1 km (fastest time)
    2: "sec",  # Run: 1 mile (fastest time)
    3: "sec",  # Run: 5 km (fastest time)
    4: "sec",  # Run: 10 km (fastest time)
    5: "sec",  # Run: Longest duration
    7: "m",  # Run: Longest distance
    8: "m",  # Bike: Longest distance
    9: "m",  # Bike: Max total ascent
    11: "sec",  # Bike: 40 km (fastest time)
    12: "count",  # Steps: Most in a day
    13: "count",  # Steps: Most in a week
    14: "count",  # Steps: Most in a month
    15: "days",  # Steps: Longest goal streak
}


def _build_v_personal_record(conn: sqlite3.Connection, existing: set[str]) -> str | None:
    """Compose ``v_personal_record`` exposing the canonical PR shape.

    Real ``garmin-health-data`` schema:
        ``(user_id, activity_id, timestamp, type_id, label, value,
        latest, create_ts)``
    Fixture schema:
        ``(id, user_id, sport, category, value, unit, activity_id,
        achieved_ts)``
    """
    cols = _cols(conn, "personal_record")
    if not cols:
        return None

    # Fixture flavour: has ``sport``/``category``/``achieved_ts`` already.
    if "sport" in cols and "category" in cols and "achieved_ts" in cols:
        id_expr = "id" if "id" in cols else "rowid"
        return (
            "CREATE VIEW IF NOT EXISTS v_personal_record AS "
            f"SELECT {id_expr} AS record_id, "
            f"{'user_id' if 'user_id' in cols else 'NULL'} AS user_id, "
            "sport AS sport, "
            "category AS category, "
            "value AS value, "
            f"{'unit' if 'unit' in cols else 'NULL'} AS unit, "
            f"{'activity_id' if 'activity_id' in cols else 'NULL'} AS activity_id, "
            "achieved_ts AS achieved_ts, "
            "NULL AS type_id, "
            "1 AS latest "
            "FROM personal_record"
        )

    # Real flavour: derive sport from v_activity JOIN + label prefix,
    # synthesize a friendly category for NULL-label rows, infer unit
    # from type_id with label-keyword fallback.
    has_v_activity = "v_activity" in existing or "activity" in existing
    has_label = "label" in cols
    has_type_id = "type_id" in cols
    has_latest = "latest" in cols
    has_timestamp = "timestamp" in cols
    has_activity_id = "activity_id" in cols

    if has_v_activity and has_activity_id:
        sport_join = (
            " LEFT JOIN v_activity va ON va.activity_id = p.activity_id"
            if "v_activity" in existing
            else ""
        )
    else:
        sport_join = ""

    sport_parts: list[str] = []
    if sport_join:
        sport_parts.append("LOWER(va.sport)")
    if has_label:
        # Extract prefix before ":" -- "Run: 1 km" -> "run".
        sport_parts.append(
            "CASE WHEN INSTR(p.label, ':') > 1 "
            "THEN LOWER(SUBSTR(p.label, 1, INSTR(p.label, ':') - 1)) "
            "END"
        )
    sport_parts.append("'unknown'")
    sport_expr = f"COALESCE({', '.join(sport_parts)})"

    # Category: prefer label; synthesize for NULL.
    if has_label and has_type_id:
        category_expr = (
            "COALESCE(p.label, CASE p.type_id WHEN 5 THEN 'Run: Longest (time)' "
            "ELSE 'Type ' || p.type_id END)"
        )
    elif has_label:
        category_expr = "p.label"
    else:
        category_expr = "'PR'"

    # Unit: per-type-id lookup then label-keyword fallback.
    unit_parts: list[str] = ["CASE"]
    if has_type_id:
        for tid, unit in _PR_TYPE_UNITS.items():
            unit_parts.append(f"WHEN p.type_id = {tid} THEN '{unit}'")
    if has_label:
        unit_parts.extend(
            [
                "WHEN LOWER(p.label) LIKE '%streak%' THEN 'days'",
                "WHEN LOWER(p.label) LIKE '%km%' OR LOWER(p.label) LIKE '%mile%' THEN 'sec'",
                "WHEN LOWER(p.label) LIKE '%longest%' OR LOWER(p.label) LIKE '%ascent%' THEN 'm'",
                "WHEN LOWER(p.label) LIKE '%power%' THEN 'W'",
                "WHEN LOWER(p.label) LIKE 'steps%' THEN 'count'",
            ]
        )
    unit_parts.append("ELSE NULL END")
    unit_expr = " ".join(unit_parts)

    where_clauses: list[str] = []
    if has_latest:
        where_clauses.append("COALESCE(p.latest, 1) = 1")
    if has_label:
        # Filter out the "Steps: Unknown Type" sentinel row(s) which are not
        # meaningful PRs in Garmin Connect.
        where_clauses.append("(p.label IS NULL OR p.label NOT LIKE '%Unknown%')")

    where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    return (
        "CREATE VIEW IF NOT EXISTS v_personal_record AS "
        "SELECT p.rowid AS record_id, "
        f"{'p.user_id' if 'user_id' in cols else 'NULL'} AS user_id, "
        f"{sport_expr} AS sport, "
        f"{category_expr} AS category, "
        f"{'p.value' if 'value' in cols else 'NULL'} AS value, "
        f"({unit_expr}) AS unit, "
        f"{'p.activity_id' if has_activity_id else 'NULL'} AS activity_id, "
        f"{'p.timestamp' if has_timestamp else 'NULL'} AS achieved_ts, "
        f"{'p.type_id' if has_type_id else 'NULL'} AS type_id, "
        f"{'COALESCE(p.latest, 1)' if has_latest else '1'} AS latest "
        f"FROM personal_record p{sport_join}{where_sql}"
    )
