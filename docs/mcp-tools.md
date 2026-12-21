# Garmin Analytics MCP Tool Catalog

`garmin-mcp` exposes the following tools over stdio. The signature headings
are checked against FastMCP's registered inputs. Examples use synthetic
data and may omit fields. Results can contain sensitive health data,
locations and paths. Only connect trusted clients; a client can forward
results to a remote model.

> Analytics tools are **read-only**. The SQLite analytics connection is
> opened with `mode=ro` + `PRAGMA query_only=ON`, and a defense-in-depth
> SELECT-only allow-list rejects writes / DDL / `PRAGMA` /
> multi-statements at the safety layer (`src/garmin_mcp/safety.py`).
> A plan proposal is read-only. Creation can write a local JSON file.
> Garmin uploads are off by default and require per-call confirmation.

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
  {"ok": true, "ts": "2026-06-01T08:14:22-07:00"}
  ```

### `garmin_version()`

Package versions for troubleshooting. Missing distribution metadata can
produce null values; `python` is not a reliable interpreter version.
Use `python --version` for that.

- **Example prompt:** "what version of the garmin tooling is running?"
- **Example response:**
  ```json
  {"garmin_analytics": "0.1.0", "garmin_health_data": "2.11.2", "fastmcp": "3.4.16", "python": null}
  ```

### `get_current_zones()`

Current profile values and derived zones. HR zones need both max HR and
LTHR; power zones need FTP. Unavailable zones are null.

- **Example prompt:** "what are my current heart-rate and power zones?"
- **Example response (excerpt):**
  ```json
  {
    "hr_zones": [
      {"zone": 2, "name": "Z2 Endurance", "low_bpm": 145, "high_bpm": 151}
    ],
    "ftp_watts": 250,
    "max_hr": 190,
    "lthr": 170,
    "effective_from": "user_profile (current)"
  }
  ```

### `last_sync_status()`

Reads `last_sync.json` beside the database. A missing or unreadable
status returns `{"present": false, "status": "missing", "ts": null}`.
A recent successful extraction need not mean optional enrichment succeeded.

- **Example prompt:** "is my data up to date?"
- **Example response:**
  ```json
  {"present": true, "ts": "2026-05-31T22:30:00-07:00",
   "ts_utc": "2026-06-01T05:30:00+00:00", "status": "ok",
   "duration_sec": 42.1, "latest_date": "2026-05-31", "err": null}
  ```

---

## Schema & safe SQL

### `garmin_schema()`

Lists non-internal tables (not views), their columns and row counts.
Check this before assuming a specific upstream schema.

- **Example prompt:** "list the warehouse tables"
- **Example response (truncated):**
  ```json
  {"table_count": 12, "tables": [
    {"name": "activity", "row_count": 5,
     "columns": [{"name": "id", "type": "INTEGER", "notnull": false, "pk": true}]}
  ]}
  ```

### `garmin_query(sql, params=None, max_rows=10000)`

Single-statement SELECT / WITH only. Multi-statements, writes, DDL,
`PRAGMA`, and `ATTACH` are rejected at the safety layer. Pass positional
bind values as a list. The wrapper caps rows and time; see the safety
reference below. The response does not echo SQL or parameters.

- **Example prompt:** "count my activities by sport"
- **Example response:**
  ```json
  {"columns": ["sport", "count"],
   "rows": [{"sport": "cycling", "count": 3}, {"sport": "running", "count": 2}],
   "row_count": 2, "truncated": false, "max_rows": 10000}
  ```

---

## Activities

### `recent_activities(sport=None, n=20)`

Newest-first activity summaries, with `n` clamped to 1-200. `sport` is
a case-insensitive match on the warehouse sport, not a family filter.

- **Example prompt:** "show me my last 10 rides"
- **Example response:**
  ```json
  {"activities": [
    {"id": 3, "start_ts": "2024-06-06T02:00:00-07:00",
     "start_ts_utc": "2024-06-06T09:00:00+00:00",
     "sport": "cycling", "sub_sport": "road",
     "distance_m": 40000, "duration_s": 5499, "avg_hr": 138,
     "avg_power_w": 200, "training_load": 66, "elevation_gain_m": 500}
  ]}
  ```

### `get_activity(activity_id, include_laps=True)`

One activity's summary and optional laps with recorded units. No GPS dump -- call
`garmin_query` against `activity_path` if you need the polyline.

- **Example prompt:** "tell me about activity 19284"
- **Example response (truncated):**
  ```json
  {"activity": {"id": 19284, "sport": "cycling", "distance_m": 48230},
   "laps": [{"lap_index": 1, "distance": 1000, "units": {"distance": "m"}}]}
  ```

### `activity_intraday(activity_id, metrics=None, grain_seconds=None, target_points=500)`

Activity telemetry, using stored downsampled data if necessary. `metrics`
defaults to heart rate, power, cadence, speed and altitude. For raw rows
over the cap, `grain_seconds=None` picks a starting width by duration
(<=2h -> 30s, 2-6h -> 60s, 6-24h -> 300s, >24h -> 900s). Buckets can
widen further to meet the point cap. Coordinates, if explicitly requested,
are sensitive.

- **Example prompt:** "show the HR and power curve for activity 19284"
- **Example response (truncated):**
  ```json
  {"activity_id": 19284, "series": {
     "heart_rate": {"grain_seconds": 30, "source": "raw", "points": 208,
       "truncated": true, "units": "bpm",
       "samples": [{"ts": "2026-05-30T00:14:00-07:00", "value": 96}]}
   }}
  ```

---

## Daily intraday metrics (single day)

The four single-metric curves return `grain_seconds`, `source`, `points`,
`truncated`, `units` and `samples`. Steps and snapshots are summaries,
not curves. Sampling rates below are typical, not guaranteed.

### `daily_heart_rate(date)`

2-minute HR series. Units: `bpm`.

- **Example prompt:** "show me yesterday's heart rate"

### `daily_stress(date)`

3-minute stress series + zone minutes. Units: `0-100`.
Zones: `rest (0-25)`, `low (26-50)`, `medium (51-75)`, `high (76-100)`.

- **Example prompt:** "how stressed was I yesterday?"
- **Example response:**
  ```json
  {"metric": "stress", "grain_seconds": 180, "source": "raw",
   "points": 480, "truncated": false, "units": "0-100",
   "samples": [{"ts": "2026-05-31T00:00:00-07:00", "value": 22}],
   "zones_minutes": {"rest": 612, "low": 480, "medium": 312, "high": 36}}
  ```

### `daily_body_battery(date)`

Charge/drain curve. Units: `0-100`.

`wake_value` is the nearest raw sample within 15 minutes of the recorded
sleep end, independent of curve smoothing/downsampling. The additive
`wake` object includes `wake_level`, `sleep_end_ts`, `sample_ts`, and
`status`; `sleep_end_ts_utc` and `sample_ts_utc` retain the UTC instants. It uses the same matching rules
as `recovery_metrics`, below.

### `daily_respiration(date)`

2-minute respiration series. Units: `brpm` (breaths per minute).

### `daily_steps_and_intensity(date)`

Daily totals for steps, floors climbed and moderate/vigorous intensity minutes.
Native step and floor intervals ending at midnight belong to the preceding day.

### `daily_snapshot(date)`

Packaged one-call dashboard summary (sleep, RHR, Body Battery at wake
and daily extremes, training readiness, daily totals, last activity). No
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
independently capped at 500 points. Check `errors` for unavailable metrics.

- **Example prompt:** "how did my HR and stress move together yesterday?"

---

## Fitness & training

### `fitness_trend(days=180, end_date=None)`

CTL (chronic load, 42d EWMA), ATL (acute load, 7d EWMA), TSB (form =
the previous day's CTL minus the previous day's ATL). Units: `training_load`.

- **Example prompt:** "is my fitness increasing?"
- **Example response (truncated):**
  ```json
  {"days": ["2025-12-04", "2025-12-05"],
   "ctl": [42.1, 42.4], "atl": [38.2, 41.0],
   "tsb": [2.8, 3.9], "units": "training_load"}
  ```

### `weekly_fitness_summary(weeks=12, end_date=None)`

Per-week, per-sport distances. Weeks start Monday in local time. The
query stops at `end_date`; `covered_end` is the last week's Sunday.

- **Example prompt:** "weekly run + ride distance for the last 8 weeks"

### `stress_trend(days=90, end_date=None)`

`rows` contains days with valid samples: `date`, `avg_stress`,
`rest_minutes`, `low_minutes`, `medium_minutes`, `high_minutes` and
`samples`. Minutes estimate observed coverage, not gaps.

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

### `create_training_plan(plan, create_local=True, push_to_garmin=False, dry_run=None, confirm=False, allow_partial=False)`

Omitting `dry_run` uses `[training_plans].default_dry_run` (shipped as
true). **Pass `dry_run=true` explicitly for a preview.** With dry run off,
`create_local=true` saves JSON without requiring `confirm`. This happens
before an optional Garmin push, so a failed push can leave a local file.
Live pushes additionally require `push_to_garmin=true`, `confirm=true`,
`[training_plans].garmin_push_enabled = true` and a matching account.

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
etc.); `match_on_family=False` removes the sport restriction entirely.
If both gains are below 50 m, the elevation delta is zero. Distance
and duration bands still apply.

- **Example prompt:** "find similar past rides to activity 19284"

### `compare_activities(activity_ids)`

Use a small list (typically 2-5 activities) for side-by-side summaries
with signed deltas (latest minus earliest, with explicit units). Weather
is optional. When presenting Open-Meteo readings, credit
[Open-Meteo](https://open-meteo.com/) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)).

- **Example prompt:** "compare these three rides side-by-side"

---

## Cycling power

### `cycling_power_summary(activity_id, ftp_watts=None)`

NP / IF / TSS / work / peak intervals
(5s, 30s, 1min, 5min, 20min, 60min). Supply FTP if the current user
profile does not expose it. Missing FTP returns an error; no samples
returns a note and `samples: 0`. Insufficient coverage yields null
metrics, not a zero effort; peaks never join samples across a recording gap.

- **Example prompt:** "how hard was activity 19284 in power terms?"

### `power_duration_curve(days=90, durations_sec=None, end_date=None)`

Rolling-N-day best power per duration. Default durations:
`[5, 30, 60, 300, 1200, 3600]`. Output arrays are index-aligned.

- **Example prompt:** "what's my best 20-min power in the last 90 days?"

---

## Records

### `list_personal_records(sport=None)`

Records from `v_personal_record`, newest first, with `count` and `by_sport`.

- **Example prompt:** "what are my running PRs?"
- **Example response:**
  ```json
  {"records": [
    {"sport": "running", "category": "5K", "value": 1226.0,
     "unit": "sec", "activity_id": 17012, "achieved_ts": "2025-09-14T08:30:00-07:00",
     "achieved_ts_utc": "2025-09-14T15:30:00+00:00"}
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

- `garmin_query` accepts a single read-only SELECT or WITH query, not
  writes or schema changes. Use positional `?` placeholders and a list
  of JSON scalar values. An empty result need not have `columns`;
  check `error` before interpreting an empty `rows` list.
- The effective row limit is the minimum of `max_rows`, the configured
  `mcp.max_rows_per_query` and 10,000. `truncated` reports extra rows.
  A watchdog calls SQLite's `interrupt()` after the shorter of
  `mcp.query_timeout_sec` and 30 seconds.
- Live Garmin training-plan writes are not SQL writes. They are gated by
  `push_to_garmin=true`, `[training_plans].garmin_push_enabled`, an
  effective `dry_run=false` and `confirm=true`. A dry run previews operations without
  contacting Garmin Connect.
