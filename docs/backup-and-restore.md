# Backup and restore

> Local ZIP backups of your Garmin warehouse. User-chosen destinations,
> verified writes, atomic renames, rotation, optional token inclusion.

Source: [`src/garmin_analytics/backup.py`](../src/garmin_analytics/backup.py).
CLIs: [`scripts/backup.ps1`](../scripts/backup.ps1) and
[`scripts/restore.ps1`](../scripts/restore.ps1), or
[`scripts/bash/backup.sh`](../scripts/bash/backup.sh) on POSIX.

## Why backup matters

Garmin Connect is *not* a backup. Garmin themselves recommend you keep
local copies of historical data -- accounts can be locked, devices can
desync, and Garmin's own data retention has changed over the years
(e.g., HRV history depth). A local backup is your safety net against:

* a corrupted `garmin_data.db` (rare; SQLite is robust, but power loss
  during a write can do damage),
* an aggressive `garmin prune --before <date>` that you regret,
* a stolen / lost laptop,
* a migration to a new machine.

## What goes in a backup

**Included by default:**

| Item | Why |
| --- | --- |
| `garmin_data.db` | Canonical normalized data |
| `garmin_files/storage/` (raw FIT/TCX/JSON) | Offline source-of-truth; allows re-process with `--process-only` later |
| `garmin_analytics.toml` | Your portable user config |
| `pyproject.toml` + `mcp-configs/` | Reproduce the environment |
| `BACKUP_MANIFEST.json` | Versions, row counts per table, file count + total bytes, SHA-256 of `garmin_data.db`, timestamp, hostname |

**Excluded by default:**

| Item | Why |
| --- | --- |
| `~/.garminconnect/<id>/garmin_tokens.json` | OAuth tokens are sensitive. Re-run `garmin auth` on the restore machine. Opt-in flag `--include-tokens` for fully restore-and-go bundles. |
| `.venv/`, `__pycache__/`, `logs/` | Reproducible from `pyproject.toml`. |

## How the backup is created safely

1. **Online SQLite snapshot.** Uses
   [`sqlite3.Connection.backup()`](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)
   to snapshot `garmin_data.db` to a temp file without holding write
   locks. Safe to run concurrently with `garmin extract`.
2. **Streamed into a temp ZIP.** `ZIP_DEFLATED` level 6. DB compresses
   ~5×; raw FIT files are already binary and compress modestly
   (10-30%).
3. **Manifest written last** (with row counts + SHA-256 of the DB).
4. **Verify after close.** Runs `zipfile.ZipFile.testzip()` and
   recomputes the DB's SHA-256 from the ZIP to confirm round-trip.
5. **Atomic rename.** Writes to
   `garmin_backup_<UTC-stamp>.zip.tmp`, then renames to final on
   success. A crash leaves a clearly-named partial file (with `.tmp`
   or `.failed` suffix) -- never a half-written "good" backup.
6. **Rotation.** `--keep-last N` (default 10) prunes older backups in
   the same destination matching `garmin_backup_*.zip`. Never touches
   files that don't match.

## CLI usage

### One-off backup

```powershell
.\scripts\backup.ps1 -Dest "D:\Backups\Garmin"
```

Common flags:

| Flag | Default | Notes |
| --- | --- | --- |
| `-Dest <path>` | required | Any folder. OneDrive / Dropbox / external USB / network share all work. |
| `-DbOnly` | off | Skip `garmin_files/storage/` for fast nightly backups (DB is the irreplaceable bit; raw FIT files are reproducible from Garmin Connect). |
| `-KeepLast <n>` | 10 | Number of older backups to retain in `Dest`. Older ones are deleted. |
| `-IncludeTokens` | off | Bundle `garmin_tokens.json`. Only do this for backups stored in fully-encrypted destinations. |

POSIX:

```bash
./scripts/bash/backup.sh --dest /mnt/backups/garmin --db-only --keep-last 30
```

### Restore

```powershell
.\scripts\restore.ps1 -ZipPath "D:\Backups\Garmin\garmin_backup_2025-12-01_080000.zip"
```

Behavior:

* Prints the manifest summary (table row counts, file count, SHA-256,
  hostname, timestamp) before doing anything.
* Refuses to overwrite an existing `garmin_data.db` without `-Force`.
* Verifies the manifest's SHA-256 against the extracted DB before
  declaring success.
* Optional `-Destination <path>` extracts to a custom location
  (useful for inspecting a backup without overwriting your live DB).

You can also use `restore.ps1` to inspect a backup without restoring
by passing a scratch destination:

```powershell
.\scripts\restore.ps1 -ZipPath ... -Destination "C:\temp\garmin-inspect"
```

## Scheduled backups

```powershell
.\scripts\install-backup-task.ps1 -Dest "D:\Backups\Garmin" -Schedule Weekly
```

Registers a Windows Scheduled Task that runs `backup.ps1` with your
chosen destination on a Daily / Weekly / Monthly schedule. The task
captures the destination at install time so it's stable across
reboots. The installer resolves an existing PowerShell executable and
sets the repository as the task's working directory. Running it again
updates only the action (including the supplied destination, retention,
and optional flags); it preserves the existing trigger, principal, and
settings. `-Schedule`, `-Time`, and `-DayOfWeek` apply only when creating
a task; edit an existing schedule in Task Scheduler instead.

`backup.ps1` enables Python UTF-8 output and returns the backup CLI's
exit code, so Task Scheduler reports a failed backup as a failure.

To remove it: Task Scheduler -> "Garmin Analytics Weekly Backup" -> Delete.

## Choosing a destination

| Destination | Verdict |
| --- | --- |
| OneDrive / iCloud / Dropbox encrypted folder | **Good** -- offsite, encrypted at rest. |
| BitLocker external USB drive | **Good** -- offline, encrypted. |
| Plain external USB | OK if physically secure. |
| Plain folder in cloud sync that isn't encrypted | **Bad** -- backups contain GPS routes, HR, body composition, cycle data. |
| Network share without auth | **Bad** -- same reason. |
| Git repo | **No** -- backups are large binary blobs and contain personal data. |

The default exclusion of OAuth tokens (`--include-tokens=false`) is
deliberate. Even with encrypted destinations, tokens are the most
sensitive item in the bundle; restoring on a new machine should always
re-run `garmin auth` rather than reuse tokens that have travelled.

## Backup contents and privacy

Backups contain potentially sensitive personal data:

* GPS routes (reveal home and work locations)
* Body composition (weight, body fat %)
* Cycle tracking
* HRV, RHR, sleep stages, stress
* Performance metrics that may be tied to identifiable race results

The README and bootstrap wizard both call this out. The user picks
the destination -- the tool does not.

## Restoring on a new device

Recommended order (see [new-device-setup.md](new-device-setup.md)):

1. `git clone` + `.\scripts\bootstrap.ps1 -RestoreFrom <zip>`.
2. Bootstrap calls `restore.ps1` before any sync, so the multi-year DB
   lands intact.
3. Bootstrap then runs `garmin auth` so the new machine has its own
   tokens.
4. Run `.\scripts\sync.ps1` once to pull anything between the backup
   timestamp and now.

## What if a backup is corrupt?

The verification step catches most issues at write time. If a backup
fails to write cleanly:

* `garmin_backup_<stamp>.zip.failed` is left in the destination for
  inspection.
* The log under `<log_dir>\backup.log` and `<log_dir>\backup.log.txt`
  has the detailed error.
* The next scheduled run will produce a fresh attempt.

To validate an old backup at any time:

```powershell
python -c "import zipfile, sys; print(zipfile.ZipFile(sys.argv[1]).testzip() or 'OK')" `
  "D:\Backups\Garmin\garmin_backup_*.zip"
```

A `testzip()` result of `None` means every member's CRC checks out.

## What backups can NOT recover

* **OAuth tokens** -- by design (`--include-tokens=false` default).
  Re-run `garmin auth`.
* **Activities not yet synced from your devices** -- the backup is a
  snapshot of `garmin_data.db`, which only has what's been pulled from
  Garmin Connect.
* **Phantom data Garmin retroactively changed** -- if Garmin recomputes
  your VO2max or training status, only the latest sync sees it. Your
  backup preserves whatever the value was at backup time.

## Future / Phase 2

* Cloud-sync-aware backup (suppress when already mid-sync).
* Differential backups for huge raw-file archives.
* `restore-into-test-db.ps1` to mount a backup as `garmin_data_test.db`
  for what-if queries without touching the live DB.
