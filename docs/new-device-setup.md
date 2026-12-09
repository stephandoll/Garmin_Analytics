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
| Python | 3.10 | `python --version` |
| SQLite | 3.35 | `sqlite3 --version` |
| Git | any recent | `git --version` |
| Garmin Connect account | -- | Email + password; MFA OK |

Windows ships with neither Python nor SQLite by default. Install
Python from [python.org](https://www.python.org/downloads/) (check
"Add Python to PATH") and SQLite from
[sqlite.org/download.html](https://www.sqlite.org/download.html), or
use winget:

```powershell
winget install Python.Python.3.12
winget install SQLite.SQLite
```

macOS:

```bash
brew install python@3.12 sqlite3
```

## Clone

```powershell
git clone <your-fork-or-repo-url> Garmin_Analytics
cd Garmin_Analytics
```

If you have a backup from another machine, copy it somewhere local
first (an external drive, OneDrive, etc.). You'll point bootstrap at
it in the next step.

## Bootstrap

The interactive wizard:

```powershell
.\scripts\bootstrap.ps1
```

The wizard:

1. Verifies Python 3.10+ and SQLite >= 3.35.
2. Creates `.venv\` and installs the package with all extras
   (`-e .[all]`, including optional Garmin workout push support).
3. Hands off to `python -m garmin_analytics.bootstrap` for the
   interactive part.

The Python wizard then walks you through:

| Step | What it does |
| --- | --- |
| Config | Copies `garmin_analytics.toml.example` to `garmin_analytics.toml` if missing. Detects your time zone (`tzlocal`). |
| Restore (optional) | If you passed `-RestoreFrom <zip>`, calls `restore.ps1` BEFORE the first sync so your multi-year DB lands intact. |
| Auth | Runs `garmin auth` so you can sign in (MFA supported). Tokens land under `~/.garminconnect/<id>/`. |
| Initial sync | Choice: full multi-year backfill (`full`), last-30-days (`quick30`, default), or skip. |
| MCP registration | Detects Copilot CLI, VS Code, Claude Desktop on this machine and writes each config with **absolute paths for this device**. Existing configs are merged, not overwritten. |
| Scheduled tasks (optional) | Registers daily sync and weekly backup as Windows scheduled tasks. |
| Doctor | Runs `scripts\doctor.ps1` to verify everything. |

### Flags

```powershell
# Headless reinstall: accept every default.
.\scripts\bootstrap.ps1 -NonInteractive

# Restore from backup BEFORE first sync.
.\scripts\bootstrap.ps1 `
  -RestoreFrom "D:\Backups\Garmin\garmin_backup_2025-12-01_080000.zip"

# Headless with daily sync registered.
.\scripts\bootstrap.ps1 -NonInteractive -InitialMode quick30 -RegisterSync

# Headless with daily sync AND weekly backup.
.\scripts\bootstrap.ps1 `
  -NonInteractive `
  -RegisterSync `
  -RegisterBackup `
  -BackupDest "D:\Backups\Garmin"

# Choose which MCP clients to wire (comma list).
.\scripts\bootstrap.ps1 -Clients copilot,vscode,claude
```

POSIX equivalent: `./scripts/bash/bootstrap.sh` -- same flags.

## Restore-from-backup path

If you're migrating from another machine, this is the recommended
order:

1. On the old machine, create a fresh backup:

   ```powershell
   .\scripts\backup.ps1 -Dest D:\OneDrive\Garmin
   ```

2. Copy the resulting `garmin_backup_*.zip` to the new machine.

3. On the new machine, clone and bootstrap with the restore flag:

   ```powershell
   git clone <repo> Garmin_Analytics
   cd Garmin_Analytics
   .\scripts\bootstrap.ps1 `
     -RestoreFrom "D:\path\to\garmin_backup_*.zip"
   ```

   The wizard restores the DB + raw files first, then skips the
   initial sync (the DB is already populated). It still runs
   `garmin auth` so your new machine has its own tokens (more secure
   than copying them).

4. After bootstrap, run a single incremental sync to pick up anything
   between the backup timestamp and now:

   ```powershell
   .\scripts\sync.ps1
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
* OAuth tokens exist at `~/.garminconnect/<id>/`
* MCP server starts and responds to a `tools/list` request
* MCP configs in the detected clients reference paths that exist
* Scheduled tasks (if registered) are enabled
* `last_sync.json` is fresh

Exit code is 0 only when everything passes. The dashboard's Home page
also surfaces a colored sync-status banner that uses the same
`last_sync.json`.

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
.\scripts\install-mcp-configs.ps1
```

Then restart Copilot CLI / VS Code.

## Portable config

Every user-specific choice -- paths, time zone, units, retention,
backup destination, MCP limits -- lives in `garmin_analytics.toml` at
the repo root. It's checked into your *own* git fork freely (no
secrets in it). When you back up, the TOML is included in the ZIP, so
restoring on a new device picks up the same settings automatically.

Secrets live separately and are **never** included in the repo or
default backups:

* `~/.garminconnect/<id>/garmin_tokens.json` -- OAuth tokens.
* `.env` -- if you wire up extras.

## If something goes wrong

* Read the output of `scripts\doctor.ps1`.
* Read `<log_dir>\bootstrap.log` and `<log_dir>\sync.log`
  (`log_dir` defaults to `./logs`).
* See [troubleshooting.md](troubleshooting.md).
