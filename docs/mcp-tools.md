# Garmin Analytics MCP Tool Catalog

This is the source-of-truth catalog for every MCP tool exposed by
`garmin-mcp`. The docstrings in `src/garmin_mcp/server.py` mirror this
content; the docs here add **example prompts** and **example
responses** so a contributor (or a code-review LLM) can verify tool
behavior end-to-end.

> Analytics tools are **read-only**. The SQLite analytics connection is
> opened with `mode=ro` + `PRAGMA query_only=ON`, and a defense-in-depth
> SELECT-only allow-list rejects writes / DDL / `PRAGMA` /
> multi-statements at the safety layer (`src/garmin_mcp/safety.py`).
> Training-plan creation is the explicit exception: proposal is
> read-only, while creation/Garmin push-back is dry-run-first, disabled
> by default, and requires per-call confirmation for live Garmin writes.

## Conventions

Every tool docstring follows the same template:

```
One-sentence statement of EXACTLY what the tool returns.

Returns: shape of the response dict.
Args:
    name: type, range, units, default behavior.
Use when: 1-2 question patterns this tool is the right answer for.
Don't use when: pointer to a better tool for adjacent questions.
```

**Use the labeled display values when reporting measurements.** Activity
cards preserve raw fields such as `distance` and add `distance_m`, a
`units` map and user-preferred `display` values. For example, 1,609.344 m
is `{"value": 1.0, "unit": "mi"}` for miles. Telemetry keeps raw `value`
and `units` with converted `display_value` and `display_unit` where applicable.

**Intraday tools cap point counts at the lower of the requested limit,
`mcp.max_points_per_series` and 500** so a full
24-hour stream cannot blow the LLM context window. The actual
`grain_seconds` and `points` used is echoed back in the response so the
LLM can warn the user about resolution loss.

**Dates are `YYYY-MM-DD` in the configured local time zone**. Tool timestamps
use local ISO strings with an explicit offset, including the repeated hour
at the end of daylight saving. Activity `start_ts` and `end_ts` now report
local instants just like `start_ts_local` and `end_ts_local`. For absolute
comparisons use the corresponding `*_utc` fields. Raw `garmin_query` SQL
results retain the warehouse's native UTC and SI conventions.

---

## Meta

### `garmin_ping()`

Liveness probe.

- **Example prompt:** "ping the garmin server"
- **Example response:**
  ```json
  {"ok": true, "ts": "2026-06-01T08:14:22Z"}
  ```

### `garmin_version()`

Version stamps for debugging cross-machine drift.

- **Example prompt:** "what version of the garmin tooling is running?"
- **Example response:**
  ```json
  {"server": "0.1.0", "schema": "1", "garmin_health_data": "0.9.4"}
  ```

### `get_current_zones()`

HR + power zones and the FTP / max HR / LTHR they were derived from.

- **Example prompt:** "what are my current heart-rate and power zones?"
- **Example response:**
  ```json
  {
    "hr_zones": [
      {"zone": 1, "lower_bpm": 95, "upper_bpm": 132},
      {"zone": 2, "lower_bpm": 133, "upper_bpm": 152}
    ],
    "power_zones": [{"zone": 1, "lower_w": 0, "upper_w": 140}],
    "ftp_watts": 280,
    "max_hr_bpm": 188,
    "lthr_bpm": 168,
    "effective_date": "2026-04-01"
  }
  ```

### `last_sync_status()`

Lets the LLM warn the user when the warehouse may be stale.

- **Example prompt:** "is my data up to date?"
- **Example response:**
  ```json
  {"ts": "2026-06-01T05:30:00Z", "status": "ok",
   "duration_sec": 42.1, "latest_date": "2026-05-31", "err": null}
  ```

---

## Schema & safe SQL

### `garmin_schema()`

Lists every table with row count + columns. Call once per session, then
keep in mind when composing queries.

- **Example prompt:** "list the warehouse tables"
- **Example response (truncated):**
  ```json
  {"tables": [
    {"name": "activity", "row_count": 1284,
     "columns": [{"name": "id", "type": "INTEGER"}, {"name": "sport", "type": "TEXT"}]},
    {"name": "heart_rate", "row_count": 1_876_032, "columns": [...]}
  ]}
  ```

### `garmin_query(sql, params, max_rows=10000)`

Single-statement SELECT / WITH only. Multi-statements, writes, DDL,
`PRAGMA`, and `ATTACH` are rejected at the safety layer. 30 s
query-timeout watchdog interrupts runaway queries.

- **Example prompt:** "show me the avg HR per month over the last year"
- **Example response:**
  ```json
  {"columns": ["month", "avg_hr"],
   "rows": [["2025-06", 134.2], ["2025-07", 135.0]],
   "row_count": 12, "truncated": false,
   "sql": "SELECT strftime('%Y-%m', ts) AS month, AVG(value) AS avg_hr FROM heart_rate GROUP BY month",
   "params_used": []}
  ```

---

## Activities

### `recent_activities(sport=None, n=20)`

Newest-first activity summaries.

- **Example prompt:** "show me my last 10 rides"
- **Example response:**
  ```json
  {"activities": [
    {"id": 19284, "start_ts": "2026-05-30T00:14:00-07:00",
     "start_ts_utc": "2026-05-30T07:14:00+00:00",
     "sport": "cycling", "sub_sport": "road",
     "distance_m": 48230, "duration_s": 6240, "avg_hr": 142,
     "avg_power_w": 215, "training_load": 134, "elevation_gain_m": 612}
  ]}
  ```

### `get_activity(activity_id, include_laps=True)`

One activity's summary and optional laps with recorded units. No GPS dump -- call
`garmin_query` against `activity_path` if you need the polyline.

- **Example prompt:** "tell me about activity 19284"
- **Example response (truncated):**
  ```json
  {"activity": {"id": 19284, "sport": "cycling", "distance_m": 48230, ...},
   "laps": [{"lap_index": 1, "distance": 1000, "units": {"distance": "m"}}, ...]}
  ```

### `activity_intraday(activity_id, metrics=None, grain_seconds=None, target_points=500)`

Per-second telemetry, auto-downsampled. `metrics` defaults to heart rate,
power, cadence, speed and altitude. When the cap requires aggregation,
`grain_seconds=None` auto-picks by duration (<=2h -> 30s,
2-6h -> 60s, 6-24h -> 300s, >24h -> 900s). Hard-capped at 500 points
per metric.

- **Example prompt:** "show the HR and power curve for activity 19284"
- **Example response (truncated):**
  ```json
  {"activity_id": 19284, "series": {
     "heart_rate": {"grain_seconds": 30, "source": "raw", "points": 208,
       "truncated": true, "units": "bpm",
       "samples": [{"ts": "2026-05-30T00:14:00-07:00", "value": 96}, ...]}
   }}
  ```

---

## Daily intraday metrics (single day)

All return a payload with `grain_seconds`, `source`
(`'raw'|'downsampled'`), `points`, `truncated`, `units`, `samples` --
and are capped at 500 points.

### `daily_heart_rate(date)`

2-minute HR series. Units: `bpm`.

- **Example prompt:** "show me yesterday's heart rate"

### `daily_stress(date)`

3-minute stress series + zone minutes. Units: `stress_score (0-100)`.
Zones: `rest (0-25)`, `low (26-50)`, `medium (51-75)`, `high (76-100)`.

- **Example prompt:** "how stressed was I yesterday?"
- **Example response:**
  ```json
  {"metric": "stress", "grain_seconds": 180, "source": "raw",
   "points": 480, "truncated": false, "units": "0-100",
   "samples": [{"ts": "2026-05-31T00:00:00-07:00", "value": 22}, ...],
   "zones_minutes": {"rest": 612, "low": 480, "medium": 312, "high": 36}}
  ```

### `daily_body_battery(date)`

Charge/drain curve. Units: `pct (0-100)`.

`wake_value` is the nearest raw sample within 15 minutes of the recorded
sleep end, independent of curve smoothing/downsampling. The additive
`wake` object includes `wake_level`, `sleep_end_ts`, `sample_ts`, and
`status`; `sleep_end_ts_utc` and `sample_ts_utc` retain the UTC instants. It uses the same matching rules
as `recovery_metrics`, below.

### `daily_respiration(date)`

2-minute respiration series. Units: `breaths_per_minute`.

### `daily_steps_and_intensity(date)`

Daily totals for steps, floors climbed and moderate/vigorous intensity minutes.
Native step and floor intervals ending at midnight belong to the preceding day.

### `daily_snapshot(date)`

Packaged one-call dashboard summary (sleep, HRV, RHR, body battery
wake/sleep, training readiness, daily totals, last activity). No
high-resolution series -- call this BEFORE drilling into single
metrics.

`resting_hr` is recorded RHR in bpm (sleep first, legacy readiness
fallback), not the daily minimum or average heart rate.
`body_battery.wake_value` and `body_battery.wake` use the same raw,
sleep-end-aligned matching as `daily_body_battery`.

- **Example prompt:** "give me a summary of yesterday"

### `daily_intraday_overlay(date, metrics=None)`

Multi-metric series for cross-correlation. Align by instant, not array position. `metrics`
defaults to `[heart_rate, stress, body_battery]`. Each metric is
independently capped at 500 points.

- **Example prompt:** "how did my HR and stress move together yesterday?"

---

## Fitness & training

### `fitness_trend(days=180, end_date=None)`

CTL (chronic load, 42d EWMA), ATL (acute load, 7d EWMA), TSB (form =
CTL - ATL). Units: `training_load`.

- **Example prompt:** "is my fitness increasing?"
- **Example response (truncated):**
  ```json
  {"days": ["2025-12-04", "2025-12-05", ...],
   "ctl": [42.1, 42.4, ...], "atl": [38.2, 41.0, ...],
   "tsb": [3.9, 1.4, ...], "units": "training_load"}
  ```

### `weekly_fitness_summary(weeks=12, end_date=None)`

Per-week, per-sport rollups. Weeks anchored Monday in local time.

- **Example prompt:** "weekly run + ride distance for the last 8 weeks"

### `stress_trend(days=90, end_date=None)`

Daily mean stress + zone minutes over a window.

### `training_load_status(end_date=None)`

Returns `status` (Garmin's stored code or label), `as_of`, `acwr`,
`vo2max`, and `vo2max_cycling`. ACWR reads
`daily_acute_chronic_workload_ratio`, with legacy `acwr`/`load_ratio`
support. Generic/running VO2max reads `vo2_max_generic` (or legacy
`vo2_max`/`vo2max`/`value`); cycling reads `vo2_max_cycling` separately.
Each VO2max channel returns its latest positive measurement as
`{"value": 44.0, "as_of": "2026-10-29"}`, even if newer rows have null
values. An unavailable channel remains null, and cycling never
substitutes for generic/running. VO2max units are mL/kg/min.

`end_date` optionally limits all records to a local calendar date.
Use `fitness_trend` for computed CTL/ATL/TSB, not this tool.

- **Example prompt:** "what's my current training status?"

### `training_recommendation_context(days=14, end_date=None)`

Evidence bundle for the LLM to recommend training. Returns `activities`,
`activity_count`, `training_load_latest`, `training_status`, and
`recovery` (the `recovery_metrics` payload), together with the window
dates. Status and recovery respect the evidence window's end date.
The LLM produces the recommendation; the tool does not
contain medical or coaching opinion.

- **Example prompt:** "what should I do tomorrow to build endurance?"

### `propose_training_plan(goal, sport="auto", start_date=None, weeks=8, days_per_week=4, available_days=None, long_day=None, experience_level="intermediate", event_date=None, event_distance_m=None, constraints=None, evidence_days=30, end_date=None)`

Read-only proposal tool for guided agentic workflows. Returns a
structured plan suggestion with `review_required=true`, evidence,
warnings, week blocks, workouts, units, and Garmin-export-normalized
workout data. The agent should show this to the user before calling any
side-effecting tool.

The evidence window ends on the selected local date. Supply enough
available weekdays for the requested sessions and choose an event in the
last plan week or the day immediately after. No workouts are scheduled on
or after the event.

- **Example prompt:** "Propose an 8-week cycling endurance plan for me
  to review."

### `create_training_plan(plan, create_local=True, push_to_garmin=False, dry_run=True, confirm=False, allow_partial=False)`

Side-effecting creation tool for a reviewed plan. By default it dry-runs
local artifact creation and Garmin operations. Live Garmin Connect
writes require `push_to_garmin=true`, `dry_run=false`, `confirm=true`,
and `[training_plans] garmin_push_enabled = true`.

Check the destination `user_id` and the preview. Edits that leave a stale
`garmin_export` are rejected. Remove the obsolete export to rebuild from
reviewed workouts. Executable targets use individual heart-rate zones;
unsupported targets are reported before upload. An uploaded workout whose
scheduling failed is returned with `scheduled=false`. Keep the local
`receipts/` in the configured plan folder: retrying an identical request
uses the existing remote ID and skips completed operations.

- **Example prompt:** "Create the reviewed plan, dry-run the Garmin push,
  and show me what would be scheduled."

---

## Sleep & recovery

### `sleep_summary(days=30, end_date=None)`

Nightly: total/deep/light/REM/awake seconds, sleep score, avg HRV,
avg SpO2, avg respiration, and recorded resting HR when available.
Sleep fields retain their warehouse names (for example
`resting_heart_rate` in the current schema).

### `recovery_metrics(days=30, end_date=None)`

Returns `days`, `hrv_trend` (`date`, `hrv_ms`), `rhr_trend`
(`date`, `rhr_bpm`), and `body_battery_wake`. RHR prefers
`sleep.resting_heart_rate`, with `resting_hr`/`rhr` aliases and per-day
fallback to legacy readiness records.

Each wake row contains `date`, `wake_level` (0-100), `sleep_end_ts`,
`sample_ts`, and `status`. The longest sleep recorded for that local
calendar date supplies the wake instant; the nearest valid raw Body
Battery sample within **15 minutes before or after** it is selected.
Equal-distance ties choose the earlier sample. Matching uses UTC
instants, handles DST/offset timestamps, and may cross midnight.
Samples are matched to the sleep record's user.

No midnight, daily-average, or distant-sample fallback is used. Days
without a match remain in the wake series with null `wake_level` and
an explicit status: `missing_sleep`, `missing_sleep_end`,
`invalid_sleep_end`, `missing_body_battery`, `no_sample_near_wake`, or
`ambiguous_user`. Successful matches have status `matched`.
The daily tools, recommendation context, and training-plan evidence
share these rules.

- **Example prompt:** "am I recovered enough for a hard session today?"

---

## Similarity & comparison

### `find_similar_activities(activity_id, distance_pct=0.10, elevation_pct=0.25, duration_pct=0.15, max_results=20, match_on_family=True)`

Returns activities ranked best-first (lower score = closer). Default
matching is **sport-family** aware (`road_cycling`, `trail_running`,
etc.); set `match_on_family=False` to fall back to bare `sport`.
Activities with <50m elevation are matched on a flat threshold rather
than the percentage band.

- **Example prompt:** "find similar past rides to activity 19284"

### `compare_activities(activity_ids)`

Side-by-side for 2-5 activities including weather context and signed
deltas (latest minus earliest, with explicit units).

- **Example prompt:** "compare these three rides side-by-side"

---

## Cycling power

### `cycling_power_summary(activity_id, ftp_watts=None)`

NP / IF / TSS / work / peak intervals
(5s, 30s, 1min, 5min, 20min, 60min). Supply FTP if the current user
profile does not expose it. Insufficient coverage is reported as null,
not a zero effort; peaks never join samples across a recording gap.

- **Example prompt:** "how hard was activity 19284 in power terms?"

### `power_duration_curve(days=90, durations_sec=None, end_date=None)`

Rolling-N-day best power per duration. Default durations:
`[5, 30, 60, 300, 1200, 3600]`. Output arrays are index-aligned.

- **Example prompt:** "what's my best 20-min power in the last 90 days?"

---

## Records

### `list_personal_records(sport=None)`

All-time bests from the `personal_record` table.

- **Example prompt:** "what are my running PRs?"
- **Example response:**
  ```json
  {"records": [
    {"sport": "running", "category": "5K", "value": 1226.0,
     "unit": "seconds", "activity_id": 17012, "achieved_ts": "2025-09-14T15:30:00Z"}
  ]}
  ```

---

## Choosing the right tool

| User question | Right tool | Wrong tool |
| --- | --- | --- |
| "Give me a summary of yesterday" | `daily_snapshot(date)` | `daily_heart_rate` (too narrow) |
| "Is my fitness trending up?" | `fitness_trend(days=180)` | `training_load_status` (single point) |
| "What should I do tomorrow?" | `training_recommendation_context()` | `recent_activities` (just history) |
| "Draft a plan for review" | `propose_training_plan(...)` | `create_training_plan` (side effects) |
| "Create the reviewed plan" | `create_training_plan(plan, ...)` | `propose_training_plan` (draft only) |
| "How was my stress this week?" | `stress_trend(days=7)` | `daily_stress` (7 calls) |
| "Compare similar rides" | `find_similar_activities` then `compare_activities` | `recent_activities` + manual filter |
| "Show me the HR curve for ride X" | `activity_intraday(activity_id=X, metrics=['heart_rate'])` | `daily_heart_rate` (wrong scope) |
| "Custom join across sleep and runs" | `garmin_query(...)` | None of the above |

---

## Safety reference

- All write keywords (`INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`,
  `CREATE`, `REPLACE`, `TRUNCATE`, `VACUUM`, `ATTACH`, `DETACH`,
  `REINDEX`, `PRAGMA`, `ANALYZE`) are rejected at
  `garmin_mcp.safety.ensure_select_only`, even when buried inside
  block comments.
- Multi-statement payloads are rejected -- only one optional trailing
  `;` is permitted.
- `garmin_query` rows are capped at `max_rows` (default 10 000); the
  response sets `truncated: true` if more were available.
- Live Garmin training-plan writes are not SQL writes. They are gated by
  `[training_plans] garmin_push_enabled`, `dry_run=false`, and
  `confirm=true`; dry-run mode reports the intended operations without
  contacting Garmin Connect.
- All `garmin_query` runs enforce a 30 s timeout via SQLite
  `progress_handler` + `interrupt()` from a watchdog thread.
- `params` accepts only `str | int | float | bool | bytes | None`.
