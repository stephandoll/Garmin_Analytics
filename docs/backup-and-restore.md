# Backup and restore

> Local ZIP backups of your Garmin warehouse. User-chosen destinations,
> verified writes, atomic renames, rotation, optional token inclusion.

Source: [`src/garmin_analytics/backup.py`](../src/garmin_analytics/backup.py).
CLIs: [`scripts/backup.ps1`](../scripts/backup.ps1) and
[`scripts/restore.ps1`](../scripts/restore.ps1), or
[`scripts/bash/backup.sh`](../scripts/bash/backup.sh) and
[`scripts/bash/restore.sh`](../scripts/bash/restore.sh) on POSIX.

## Why backup matters

Garmin Connect is *not* a backup of your warehouse. Keep a private copy
of the database and raw files in case of:

* a corrupted `garmin_data.db` (rare; SQLite is robust, but power loss
  during a write can do damage),
* an overly aggressive retention policy,
* a stolen / lost laptop,
* a migration to a new machine.

## What goes in a backup

**Included by default:**

| Item | Why |
| --- | --- |
| `garmin_data.db` | Canonical normalized data |
| `garmin_files/` (regular files throughout the tree, excluding symlinks, `.lock` and `.sync.lock`) | Original data for offline reprocessing |
| `BACKUP_MANIFEST.json` | Versions, row counts per table, file count + total bytes, SHA-256 of `garmin_data.db`, timestamp, hostname |

**Excluded by default:**

| Item | Why |
| --- | --- |
| `~/.garminconnect/<id>/garmin_tokens.json` | OAuth tokens are sensitive. Re-run `garmin auth` on the restore machine. |
| `garmin_analytics.toml` and MCP configs | Copy the TOML separately and regenerate client paths on the new device. |
| `.venv/`, `__pycache__/`, `logs/`, `training_plans/`, `exports/` | Recreate the environment; preserve any needed reports, plans and workout receipts separately. |

These exclusions assume the standard layout. **Do not store unrelated
files or credentials inside `garmin_files/`.** Backups are compressed,
not encrypted by the backup tool.

## How the backup is created safely

1. **Online SQLite snapshot.** Uses
   [`sqlite3.Connection.backup()`](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)
   to snapshot `garmin_data.db` to a temp file without holding write
   locks. This snapshots SQLite, not the raw file tree. A full POSIX
   backup waits for the shared sync lock; avoid concurrent raw-file
   changes, especially on Windows.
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
| `-DbOnly` | off | Skip the entire raw tree. Do not assume older raw files can be downloaded again. |
| `-KeepLast <n>` | 10 | Retain the newest N archives, including this one, subject to full-backup protection. |
| `-IncludeTokens` | off | Can bundle all files under `~/.garminconnect/`, across accounts. Leave off. |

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
.\scripts\restore.ps1 -ZipPath "D:\Backups\Garmin\garmin_backup_20251201_080000.zip"
```

Behavior:

* Stop all writers. Restore refuses to merge a raw tree or reuse SQLite
  sidecars. `--force` (`-Force` on Windows) replaces the DB only.
* Stage privately in the destination. Verify ZIP paths, CRCs, manifest
  counts/sizes, DB SHA-256 and SQLite `quick_check` before publishing.
* Ignore old lock files, bundled tokens, settings and unrelated files.
  Sign in again on the new machine. The live database and raw files
  are restored, not the manifest.

Use an exact archive path. The default destination is the configured
database directory. To inspect a backup, restore it to a **new private
scratch directory** instead. This writes a copy of the data:

```powershell
.\scripts\restore.ps1 -ZipPath "D:\Backups\Garmin\garmin_backup_20251201_080000.zip" -Destination "$HOME\garmin-inspect"
```

## Scheduled backups

Linux: see [systemd user timers](new-device-setup.md#linux-systemd-user-timers).

```powershell
.\scripts\install-backup-task.ps1 -Dest "D:\Backups\Garmin" -Schedule Weekly
```

Registers a Windows Scheduled Task that runs `backup.ps1` with your
chosen destination. Windows `Daily` and `Weekly` use calendar triggers;
`Monthly` repeats every 30 days, not on the first of each month.
Linux systemd's `monthly` uses the first of the month. The Windows task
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
| Cloud-synced folder | Use end-to-end encryption. Provider encryption at rest alone is not the same. |
| BitLocker external USB drive | **Good** -- offline, encrypted. |
| Plain external USB | OK if physically secure. |
| Plain folder in cloud sync that isn't encrypted | **Bad** -- backups contain GPS routes, HR, body composition, cycle data. |
| Network share without auth | **Bad** -- same reason. |
| Git repo | **No** -- backups are large binary blobs and contain personal data. |

Omit `--include-tokens` / `-IncludeTokens` to exclude OAuth tokens.
The CLI uses a switch, not a boolean argument or the TOML value.
Sign in again on a new machine; restore ignores any bundled credentials.

## Backup contents and privacy

Backups contain potentially sensitive personal data:

* GPS routes (reveal home and work locations)
* Body composition (weight, body fat %)
* Cycle tracking
* HRV, RHR, sleep stages, stress
* Performance metrics that may be tied to identifiable race results

The manifest also contains the source hostname. Check `paths.backup_dest`
before using the POSIX default and never attach an archive to a bug report.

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

To check ZIP member CRCs, use the exact archive filename:

```powershell
python -c "import zipfile, sys; print(zipfile.ZipFile(sys.argv[1]).testzip() or 'OK')" `
  "D:\Backups\Garmin\garmin_backup_20251201_080000.zip"
```

`OK` means every member's CRC checks out. This does not check the
manifest or SQLite contents. Restore to a scratch directory for that.

## What backups can NOT recover

* **OAuth tokens** -- restore never installs them, even if bundled.
  Re-run `garmin auth`.
* **Activities not yet synced from your devices** -- the backup is a
  snapshot of `garmin_data.db`, which only has what's been pulled from
  Garmin Connect.
* **Phantom data Garmin retroactively changed** -- if Garmin recomputes
  your VO2max or training status, only the latest sync sees it. Your
  backup preserves whatever the value was at backup time.
