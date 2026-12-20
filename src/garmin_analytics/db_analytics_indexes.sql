-- Analytics-side indexes applied idempotently on first DB open.
-- garmin-health-data owns the base schema; this file only adds indexes
-- our analytics, dashboard, and MCP queries rely on. Each statement
-- is wrapped in IF NOT EXISTS so re-running is safe.
--
-- apply_analytics_indexes() in db.py runs each statement in its own
-- try/except so a column rename in a future upstream version skips
-- the corresponding index instead of breaking the dashboard. That also
-- means we can list BOTH the real-schema and test-fixture column
-- variants and let the irrelevant ones fall through silently.

-- Real schema (garmin-health-data v2.x): activity_type_key + timestamp.
CREATE INDEX IF NOT EXISTS idx_activity_type_key_start_ts
    ON activity(activity_type_key, start_ts);

-- Test fixture / older schemas: sport column.
CREATE INDEX IF NOT EXISTS idx_activity_sport_start_ts
    ON activity(sport, start_ts);

CREATE INDEX IF NOT EXISTS idx_activity_start_ts
    ON activity(start_ts);

CREATE INDEX IF NOT EXISTS idx_activity_user_id
    ON activity(user_id);

-- Real schema uses `timestamp`; fixture uses `ts`. Both variants are tried.
CREATE INDEX IF NOT EXISTS idx_heart_rate_user_timestamp
    ON heart_rate(user_id, timestamp);

CREATE INDEX IF NOT EXISTS idx_heart_rate_user_ts
    ON heart_rate(user_id, ts);

CREATE INDEX IF NOT EXISTS idx_stress_user_timestamp
    ON stress(user_id, timestamp);

CREATE INDEX IF NOT EXISTS idx_stress_user_ts
    ON stress(user_id, ts);

CREATE INDEX IF NOT EXISTS idx_body_battery_user_timestamp
    ON body_battery(user_id, timestamp);

CREATE INDEX IF NOT EXISTS idx_body_battery_user_ts
    ON body_battery(user_id, ts);

-- Single-account range scans without a user_id predicate.
CREATE INDEX IF NOT EXISTS idx_heart_rate_timestamp ON heart_rate(timestamp);
CREATE INDEX IF NOT EXISTS idx_stress_timestamp ON stress(timestamp);
CREATE INDEX IF NOT EXISTS idx_battery_timestamp ON body_battery(timestamp);
CREATE INDEX IF NOT EXISTS idx_respiration_timestamp ON respiration(timestamp);
CREATE INDEX IF NOT EXISTS idx_readiness_timestamp ON training_readiness(timestamp);
CREATE INDEX IF NOT EXISTS idx_heart_rate_ts ON heart_rate(ts);
CREATE INDEX IF NOT EXISTS idx_stress_ts ON stress(ts);
CREATE INDEX IF NOT EXISTS idx_battery_ts ON body_battery(ts);
CREATE INDEX IF NOT EXISTS idx_respiration_ts ON respiration(ts);

CREATE INDEX IF NOT EXISTS idx_training_load_user_date
    ON training_load(user_id, date);

CREATE INDEX IF NOT EXISTS idx_respiration_user_timestamp
    ON respiration(user_id, timestamp);

CREATE INDEX IF NOT EXISTS idx_respiration_user_ts
    ON respiration(user_id, ts);

CREATE INDEX IF NOT EXISTS idx_activity_ts_metric_aid_ts_name
    ON activity_ts_metric(activity_id, timestamp, name);

CREATE INDEX IF NOT EXISTS idx_activity_ts_metric_aid_name
    ON activity_ts_metric(activity_id, name);

CREATE INDEX IF NOT EXISTS idx_activity_ts_metric_downsampled_aid_name
    ON activity_ts_metric_downsampled(activity_id, name, bucket_ts);

CREATE INDEX IF NOT EXISTS idx_activity_weather_activity_id
    ON activity_weather(activity_id);

CREATE INDEX IF NOT EXISTS idx_activity_path_activity_id
    ON activity_path(activity_id);

CREATE INDEX IF NOT EXISTS idx_sleep_calendar_date
    ON sleep(calendar_date);

CREATE INDEX IF NOT EXISTS idx_training_readiness_user_timestamp
    ON training_readiness(user_id, timestamp);

