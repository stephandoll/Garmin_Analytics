"""FastMCP server entrypoint for Garmin Analytics.

Exposes the local analytics surface over stdio so GitHub Copilot CLI
and VS Code MCP can consume it. Analytics wrappers use a read-only
SQLite connection from the user's ``garmin_analytics.toml``; explicit
training-plan creation tools are dry-run-first and separately gated.

Run:

    python -m garmin_mcp.server         # stdio
    garmin-mcp                          # console script

Set ``GARMIN_ANALYTICS_CONFIG`` to point at a non-default config.
"""

# Eager annotations keep FastMCP 2.x from rebuilding functions without their keyword defaults.
import sqlite3
from collections.abc import Callable
from datetime import date as date_cls
from typing import Any

from fastmcp import FastMCP

from garmin_analytics import db as db_mod
from garmin_analytics.config import Config, load_config
from garmin_mcp.tools import (
    activity_tools,
    fitness_tools,
    intraday_tools,
    meta_tools,
    power_tools,
    records_tools,
    recovery_tools,
    schema_tools,
    similarity_tools,
    training_plan_tools,
)

__all__ = ["build_server", "main"]


# Cached config + connection holder so repeated calls don't reload the
# TOML or re-PRAGMA the connection on every tool invocation. Connections
# are read-only so sharing is safe within a single process.
class _ConnectionFactory:
    """Open a read-only connection (per process) lazily."""

    def __init__(self, config: Config | None = None) -> None:
        self._config = config
        self._conn: sqlite3.Connection | None = None
        self._version: tuple[int, int, int] | None = None

    @property
    def config(self) -> Config:
        if self._config is None:
            self._config = load_config()
        return self._config

    def get(self) -> sqlite3.Connection:
        path = self.config.db_path
        if self._conn is not None and self._version != db_mod.warehouse_version(path, self._conn):
            self.close()
        if self._conn is None:
            self._conn = db_mod.open_read_only(path, user_id=self.config.user.user_id)
            self._version = db_mod.warehouse_version(path, self._conn)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None


def _coerce_date(value: str | date_cls) -> date_cls:
    if isinstance(value, date_cls):
        return value
    return date_cls.fromisoformat(str(value))


def build_server(  # noqa: PLR0915 -- one-time wiring of all MCP tool wrappers
    *,
    config: Config | None = None,
    connection_factory: Callable[[], sqlite3.Connection] | None = None,
) -> FastMCP:
    """Build (but do not run) the FastMCP server.

    Wired this way so tests can inject a fixture-DB connection without
    touching ``garmin_analytics.toml``.
    """
    factory = _ConnectionFactory(config)
    if connection_factory is None:
        connection_factory = factory.get

    mcp = FastMCP("garmin-analytics")

    # -- Meta -----------------------------------------------------------
    @mcp.tool()
    def garmin_ping() -> dict[str, Any]:
        """Return ``{ok: true, ts}`` for liveness checks.

        Returns: ``{ok: true, ts: <local ISO timestamp with offset>}``.
        Use when: verifying the MCP server is alive, in a doctor script,
            or as the very first call when troubleshooting.
        Don't use when: you actually need data — this hits no DB.
        """
        return meta_tools.garmin_ping(config=factory.config)

    @mcp.tool()
    def garmin_version() -> dict[str, Any]:
        """Return installed package versions for troubleshooting.

        Returns: ``{garmin_analytics, garmin_health_data, fastmcp, python}``.
            Missing distribution versions can be null.
        Use when: debugging "why does my data look different?" -- compare
            versions across machines.
        Don't use when: answering user questions about training/health.
        """
        return meta_tools.garmin_version()

    @mcp.tool()
    def get_current_zones() -> dict[str, Any]:
        """Return current HR + power zones, FTP, max HR, and LTHR.

        Returns: ``{hr_zones: [{zone, name, low_bpm, high_bpm}],
            power_zones: [{zone, name, low_watts, high_watts, ...}],
            ftp_watts, max_hr, lthr, weight_kg, weight, units, effective_from}``.
            Unavailable zones are null.
        Use when: the user asks "what are my zones?", or before reasoning
            about zone distribution, intensity, or polarization.
        Don't use when: the question is about historical zones at a
            point in time -- use ``garmin_query`` against ``user_profile``.
        """
        return meta_tools.get_current_zones(connection_factory(), config=factory.config)

    @mcp.tool()
    def last_sync_status() -> dict[str, Any]:
        """Return ``last_sync.json`` so the LLM can warn on stale data.

        Returns: ``{present, ts (local ISO), ts_utc, status, duration_sec,
            latest_date, err, ...}`` or ``{present: false, status: 'missing',
            ts: null}`` if the status file is absent or unreadable.
        Use when: starting any session, or before answering "what was my
            latest activity?" so you can caveat if data is stale.
        Don't use when: a query has just succeeded -- this adds noise.
        """
        return meta_tools.last_sync_status(config=factory.config)

    # -- Schema / safe SQL ----------------------------------------------
    @mcp.tool()
    def garmin_schema() -> dict[str, Any]:
        """List warehouse tables + columns + row counts.

        Returns: ``{table_count, tables: [{name, row_count,
            columns: [{name, type, notnull, pk}]}]}``. Excludes views.
        Use when: composing a ``garmin_query`` and you need to know the
            schema. Call this once per session, then cache mentally.
        Don't use when: you already have the schema in context, or the
            user's question is answered by a higher-level tool.
        """
        return schema_tools.garmin_schema(connection_factory())

    @mcp.tool()
    def garmin_query(
        sql: str,
        params: list | None = None,
        max_rows: int = 10_000,
    ) -> dict[str, Any]:
        """Run a read-only SELECT/WITH query with SELECT-only enforcement.

        Returns: ``{rows: [object], row_count, truncated, max_rows, columns}``.
            Empty results omit columns. Check ``error`` for rejected queries.
            Values retain warehouse units and UTC timestamps.
        Args:
            sql: a single SELECT or WITH ... SELECT statement. Other
                statements (INSERT/UPDATE/DDL/PRAGMA/multiple statements)
                are rejected at the safety layer.
            params: optional list of scalar values for positional placeholders.
            max_rows: positive, capped at 10000 and the configured limit.
                The timeout is the configured value or 30s, whichever is less.
        Use when: a higher-level tool doesn't exist for the question, or
            you need to join across tables.
        Don't use when: a dedicated tool exists (``fitness_trend``,
            ``sleep_summary``, etc.) -- those return better-shaped data.
        """
        limits = factory.config.mcp
        if max_rows < 1:
            raise ValueError("max_rows must be positive")
        return schema_tools.garmin_query(
            connection_factory(),
            sql,
            params,
            max_rows=min(10000, max_rows, limits.max_rows_per_query),
            timeout_sec=min(30, limits.query_timeout_sec),
        )

    # -- Activities -----------------------------------------------------
    @mcp.tool()
    def recent_activities(sport: str | None = None, n: int = 20) -> dict[str, Any]:
        """Return the N most recent activities.

        Returns: ``{activities: [{id, start_ts, sport, sub_sport,
            distance_m, duration_s, avg_hr, avg_power_w, training_load,
            elevation_gain_m}]}`` newest-first.
        Args:
            sport: optional Garmin sport string (e.g. ``cycling``,
                ``running``); None returns all sports.
            n: 1 .. 200 (default 20).
        Use when: "what did I do last week?", or to find an activity_id
            for follow-up tools (``get_activity``,
            ``find_similar_activities``, etc.).
        Don't use when: you already know the activity_id.
        """
        return activity_tools.recent_activities(
            connection_factory(), sport=sport, n=n, config=factory.config
        )

    @mcp.tool()
    def get_activity(activity_id: int, include_laps: bool = True) -> dict[str, Any]:
        """Return one activity's full summary, zones, and (optionally) laps.

        Returns: ``{activity: {start_ts (local ISO), start_ts_utc, units,
            display, ...}, laps: [...]}``. No GPS dump --
            use ``garmin_query`` against ``activity_path`` if needed.
        Args:
            activity_id: Garmin activity id from ``recent_activities`` or
                a similarity query.
            include_laps: default True; False leaves the laps array empty.
        Use when: the user asks about one specific activity in detail.
        Don't use when: you need the per-second telemetry stream -- use
            ``activity_intraday`` instead.
        """
        return activity_tools.get_activity(
            connection_factory(), activity_id, include_laps=include_laps, config=factory.config
        )

    @mcp.tool()
    def activity_intraday(
        activity_id: int,
        metrics: list[str] | None = None,
        grain_seconds: int | None = None,
        target_points: int = 500,
    ) -> dict[str, Any]:
        """Return activity telemetry, downsampled when needed.

        Returns: ``{activity_id, series: {metric: {grain_seconds, source,
            points, truncated, units, display_unit, samples}}}``. Timestamps
            are local ISO with offset; values are raw units, display_value is converted.
        Args:
            activity_id: Garmin activity id.
            metrics: defaults to heart_rate, power, cadence, speed and
                altitude. Also accepts distance, temperature and sensitive
                position_lat/position_long (semicircles).
            grain_seconds: target bucket size in seconds (e.g. 30, 60,
                300). None keeps native cadence when possible. For raw
                data over the cap, initial widths are 30s up to 2h,
                60s up to 6h, 300s up to 24h, otherwise 900s.
            target_points: hard cap per metric (default 500, max 500).
                Output is downsampled to fit even if grain_seconds would
                produce more points.
        Use when: charting an activity's HR/power curve, or computing
            decoupling / NP / interval bests over the stream.
        Don't use when: you only need summary metrics -- use
            ``get_activity``, which has avg/max/zones already.
        """
        return activity_tools.activity_intraday(
            connection_factory(),
            activity_id,
            metrics=metrics,
            grain_seconds=grain_seconds,
            target_points=target_points,
            config=factory.config,
        )

    # -- Intraday day metrics -------------------------------------------
    @mcp.tool()
    def daily_heart_rate(date: str) -> dict[str, Any]:
        """Return the 2-min HR series for one calendar day, capped at 500 points.

        Returns: ``{metric: 'heart_rate', grain_seconds, source, points,
            truncated, units: 'bpm', samples: [{ts, value}]}``.
        Args:
            date: ``YYYY-MM-DD`` in the user's local time zone.
        Use when: charting one day's HR, comparing daytime readings, or
            correlating HR with stress/body battery on the same day.
        Don't use when: you need multi-day trends -- use
            ``recovery_metrics`` (RHR trend) or ``garmin_query``.
        """
        return intraday_tools.daily_heart_rate(
            connection_factory(), _coerce_date(date), config=factory.config
        )

    @mcp.tool()
    def daily_stress(date: str) -> dict[str, Any]:
        """Return the 3-min stress series + zone minutes for one day.

        Returns: ``{metric: 'stress', grain_seconds, source, points,
            truncated, units: '0-100', samples,
            zones_minutes: {rest, low, medium, high}}``. Zones use Garmin's
            standard cutoffs (0-25 rest, 26-50 low, 51-75 medium, 76-100
            high).
        Args:
            date: ``YYYY-MM-DD`` in the user's local time zone.
        Use when: "how was my stress yesterday?", or comparing stress on
            workout vs rest days.
        Don't use when: you need multi-day trends -- use
            ``stress_trend``.
        """
        return intraday_tools.daily_stress(
            connection_factory(), _coerce_date(date), config=factory.config
        )

    @mcp.tool()
    def daily_body_battery(date: str) -> dict[str, Any]:
        """Return the body-battery charge/drain curve for one day, capped at 500 points.

        Returns: ``{metric: 'body_battery', grain_seconds, source, points,
            truncated, units: '0-100', samples, wake_value, wake,
            lowest_value, highest_value}``. Wake is the nearest raw
            sample within 15 minutes of recorded sleep end; missing
            wake data is null with a status in ``wake``.
        Args:
            date: ``YYYY-MM-DD`` in the user's local time zone.
        Use when: assessing daily recovery quality, or showing the user
            their best/worst hours.
        Don't use when: you only need the wake value -- use
            ``daily_snapshot`` which packages them.
        """
        return intraday_tools.daily_body_battery(
            connection_factory(), _coerce_date(date), config=factory.config
        )

    @mcp.tool()
    def daily_respiration(date: str) -> dict[str, Any]:
        """Return the 2-min respiration series for one day, capped at 500 points.

        Returns: ``{metric: 'respiration', grain_seconds, source, points,
            truncated, units: 'brpm', samples}`` (breaths per minute).
        Args:
            date: ``YYYY-MM-DD`` in the user's local time zone.
        Use when: examining breathing patterns or comparing breathing
            with stress on the same day.
        Don't use when: the user just wants a single-night summary --
            use ``sleep_summary`` (which includes respiration averages).
        """
        return intraday_tools.daily_respiration(
            connection_factory(), _coerce_date(date), config=factory.config
        )

    @mcp.tool()
    def daily_steps_and_intensity(date: str) -> dict[str, Any]:
        """Return total steps, floors, and intensity minutes for one day.

        Returns: ``{date, steps, floors_climbed, intensity_minutes_moderate,
            intensity_minutes_vigorous, units}``. Missing measurements are null.
        Args:
            date: ``YYYY-MM-DD`` in the user's local time zone.
        Use when: showing the user a movement-distribution view of their
            day, or checking weekly intensity-minute compliance.
        Don't use when: you need a multi-day step trend -- use
            ``garmin_query`` against the ``steps`` table.
        """
        return intraday_tools.daily_steps_and_intensity(
            connection_factory(), _coerce_date(date), config=factory.config
        )

    @mcp.tool()
    def daily_snapshot(date: str) -> dict[str, Any]:
        """Return a packaged single-call dashboard for one day.

        Returns: ``{date, sleep, resting_hr, training_readiness,
            body_battery: {wake_value, wake, lowest_value, highest_value},
            stress, heart_rate, last_activity}``. RHR is recorded bpm,
            not a daily HR average/minimum. Wake is a raw sample matched
            to sleep end within 15 minutes, with provenance/status in
            ``wake``. No high-resolution series.
        Args:
            date: ``YYYY-MM-DD`` in the user's local time zone.
        Use when: the user asks "give me a summary of my day", or as the
            very first call before drilling into intraday series.
        Don't use when: the user wants the actual HR/stress curve --
            use ``daily_heart_rate`` / ``daily_stress``.
        """
        return intraday_tools.daily_snapshot(
            connection_factory(), _coerce_date(date), config=factory.config
        )

    @mcp.tool()
    def daily_intraday_overlay(
        date: str,
        metrics: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return independently sampled intraday series for one day.

        Returns: ``{date, series: {<name>: {grain_seconds, points,
            truncated, samples: [{ts, value}]}}, units, errors}``.
            Each metric is capped at 500 points. Align by timestamp, not index.
        Args:
            date: ``YYYY-MM-DD`` in the user's local time zone.
            metrics: subset of ``[heart_rate, stress, body_battery,
                respiration]``; None defaults to the first three.
        Use when: the user asks "how did my stress and HR move together
            yesterday?" -- this is the single best tool for that.
        Don't use when: you only need one metric -- use the
            single-metric tools for a smaller payload.
        """
        return intraday_tools.daily_intraday_overlay(
            connection_factory(), _coerce_date(date), metrics=metrics, config=factory.config
        )

    # -- Fitness / training ---------------------------------------------
    @mcp.tool()
    def fitness_trend(days: int = 180, end_date: str | None = None) -> dict[str, Any]:
        """Return the CTL / ATL / TSB time-series over the last N days.

        Returns: ``{days: [YYYY-MM-DD], ctl, atl, tsb, units:
            'training_load'}``. CTL = chronic load (42d EWMA), ATL =
            acute load (7d EWMA), TSB = previous day's CTL minus ATL.
        Args:
            days: window in days (default 180; suggested 7 .. 730).
            end_date: ``YYYY-MM-DD`` anchor; None = today.
        Use when: "is my fitness increasing?", "am I overreaching?", or
            charting form/freshness curves.
        Don't use when: the user wants a single-day snapshot -- use
            ``training_load_status``.
        """
        return fitness_tools.fitness_trend(
            connection_factory(), days=days, end_date=end_date, config=factory.config
        )

    @mcp.tool()
    def weekly_fitness_summary(weeks: int = 12, end_date: str | None = None) -> dict[str, Any]:
        """Return weekly distance by sport over the last N weeks.

        Returns: ``{weeks: [{week (Monday), by_sport, total_m, display}], units}``.
            by_sport contains meters; display uses the configured distance unit.
        Args:
            weeks: suggested 1 .. 104 (default 12). Weeks are Monday-anchored in
                the user's local time zone.
            end_date: inclusive ``YYYY-MM-DD`` cutoff; None = today.
        Use when: "how much did I run this month?", or stacked-bar
            volume comparisons.
        Don't use when: the user wants per-activity detail -- use
            ``recent_activities``.
        """
        return fitness_tools.weekly_fitness_summary(
            connection_factory(), weeks=weeks, end_date=end_date, config=factory.config
        )

    @mcp.tool()
    def stress_trend(days: int = 90, end_date: str | None = None) -> dict[str, Any]:
        """Return daily mean stress + zone minutes over the last N days.

        Returns: ``{start, end, rows: [{date, avg_stress, rest_minutes,
            low_minutes, medium_minutes, high_minutes, samples}]}``.
            Averages are on a 0-100 scale. Days without valid samples are omitted.
        Args:
            days: suggested 7 .. 365 (default 90).
            end_date: ``YYYY-MM-DD`` anchor; None = today.
        Use when: "is my stress trending up?" or rolling-average
            comparisons across weeks/months.
        Don't use when: drilling into one day -- use ``daily_stress``.
        """
        return fitness_tools.stress_trend(
            connection_factory(), days=days, end_date=end_date, config=factory.config
        )

    @mcp.tool()
    def training_load_status(end_date: str | None = None) -> dict[str, Any]:
        """Return a current training-status snapshot (single point in time).

        Returns: ``{status, as_of, acwr, vo2max: {value, as_of},
            vo2max_cycling: {value, as_of}}``. VO2max channels are
            independently dated latest non-null measurements; unavailable
            values remain null. Status is Garmin's stored code or label.
        Args:
            end_date: Optional local ``YYYY-MM-DD`` historical cutoff.
        Use when: the user asks "where am I right now?" or before
            recommending the next training session.
        Don't use when: the user wants a chart -- use ``fitness_trend``.
        """
        return fitness_tools.training_load_status(
            connection_factory(), end_date=end_date, config=factory.config
        )

    @mcp.tool()
    def training_recommendation_context(
        days: int = 14, end_date: str | None = None
    ) -> dict[str, Any]:
        """Return a packaged evidence bundle for an LLM to recommend training.

        Returns: ``{window_days, start, end, activities, activity_count,
            training_load_latest, training_status,
            recovery: {days, hrv_trend, rhr_trend, body_battery_wake}}``.
            This tool returns evidence; the LLM produces the
            recommendation.
        Args:
            days: recent activity window (default 14; suggested 7 .. 30).
            end_date: ``YYYY-MM-DD`` anchor; None = today.
        Use when: "what should I do tomorrow?", "what training should
            I do to build endurance?".
        Don't use when: the user is asking historical questions --
            use ``fitness_trend`` or ``weekly_fitness_summary``.
        """
        return fitness_tools.training_recommendation_context(
            connection_factory(), days=days, end_date=end_date, config=factory.config
        )

    @mcp.tool()
    def propose_training_plan(
        goal: str,
        *,
        sport: str = "auto",
        start_date: str | None = None,
        weeks: int = 8,
        days_per_week: int = 4,
        available_days: list[str] | None = None,
        long_day: str | None = None,
        experience_level: str = "intermediate",
        event_date: str | None = None,
        event_distance_m: float | None = None,
        constraints: str | None = None,
        evidence_days: int = 30,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """Propose a training plan for review without creating workouts.

        Returns: ``{proposal_id, review_required, created_for, evidence,
            warnings, weeks, workouts, units, garmin_export}``.
        Args:
            goal: Training goal, e.g. "build endurance" or "5K PR".
            sport: ``cycling``, ``running``, or ``auto`` (default).
            start_date: Local ``YYYY-MM-DD``; None starts tomorrow.
            weeks: Plan length, 1 .. 52 (default 8).
            days_per_week: Training days per week, 1 .. 7 (default 4).
            available_days: Optional weekday names to schedule on.
            long_day: Optional preferred long-workout weekday.
            experience_level: ``beginner``, ``intermediate``, or
                ``advanced`` guidance for default volume.
            event_date: Local event date in the final week or immediately after the plan.
            event_distance_m: Optional target event distance in meters.
            constraints: Optional user constraints such as travel or injury.
            evidence_days: Recent evidence window, clamped to 7 .. 90 days.
            end_date: Optional local evidence anchor date.
        Use when: drafting a plan for user review before any creation or
            Garmin Connect writes.
        Don't use when: the user has already approved a reviewed plan and
            wants it created -- use ``create_training_plan``.
        """
        return training_plan_tools.propose_training_plan(
            connection_factory(),
            config=factory.config,
            goal=goal,
            sport=sport,
            start_date=start_date,
            weeks=weeks,
            days_per_week=days_per_week,
            available_days=available_days,
            long_day=long_day,
            experience_level=experience_level,
            event_date=event_date,
            event_distance_m=event_distance_m,
            constraints=constraints,
            evidence_days=evidence_days,
            end_date=end_date,
        )

    @mcp.tool()
    def create_training_plan(
        plan: dict[str, Any],
        *,
        create_local: bool = True,
        push_to_garmin: bool = False,
        dry_run: bool | None = None,
        confirm: bool = False,
        allow_partial: bool = False,
    ) -> dict[str, Any]:
        """Create a reviewed training plan and optionally push it to Garmin Connect.

        Returns: ``{status, dry_run, local, garmin, errors, warnings}``,
            where live Garmin writes are refused unless enabled and
            confirmed.
        Args:
            plan: Reviewed plan payload from ``propose_training_plan``.
            create_local: If true, save local JSON when not in dry-run mode.
                This happens before any upload and does not require confirm.
            push_to_garmin: If true, create/schedule supported Garmin
                workouts from the reviewed plan.
            dry_run: If true, return planned operations without side
                effects; None uses ``[training_plans].default_dry_run``.
            confirm: Must be true for live Garmin Connect writes.
            allow_partial: If true, push supported workouts when others
                cannot be represented.
        Use when: the user has reviewed a proposed plan and explicitly
            wants the agent to create it.
        Don't use when: the user only wants advice or a draft -- use
            ``propose_training_plan``.
        """
        return training_plan_tools.create_training_plan(
            plan,
            config=factory.config,
            create_local=create_local,
            push_to_garmin=push_to_garmin,
            dry_run=dry_run,
            confirm=confirm,
            allow_partial=allow_partial,
        )

    # -- Sleep / recovery -----------------------------------------------
    @mcp.tool()
    def sleep_summary(days: int = 30, end_date: str | None = None) -> dict[str, Any]:
        """Return nightly sleep summaries over the last N days.

        Returns: ``{count, nights: [...]}`` newest-first. Fields retain
            their warehouse names and depend on the schema. Durations are
            in seconds, HRV in ms, SpO2 in percent and resting HR in bpm.
        Args:
            days: suggested 1 .. 365 (default 30).
            end_date: ``YYYY-MM-DD`` anchor; None = today.
        Use when: "how have I been sleeping?", or computing 7d/14d
            rolling averages.
        Don't use when: drilling into one night's stage timeline --
            use ``garmin_query`` against ``sleep_level``.
        """
        return recovery_tools.sleep_summary(
            connection_factory(), days=days, end_date=end_date, config=factory.config
        )

    @mcp.tool()
    def recovery_metrics(days: int = 30, end_date: str | None = None) -> dict[str, Any]:
        """Return HRV / RHR / body-battery wake trends over the last N days.

        Returns: ``{days, hrv_trend: [{date, hrv_ms}],
            rhr_trend: [{date, rhr_bpm}], body_battery_wake:
            [{date, wake_level, sleep_end_ts, sample_ts, status}]}``.
            RHR prefers recorded sleep values, with legacy readiness fallback.
            Wake level (0-100) is the nearest raw sample within 15 minutes
            of recorded sleep end, never a midnight reading or average.
            Missing wake data is null with an explicit status.
        Args:
            days: suggested 7 .. 365 (default 30).
            end_date: ``YYYY-MM-DD`` anchor; None = today.
        Use when: comparing recovery indicators, HRV and rolling RHR
            against a baseline, not for medical diagnosis.
        Don't use when: drilling into one specific night -- use
            ``sleep_summary`` or ``garmin_query``.
        """
        return recovery_tools.recovery_metrics(
            connection_factory(), days=days, end_date=end_date, config=factory.config
        )

    # -- Similarity / comparison ----------------------------------------
    @mcp.tool()
    def find_similar_activities(
        activity_id: int,
        *,
        distance_pct: float = 0.10,
        elevation_pct: float = 0.25,
        duration_pct: float = 0.15,
        max_results: int = 20,
        match_on_family: bool = True,
    ) -> dict[str, Any]:
        """Return activities similar to ``activity_id``, ranked best-first.

        Returns: ``{target_activity_id, matches: [{id, sport,
            sub_sport, start_ts, distance_m, elevation_gain_m,
            moving_time_s, family, score}]}`` where lower score = closer.
        Args:
            activity_id: target activity to compare against.
            distance_pct: suggested 0.05 .. 0.50 (default 0.10) -- distance band
                as a fraction of target.
            elevation_pct: suggested 0.05 .. 1.00 (default 0.25).
                If both gains are below 50 m, ignore the elevation delta.
            duration_pct: suggested 0.05 .. 0.50 (default 0.15) -- moving time band.
            max_results: suggested 1 .. 50 (default 20).
            match_on_family: True (default) restricts to the same sport
                family; False removes the sport filter entirely.
        Use when: "find me similar past rides/runs", or before calling
            ``compare_activities`` to choose comparators.
        Don't use when: you want activities of a specific sport in a
            date window -- use ``recent_activities(sport=...)``.
        """
        return similarity_tools.find_similar_activities(
            connection_factory(),
            activity_id,
            distance_pct=distance_pct,
            elevation_pct=elevation_pct,
            duration_pct=duration_pct,
            max_results=max_results,
            match_on_family=match_on_family,
            config=factory.config,
        )

    @mcp.tool()
    def compare_activities(activity_ids: list[int]) -> dict[str, Any]:
        """Return side-by-side summaries with optional weather context.

        Returns: ``{activities: [{id, units, display, weather, ...}], deltas}``
            -- signed latest minus earliest, with explicit units. Credit
            Open-Meteo (https://open-meteo.com/) when showing its weather data.
        Args:
            activity_ids: suggested 2-5 activity ids (typically the target
                + a few results from ``find_similar_activities``).
        Use when: "compare these rides side-by-side" -- including
            weather context (temperature, wind) for fair comparisons.
        Don't use when: only one activity is involved -- use
            ``get_activity``.
        """
        return similarity_tools.compare_activities(
            connection_factory(), activity_ids, config=factory.config
        )

    # -- Power ----------------------------------------------------------
    @mcp.tool()
    def cycling_power_summary(activity_id: int, ftp_watts: int | None = None) -> dict[str, Any]:
        """Return NP / IF / TSS / peak intervals for one ride.

        Returns: ``{activity_id, normalized_power, intensity_factor, tss,
            ftp_watts, work_kj, peaks, units}``. Missing FTP gives an error;
            no samples gives a note. Insufficient coverage yields null metrics.
        Args:
            activity_id: cycling activity id with recorded power.
            ftp_watts: override FTP; None uses the current profile FTP if present.
        Use when: "how hard was this ride?", interval analysis,
            or computing TSS for load math.
        Don't use when: the activity has no power data -- check via
            ``get_activity`` first.
        """
        return power_tools.cycling_power_summary(
            connection_factory(), activity_id, ftp_watts=ftp_watts
        )

    @mcp.tool()
    def power_duration_curve(
        days: int = 90,
        durations_sec: list[int] | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """Return the rolling-N-day best power for each duration.

        Returns: ``{window_days, durations_sec, watts, best_activity_id_by_duration,
            units: 'W'}``. Null means no qualifying effort. ``watts[i]`` corresponds to
            ``durations_sec[i]``.
        Args:
            days: suggested 7 .. 365 (default 90).
            durations_sec: list of durations in seconds; default
                ``[5, 30, 60, 300, 1200, 3600]``.
            end_date: ``YYYY-MM-DD`` anchor; None = today.
        Use when: "what's my 20-min best?", FTP testing context, or
            comparing PDC across windows.
        Don't use when: comparing one ride -- use
            ``cycling_power_summary``.
        """
        return power_tools.power_duration_curve(
            connection_factory(),
            days=days,
            durations_sec=durations_sec,
            end_date=end_date,
            config=factory.config,
        )

    # -- Records --------------------------------------------------------
    @mcp.tool()
    def list_personal_records(sport: str | None = None) -> dict[str, Any]:
        """Return personal records from the ``v_personal_record`` view.

        Returns: ``{records: [{sport, category, value, unit,
            activity_id, achieved_ts}]}`` -- one row per record,
            newest-first.
        Args:
            sport: optional filter (``running``, ``cycling``, ...);
                None returns all sports.
        Use when: "what are my PRs?", or surfacing context before a
            similarity comparison.
        Don't use when: the user wants a per-activity ranking that
            isn't a PR -- use ``garmin_query``.
        """
        return records_tools.list_personal_records(
            connection_factory(), sport=sport, config=factory.config
        )

    # Attach the factory so tests can introspect / close it.
    mcp._garmin_factory = factory  # type: ignore[attr-defined]
    return mcp


def main() -> None:  # pragma: no cover - entrypoint
    """Run the MCP server over stdio."""
    server = build_server()
    try:
        server.run()
    finally:
        factory = getattr(server, "_garmin_factory", None)
        if factory is not None:
            factory.close()


if __name__ == "__main__":  # pragma: no cover
    main()
