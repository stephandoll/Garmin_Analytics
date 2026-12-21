# New-device setup

> Walk-through for getting Garmin Analytics running on a fresh
> machine: clone, bootstrap, optionally restore a backup, and verify.

## Goal

After this you should be able to:

* Run `scripts\dashboard.ps1` and see your data.
* Ask GitHub Copilot CLI (or VS Code Copilot, or Claude Desktop) a
  question about your training and get a real answer grounded in your
  warehouse.
* Know how to add this device to your daily sync + backup schedule.

## Prerequisites

| Tool | Min version | Check |
| --- | --- | --- |
| Python | 3.11 | `python --version` |
| Python's SQLite library | 3.35 | `python -c "import sqlite3; print(sqlite3.sqlite_version)"` |
| Git | any recent | `git --version` |
| Garmin Connect account | -- | Required for downloads, not for reading restored data |

On Windows install Python from [python.org](https://www.python.org/downloads/)
(check "Add Python to PATH") or use winget. A standalone `sqlite3`
executable is not required.

```powershell
winget install Python.Python.3.12
```

For an existing checkout, the dashboard requires Streamlit 1.68 or later
in the 1.x series. When moving from Python 3.10 or FastMCP 2, rebuild the
environment so old packages such as `diskcache` are not left installed.
Stop the dashboard, MCP clients and scheduled jobs, deactivate the
environment and move **only** `.venv` aside outside the checkout. Re-run
bootstrap with Python 3.11+ (3.12 recommended) and `--initial-mode skip`
or `-InitialMode skip`. Keep your warehouse, raw files, config and
credentials in place; no data migration is needed.

macOS:

```bash
brew install python@3.12
```

## Clone

```powershell
git clone https://github.com/stephandoll/Garmin_Analytics.git
cd Garmin_Analytics
```

Before bootstrap, review [what leaves the machine](../README.md#privacy).
Normal sync contacts Garmin, applies retention and, by default, sends
rounded activity start coordinates and dates to Open-Meteo. To prevent
backfill, skip initial sync, set `enabled = false` under `[weather]` in
the created TOML and only then run or schedule sync. See
[client configuration](../mcp-configs/README.md) before registering MCP.

When migrating, copy the backup ZIP and private TOML separately. Adapt
paths and time zone before restoring. `garmin_files/` must be beside the
database. Use separate warehouses for different accounts.

## Linux

Run these commands from the checkout. Bash uses `.venv/bin/python` and
anchors relative paths to the repo, even when a timer launches the script.
Python 3.12 is recommended; if it is missing and `uv` is available, bootstrap
can provision it without replacing the system Python. Install from
`pyproject.toml` rather than installing the Windows lock file as requirements.

For a new warehouse, follow the [Linux quickstart](../README.md#linux-setup).
Interactive `./scripts/bash/bootstrap.sh` offers sign-in, client registration
and scheduling. For an **existing warehouse**, instead:

1. Stop any local writers. Start with an unused DB and raw directory. Copy
   `garmin_analytics.toml` separately into the checkout if you have one
   (`install -m 600 /path/to/garmin_analytics.toml ./garmin_analytics.toml`
   on a fresh clone). Replace Windows drive paths in the copy. Keep the
   SQLite file local, with `garmin_files/` next to it, and set
   `paths.backup_dest` to a dedicated Linux directory.
2. Bootstrap with the ZIP. This skips the initial download and does not
   prompt for credentials. Omit `--clients copilot` to leave client
   settings alone in non-interactive mode.

   ```bash
   ./scripts/bash/bootstrap.sh --non-interactive --restore-from /path/to/backup.zip --clients copilot
   ./scripts/bash/doctor.sh
   ./scripts/bash/dashboard.sh
   ```

3. Confirm the dashboard at <http://127.0.0.1:8501>. Restart Copilot CLI
   to load the merged stdio entry. Missing login and sync status warnings
   are normal at this point. If a later step fails **after** restore,
   rerun that step, not the restore.
4. From a terminal, sign in and run an incremental sync without pruning.
   Increase `--days` if the gap since the backup is longer. Normal syncs
   apply `[sync]` retention; the first check below also skips weather and
   calendar enrichment.

   ```bash
   ./scripts/bash/auth.sh
   ./scripts/bash/sync.sh --days 7 --skip-retention --skip-weather --skip-training-plan
   ./scripts/bash/doctor.sh
   ```

`--non-interactive --initial-mode skip` also supports installing without
Garmin access or a ZIP. Installing packages still requires a package source.
An unattended download requires an existing login.
For a resumable historical download use `./scripts/bash/backfill.sh --start-year 2018`
and `--retry-failed /path/to/backfill-failures-....json` to retry just the
failed chunks. Exit 3 means partial completion. For weather alone use
`./scripts/bash/weather-backfill.sh --since-days 30`.

### Linux systemd user timers

After a successful manual sync and backup, install daily sync (06:30 local)
and backup (03:30, Sunday for the default weekly policy). No sudo is needed.
For a local backup folder:

```bash
./scripts/bash/backup.sh
./scripts/bash/install-scheduled-task.sh
./scripts/bash/install-backup-task.sh
```

For a mounted backup folder, **replace the backup commands** above with
the guarded versions below. Set `paths.backup_dest` below the mount.
Use the actual mount path and service name on your machine. `--after`
orders the jobs; `--require-mount` refuses to write or rotate on the
underlying filesystem if the mount is unavailable.

```bash
./scripts/bash/backup.sh --require-mount "$HOME/OneDrive"
./scripts/bash/install-backup-task.sh --require-mount "$HOME/OneDrive" --after rclone-onedrive.service
```

Both installers accept `--install-only` to stage units without enabling
them. Reinstalling a managed backup job preserves its existing mount check
and provider ordering unless replaced explicitly. Persistent
timers catch up when the user manager next runs, typically at login; these
scripts do not enable lingering. Inspect, start on demand, or disable:

```bash
systemctl --user list-timers 'garmin-analytics-*'
journalctl --user -u garmin-analytics-sync.service -u garmin-analytics-backup.service
systemctl --user start garmin-analytics-backup.service
systemctl --user disable --now garmin-analytics-{sync,backup}.timer
```

## Windows bootstrap

For a fresh Windows machine, defer the initial sync until you sign in:

```powershell
.\scripts\bootstrap.ps1 -NonInteractive -InitialMode skip -Clients copilot
.\.venv\Scripts\garmin.exe auth
.\scripts\sync.ps1 -Days 30 -SkipWeather -SkipRetention
```

The wizard:

1. Checks Python 3.11+.
2. Creates or reuses `.venv\` and installs the package with all extras
   (`-e .[all]`, including optional Garmin workout push support).
3. Hands off to `python -m garmin_analytics.bootstrap`, which also
   checks Python's SQLite version. Omit `-NonInteractive` for prompts.

The Python wizard then walks you through:

| Step | What it does |
| --- | --- |
| Config | Copies `garmin_analytics.toml.example` to `garmin_analytics.toml` if missing. Detects your time zone (`tzlocal`). |
| Restore (optional) | If you passed `-RestoreFrom <zip>`, calls `restore.ps1` BEFORE the first sync so your multi-year DB lands intact. |
| Auth | Skipped on Windows. Run [interactive sign-in](auth.md) separately. |
| Initial sync | `full`, `quick30` (default) or `skip`. A download requires a login. Restore skips this step. |
| MCP registration | Writes the requested clients, by default Copilot CLI and VS Code, without detecting installed apps. Replaces the named server entry and preserves other entries. |
| Scheduled tasks (optional) | Registers daily sync and weekly backup as Windows scheduled tasks. |
| Doctor | Runs the diagnostic checks in process. Warnings alone do not fail setup. |

### Flags

```powershell
# Reinstall with an existing login: downloads the last 30 days.
.\scripts\bootstrap.ps1 -NonInteractive

# Restore from backup BEFORE first sync.
.\scripts\bootstrap.ps1 `
  -RestoreFrom "D:\Backups\Garmin\garmin_backup_20251201_080000.zip"

# Headless with daily sync registered.
.\scripts\bootstrap.ps1 -NonInteractive -InitialMode quick30 -RegisterSync

# Headless with daily sync AND weekly backup.
.\scripts\bootstrap.ps1 `
  -NonInteractive `
  -RegisterSync `
  -RegisterBackup `
  -BackupDest "D:\Backups\Garmin"

# Choose which MCP clients to wire (comma list).
.\scripts\bootstrap.ps1 -Clients "copilot,vscode,claude"
```

## Restore-from-backup path

If you're migrating from another machine, this is the recommended
order:

1. On the old machine, create a fresh backup:

   ```powershell
   .\scripts\backup.ps1 -Dest D:\OneDrive\Garmin
   ```

2. Copy the resulting `garmin_backup_*.zip` to the new machine.

3. On the new machine, [clone the repository](#clone), adapt your
   TOML and bootstrap with the exact filename of your archive:

   ```powershell
   .\scripts\bootstrap.ps1 `
     -NonInteractive -RestoreFrom "D:\Backups\Garmin\garmin_backup_20251201_080000.zip"
   ```

   The wizard restores the database and any bundled raw files, then
   skips initial sync. It does not restore credentials or sign you in.

4. Sign in and choose enough days to cover the gap since the backup:

   ```powershell
   .\.venv\Scripts\garmin.exe auth
   .\scripts\sync.ps1 -Days 30 -SkipRetention -SkipWeather
   ```

See [backup-and-restore.md](backup-and-restore.md) for the full
backup/restore reference.

## Verify

```powershell
.\scripts\doctor.ps1
```

`doctor.ps1` is read-only and prints a colored report. It checks:

* Python + SQLite versions
* `.venv\` exists and required packages import (`streamlit`,
  `fastmcp`, `pandas`, etc.)
* `garmin_data.db` exists and is readable
* Token file presence and unambiguous account selection (not login validity)
* In-process MCP tool listing and ping, plus a separate interpreter import
* The configured MCP client commands point to existing files
* `last_sync.json` is fresh

Exit code is 0 when no check fails. Missing data, login, client entries
or sync history can produce warnings. The dashboard header uses
the same `last_sync.json` to show sync freshness on every destination.

## Try the dashboard

```powershell
.\scripts\dashboard.ps1
```

Opens [http://localhost:8501](http://localhost:8501).

## Try Copilot

In Copilot CLI:

> ping the garmin server

You should see `{ok: true, ts: ...}` from `garmin_ping`. Then try a
real question:

> Summarize my last 7 days of training.

If Copilot can't find the garmin tools, re-register the configs:

```powershell
.\scripts\install-mcp-configs.ps1 -Client copilot -Write
```

Then restart Copilot CLI / VS Code.

## Portable config

Every user-specific choice -- paths, time zone, units, retention,
backup destination, MCP limits -- lives in `garmin_analytics.toml` at
the repo root. Keep this git-ignored file private and copy it separately
when migrating. The ZIP contains the warehouse, not device settings.

OAuth tokens live separately at `~/.garminconnect/<id>/garmin_tokens.json`
and are excluded from backups by default. No `.env` file is needed.

## If something goes wrong

* Read the output of `scripts\doctor.ps1`.
* Read the wizard's terminal output and, for sync errors,
  `<log_dir>\sync_extract.log` (`log_dir` defaults to `./logs`).
* See [troubleshooting.md](troubleshooting.md).
