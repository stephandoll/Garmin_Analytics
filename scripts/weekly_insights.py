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
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from garmin_analytics.config import Config, load_config
from garmin_analytics.db import read_only_connection
from garmin_analytics.queries import activities_in_range
from garmin_analytics.recovery import recovery_metrics, sleep_summary
from garmin_analytics.sport_taxonomy import classify
from garmin_analytics.timeutil import day_range, iter_days, local_iso, local_today
from garmin_analytics.units import meters_to, meters_to_elev
from garmin_mcp.tools.fitness_tools import fitness_trend, stress_trend, training_load_status
from garmin_mcp.tools.meta_tools import last_sync_status

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

AI_FLOAT_EXE = "ai-float.exe"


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
    """Compare the two complete local weeks preceding the anchor date."""
    cfg = load_config()
    today = end_date or local_today(cfg)
    week_end = today - _dt.timedelta(days=1)  # last complete day
    week_start = week_end - _dt.timedelta(days=6)
    prior_end = week_start - _dt.timedelta(days=1)
    prior_start = prior_end - _dt.timedelta(days=6)

    with read_only_connection(cfg) as conn:
        nights = sleep_summary(conn, days=90, end_date=week_end, config=cfg)["nights"]
        recovery = recovery_metrics(conn, days=14, end_date=week_end, config=cfg)
        trend = fitness_trend(conn, days=14, end_date=week_end, config=cfg)
        stress = stress_trend(conn, days=14, end_date=week_end, config=cfg)
        status = training_load_status(conn, end_date=week_end, config=cfg)
        activities = [
            dict(row)
            for row in activities_in_range(
                conn,
                start=day_range(today - _dt.timedelta(days=90), cfg)[0],
                end=day_range(today, cfg)[0],
                config=cfg,
            )
        ]
    dates = [d.isoformat() for d in iter_days(prior_start, week_end)]
    sleep_by_date = {_field(n, "calendar_date", "sleep_date", "date", "day"): n for n in nights}
    scores = {
        d: _field(n, "score_overall_value", "score", "sleep_score", "overall_score")
        for d, n in sleep_by_date.items()
    }
    sleep = _weekly_stats(scores, dates)
    sleep["nights"] = [sleep_by_date[d] for d in reversed(dates) if d in sleep_by_date]
    sleep["last7_scores"] = sleep.pop("last7")
    sleep["prior7_scores"] = sleep.pop("prior7")
    sleep["min_score"] = sleep.pop("min")
    hr = _weekly_stats({r["date"]: r["hrv_ms"] for r in recovery["hrv_trend"]}, dates)
    battery = _weekly_stats(
        {r["date"]: r["wake_level"] for r in recovery["body_battery_wake"]}, dates
    )
    rides, zones, weekly_load, prior_load = _recent_activities(activities, cfg, week_start)
    training = _load_summary(trend, status, weekly_load, prior_load)
    return {
        "anchor_date": today.isoformat(),
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "prior_start": prior_start.isoformat(),
        "prior_end": prior_end.isoformat(),
        "sync": last_sync_status(config=cfg),
        "sleep": sleep,
        "hrv": hr,
        "body_battery_wake": battery,
        "training_load": training,
        "hr_zones_week": zones,
        "stress14": stress,
        "week_activities": rides,
        "headline_90d": _headline(activities, nights, cfg),
        "flags": _flags(sleep, hr, training, zones),
        "units": {"distance": cfg.units.distance, "elevation": cfg.units.elevation},
    }


def _field(row: dict, *keys: str) -> Any:
    return next((row[key] for key in keys if row.get(key) is not None), None)


def _weekly_stats(values: dict, dates: list[str]) -> dict[str, Any]:
    last = {d: values.get(d) for d in dates[7:]}
    prior = {d: values.get(d) for d in dates[:7]}
    current, previous = _avg(list(last.values())), _avg(list(prior.values()))
    return {
        "last7_avg": current,
        "prior7_avg": previous,
        "last7": last,
        "prior7": prior,
        "delta": round(current - previous, 2)
        if current is not None and previous is not None
        else None,
        "min": min((v for v in last.values() if v is not None), default=None),
    }


def _load_summary(trend: dict, status: dict, weekly_load: float, prior_load: float) -> dict:
    latest = trend["latest"]
    out = {
        "latest": latest,
        "acwr": round(latest["atl"] / latest["ctl"], 2) if latest["ctl"] else None,
        "tsb_consecutive_below_neg40": _consecutive_below(trend["tsb"][-7:], -40),
        "weekly_tl_last7_bike_run": round(weekly_load, 0),
        "weekly_tl_prior7_bike_run": round(prior_load, 0),
        "garmin_status_code": status.get("status"),
    }
    for key in ("ctl", "atl", "tsb"):
        out[f"{key}_avg_last7"] = _avg(trend[key][-7:])
        out[f"{key}_avg_prior7"] = _avg(trend[key][:-7])
    return out


def _recent_activities(
    activities: list[dict], cfg: Config, week_start: _dt.date
) -> tuple[list, dict, float, float]:
    zone_totals = {z: 0.0 for z in ("Z1", "Z2", "Z3", "Z4", "Z5")}
    week_rides_runs = []
    weekly_load = 0.0
    prior_week_load = 0.0
    for a in reversed(activities):
        local = local_iso(a["start_ts"], cfg)
        local_date = _dt.date.fromisoformat(local[:10])
        sport = classify(a["sport"], a.get("sub_sport")).base_sport
        if sport not in {"cycling", "running"}:
            continue
        if week_start - _dt.timedelta(days=7) <= local_date < week_start:
            prior_week_load += a.get("training_load") or 0.0
        if local_date >= week_start:
            buckets = _bucket_by_hr_zone(a)
            for z, m in buckets.items():
                zone_totals[z] += m
            weekly_load += a.get("training_load") or 0.0
            week_rides_runs.append(
                {
                    "start_ts_local": local,
                    "date_label": local_date.strftime("%a %m-%d"),
                    "time_label": local[11:16],
                    "sport": "Bike" if sport == "cycling" else "Run",
                    f"distance_{cfg.units.distance}": round(
                        meters_to(a.get("distance") or 0, cfg.units.distance), 1
                    ),
                    "duration_min": round((a.get("duration") or 0) / 60.0, 0),
                    "avg_hr": a.get("avg_hr"),
                    "max_hr": a.get("max_hr"),
                    "training_load": round(a.get("training_load") or 0, 0),
                    "zones_min": {k: round(v, 1) for k, v in buckets.items()},
                    f"elevation_gain_{cfg.units.elevation}": meters_to_elev(
                        a["elevation_gain"], cfg.units.elevation
                    )
                    if a.get("elevation_gain") is not None
                    else None,
                }
            )

    zone_totals_round = {z: round(m, 1) for z, m in zone_totals.items()}
    gray_zone_heavy = zone_totals_round["Z3"] > (zone_totals_round["Z1"] + zone_totals_round["Z2"])

    return (
        week_rides_runs,
        {"minutes": zone_totals_round, "gray_zone_heavy": gray_zone_heavy},
        weekly_load,
        prior_week_load,
    )


def _headline(activities: list[dict], nights: list[dict], cfg: Config) -> dict:
    rides = [
        a for a in activities if classify(a["sport"], a.get("sub_sport")).base_sport == "cycling"
    ]
    meters = sum(a.get("distance") or 0 for a in rides)
    seconds = _avg(
        [
            _field(n, "sleep_time_seconds", "total_sleep_seconds", "total_seconds", "duration_sec")
            for n in nights
        ]
    )
    return {
        f"bike_{cfg.units.distance}": round(meters_to(meters, cfg.units.distance), 0),
        "bike_h": round(sum(a.get("duration") or 0 for a in rides) / 3600, 0),
        "bike_n": len(rides),
        "max_hr": max((a["max_hr"] for a in activities if a.get("max_hr")), default=None),
        "sleep_h_avg": round(seconds / 3600, 1) if seconds is not None else None,
    }


def _flags(sleep: dict, hr: dict, training: dict, zones: dict) -> list[dict]:
    last_sleep_avg, prior_sleep_avg, min_sleep = (
        sleep["last7_avg"],
        sleep["prior7_avg"],
        sleep["min_score"],
    )
    last_hrv_avg, prior_hrv_avg = hr["last7_avg"], hr["prior7_avg"]
    atl_avg, prior_atl_avg = training["atl_avg_last7"], training["atl_avg_prior7"]
    acwr, tsb_below40_run = training["acwr"], training["tsb_consecutive_below_neg40"]
    zone_totals_round, gray_zone_heavy = zones["minutes"], zones["gray_zone_heavy"]
    flags = []
    if (
        last_sleep_avg is not None
        and prior_sleep_avg is not None
        and (prior_sleep_avg - last_sleep_avg) > 5
    ):
        flags.append(
            {
                "code": "SLEEP_AVG_DROP",
                "detail": f"7d avg sleep score dropped {round(prior_sleep_avg - last_sleep_avg, 1)} pts ({prior_sleep_avg} -> {last_sleep_avg}).",
            }
        )
    if min_sleep is not None and min_sleep < 60:
        flags.append(
            {
                "code": "SLEEP_LOW_NIGHT",
                "detail": f"Single night sleep score {min_sleep} (< 60).",
            }
        )
    if (
        last_hrv_avg is not None
        and prior_hrv_avg is not None
        and (prior_hrv_avg - last_hrv_avg) > 3
    ):
        flags.append(
            {
                "code": "HRV_AVG_DROP",
                "detail": f"7d avg HRV dropped {round(prior_hrv_avg - last_hrv_avg, 1)} ms ({prior_hrv_avg} -> {last_hrv_avg}).",
            }
        )
    if last_hrv_avg is not None and last_hrv_avg < 35:
        flags.append(
            {
                "code": "HRV_LOW",
                "detail": f"7d avg HRV {last_hrv_avg} ms (< 35).",
            }
        )
    if (
        tsb_below40_run > 3
        and atl_avg is not None
        and prior_atl_avg is not None
        and atl_avg >= prior_atl_avg
    ):
        flags.append(
            {
                "code": "TSB_PERSISTENT_NEG",
                "detail": f"TSB stayed below -40 for {tsb_below40_run} consecutive days while ATL climbed.",
            }
        )
    elif tsb_below40_run >= 7:
        flags.append(
            {
                "code": "TSB_WEEK_BELOW40",
                "detail": f"TSB below -40 every day of the last 7 (run = {tsb_below40_run}).",
            }
        )
    if acwr is not None and (acwr < 0.8 or acwr > 1.3):
        flags.append(
            {
                "code": "ACWR_OUT_OF_BAND",
                "detail": f"ACWR (ATL/CTL) = {acwr}, outside 0.8-1.3 band.",
            }
        )
    if gray_zone_heavy:
        flags.append(
            {
                "code": "GRAY_ZONE_HEAVY",
                "detail": f"Z3 {zone_totals_round['Z3']} min > Z1+Z2 {round(zone_totals_round['Z1'] + zone_totals_round['Z2'], 1)} min.",
            }
        )

    return flags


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
HEADER_PILL_ANCHOR = re.compile(r'<span class="pill">Current entry: [^<]+</span>')


def _esc(s: str) -> str:
    return _html.escape(s, quote=False)


def _render_findings(items: list[dict[str, str]]) -> str:
    out = []
    for it in items:
        title = _esc(it.get("title", ""))
        body = _esc(it.get("body", ""))
        out.append(
            f'          <li class="finding">\n'
            f"            <strong>{title}</strong>\n"
            f"            <span>{body}</span>\n"
            f"          </li>"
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


def _build_entry_html(p: dict[str, Any], *, timezone: str) -> str:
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
        f"        <div>\n"
        f'          <p class="eyebrow">{eyebrow}</p>\n'
        f"          <h2>{headline}</h2>\n"
        f"        </div>\n"
        f'        <div class="timestamp">{_esc(pill)}</div>\n'
        f"      </div>\n\n"
        f'      <section class="section">\n'
        f"        <h3>Executive summary</h3>\n"
        f'        <p class="muted">\n'
        f"          {exec_summary}\n"
        f"        </p>\n"
        f"      </section>\n\n"
        f'      <section class="section">\n'
        f"        <h3>Patterns spotted</h3>\n"
        f'        <ul class="finding-list">\n'
        f"{patterns}\n"
        f"        </ul>\n"
        f"      </section>\n\n"
        f'      <section class="section">\n'
        f"        <h3>HR-zone breakdown for the week (bike + run, minutes)</h3>\n"
        f'        <table aria-label="Week heart-rate zone breakdown">\n'
        f"          <thead>\n"
        f"            <tr>\n"
        f"              <th>Date ({_esc(timezone)})</th>\n"
        f"              <th>Sport</th>\n"
        f"              <th>Dist / Dur</th>\n"
        f"              <th>Avg HR</th>\n"
        f"              <th>Z1</th>\n"
        f"              <th>Z2</th>\n"
        f"              <th>Z3</th>\n"
        f"              <th>Z4</th>\n"
        f"              <th>Z5</th>\n"
        f"              <th>TL</th>\n"
        f"            </tr>\n"
        f"          </thead>\n"
        f"          <tbody>\n"
        f"{zones_table}\n"
        f"          </tbody>\n"
        f"        </table>\n"
        f"      </section>\n\n"
        f'      <section class="section">\n'
        f"        <h3>Week-ahead recommendations</h3>\n"
        f'        <ul class="finding-list">\n'
        f"{recs}\n"
        f"        </ul>\n"
        f"      </section>\n\n"
        f'      <section class="section">\n'
        f"        <h3>Watch for next week</h3>\n"
        f'        <p class="muted">\n'
        f"          {watch}\n"
        f"        </p>\n"
        f"      </section>\n"
        f"    </article>\n\n"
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
        f"      </article>"
        for c in cards
    )
    new_grid = (
        '<section class="grid" aria-label="Current headline metrics">\n'
        f"{new_grid_inner}\n    </section>"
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

    cfg = load_config()
    insights_path = cfg.resolve(cfg.paths.insights_html)
    if not insights_path.exists():
        raise FileNotFoundError(f"insights HTML not found: {insights_path}")

    text = insights_path.read_text(encoding="utf-8")

    # Idempotency guard: refuse if this iso timestamp is already present.
    iso = payload["entry_iso_timestamp"]
    if f'data-analysis-timestamp="{iso}"' in text:
        return {
            "status": "noop",
            "reason": f"entry with timestamp {iso} already present; skipping splice.",
            "validation": _validate_html(insights_path),
            "notify": "skipped (noop)",
        }

    entry_html = _build_entry_html(payload, timezone=cfg.user.timezone)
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
    backup = insights_path.with_suffix(".html.bak")
    backup.write_bytes(insights_path.read_bytes())
    insights_path.write_text(new_text, encoding="utf-8")

    validation = _validate_html(insights_path)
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
        "html_path": str(insights_path),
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
