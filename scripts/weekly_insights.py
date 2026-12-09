"""Weekly Garmin fitness insights helper.

Two modes, both designed to keep the Clawpilot weekly automation to a single
shell-permission grant per phase:

    python weekly_insights.py pull-data [--end-date YYYY-MM-DD]
        Pulls every block the LLM needs and prints a single JSON object on
        stdout. Includes pre-computed 7d-vs-prior-7d deltas, ACWR, HR-zone
        totals, 90-day rolling card values, and triggered flags.

    python weekly_insights.py write-entry < payload.json
        Reads a JSON payload from stdin describing the new entry, splices it
        into the insights HTML log above the most recent entry, optionally
        updates headline cards, validates well-formedness (best-effort), and
        fires the ai-float desktop notification. Prints a one-line summary.

The agent's job is reduced to: (1) call pull-data, (2) write prose for the
narrative sections, (3) call write-entry with the payload. No view/edit on
the OneDrive HTML file required.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import html as _html
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

INSIGHTS_HTML = Path(r"C:\Users\sdoll\OneDrive\garmin-fitness-insights.html")
AI_FLOAT_EXE = "ai-float.exe"
LOCAL_TZ = ZoneInfo("America/Los_Angeles")
MILES_PER_METER = 1.0 / 1609.344


# ---------------------------------------------------------------------------
# Mode 1: pull-data
# ---------------------------------------------------------------------------

def _avg(xs: list[float | int | None]) -> float | None:
    vals = [float(v) for v in xs if v is not None]
    return round(sum(vals) / len(vals), 2) if vals else None


def _consecutive_below(values: list[float | None], threshold: float) -> int:
    """Longest tail-run of values strictly below threshold."""
    run = 0
    best = 0
    for v in values:
        if v is None:
            run = 0
            continue
        if v < threshold:
            run += 1
            best = max(best, run)
        else:
            run = 0
    return best


def _bucket_by_hr_zone(zone_seconds: dict[str, float]) -> dict[str, float]:
    """Convert Garmin's per-activity zone seconds into Z1..Z5 minute buckets.

    The zone boundaries themselves are whatever is configured on the Garmin
    device/profile at recording time -- this helper only reshapes Garmin's
    ``hr_time_in_zone_N`` seconds into minutes and never re-derives zones.
    Changing zones in Garmin Connect is therefore picked up automatically for
    new activities, but is NOT retroactive for already-recorded ones.
    """
    return {
        "Z1": round((zone_seconds.get("hr_time_in_zone_1") or 0) / 60.0, 1),
        "Z2": round((zone_seconds.get("hr_time_in_zone_2") or 0) / 60.0, 1),
        "Z3": round((zone_seconds.get("hr_time_in_zone_3") or 0) / 60.0, 1),
        "Z4": round((zone_seconds.get("hr_time_in_zone_4") or 0) / 60.0, 1),
        "Z5": round((zone_seconds.get("hr_time_in_zone_5") or 0) / 60.0, 1),
    }


def pull_data(end_date: _dt.date | None = None) -> dict[str, Any]:
    """Run every fetch needed for the weekly review and return one payload.

    All DB access happens here so the agent never has to run a separate Python
    invocation. Imports are local because they touch the project virtualenv.
    """
    from garmin_mcp.tools.recovery_tools import sleep_summary, recovery_metrics
    from garmin_mcp.tools.fitness_tools import (
        fitness_trend,
        stress_trend,
        training_load_status,
    )
    from garmin_mcp.tools.activity_tools import recent_activities
    from garmin_mcp.tools.meta_tools import last_sync_status
    from garmin_analytics.config import load_config
    from garmin_analytics.db import open_read_only
    import sqlite3

    cfg = load_config()
    conn = open_read_only(cfg.db_path)
    raw_conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)

    today = end_date or _dt.datetime.now(LOCAL_TZ).date()
    week_end = today - _dt.timedelta(days=1)  # last complete day
    week_start = week_end - _dt.timedelta(days=6)
    prior_end = week_start - _dt.timedelta(days=1)
    prior_start = prior_end - _dt.timedelta(days=6)

    sync = last_sync_status(config=cfg)
    sleep14 = sleep_summary(conn, days=14)
    recov14 = recovery_metrics(conn, days=14)
    # CTL is a 42-day EWMA; short windows initialize from zero and understate
    # fitness. Match the dashboard/MCP default long-history basis.
    fit_trend = fitness_trend(conn, days=180)
    stress14 = stress_trend(conn, days=14)
    load_status = training_load_status(conn)
    activities = recent_activities(conn, n=25)["activities"]

    # ---- Sleep score 7d vs prior 7d -------------------------------------
    def _by_date_sleep() -> dict[str, dict]:
        return {n["calendar_date"]: n for n in sleep14["nights"]}

    sleep_by_date = _by_date_sleep()

    def _window_dates(start: _dt.date, end: _dt.date) -> list[str]:
        return [(start + _dt.timedelta(days=i)).isoformat()
                for i in range((end - start).days + 1)]

    last_dates = _window_dates(week_start, week_end)
    prior_dates = _window_dates(prior_start, prior_end)

    last_sleep = [sleep_by_date.get(d, {}).get("score_overall_value") for d in last_dates]
    prior_sleep = [sleep_by_date.get(d, {}).get("score_overall_value") for d in prior_dates]
    last_sleep_avg = _avg(last_sleep)
    prior_sleep_avg = _avg(prior_sleep)
    min_sleep = min([s for s in last_sleep if s is not None], default=None)

    # ---- HRV --------------------------------------------------------------
    hrv_by_date = {r["date"]: r["hrv_ms"] for r in recov14["hrv_trend"]}
    last_hrv = [hrv_by_date.get(d) for d in last_dates]
    prior_hrv = [hrv_by_date.get(d) for d in prior_dates]
    last_hrv_avg = _avg(last_hrv)
    prior_hrv_avg = _avg(prior_hrv)
    min_hrv = min([h for h in last_hrv if h is not None], default=None)

    # ---- Body battery wake -----------------------------------------------
    # The recovery_metrics helper's body_battery_wake has historically mapped
    # some days to the local-midnight value. For wake readiness, use the first
    # body-battery sample at/after the sleep row's end_ts instead.
    bb_by_date = {r["date"]: r["wake_level"] for r in recov14["body_battery_wake"]}
    cur_bb = raw_conn.cursor()
    cur_bb.execute(
        """
        SELECT s.calendar_date,
               (
                 SELECT b.value
                 FROM body_battery b
                 WHERE b.timestamp >= s.end_ts
                 ORDER BY b.timestamp
                 LIMIT 1
               ) AS wake_level
        FROM sleep s
        WHERE s.calendar_date BETWEEN ? AND ?
        """,
        (prior_start.isoformat(), week_end.isoformat()),
    )
    bb_by_date.update({d: v for d, v in cur_bb.fetchall() if v is not None})
    last_bb = [bb_by_date.get(d) for d in last_dates]
    prior_bb = [bb_by_date.get(d) for d in prior_dates]
    last_bb_avg = _avg(last_bb)
    prior_bb_avg = _avg(prior_bb)

    # ---- Fitness: CTL / ATL / TSB ----------------------------------------
    fit_days = fit_trend["days"]
    fit_idx = {d: i for i, d in enumerate(fit_days)}

    def _series_for(window: list[str], key: str) -> list[float | None]:
        return [fit_trend[key][fit_idx[d]] if d in fit_idx else None for d in window]

    last_atl = _series_for(last_dates, "atl")
    last_ctl = _series_for(last_dates, "ctl")
    last_tsb = _series_for(last_dates, "tsb")
    prior_atl = _series_for(prior_dates, "atl")
    prior_ctl = _series_for(prior_dates, "ctl")
    prior_tsb = _series_for(prior_dates, "tsb")

    atl_avg = _avg(last_atl)
    ctl_avg = _avg(last_ctl)
    tsb_avg = _avg(last_tsb)
    prior_atl_avg = _avg(prior_atl)
    prior_ctl_avg = _avg(prior_ctl)
    prior_tsb_avg = _avg(prior_tsb)

    latest = fit_trend["latest"]
    acwr = round(latest["atl"] / latest["ctl"], 2) if latest["ctl"] else None
    tsb_below40_run = _consecutive_below(last_tsb, -40)

    # ---- Activities in last 7d, classify by HR zone ----------------------
    week_activities = []
    for a in activities:
        # start_ts_local is YYYY-MM-DDTHH:MM:SS-07:00
        local_date = _dt.date.fromisoformat(a["start_ts_local"][:10])
        if week_start <= local_date <= week_end:
            week_activities.append(a)

    zone_totals = {z: 0.0 for z in ("Z1", "Z2", "Z3", "Z4", "Z5")}
    week_rides_runs = []
    weekly_load = 0.0
    for a in week_activities:
        sport = a.get("sport") or ""
        if sport in ("road_biking", "running", "cycling"):
            local_date = _dt.date.fromisoformat(a["start_ts_local"][:10])
            buckets = _bucket_by_hr_zone(a)
            for z, m in buckets.items():
                zone_totals[z] += m
            weekly_load += a.get("training_load") or 0.0
            week_rides_runs.append({
                "start_ts_local": a["start_ts_local"],
                "date_label": local_date.strftime("%a %m-%d"),
                "time_label": a["start_ts_local"][11:16],
                "sport": "Bike" if sport in ("road_biking", "cycling") else "Run",
                "distance_mi": round((a.get("distance") or 0) * MILES_PER_METER, 1),
                "duration_min": round((a.get("duration") or 0) / 60.0, 0),
                "avg_hr": a.get("avg_hr"),
                "max_hr": a.get("max_hr"),
                "training_load": round(a.get("training_load") or 0, 0),
                "zones_min": {k: round(v, 1) for k, v in buckets.items()},
                "elevation_gain_m": a.get("elevation_gain"),
            })

    # Prior week load for the same sports (from the same `activities` window)
    prior_week_load = 0.0
    for a in activities:
        local_date = _dt.date.fromisoformat(a["start_ts_local"][:10])
        if prior_start <= local_date <= prior_end:
            sport = a.get("sport") or ""
            if sport in ("road_biking", "running", "cycling"):
                prior_week_load += a.get("training_load") or 0.0

    zone_totals_round = {z: round(m, 1) for z, m in zone_totals.items()}
    gray_zone_heavy = zone_totals_round["Z3"] > (
        zone_totals_round["Z1"] + zone_totals_round["Z2"]
    )

    # ---- 90-day rolling headline cards -----------------------------------
    cur = raw_conn.cursor()
    anchor = today.isoformat()
    cur.execute(
        """
        SELECT
          COALESCE(SUM(CASE WHEN activity_type_key='road_biking' THEN distance ELSE 0 END), 0) AS bike_m,
          COALESCE(SUM(CASE WHEN activity_type_key='road_biking' THEN duration ELSE 0 END), 0)/3600.0 AS bike_h,
          COUNT(CASE WHEN activity_type_key='road_biking' THEN 1 END) AS bike_n,
          MAX(max_hr) AS max_hr_overall
        FROM activity
        WHERE date(substr(start_ts, 1, 10)) >= date(?, '-90 day')
        """,
        (anchor,),
    )
    bike_m_90, bike_h_90, bike_n_90, max_hr_90 = cur.fetchone()
    cur.execute(
        "SELECT AVG(sleep_time_seconds)/3600.0 FROM sleep WHERE calendar_date >= date(?, '-90 day')",
        (anchor,),
    )
    (sleep_h_90,) = cur.fetchone()

    # ---- Flag computation -------------------------------------------------
    flags = []
    if last_sleep_avg is not None and prior_sleep_avg is not None and (
        prior_sleep_avg - last_sleep_avg
    ) > 5:
        flags.append({
            "code": "SLEEP_AVG_DROP",
            "detail": f"7d avg sleep score dropped {round(prior_sleep_avg - last_sleep_avg, 1)} pts ({prior_sleep_avg} -> {last_sleep_avg}).",
        })
    if min_sleep is not None and min_sleep < 60:
        flags.append({
            "code": "SLEEP_LOW_NIGHT",
            "detail": f"Single night sleep score {min_sleep} (< 60).",
        })
    if last_hrv_avg is not None and prior_hrv_avg is not None and (
        prior_hrv_avg - last_hrv_avg
    ) > 3:
        flags.append({
            "code": "HRV_AVG_DROP",
            "detail": f"7d avg HRV dropped {round(prior_hrv_avg - last_hrv_avg, 1)} ms ({prior_hrv_avg} -> {last_hrv_avg}).",
        })
    if last_hrv_avg is not None and last_hrv_avg < 35:
        flags.append({
            "code": "HRV_LOW",
            "detail": f"7d avg HRV {last_hrv_avg} ms (< 35).",
        })
    if tsb_below40_run > 3 and atl_avg is not None and prior_atl_avg is not None and atl_avg >= prior_atl_avg:
        flags.append({
            "code": "TSB_PERSISTENT_NEG",
            "detail": f"TSB stayed below -40 for {tsb_below40_run} consecutive days while ATL climbed.",
        })
    elif tsb_below40_run >= 7:
        flags.append({
            "code": "TSB_WEEK_BELOW40",
            "detail": f"TSB below -40 every day of the last 7 (run = {tsb_below40_run}).",
        })
    if acwr is not None and (acwr < 0.8 or acwr > 1.3):
        flags.append({
            "code": "ACWR_OUT_OF_BAND",
            "detail": f"ACWR (ATL/CTL) = {acwr}, outside 0.8-1.3 band.",
        })
    if gray_zone_heavy:
        flags.append({
            "code": "GRAY_ZONE_HEAVY",
            "detail": f"Z3 {zone_totals_round['Z3']} min > Z1+Z2 {round(zone_totals_round['Z1']+zone_totals_round['Z2'],1)} min.",
        })

    payload = {
        "anchor_date": today.isoformat(),
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "prior_start": prior_start.isoformat(),
        "prior_end": prior_end.isoformat(),
        "sync": sync,
        "sleep": {
            "last7_avg": last_sleep_avg,
            "prior7_avg": prior_sleep_avg,
            "delta": round((last_sleep_avg or 0) - (prior_sleep_avg or 0), 2)
            if last_sleep_avg is not None and prior_sleep_avg is not None else None,
            "min_score": min_sleep,
            "last7_scores": dict(zip(last_dates, last_sleep)),
            "prior7_scores": dict(zip(prior_dates, prior_sleep)),
            "nights": sleep14["nights"],
        },
        "hrv": {
            "last7_avg": last_hrv_avg,
            "prior7_avg": prior_hrv_avg,
            "delta": round((last_hrv_avg or 0) - (prior_hrv_avg or 0), 2)
            if last_hrv_avg is not None and prior_hrv_avg is not None else None,
            "min": min_hrv,
            "last7": dict(zip(last_dates, last_hrv)),
        },
        "body_battery_wake": {
            "last7_avg": last_bb_avg,
            "prior7_avg": prior_bb_avg,
            "last7": dict(zip(last_dates, last_bb)),
        },
        "training_load": {
            "latest": latest,
            "acwr": acwr,
            "atl_avg_last7": atl_avg,
            "ctl_avg_last7": ctl_avg,
            "tsb_avg_last7": tsb_avg,
            "atl_avg_prior7": prior_atl_avg,
            "ctl_avg_prior7": prior_ctl_avg,
            "tsb_avg_prior7": prior_tsb_avg,
            "tsb_consecutive_below_neg40": tsb_below40_run,
            "weekly_tl_last7_bike_run": round(weekly_load, 0),
            "weekly_tl_prior7_bike_run": round(prior_week_load, 0),
            "garmin_status_code": load_status.get("status"),
        },
        "hr_zones_week": {
            "minutes": zone_totals_round,
            "gray_zone_heavy": gray_zone_heavy,
        },
        "stress14": stress14,
        "week_activities": week_rides_runs,
        "headline_90d": {
            "bike_mi": round((bike_m_90 or 0) * MILES_PER_METER, 0),
            "bike_h": round(bike_h_90 or 0, 0),
            "bike_n": bike_n_90,
            "max_hr": int(max_hr_90) if max_hr_90 else None,
            "sleep_h_avg": round(sleep_h_90 or 0, 1),
        },
        "flags": flags,
    }
    return payload


# ---------------------------------------------------------------------------
# Mode 2: write-entry
# ---------------------------------------------------------------------------

ENTRY_INSERT_ANCHOR = re.compile(
    r'(\n    </section>\n\n)(    <article class="entry")',
    re.MULTILINE,
)
HEADLINE_GRID_ANCHOR = re.compile(
    r'<section class="grid" aria-label="Current headline metrics">(.*?)</section>',
    re.DOTALL,
)
HEADER_PILL_ANCHOR = re.compile(
    r'<span class="pill">Current entry: [^<]+</span>'
)


def _esc(s: str) -> str:
    return _html.escape(s, quote=False)


def _render_findings(items: list[dict[str, str]]) -> str:
    out = []
    for it in items:
        title = _esc(it.get("title", ""))
        body = _esc(it.get("body", ""))
        out.append(
            f'          <li class="finding">\n'
            f'            <strong>{title}</strong>\n'
            f'            <span>{body}</span>\n'
            f'          </li>'
        )
    return "\n".join(out)


def _render_zone_rows(rows: list[dict[str, Any]], total: dict[str, Any]) -> str:
    out = []
    for r in rows:
        out.append(
            "            <tr>\n"
            f"              <td>{_esc(r['date_label'])}</td>\n"
            f"              <td>{_esc(r['sport'])}</td>\n"
            f"              <td>{_esc(r['dist_dur'])}</td>\n"
            f"              <td>{_esc(str(r.get('avg_hr', '-')))}</td>\n"
            f"              <td>{r['Z1']}</td>\n"
            f"              <td>{r['Z2']}</td>\n"
            f"              <td>{r['Z3']}</td>\n"
            f"              <td>{r['Z4']}</td>\n"
            f"              <td>{r['Z5']}</td>\n"
            f"              <td>{_esc(str(r.get('tl', '-')))}</td>\n"
            "            </tr>"
        )
    out.append(
        "            <tr>\n"
        "              <td><strong>Week total</strong></td>\n"
        "              <td>-</td>\n"
        f"              <td>{_esc(total['dist_dur'])}</td>\n"
        "              <td>-</td>\n"
        f"              <td><strong>{total['Z1']}</strong></td>\n"
        f"              <td><strong>{total['Z2']}</strong></td>\n"
        f"              <td><strong>{total['Z3']}</strong></td>\n"
        f"              <td><strong>{total['Z4']}</strong></td>\n"
        f"              <td><strong>{total['Z5']}</strong></td>\n"
        f"              <td><strong>{total['tl']}</strong></td>\n"
        "            </tr>"
    )
    return "\n".join(out)


def _build_entry_html(p: dict[str, Any]) -> str:
    iso = p["entry_iso_timestamp"]
    pill = p["entry_pill_timestamp"]
    eyebrow = _esc(p["eyebrow"])
    headline = _esc(p["headline"])
    exec_summary = _esc(p["exec_summary"])
    patterns = _render_findings(p["patterns"])
    zones_table = _render_zone_rows(p["zone_rows"], p["zone_total"])
    recs = _render_findings(p["recommendations"])
    watch = _esc(p["watch_for_next_week"])

    return (
        f'    <article class="entry" data-analysis-timestamp="{iso}">\n'
        f'      <div class="entry-header">\n'
        f'        <div>\n'
        f'          <p class="eyebrow">{eyebrow}</p>\n'
        f'          <h2>{headline}</h2>\n'
        f'        </div>\n'
        f'        <div class="timestamp">{_esc(pill)}</div>\n'
        f'      </div>\n\n'
        f'      <section class="section">\n'
        f'        <h3>Executive summary</h3>\n'
        f'        <p class="muted">\n'
        f'          {exec_summary}\n'
        f'        </p>\n'
        f'      </section>\n\n'
        f'      <section class="section">\n'
        f'        <h3>Patterns spotted</h3>\n'
        f'        <ul class="finding-list">\n'
        f'{patterns}\n'
        f'        </ul>\n'
        f'      </section>\n\n'
        f'      <section class="section">\n'
        f'        <h3>HR-zone breakdown for the week (bike + run, minutes)</h3>\n'
        f'        <table aria-label="Week heart-rate zone breakdown">\n'
        f'          <thead>\n'
        f'            <tr>\n'
        f'              <th>Date (PDT)</th>\n'
        f'              <th>Sport</th>\n'
        f'              <th>Dist / Dur</th>\n'
        f'              <th>Avg HR</th>\n'
        f'              <th>Z1</th>\n'
        f'              <th>Z2</th>\n'
        f'              <th>Z3</th>\n'
        f'              <th>Z4</th>\n'
        f'              <th>Z5</th>\n'
        f'              <th>TL</th>\n'
        f'            </tr>\n'
        f'          </thead>\n'
        f'          <tbody>\n'
        f'{zones_table}\n'
        f'          </tbody>\n'
        f'        </table>\n'
        f'      </section>\n\n'
        f'      <section class="section">\n'
        f'        <h3>Week-ahead recommendations</h3>\n'
        f'        <ul class="finding-list">\n'
        f'{recs}\n'
        f'        </ul>\n'
        f'      </section>\n\n'
        f'      <section class="section">\n'
        f'        <h3>Watch for next week</h3>\n'
        f'        <p class="muted">\n'
        f'          {watch}\n'
        f'        </p>\n'
        f'      </section>\n'
        f'    </article>\n\n'
    )


def _maybe_update_cards(html_text: str, cards: list[dict[str, str]] | None) -> tuple[str, int]:
    """Replace the four headline-grid cards with the supplied list (4 items).

    If `cards` is None or empty, no update. Returns (new_html, n_updated).
    """
    if not cards:
        return html_text, 0
    if len(cards) != 4:
        raise ValueError("headline_cards, if provided, must have exactly 4 entries")

    new_grid_inner = "\n".join(
        f'      <article class="card">\n'
        f'        <div class="metric">{_esc(c["metric"])}</div>\n'
        f'        <p class="label">{_esc(c["label"])}</p>\n'
        f'      </article>'
        for c in cards
    )
    new_grid = (
        '<section class="grid" aria-label="Current headline metrics">\n'
        f'{new_grid_inner}\n    </section>'
    )
    new_html, n = HEADLINE_GRID_ANCHOR.subn(new_grid, html_text, count=1)
    return new_html, n


def _update_header_pill(html_text: str, pill_ts: str) -> str:
    return HEADER_PILL_ANCHOR.sub(
        f'<span class="pill">Current entry: {_esc(pill_ts)}</span>',
        html_text,
        count=1,
    )


def _validate_html(path: Path) -> str:
    """Best-effort sanity checks. Returns 'ok' or a short warning string."""
    text = path.read_text(encoding="utf-8")
    if "</html>" not in text[-200:]:
        return "WARN: file does not end with </html>"
    if text.count("<article") < 2:
        return "WARN: fewer than 2 <article> elements remain"
    return "ok"


def _notify(icon: str, title: str, message: str) -> str:
    if shutil.which(AI_FLOAT_EXE) is None:
        return "ai-float.exe not on PATH; skipped notification."
    try:
        proc = subprocess.run(
            [AI_FLOAT_EXE, "send", "--icon", icon, "--title", title, message],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return f"ai-float exit {proc.returncode}: {proc.stderr.strip()[:200]}"
        return "notified"
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        return f"ai-float failed: {exc}"


def write_entry(payload: dict[str, Any]) -> dict[str, Any]:
    """Splice a new entry into the HTML, validate, and notify. Idempotent on iso ts."""
    required = {
        "entry_iso_timestamp",
        "entry_pill_timestamp",
        "eyebrow",
        "headline",
        "exec_summary",
        "patterns",
        "zone_rows",
        "zone_total",
        "recommendations",
        "watch_for_next_week",
        "notify_icon",
        "notify_message",
    }
    missing = required - payload.keys()
    if missing:
        raise ValueError(f"payload missing required keys: {sorted(missing)}")

    if not INSIGHTS_HTML.exists():
        raise FileNotFoundError(f"insights HTML not found: {INSIGHTS_HTML}")

    text = INSIGHTS_HTML.read_text(encoding="utf-8")

    # Idempotency guard: refuse if this iso timestamp is already present.
    iso = payload["entry_iso_timestamp"]
    if f'data-analysis-timestamp="{iso}"' in text:
        return {
            "status": "noop",
            "reason": f"entry with timestamp {iso} already present; skipping splice.",
            "validation": _validate_html(INSIGHTS_HTML),
            "notify": "skipped (noop)",
        }

    entry_html = _build_entry_html(payload)
    new_text, n = ENTRY_INSERT_ANCHOR.subn(
        lambda m: m.group(1) + entry_html + m.group(2),
        text,
        count=1,
    )
    if n != 1:
        raise RuntimeError(
            "insert anchor not found. Expected '</section>\\n\\n    <article class=\"entry\"' "
            "immediately after the headline grid."
        )

    cards = payload.get("headline_cards")
    new_text, cards_updated = _maybe_update_cards(new_text, cards)
    new_text = _update_header_pill(new_text, payload["entry_pill_timestamp"])

    # Backup before overwrite.
    backup = INSIGHTS_HTML.with_suffix(".html.bak")
    backup.write_bytes(INSIGHTS_HTML.read_bytes())
    INSIGHTS_HTML.write_text(new_text, encoding="utf-8")

    validation = _validate_html(INSIGHTS_HTML)
    notify = _notify(
        payload["notify_icon"],
        "Weekly Garmin Review",
        payload["notify_message"],
    )
    return {
        "status": "ok",
        "entry_iso_timestamp": iso,
        "headline_cards_updated": cards_updated,
        "validation": validation,
        "notify": notify,
        "html_path": str(INSIGHTS_HTML),
        "backup_path": str(backup),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)

    p_pull = sub.add_parser("pull-data", help="Print analysis JSON to stdout.")
    p_pull.add_argument("--end-date", help="YYYY-MM-DD anchor; defaults to today.")

    p_write = sub.add_parser(
        "write-entry",
        help="Read JSON payload from stdin (or --payload-file), splice + notify.",
    )
    p_write.add_argument("--payload-file", help="Path to JSON file instead of stdin.")

    args = parser.parse_args(argv)

    if args.mode == "pull-data":
        end = _dt.date.fromisoformat(args.end_date) if args.end_date else None
        payload = pull_data(end_date=end)
        json.dump(payload, sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
        return 0

    if args.mode == "write-entry":
        if args.payload_file:
            raw = Path(args.payload_file).read_text(encoding="utf-8")
        else:
            raw = sys.stdin.read()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(f"ERROR: payload is not valid JSON: {exc}", file=sys.stderr)
            return 2
        try:
            result = write_entry(payload)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 3
        json.dump(result, sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
