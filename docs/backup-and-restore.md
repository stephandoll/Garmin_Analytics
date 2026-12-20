# Backup and restore

> Local ZIP backups of your Garmin warehouse. User-chosen destinations,
> verified writes, atomic renames, rotation, optional token inclusion.

Source: [`src/garmin_analytics/backup.py`](../src/garmin_analytics/backup.py).
CLIs: [`scripts/backup.ps1`](../scripts/backup.ps1) and
[`scripts/restore.ps1`](../scripts/restore.ps1), or
[`scripts/bash/backup.sh`](../scripts/bash/backup.sh) and
[`scripts/bash/restore.sh`](../scripts/bash/restore.sh) on POSIX.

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
| `garmin_files/` (raw FIT/TCX/JSON and lifecycle data, excluding locks) | Original data for offline reprocessing |
| `BACKUP_MANIFEST.json` | Versions, row counts per table, file count + total bytes, SHA-256 of `garmin_data.db`, timestamp, hostname |

**Excluded by default:**

| Item | Why |
| --- | --- |
| `~/.garminconnect/<id>/garmin_tokens.json` | OAuth tokens are sensitive. Re-run `garmin auth` on the restore machine. |
| `garmin_analytics.toml` and MCP configs | Copy the TOML separately and regenerate client paths on the new device. |
| `.venv/`, `__pycache__/`, `logs/` | Reproducible from `pyproject.toml`. |

## How the backup is created safely

1. **Online SQLite snapshot.** Uses
   [`sqlite3.Connection.backup()`](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)
   to snapshot `garmin_data.db` to a temp file without holding write
   locks. Safe to run concurrently with `garmin extract`.
2. **Local staging.** Build a compressed ZIP with the manifest, snapshot
   and optional raw files. Allow temporary space for the snapshot and ZIP.
3. **Verification.** Check member CRCs and stream the database SHA-256
   from the ZIP. Copy to `garmin_backup_<UTC-stamp>.zip.tmp` at the
   destination and compare the ZIP hashes before renaming to `.zip`.
4. **Rotation.** `--keep-last N` (default 10) prunes older backups in
   the same destination matching `garmin_backup_*.zip`. Never touches
   files that don't match. A DB-only run also retains the last full
   backup even if it falls outside the window. Missing or empty raw
   storage fails a full backup before rotation; use `--db-only` explicitly
   for a database snapshot.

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
./scripts/bash/backup.sh  # paths.backup_dest and backup.keep_last from TOML
./scripts/bash/backup.sh --dest /mnt/backups/garmin --db-only --keep-last 30
```

For a separate mount, add `--require-mount /mnt/backups` to prevent
accidentally writing to local storage if it disappears.

### Restore

Linux (use `--destination` for a different, empty directory):

```bash
./scripts/bash/restore.sh --zip /path/to/backup.zip
```

Windows:

```powershell
.\scripts\restore.ps1 -ZipPath "D:\Backups\Garmin\garmin_backup_2025-12-01_080000.zip" -Destination .
```

Behavior:

* Stop all writers. Restore refuses to merge a raw tree or reuse SQLite
  sidecars. `--force` (`-Force` on Windows) replaces the DB only.
* Stage privately in the destination. Verify ZIP paths, CRCs, manifest
  counts/sizes, DB SHA-256 and SQLite `quick_check` before publishing.
* Ignore old lock files, bundled tokens, settings and unrelated files.
  Sign in again on the new machine. The live database and raw files
  are restored, not the manifest.

You can also use `restore.ps1` to inspect a backup without restoring
by passing a scratch destination:

```powershell
.\scripts\restore.ps1 -ZipPath ... -Destination "C:\temp\garmin-inspect"
```

## Scheduled backups

Linux: see [systemd user timers](new-device-setup.md#linux-systemd-user-timers).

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

1. Clone the repo, copy the TOML and adapt the paths for the device.
2. Bootstrap with `--restore-from` on Linux or `-RestoreFrom` on Windows.
3. Sign in locally with `garmin auth` so the new machine has its own tokens.
4. Run an incremental sync covering the gap since the backup.

## What if a backup is corrupt?

The verification step catches most issues at write time. If a backup
fails to write cleanly:

* A failed destination copy can leave a `.tmp` or `.failed` file;
  a failed local verification never publishes a ZIP.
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
