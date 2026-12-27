# Garmin Analytics

Explore your Garmin Connect data in a local Streamlit dashboard or ask
questions through an MCP client such as Copilot CLI, VS Code or Claude
Desktop. This unofficial project is not affiliated with or endorsed by Garmin.
It uses [garmin-health-data](https://pypi.org/project/garmin-health-data/)
for sign-in and extraction. A local database does **not** mean every
operation is offline; see [Privacy](#privacy) before connecting a client.

![Garmin Analytics dashboard showing 180 days of fitness, fatigue and form trends](docs/images/training-dashboard.jpg)

*Training > Load & volume, shown with synthetic data.*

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

* **SQLite warehouse** with intraday health measurements, activity
  telemetry, sleep, training load and personal records. Coverage and
  sampling depend on the device, upstream schema and retention policy.
  See [architecture](docs/architecture.md).
* **Streamlit dashboard**: a status-first overview with training and recovery
  alerts, seven-day health averages and links to the relevant reports.
  [Seven destinations](#launch-the-dashboard) cover everything from intraday
  readings and comparable activities to route maps and event planning.
* **Year in review**: one interactive HTML page about a year of cycling,
  running, hiking and walking. It works offline and has two looks to switch
  between. See [Look back on a year](#look-back-on-a-year).
* **MCP server** with 30 tools. Analytics tools are read-only.
  Plan creation can save local files and, with opt-in and confirmation,
  schedule Garmin workouts. The shipped default is a dry run. Full catalog:
  [docs/mcp-tools.md](docs/mcp-tools.md).
* **Backup + restore** as portable ZIP files to any local / OneDrive /
  external location. See [docs/backup-and-restore.md](docs/backup-and-restore.md).
* **Weather context** from [Open-Meteo](https://open-meteo.com/) for
  activity comparisons and an adjusted overlay in Performance > Trends.

## Getting started

To contribute without a Garmin account, use the [synthetic test setup](CONTRIBUTING.md).
To move an existing warehouse, follow the [restore instructions](docs/new-device-setup.md)
instead of starting a new sync.

### Prereqs

* Python 3.11+ (`python --version`); 3.12 recommended
* Python's SQLite library 3.35+ (`python -c "import sqlite3; print(sqlite3.sqlite_version)"`)
* Git
* A Garmin Connect account for downloads (sign in only in your terminal)

```sh
git clone https://github.com/stephandoll/Garmin_Analytics.git
cd Garmin_Analytics
```

**Before first sync:** by default, sync contacts Garmin and sends outdoor
activity start coordinates rounded to two decimals and the UTC date to
Open-Meteo. That can reveal where you live or train. The examples below
skip the initial download during setup and skip weather and retention on
the first manual sync. For a persistent opt-out, edit the existing
`[weather]` section in `garmin_analytics.toml` after bootstrap and set
`enabled = false` **before** starting normal or scheduled syncs.

The examples register the local server with Copilot CLI. Choose only
clients you trust. [Client setup](mcp-configs/README.md) explains what
is written and how to preview changes.

### Linux setup

Use Bash and Python 3.11+ (or `uv`). The launchers use the checkout's
`.venv/bin` directly:

```bash
./scripts/bash/bootstrap.sh --non-interactive --initial-mode skip --clients copilot
./scripts/bash/auth.sh
./scripts/bash/sync.sh --days 30 --skip-weather --skip-retention
./scripts/bash/dashboard.sh
```

Omit `--clients copilot` in non-interactive mode to leave client files
alone. Interactive Linux setup can also prompt for sign-in and scheduling.
See [Linux migration and systemd](docs/new-device-setup.md#linux).

### Windows setup

```powershell
.\scripts\bootstrap.ps1 -NonInteractive -InitialMode skip -Clients copilot
.\.venv\Scripts\garmin.exe auth
.\scripts\sync.ps1 -Days 30 -SkipWeather -SkipRetention
.\scripts\dashboard.ps1
```

Windows bootstrap does **not** sign you in. `-NonInteractive` skips
wizard questions, not downloads; `-InitialMode skip` defers extraction
until after sign-in. Without `-Clients`, Windows selects Copilot CLI and
VS Code. Warnings about a missing warehouse, tokens or sync status are
expected before first use. See [setup and migration](docs/new-device-setup.md).

### Launch the dashboard

Run `./scripts/bash/dashboard.sh` or `.\scripts\dashboard.ps1` to reopen
[the local dashboard](http://127.0.0.1:8501). On an existing install,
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

### Look back on a year

Build a page for this year, or for any earlier one, from the project
environment:

```sh
python -m garmin_dashboard.year_review --open
python -m garmin_dashboard.year_review --year 2025
```

Each page is saved as `exports/year-in-review-<year>.html`. Set
`[paths] year_review_dir` to use another folder. Run the command again after
a sync to include new activities. Switch between **Race poster** and
**Night ride** at the top of the page, choose a sport to filter by, or press
**Play the year** to watch your routes appear in date order. Other years are
mentioned only where the chosen year stands out.

The page holds your exact routes, including where you live. Keep it private.

### Ask Copilot a question

After registering the MCP server, restart the selected client and try:

> **You:** Is my fitness increasing? Show me my CTL trend over the last
> 6 months.

`fitness_trend(days=180)` supplies the CTL, ATL and TSB series. The
client decides how to present them. These estimates are not medical advice.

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
read-only. Preview a plan before creating it. Garmin Connect writes
require an explicit push request, config opt-in, dry run off and confirmation.

## Day-to-day operation

| You want | Run in PowerShell |
| --- | --- |
| Daily incremental sync | `.\scripts\sync.ps1` (also refreshes planned workouts and events when enabled) |
| Multi-year backfill | `.\scripts\backfill.ps1 -StartYear 2018 -EndYear 2025` |
| Weather backfill | `.\scripts\weather-backfill.ps1` |
| Backup | `.\scripts\backup.ps1 -Dest D:\Backups\Garmin` |
| Restore | `.\scripts\restore.ps1 -ZipPath D:\Backups\Garmin\garmin_backup_20260531_080000.zip` |
| Open the dashboard | `.\scripts\dashboard.ps1` |
| Health check | `.\scripts\doctor.ps1` |
| Register Copilot CLI | `.\scripts\install-mcp-configs.ps1 -Client copilot -Write` |
| Bootstrap on a new device | [Windows setup](#windows-setup) |

On Linux use the Bash launchers, e.g. `./scripts/bash/sync.sh --days 7`,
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

A single TOML file, `garmin_analytics.toml`, configures paths, time zone,
units, retention, dashboard defaults, MCP limits, training plans and
POSIX backup defaults. Windows backup tasks use installer arguments.
Bootstrap copies `garmin_analytics.toml.example` if absent and detects
the time zone. Edit the local copy yourself. Normal incremental syncs
apply `[sync]` downsampling and pruning unless you pass `--skip-retention`
or `-SkipRetention`. Review these settings before importing older data.

Dates, weeks and display times follow `[user].timezone`, not the host
clock or a watch's recorded UTC offset. Dashboard and MCP display values
use the individual `[units]` preferences; storage remains UTC and SI.
Use one warehouse and sibling `garmin_files/` directory per account.
If multiple accounts are signed in, set the numeric `[user].user_id`
in the matching local TOML. Mixed-account warehouses are rejected rather
than silently merging health data or choosing a workout destination.

`python scripts/weekly_insights.py pull-data --end-date YYYY-MM-DD` compares
two consecutive seven-day windows ending the day before the anchor. Treat
the output as sensitive. `write-entry` needs an existing compatible HTML
log at `paths.insights_html`; desktop notification is optional.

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
* No `.env` file is required. Enter credentials only in the terminal's sign-in prompts.

## Privacy

* The launchers bind the dashboard to loopback. The MCP server uses
  stdio, not a network port. A connected client can read health and
  location data and may send results to its AI provider. Review its
  permissions and data policy. Don't paste real outputs into issues.
* Normal sync downloads data from Garmin, including planned workouts and
  events when enabled. The dashboard's sync button also starts this flow.
  `create_training_plan` can write a local artifact outside dry-run mode.
  Uploading workouts additionally requires `push_to_garmin=true`, config
  opt-in and `confirm=true`. Explicitly use `dry_run=true` to preview.
* Year-in-review pages make no network requests, but they embed exact GPS
  routes. The default folder is git-ignored, and on Linux and macOS only
  your user account can read the file. Don't publish or attach one.
* Weather backfill sends the rounded location and date described above.
  `--skip-weather` / `-SkipWeather` applies to one sync. On POSIX,
  `backfill_on_sync = false` also stops automatic backfill. Use
  `enabled = false` to disable backfill across platforms. **Refresh
  forecast cache** separately sends stage coordinates rounded to three
  decimals and dates, even if backfill is disabled.
* Automatic course surface lookup is **off by default**. Enabling
  `[training_plans] course_surface_osm_enabled = true` sends sampled
  course midpoints at seven decimal places to the configured Overpass
  service for routes without surface data. This is separate from weather.
  Running `garmin-course-surface-backfill` manually is a separate request:
  even `--dry-run` can send coordinates; it skips saving the estimates.
* Backups will contain potentially sensitive personal data (HR, GPS,
  body composition, cycle tracking). Choose a destination that is
  local-only or end-to-end encrypted. The optional token flag can include
  **all** accounts in the token directory. Restore ignores bundled tokens.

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

Re-register Copilot CLI with `.\scripts\install-mcp-configs.ps1 -Client copilot -Write`
or `./scripts/bash/install-mcp-configs.sh --client copilot --write`. Restart
Copilot CLI / VS Code afterward. Then verify in Copilot: "ping the
garmin server" -- you should see `{ok: true, ts: ...}`.

> "Sync is failing with 401 / 403."

Tokens probably expired. Re-run `garmin auth`. See
[docs/auth.md](docs/auth.md) for the MFA flow.

For anything else: run `scripts\doctor.ps1` and read
[docs/troubleshooting.md](docs/troubleshooting.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for account-free setup, generated
fixtures and the offline CI commands. Report security or privacy concerns
[privately](SECURITY.md), not in a public issue.

## License

The project code is [MIT licensed](LICENSE). That license does not cover
Garmin services or third-party data. Use only accounts you are authorized
to access and follow [Garmin's terms](https://www.garmin.com/en-US/legal/terms-of-use/).

Year-in-review pages embed the [Georama](https://github.com/productiontype/Georama)
font, which is under the [SIL Open Font License](src/garmin_dashboard/year_review/assets/fonts/OFL.txt).

Weather data by [Open-Meteo](https://open-meteo.com/) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/));
the dashboard derives adjusted trends and may average historical readings.
The [free API terms](https://open-meteo.com/en/terms) restrict commercial
use and request volume. Optional surface estimates use data from
[OpenStreetMap contributors](https://www.openstreetmap.org/copyright) (ODbL).
