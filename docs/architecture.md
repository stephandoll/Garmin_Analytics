# Architecture

This document explains how Garmin Analytics is organized: the data
warehouse, the analytics layer, the dashboard, and the MCP server. For
day-to-day operation, see the top-level [README](../README.md). For
every MCP tool's contract, see [mcp-tools.md](mcp-tools.md).

## System diagram

```
            Garmin Connect (cloud)
                    |
                    | scripts/sync.ps1 or scripts/bash/sync.sh
                    | -> garmin_analytics.extract
                    | -> optional calendar and weather enrichment
                    v
   +--------------------------------------------+
   |  Local warehouse (git-ignored)             |
   |  - garmin_data.db   (SQLite, WAL mode)     |
   |  - garmin_files/    (raw FIT / TCX / JSON) |
   |  - training_plans/  (plan cache artifacts) |
   +-----+-------------------+------------------+
         |                   |
         | analytics layer (garmin_analytics.*)
         |                   |
         v                   v
   Streamlit            FastMCP server
   dashboard            (stdio; mostly read-only,
   (localhost)          gated plan creation)
                             |
                            v
            Copilot CLI + VS Code + Claude Desktop
```

SQLite is the source of truth for analytics. After warehouse initialization,
dashboard and MCP queries use read-only connections. The dashboard can
also launch a sync, refresh forecasts and export files. Plan creation can
write a local artifact and, when explicitly enabled and confirmed, schedule
Garmin workouts. See [privacy and external services](../README.md#privacy).

Both sync launchers use `garmin_analytics.extract`, a compatibility wrapper
around the upstream CLI. Normal incremental sync applies retention unless
skipped. After a successful extract, calendar sync can populate local
workout, event and course tables plus a JSON cache. Weather backfill is
also optional. These enrichment failures do not turn a successful extract
into a failed one. Historical backfill processes downloads in chunks;
it is not the incremental sync workflow.

## Data warehouse

The warehouse is created and maintained by the upstream
[`garmin-health-data`](https://pypi.org/project/garmin-health-data/)
package. We do not fork or re-implement that pipeline -- we configure
it, schedule it, back it up, and read from it.

### Upstream schema by version

The `garmin-health-data` 2.11.2 models in the lock-file version declare
the following 38 tables. Installation uses the range in `pyproject.toml`,
not an exact version. Use `garmin_schema()` for the current warehouse;
not every table or measurement is available on every installation.

| Category | Tables |
| --- | --- |
| User & profile (3) | `user`, `user_profile`, `body_composition` |
| Activities (12) | `activity`, `activity_lap_metric`, `activity_split_metric`, `activity_path`, `activity_ts_metric`, `activity_ts_metric_downsampled`, `supplemental_activity_metric`, `strength_exercise`, `strength_set`, `running_agg_metrics`, `cycling_agg_metrics`, `swimming_agg_metrics` |
| Sleep (6) | `sleep`, `sleep_level`, `sleep_movement`, `sleep_restless_moment`, `spo2`, `hrv` |
| Health time-series (8) | `heart_rate`, `stress`, `respiration`, `body_battery`, `steps`, `floors`, `intensity_minutes`, `breathing_disruption` |
| Training (5) | `training_load`, `training_readiness`, `vo2_max`, `race_predictions`, `acclimation` |
| Records (1) | `personal_record` |
| Cycle tracking (3) | `menstrual_cycle_day`, `menstrual_cycle_summary`, `menstrual_cycle_tag` |

`weather.py` creates `activity_weather`. Plan/event calendar sync populates
`garmin_planned_workout`, `garmin_calendar_event` and `garmin_course_detail`
for Planning. These are project-owned tables, not upstream models.
`garmin_course_detail` stores fetched Garmin course summaries, route
geometry, elevation profiles, and raw course detail JSON keyed by
`course_id`; event rows are refreshed on successful calendar syncs so
Garmin Connect route edits update local distance, elevation, and course
metadata.

`db_compat_views.py` normalizes differences between supported versions
and test fixtures. Analytics readers use `v_activity`, `v_intraday_*`,
`v_activity_ts_metric` and `v_personal_record`. These are views, not
additional raw tables.

### Sample rates

Examples of typical recordings, not guaranteed coverage or cadence:

| Metric | Sample rate | Table |
| --- | --- | --- |
| Heart rate | every 2 minutes (all day) | `heart_rate` |
| Stress | every 3 minutes | `stress` |
| Respiration | every 2 minutes | `respiration` |
| Body Battery | continuous | `body_battery` |
| Steps / floors / intensity | 15-minute intervals | `steps`, `floors`, `intensity_minutes` |
| Sleep stages | discrete intervals | `sleep_level` |
| Sleep movement / SpO2 / HRV | per-night intervals | `sleep_movement`, `spo2`, `hrv` |
| Activity sensors | per-second | `activity_ts_metric` |

This means the dashboard and MCP server can answer not only
daily-rollup questions ("how was my stress yesterday?") but
**intraday-resolution** questions ("show the stress curve hour-by-hour
on the day of my long run").

### Performance & integrity

* **Initialization** in `src/garmin_analytics/db.py` needs write access
  to enable WAL and install indexes and compatibility views before opening
  readers. WAL lets concurrent readers observe committed writes.
* **Read-only connections** for analytics, dashboard, and MCP:
  `mode=ro` + `PRAGMA query_only=ON` + 64 MB cache.
* **Analytics-side indexes** are applied idempotently by
  `db_analytics_indexes.sql` where the schema supports them. Examples
  below use fixture names; production schemas can use `activity_type_key`
  and `timestamp` instead of `sport` and `ts`:
  * `activity(sport, start_ts)` -- similarity + recent_activities
  * `activity(start_ts)` -- weekly rollups
  * `heart_rate(user_id, ts)`, `stress(user_id, ts)`,
    `body_battery(user_id, ts)` -- intraday day slices
  * `training_load(user_id, date)` -- CTL/ATL/TSB rollups
* **MCP query timeout**: a watchdog calls `interrupt()` after at most
  30 seconds. `[mcp].query_timeout_sec` can lower the limit.

### Storage growth

High-frequency `activity_ts_metric` rows can dominate database size.
By default incremental sync asks the upstream extractor to downsample
records older than 12 months into 60-second buckets **and prune raw
rows at the same age**. Review `[sync]` and [back up](backup-and-restore.md)
before changing retention. `-SkipRetention` / `--skip-retention` bypasses
this policy for one incremental sync.

The intraday reader can use `activity_ts_metric_downsampled` when raw
samples are absent. Aggregates cannot recover lost resolution; metrics
requiring continuous raw power may be unavailable.

## Analytics layer (`src/garmin_analytics/`)

Keep analytics independent of the presentation layers. The diagnostics
entry point also imports MCP configuration helpers and builds the server
for its in-process check.

| Module | Responsibility |
| --- | --- |
| `config.py` | Loads `garmin_analytics.toml` (single source of truth). |
| `logging_setup.py` | Rotating sync/backup logs, `last_sync.json` helpers and optional Windows failure notifications. |
| `extract.py`, `sync.py` | Upstream extraction compatibility and the POSIX sync/backfill driver. |
| `timeutil.py` | Tz-aware day / week bucketing. Anchors weeks to Monday in user's local TZ. |
| `units.py` | SI <-> user-preferred conversions (mi/km, ft/m, F/C, lb/kg, min/mi vs. min/km). |
| `db.py`, `db_compat_views.py` | Warehouse initialization, read/write connection helpers, account checks and schema normalization. |
| `schema.py` | Table / column introspection + cached catalog. |
| `geo.py` | Parse, split and simplify recorded GPS paths. |
| `sport_taxonomy.py` | Sport-family mapping (road_cycling, trail_running, ...). |
| `zones.py` | Resolve HR / power zones at a point in time. |
| `metrics.py` | CTL / ATL / TSB, weekly rollups, TRIMP, decoupling, **NP / IF / TSS**, power-duration curve. |
| `intraday.py` | 24h alignment + smoothing. Falls back to downsampled table when raw is pruned. |
| `similarity.py` | Family-aware similar-activity search with tunable bands. |
| `queries.py` | Parameterized SQL helpers. |
| `weather.py`, `weather_forecast.py` | Activity backfill and independent manual stage forecasts from [Open-Meteo](https://open-meteo.com/). |
| `course_surface.py` | Optional surface estimates from [OpenStreetMap contributors](https://www.openstreetmap.org/copyright) through Overpass. |
| `training_plans.py`, `garmin_workouts.py` | Plan proposals, local artifacts and gated Garmin scheduling. |
| `training_plan_sync.py` | Garmin Connect scheduled workout/event calendar pull + SQLite tables and compatibility cache. |
| `backup.py` | Online SQLite snapshot + ZIP + verify + rotate. |
| `bootstrap.py` | The interactive setup wizard. |
| `diagnostics.py` | The health checks used by `doctor.ps1`. |

## Dashboard (`src/garmin_dashboard/`)

`Home.py` runs the shared header and `st.navigation`. Only the selected
destination and its active report execute. File-backed destinations live in
`views/`, not Streamlit's auto-discovered `pages/` directory.

```
views/overview.py      /              status and alerts, weekly review
views/training.py      /training      load and volume, risk, zones
views/performance.py   /performance   trends, best efforts, all-time records
views/recovery.py      /recovery      trends, daily snapshot, sleep
views/activities.py    /activities    browse and compare
views/routes.py        /routes        density map and frequent segments
views/planning.py      /planning      season, event readiness, stages and forecast
```

`reports/` holds individual renderers and alert rules. `components/navigation.py`
registers the destinations and binds the report selector to a URL parameter.
An explicit drill-down passes the selected activity, training window or event
inputs in session state, never in a URL. Switching away or resetting clears
the selection. The old report URLs have no aliases. `components/layout.py`
and `components/charts.py` apply shared grid and Plotly styles; light and dark
colors live in the project's `.streamlit/config.toml`.

Dashboard loaders in `_data.py` use `@st.cache_data` with keys derived
from the request and a warehouse change marker. The marker accounts for
the main database and WAL sidecar, so a rerun can pick up committed data
before a checkpoint.

Routes uses one disk-cached GPS aggregation for the selected sport. The
map, counts and top segments all use the same period (all history or one year).

Planning's **Stages & forecast** report owns demand, surface, effort, maps,
profiles and combined GPX export. Forecast refresh is explicit, uses rounded
stage/course coordinates rather than full traces and caches JSON under `log_dir`.

Season and Event readiness read workouts from the warehouse first and fall
back to the legacy calendar cache. Both count only the workouts in their
respective date windows. Season lists the next 20 through its 120-day horizon.

**Event readiness** reads Garmin event blocks, planned workouts,
course details, training-load projections, recovery signals, and
historical multi-day comparators through `_data.py`. User-adjustable
threshold defaults live in `[event_readiness]`; this view supports overrides,
labels projection confidence with reasons, and exports
sanitized Markdown/JSON/CSV artifacts without raw Garmin payloads.
Durability windows and block lengths are comma-separated whole days within
the historical comparison window (1 to 1,095 days).

### Year in review (`year_review/`)

`python -m garmin_dashboard.year_review` writes one HTML file per calendar
year. It does not import Streamlit.

```
data.py       # activities, totals, streaks, tours, routes and elevation in SI units
story.py      # display units and every computed sentence, as JSON-ready data
render.py     # inline the assets and data, then replace the file in one step
assets/       # page.html, style.css, js/ (one file per section) and the Georama font
```

* Days follow `[user].timezone`. When two recordings mostly overlap, the one
  with more distance counts.
* `story.py` mentions other years only for a record across every year on file,
  or for at least 1.5 times the distance of the year before.
* A tour is two or more days of rides that each start near the last finish and
  away from the first start. One rest day is allowed.
* Elevation profiles use `activity_intraday`, so pruned years fall back to
  60-second data. Years without GPS leave out the maps and profiles.
* Both looks share one page structure. `style.css` holds the colors and type of
  each. Only the opening map, drawn on a canvas, asks the script which look is on.
* A content security policy in `page.html` blocks every network request.

## MCP server (`src/garmin_mcp/`)

FastMCP server over stdio. Most tools are read-only analytics tools;
training-plan creation is explicitly side-effecting and gated:

```
server.py                     # FastMCP app wiring + docstring discipline
safety.py                     # SELECT-only enforcement + row cap + timeout
configgen.py                  # generate client configs for Copilot / VS Code / Claude
tools/
  meta_tools.py               # ping, version, zones, last_sync_status
  schema_tools.py             # schema, garmin_query
  activity_tools.py           # recent, get, intraday
  intraday_tools.py           # daily_*: hr, stress, body_battery, ...
  fitness_tools.py            # fitness_trend, weekly_summary, ...
  recovery_tools.py           # sleep_summary, recovery_metrics
  similarity_tools.py         # find_similar, compare_activities
  power_tools.py              # cycling_power_summary, PD curve
  records_tools.py            # list_personal_records
  training_plan_tools.py      # propose/create training plans
```

Tool descriptions include `Returns:`, `Args:` for tools with inputs,
`Use when:` and `Don't use when:`. `tests/test_mcp_server.py` checks
the common section markers and compares catalog headings with the
registered input schemas. Example responses still need manual review.

## Smoothing & downsampling

Four-layer strategy (each layer owns one problem):

1. **Storage**: upstream retention determines available resolution.
2. **Analytics**: `intraday.py` groups samples into elapsed-time buckets,
   averages values, preserves available min/max envelopes and optionally
   smooths the result.
3. **Dashboard**: reports choose their own windows and point budgets.
   Daily snapshot offers a rolling-window slider.
4. **MCP intraday tools**: each series is limited to the lowest of the
   requested, configured and 500-point limits. Read `grain_seconds`,
   `points` and `truncated` rather than assuming native cadence.

## Testing

* `tests/fixtures/build_fixture.py` -- generates synthetic SQLite databases
  on demand. Pytest shares a temporary base and uses copies for mutations;
  planning tests can include calendar tables. No account or checked-in DB.
* `tests/test_*.py` -- unit tests for each module.
* `tests/test_dashboard_smoke.py` -- runs every Streamlit page
  headlessly via `streamlit.testing.v1.AppTest`.
* `tests/test_mcp_server.py` -- exercises the FastMCP wiring +
  enforces the docstring convention.
* `tests/test_backup.py`, `tests/test_bootstrap.py`, etc.
* CI runs privacy checks, Ruff and offline pytest on pushes and pull
  requests targeting `main`. See [CONTRIBUTING.md](../CONTRIBUTING.md).
