# Similar-activity matching

> How `find_similar_activities` decides what counts as "similar", and
> how to tune it for your training.

Source: [`src/garmin_analytics/similarity.py`](../src/garmin_analytics/similarity.py).

## Problem

"Compare this ride to similar past rides" is the most-asked question
of any training analyzer -- and the easiest one to get wrong.

Bad matching destroys the insight. A 30-minute indoor recovery spin
will look very fast at very low HR; a 4-hour gravel ride will look
slow at high HR. If you pool them into "Cycling" they cancel out and
your "trend" is just noise. The matcher has to filter aggressively
*and* loosen gracefully when no matches survive.

## Definition

A candidate activity is **similar** to a target when **all** of:

1. Same **sport family** (default; can opt out).
2. Distance within ±**10%** of the target.
3. Moving time within ±**15%** of the target.
4. Elevation gain within ±**25%** of the target -- *unless* both
   activities have < 50 m elevation, in which case "flat" treats them
   as comparable on the elevation axis.

Candidates that pass all three bands are **scored** with a weighted
distance:

```
score = 0.45 * distance_delta_pct
      + 0.30 * duration_delta_pct
      + 0.25 * elevation_delta_pct
```

Lower is better. The matcher returns up to `max_results=20` candidates
sorted ascending by score.

## Sport families

The matcher classifies (`sport`, `subSport`) pairs into one of seven
families, not the bare Garmin sport string. This is the single most
important quality lever -- a road-bike ride should not be compared to
an indoor trainer session, full stop.

| Family | Typical Garmin (sport, subSport) | Indoor? |
| --- | --- | --- |
| `road_cycling` | cycling/road, cycling/cyclocross, cycling/(default) | no |
| `gravel_cycling` | cycling/gravel, cycling/mountain | no |
| `indoor_cycling` | cycling/indoor_cycling, cycling/virtual_ride, cycling/spin | **yes** |
| `road_running` | running/street, running/track, running/(default) | no |
| `trail_running` | running/trail | no |
| `treadmill_running` | running/treadmill, running/indoor_running | **yes** |
| `other` | anything we don't have rules for | no |

Indoor families are flagged so other parts of the system can:

* skip the weather backfill (`weather.py` short-circuits indoor),
* prefer power/HR drift over GPS pace when comparing,
* avoid mixing indoor and outdoor sessions in side-by-side charts.

The full rule table lives in
[`sport_taxonomy.py`](../src/garmin_analytics/sport_taxonomy.py).

## Tuning knobs

Every band and every weight is overridable per call via the
`Tolerance` dataclass:

```python
from garmin_analytics.similarity import (
    Tolerance,
    find_similar_activities,
)

# Stricter: only really-close matches.
tight = Tolerance(
    distance_pct=0.05,
    elevation_pct=0.15,
    duration_pct=0.10,
)

# Looser: when training a brand-new distance and there's nothing close.
loose = Tolerance(
    distance_pct=0.20,
    elevation_pct=0.50,
    duration_pct=0.25,
)

# Weight distance more heavily than duration.
distance_heavy = Tolerance(
    weights={"distance": 0.70, "duration": 0.20, "elevation": 0.10},
)

results = find_similar_activities(conn, activity_id=1234, tolerance=tight)
```

You can also turn off the family filter:

```python
results = find_similar_activities(
    conn,
    activity_id=1234,
    match_on_family=False,   # rare; use only when you know why
)
```

This compares across sport families, which is almost always wrong
(road vs trail running by distance alone, indoor vs outdoor cycling by
duration alone). Use it for explicit cross-discipline questions like
"all my 90-minute sessions regardless of sport".

## Flat-activity special case

A 5 m elevation gain vs 2 m elevation gain is technically a 150%
difference -- it would fail the elevation band -- but both are
"basically flat" and meaningfully comparable. The matcher treats both
candidates as flat if their elevation gain is below
`tolerance.flat_elevation_m` (default 50 m) and assigns an elevation
delta of 0.0 to the score.

This means flat 5K race attempts compare cleanly even when one
recorded `0` and the other recorded `8 m` of elevation -- a common
GPS artifact difference.

## Weather context (when available)

Per the architecture, an `activity_weather` table is populated by
`weather.py` for outdoor GPS activities. The comparison side
(`compare_activities`, `Compare Similar` dashboard page) annotates each
returned similar activity with its temperature / humidity / wind, and
optionally shows a weather-adjusted pace column when the temperature
delta exceeds 5 °C. The matcher itself does **not** filter on weather
-- you'll see both the hot rides and the cold ones; the comparison
view explains why.

## Behavior when no matches survive

* If the target activity doesn't exist, returns `[]`.
* If the target has zero distance or zero moving time (data error),
  returns `[]` (no meaningful comparison possible).
* If candidates exist but none pass the bands, returns `[]`. The
  caller (dashboard / MCP tool) is expected to suggest loosening the
  tolerance -- the matcher does not silently widen bands.

## Performance

The matcher loads candidates from `activity` with a single query, then
scores in Python. With `activity(sport, start_ts)` and `activity(start_ts)`
indexes (applied by `db_analytics_indexes.sql` on first DB open), the
candidate query is fast even for warehouses with tens of thousands of
rows.

If you ever have > 100k activities, push the family + bands filter
into SQL.

## MCP surface

* `find_similar_activities(activity_id, tolerance=...)` -- the same
  algorithm, exposed as an MCP tool. The LLM passes a target
  `activity_id` and (optionally) custom tolerances.
* `compare_activities(ids=[...])` -- takes the IDs the matcher returned
  and produces a side-by-side metrics + deltas report including
  weather. See [mcp-tools.md](mcp-tools.md).
