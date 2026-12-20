# Architecture

This document explains how Garmin Analytics is organized: the data
warehouse, the analytics layer, the dashboard, and the MCP server. For
day-to-day operation, see the top-level [README](../README.md). For
every MCP tool's contract, see [mcp-tools.md](mcp-tools.md).

## System diagram

```
            Garmin Connect (cloud)
                    |
                    | scripts/sync.ps1 -> garmin extract
                    |                 -> plan/event calendar sync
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

The local SQLite database is the single source of truth. Every other
component is a thin presenter on top of it. The dashboard and analytics
MCP tools open the DB read-only, so they can run concurrently with a
scheduled `garmin extract` writing to it (thanks to WAL mode). The
training-plan create tool is the exception: it can write a local plan
artifact and, when explicitly enabled and confirmed, schedule workouts
in Garmin Connect. Daily sync also attempts a non-fatal Garmin Connect plan/event calendar
pull and writes normalized planned workouts and events into analytics-owned
SQLite tables for dashboard use. A JSON cache is still written for
compatibility/debugging.

## Data warehouse

The warehouse is created and maintained by the upstream
[`garmin-health-data`](https://pypi.org/project/garmin-health-data/)
package. We do not fork or re-implement that pipeline -- we configure
it, schedule it, back it up, and read from it.

### 38 tables across 7 categories

| Category | Tables |
| --- | --- |
| User & profile (2) | `user_profile`, `user_settings` |
| Activities (12) | `activity`, `activity_lap`, `activity_split`, `activity_set`, `activity_zone_minutes`, `activity_hr_timeinzones`, `activity_power_timeinzones`, `activity_path`, `activity_ts_metric`, `activity_ts_metric_downsampled`, `activity_weather`, `activity_workout` |
| Sleep (7) | `sleep`, `sleep_level`, `sleep_movement`, `sleep_restless_moment`, `sleep_summary`, `spo2`, `hrv` |
| Health time-series (8) | `heart_rate`, `stress`, `respiration`, `body_battery`, `steps`, `floors`, `intensity_minutes`, `breathing_disruption` |
| Training (4) | `training_load`, `training_readiness`, `vo2_max`, `race_predictions` |
| Records (2) | `personal_record`, `personal_record_history` |
| Cycle tracking (3) | `cycle_period`, `cycle_event`, `cycle_symptom` |

Garmin Analytics also owns a few local augmentation tables that are not
part of upstream `garmin-health-data`: `garmin_planned_workout`,
`garmin_calendar_event`, and `garmin_course_detail`. These are populated
by the plan/event calendar sync and feed the Event Readiness dashboard.
`garmin_course_detail` stores fetched Garmin course summaries, route
geometry, elevation profiles, and raw course detail JSON keyed by
`course_id`; event rows are refreshed on successful calendar syncs so
Garmin Connect route edits update local distance, elevation, and course
metadata.

### Sample rates

Garmin Analytics captures the **full intraday stream** -- not just
daily summaries:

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

* **WAL mode** is enabled on first open of the DB by
  `src/garmin_analytics/db.py`. This lets dashboard / MCP readers run
  concurrently with `garmin extract` writers.
* **Read-only connections** for analytics, dashboard, and MCP:
  `mode=ro` + `PRAGMA query_only=ON` + 64 MB cache.
* **Analytics-side indexes** are applied idempotently by
  `db_analytics_indexes.sql` on first open:
  * `activity(sport, start_ts)` -- similarity + recent_activities
  * `activity(start_ts)` -- weekly rollups
  * `heart_rate(user_id, ts)`, `stress(user_id, ts)`,
    `body_battery(user_id, ts)` -- intraday day slices
  * `training_load(user_id, date)` -- CTL/ATL/TSB rollups
* **Per-query 30s timeout** in the MCP `garmin_query` tool via SQLite
  `progress_handler` + watchdog thread.

### Storage growth

Per-second `activity_ts_metric` dominates DB size (~93% per upstream
docs). Use `garmin downsample` + `garmin prune` from the
[`garmin-health-data`](https://pypi.org/project/garmin-health-data/)
CLI for retention:

* Keep raw for the last 12 months (configurable in
  `garmin_analytics.toml`).
* Older raw is downsampled to 60-second buckets in
  `activity_ts_metric_downsampled`.
* Even older raw can be pruned.

The analytics layer reads the downsampled table when raw is gone, so
charts and MCP tools stay consistent regardless of retention age.

## Analytics layer (`src/garmin_analytics/`)

Pure-Python, dependency-light, fully unit-tested. Imports nothing from
the dashboard or MCP packages.

| Module | Responsibility |
| --- | --- |
| `config.py` | Loads `garmin_analytics.toml` (single source of truth). |
| `logging_setup.py` | Uniform JSON-lines + plain-text logging for every entrypoint; rotates daily; writes `last_sync.json`; Windows toast on failure. |
| `timeutil.py` | Tz-aware day / week bucketing. Anchors weeks to Monday in user's local TZ. |
| `units.py` | SI <-> user-preferred conversions (mi/km, ft/m, F/C, lb/kg, min/mi vs. min/km). |
| `db.py` | Read-only SQLite connection helpers (WAL, PRAGMAs). |
| `schema.py` | Table / column introspection + cached catalog. |
| `sport_taxonomy.py` | Sport-family mapping (road_cycling, trail_running, ...). |
| `zones.py` | Resolve HR / power zones at a point in time. |
| `metrics.py` | CTL / ATL / TSB, weekly rollups, TRIMP, decoupling, **NP / IF / TSS**, power-duration curve. |
| `intraday.py` | 24h alignment + smoothing. Falls back to downsampled table when raw is pruned. |
| `similarity.py` | Family-aware similar-activity search with tunable bands. |
| `queries.py` | Parameterized SQL helpers. |
| `weather.py` | Open-Meteo client + `activity_weather` upserts. |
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

Every page reads through `_data.py`, which uses `@st.cache_data` with
cache keys derived from `(db_mtime, params)`. The cache invalidates
the instant `garmin_data.db` is updated.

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

Tool docstrings follow a strict convention (1-sentence Returns,
"Use when", "Don't use when", units & ranges, point caps). A guard
test in `tests/test_mcp_server.py` fails CI if a new tool is added
without those sections.

## Smoothing & downsampling

Four-layer strategy (each layer owns one problem):

1. **Storage** (`garmin downsample` / `garmin prune`): older raw goes
   to 60s buckets in `activity_ts_metric_downsampled`; even older raw
   can be pruned.
2. **Analytics** (`intraday.py` / `metrics.py`): pandas resampling
   with a `target_points` parameter; auto-falls-back to the
   downsampled table.
3. **Dashboard** (Streamlit pages): Plotly `Scattergl` for any series
   > 500 points after analytics-layer downsampling; sidebar slider
   for rolling window size.
4. **MCP tools**: mandatory 500-point cap per series, enforced before
   serialization. Tools echo the actual grain + point count in the
   response.

LLM context budget is the hard ceiling -- even if a user asks for finer
grain, the safety layer caps at 500 points per metric and the tool
returns a clear note about the cap.

## Testing

* `tests/fixtures/build_fixture.py` -- deterministic 500 KB synthetic
  SQLite DB used by every analytics test (no Garmin auth needed).
* `tests/test_*.py` -- unit tests for each module.
* `tests/test_dashboard_smoke.py` -- runs every Streamlit page
  headlessly via `streamlit.testing.v1.AppTest`.
* `tests/test_mcp_server.py` -- exercises the FastMCP wiring +
  enforces the docstring convention.
* `tests/test_backup.py`, `tests/test_bootstrap.py`, etc.
* CI: `ruff check`, `ruff format --check`, `pytest -q` on every push.
