# Garmin Analytics

> Local-first, privacy-first analytics for Garmin Connect data. SQLite
> warehouse, Streamlit dashboard, and an MCP server so GitHub Copilot
> (CLI + VS Code) and Claude Desktop can answer questions about your
> fitness, sleep, stress, and training -- with analytics remaining local
> and Garmin Connect writes explicitly gated.

## What you get

```
            Garmin Connect (cloud)
                    |
                    | scripts/bash/sync.sh or scripts/sync.ps1
                    v
   +---------------------------------------+
   |   Local warehouse (git-ignored)       |
   |   - garmin_data.db   (SQLite, WAL)    |
   |   - garmin_files/    (raw FIT/TCX)    |
   +-----+----------------+----------------+
         |                |
         v                v
   Streamlit         FastMCP server
   dashboard         (stdio; mostly read-only,
   (localhost)       gated plan creation)
                           |
                          v
            Copilot CLI + VS Code + Claude Desktop
```

* **38-table SQLite warehouse** with full intraday 24-hour metrics
  (2-min HR, 3-min stress, 15-min steps, per-second activity telemetry)
  plus sleep, training load, personal records, body composition, race
  predictions, cycle tracking. See [docs/architecture.md](docs/architecture.md)
  for the full catalog.
* **Streamlit dashboard**: a status-first overview with training and recovery
  alerts, seven-day health averages and links to the relevant reports.
  [Seven destinations](#launch-the-dashboard) cover everything from intraday
  readings and comparable activities to route maps and event planning.
* **MCP server** with 30 tools that follow strict description
  discipline so LLMs pick the right tool for the question. Analytics
  tools are read-only; training-plan creation and Garmin push-back are
  explicit, dry-run-first, and gated. Full catalog:
  [docs/mcp-tools.md](docs/mcp-tools.md).
* **Backup + restore** as portable ZIP files to any local / OneDrive /
  external location. See [docs/backup-and-restore.md](docs/backup-and-restore.md).
* **Weather backfill** from Open-Meteo (no API key) so similar-ride
  comparisons can correct for temperature swings.

## First 5 minutes

### Prereqs

* Python 3.11+ (`python --version`); 3.12 recommended
* SQLite 3.35+ (`sqlite3 --version`)
* Git
* A Garmin Connect account (email + password; MFA supported)

### Linux setup

Use Python 3.12 or `uv` and Bash. The launchers use the checkout's
`.venv/bin` directly; no PowerShell, Windows executable or activation is
needed. For a **fresh** install:

```bash
./scripts/bash/bootstrap.sh --clients copilot
./scripts/bash/dashboard.sh
```

**Moving an existing warehouse?** Copy your TOML separately and use
`--restore-from` before the first sync. See the
[Linux migration and systemd instructions](docs/new-device-setup.md#linux).
Garmin login and MFA run in your terminal via `./scripts/bash/auth.sh`.
The dashboard and MCP server can use restored data without a login.

### Windows setup

```powershell
git clone <your-fork> Garmin_Analytics
cd Garmin_Analytics
.\scripts\bootstrap.ps1
```

The bootstrap wizard handles:

1. Creating `.venv` and installing the package with all extras
   (`dashboard`, `mcp`, `weather`, and Garmin workout push support).
2. Creating `garmin_analytics.toml` if missing (repo-relative data by default).
3. Restoring from a `*.zip` backup if supplied.
4. Garmin sign-in when needed for extraction (`garmin auth`).
5. Initial data load: full multi-year backfill, last-30-days quick
   start, or skip.
6. Registering the MCP server in the clients you have installed
   (Copilot CLI, VS Code, Claude Desktop).
7. (Optional) Registering Windows scheduled tasks for daily sync and
   weekly backup.
8. Running `scripts/doctor.ps1` to verify the install.

Add `-NonInteractive` to accept every default; useful for headless
reinstalls.

### Launch the dashboard

```powershell
.\scripts\dashboard.ps1
```

Opens [http://localhost:8501](http://localhost:8501). On an existing install,
update the dashboard extra with `python -m pip install -e ".[dashboard]"`
in the project environment (Python 3.11+, Streamlit 1.68+). Home still opens
at `/`; replace bookmarks to the old individual reports.

| Destination | What to look for |
| --- | --- |
| Overview | Today's status and alerts, seven-day averages, latest activity, selected-week review |
| Training | Fitness, fatigue and form (CTL/ATL/TSB), weekly distance, all-sport risk, zones and heart-rate drift |
| Performance | Adjusted pace/speed, weather and efficiency, comparable efforts, year-over-year progress, peaks and records |
| Recovery | Stress, resting HR, Body Battery, local-day streams and sleep analysis |
| Activities | Browse, map and compare a selected activity |
| Routes | Density map and ranked segments for one sport and period |
| Planning | Season targets, event readiness, stages, elevation, GPX, report downloads and optional forecasts |

Use the selector below the title to change reports. Filters belong to the
current report. **Compare this activity** and **View stages for this event**
carry your selection across; **Reset** returns to the destination's own controls.

### Ask Copilot a question

After `bootstrap.ps1` registers the MCP server, open Copilot CLI or
VS Code Copilot Chat and try:

> **You:** Is my fitness increasing? Show me my CTL trend over the last
> 6 months.

Copilot calls `fitness_trend(days=180)`, plots the CTL/ATL/TSB curve in
its response, and identifies whether you're in a build, maintain, or
overreaching phase. (See `docs/mcp-tools.md` for every tool the LLM
can use.)

## Sample Copilot prompts

The MCP tool catalog is designed for natural-language questions like
these:

| Goal | Sample prompt |
| --- | --- |
| Daily check-in | "Give me a summary of yesterday." |
| Recovery decision | "Am I recovered enough for a hard session today?" |
| Weekly review | "Summarize my week -- volume, intensity, sleep, fitness change." |
| Trend question | "Is my fitness increasing? Compare the last 90 days to the previous 90." |
| Stress patterns | "When during the day is my stress highest? Look at the last 30 days." |
| Sleep quality | "How has my sleep score and HRV trended over the last 60 days?" |
| Cross-correlation | "How did my HR and stress move together yesterday?" |
| Training recommendation | "Given my recent training and recovery, what should I do tomorrow to build endurance?" |
| Training plans | "Propose an 8-week cycling plan for me to review, then create it after I approve it." |
| Similar activities | "Find similar past rides to my last weekend ride and compare them side by side. Factor in weather." |
| Power | "What's my best 20-minute power in the last 90 days, and which ride set it?" |
| PRs | "List all my running PRs sorted by date." |
| Custom SQL | "Join sleep + recent activities and tell me whether harder days lead to lower deep-sleep minutes the following night." |

Bad / off-topic prompts the MCP server can't help with: create a
TrainingPeaks plan, change zones, sync with Strava. Analytics tools are
read-only; training-plan creation is a separate side-effecting flow that
requires dry-run review, config opt-in, and confirmation before Garmin
Connect writes.

## Day-to-day operation

| You want | Run |
| --- | --- |
| Daily incremental sync | `scripts\sync.ps1` (or schedule it; also refreshes Garmin Connect planned workouts and events when available) |
| Multi-year backfill | `scripts\backfill.ps1 -StartYear 2018 -EndYear 2025` |
| Weather backfill | `scripts\weather-backfill.ps1` |
| Backup | `scripts\backup.ps1 -Dest D:\Backups\Garmin` |
| Restore | `scripts\restore.ps1 -ZipPath D:\Backups\Garmin\garmin_backup_2026-05-31_080000.zip` |
| Open the dashboard | `scripts\dashboard.ps1` |
| Health check | `scripts\doctor.ps1` |
| Re-register MCP clients | `scripts\install-mcp-configs.ps1` |
| Bootstrap on a new device | `scripts\bootstrap.ps1` |

On Linux use `./scripts/bash/<name>.sh` with `--help` for the Bash
options, e.g. `./scripts/bash/sync.sh --days 7`,
`./scripts/bash/backfill.sh --start-year 2018`,
`./scripts/bash/backup.sh`, `./scripts/bash/restore.sh --zip /path/to/backup.zip`
and `./scripts/bash/doctor.sh`. To register only Copilot CLI, use
`./scripts/bash/install-mcp-configs.sh --client copilot --write`.

The sync and backfill scripts use `python -m garmin_analytics.extract`,
a compatibility entrypoint around `garmin-health-data`. It accepts the
upstream `garmin extract` options, treats optional null sleep objects as
missing measurements (not zero), and returns a failing exit code if any
daily database batch is quarantined. Use this entrypoint rather than
invoking `garmin extract` directly when manually recovering downloads;
`--process-only` imports files staged in `garmin_files/ingest` without
contacting Garmin. Original downloaded payloads are not rewritten.

## Configuration

A single TOML file, `garmin_analytics.toml`, captures every
user-specific choice (paths, time zone, units, retention, dashboard
defaults, MCP limits, training-plan output/push/calendar-sync settings,
backup schedule). Ships as
`garmin_analytics.toml.example`; `bootstrap.ps1` copies it in place
and walks you through customizing it.

Dates, weeks and display times follow `[user].timezone`, not the host
clock or a watch's recorded UTC offset. Dashboard and MCP display values
use the individual `[units]` preferences; storage remains UTC and SI.
Use one warehouse and sibling `garmin_files/` directory per account.
If multiple accounts are signed in, set the numeric `[user].user_id`
in the matching local TOML. Mixed-account warehouses are rejected rather
than silently merging health data or choosing a workout destination.

`scripts/weekly_insights.py pull-data --end-date YYYY-MM-DD` uses the
two complete local weeks preceding the anchor. Set `paths.insights_html`
to an existing insights HTML document before using `write-entry`.

Training-plan proposals work without Garmin writes. To let MCP create
or schedule reviewed plan workouts in Garmin Connect, explicitly opt in:

```toml
[training_plans]
garmin_push_enabled = true
```

Secrets live separately:

* `~/.garminconnect/<id>/garmin_tokens.json` -- OAuth tokens, written
  by `garmin auth` and reused by optional Garmin workout push. Never
  committed. Default-excluded from backups (override with
  `--include-tokens` only if you know why).
* `.env` -- only needed if you wire up extra integrations.

## Privacy

* Your Garmin analytics data stays local. The MCP server runs over stdio
  on `localhost`; the dashboard binds to `localhost`. Garmin Connect
  workout writes happen only through the explicit training-plan creation
  flow when push is enabled, dry-run is disabled, and the call is
  confirmed.
* The weather backfill sends a rounded start lat/long to Open-Meteo --
  not the GPS trace, not anything that uniquely identifies you. Set
  `[weather] enabled = false` in `garmin_analytics.toml` to disable.
* Automatic course surface lookup is **off by default**. Enabling
  `[training_plans] course_surface_osm_enabled = true` sends sampled
  course midpoints at seven decimal places to the configured Overpass
  service for routes without surface data. This is separate from weather.
  Existing explicit settings are preserved; review yours before syncing.
* Backups will contain potentially sensitive personal data (HR, GPS,
  body composition, cycle tracking). Choose a destination that is
  local-only or end-to-end encrypted.

## Documentation

* [docs/architecture.md](docs/architecture.md) -- system overview,
  warehouse schema, smoothing strategy.
* [docs/mcp-tools.md](docs/mcp-tools.md) -- every MCP tool, example
  prompts, example responses, "choosing the right tool" matrix.
* [docs/similar-activities.md](docs/similar-activities.md) -- how the
  similarity algorithm works and how to tune it.
* [docs/new-device-setup.md](docs/new-device-setup.md) -- bootstrap
  walkthrough + portable-config notes.
* [docs/backup-and-restore.md](docs/backup-and-restore.md) -- ZIP
  layout, manifest, restore workflow.
* [docs/troubleshooting.md](docs/troubleshooting.md) -- common issues,
  log locations, what `doctor.ps1` is telling you.
* [docs/auth.md](docs/auth.md) -- Garmin authentication and MFA.

## Troubleshooting

> "I just installed and the dashboard is empty."

You probably haven't run the initial sync. Run `scripts\sync.ps1 -Days 30`
(or `scripts\backfill.ps1` for multi-year history) and refresh.

> "Copilot isn't finding the garmin tools."

Re-register MCP configs: `scripts\install-mcp-configs.ps1`. Restart
Copilot CLI / VS Code afterward. Then verify in Copilot: "ping the
garmin server" -- you should see `{ok: true, ts: ...}`.

> "Sync is failing with 401 / 403."

Tokens probably expired. Re-run `garmin auth`. See
[docs/auth.md](docs/auth.md) for the MFA flow.

For anything else: run `scripts\doctor.ps1` and read
[docs/troubleshooting.md](docs/troubleshooting.md).

## Contributing

* `pytest -q -m "not needs_network"` runs the offline CI suite with
  synthetic data. Live provider tests are marked `needs_network`.
* `ruff check src tests scripts` for lint.
* The MCP tool docstring convention is enforced by a guard test --
  if you add a tool, your docstring must have `Returns:`, `Use when:`,
  and `Don't use when:` sections. See `src/garmin_mcp/server.py` for
  examples.
* CI runs lint + tests on push.

## License

MIT.
