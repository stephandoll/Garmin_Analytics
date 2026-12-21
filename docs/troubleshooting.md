# Troubleshooting

> Start with `./scripts/bash/doctor.sh` on Linux or `scripts\doctor.ps1` on Windows. Then read
> the right log under `<log_dir>` (defaults to `./logs`). This page
> covers the common failures and the structured way to interpret them.

## Step 1: run doctor

```bash
./scripts/bash/doctor.sh
systemctl --user list-timers 'garmin-analytics-*'
```

```powershell
.\scripts\doctor.ps1
```

Doctor prints a line-by-line report (colorized by the Windows wrapper).
It exits nonzero on failure. Warnings alone still give exit code zero.
Each check has one of three outcomes:

| Marker | Meaning |
| --- | --- |
| `OK` (green) | Check passed. |
| `WARN` (yellow) | Non-fatal: feature works but is degraded. |
| `FAIL` (red) | Blocking: fix this before moving on. |

Read failures top-down -- a `FAIL` on Python version cascades into
every other check.

The checks, in order:

1. **Python 3.11+ available** (`python --version`). For an older virtual
   environment, follow the [upgrade instructions](new-device-setup.md#prerequisites).
2. **SQLite >= 3.35** in Python's `sqlite3` module.
3. **The running interpreter is the project venv**.
4. **Required packages import**: `streamlit`, `fastmcp`, `pandas`,
   `plotly`, `garmin_health_data`. If Garmin workout push is enabled,
   `garminconnect` is checked too.
5. **Warehouse readability**: a missing or empty warehouse warns;
   an unreadable database fails.
6. **OAuth token files**: missing tokens warn; multiple logins without
   `[user].user_id` fail. Existence alone does not validate sign-in.
7. **`last_sync.json`** is present and recent (warn if missing or stale;
   fail if the last run reported an error).
8. **MCP config entries** reference commands that exist. A missing
   client config or entry is a warning, not an installation requirement.
9. **In-process MCP handshake** lists tools and calls `garmin_ping`.
10. **The interpreter can import the server** in a separate process.

## Step 2: read the right log

Sync and backup use structured JSON lines and a human-readable `.log.txt`
mirror under `[paths].log_dir` (default `./logs`). Other commands may
only print to the terminal. Inspect these sources **locally**:

| Symptom | Log to read |
| --- | --- |
| Bootstrap or doctor failed | Terminal output and the failing check |
| Sync failed | `sync.log`, `sync_extract.log`, `last_sync.json` beside the DB |
| Backfill failed | Terminal output, retry sidecar and, on POSIX, `backfill_extract.log` |
| Backup failed | `backup.log` and terminal output |
| Dashboard won't start | Launcher terminal or service journal |
| Dashboard-triggered sync failed | `sync_launch_*.log` and sync logs |
| MCP can't list / call tools | Client diagnostics and the doctor's MCP checks |

`RUN_SUMMARY` contains status, duration and operation-specific fields.
For the last recorded sync in a default checkout:

```powershell
Get-Content .\last_sync.json -Raw | ConvertFrom-Json | Select-Object status, latest_date
```

The structured logs and their mirrors rotate daily (`[logging].keep_days`,
default 14). A successful extraction can still have failed optional steps.

## Common failures

### Sync: 401 / 403 / `LoginError` / `AuthError`

**Cause:** OAuth tokens expired or revoked. Garmin's Cloudflare WAF
also returns 403 sometimes during partial outages.

**Fix:**

```powershell
.\.venv\Scripts\garmin.exe auth
```

On Linux use `./scripts/bash/auth.sh` in a terminal. If scheduled sync
fails, check `journalctl --user -u garmin-analytics-sync.service` and
`logs/sync_extract.log`.

You'll be prompted for email + password and, if your account has MFA
enabled, the code. Tokens land under `~/.garminconnect/<id>/`. Re-run
sync.

If `garmin auth` itself fails, see [auth.md](auth.md) for the MFA flow.

### Sign-in: HTTP 429 or `Too Many Requests`

Stop login attempts and follow the [rate-limit guidance](auth.md#http-429-during-sign-in).
The upstream client can try several strategies in one run. A 429 while
loading the login page is not a password or MFA rejection.

### Backfill: `DONE with N failed chunk(s)` (exit code 3)

**Cause:** One or more 6-month chunks failed even after the in-script
retry. Common reasons: a transient Cloudflare 429, a network blip, or
(less often) a specific date range whose Garmin data is malformed.

**What it means:** Exit code 3 is **partial success** — the warehouse
is populated and usable, but some date ranges are missing. The
bootstrap wizard treats this as a warning (not a fail) so MCP and
scheduled-task setup continue.

**Fix:** the failed chunks are listed by index and date range on the
final lines of the script output, and a sidecar JSON is written to
`logs\backfill-failures-<UTC-timestamp>.json`. To retry only the
failures (much faster than re-running the whole range):

```powershell
.\scripts\backfill.ps1 -RetryFailed "logs\backfill-failures-<stamp>.json"
```

If the same chunks keep failing on repeated retries, inspect the
`last_error` field in the sidecar and the backfill output. On Linux,
use `./scripts/bash/backfill.sh --retry-failed /path/to/sidecar.json`.

### Backfill: `DONE: every chunk failed` (exit code 1)

**Cause:** Every chunk failed, which almost always means broken
credentials (`~/.garminconnect/` missing or stale), an account locked
by Garmin's bot protection, or no network at all.

**Fix:**

1. Confirm you can reach Garmin Connect from a browser.
2. Run `.\scripts\doctor.ps1` — it checks tokens and the last-sync
   timestamp.
3. If tokens are stale, re-authenticate by running
   `.venv\Scripts\garmin auth` and then re-run `backfill.ps1`.

### Sync: `database is locked`

**Cause:** something else (an old Streamlit process, a hung
`garmin extract`, a previous backup that didn't close cleanly) is
holding a write lock.

**Fix:**

```powershell
# Find python processes that might be holding the DB.
Get-Process python -ErrorAction SilentlyContinue | Format-Table Id, Path, StartTime
```

Wait for active writers to finish. Close only the application you have
identified as holding the lock, then retry. Do not delete `-wal`, `-shm`
or `-journal` files: they may be needed for recovery. WAL permits
concurrent readers but not multiple simultaneous writers.

### Bootstrap / doctor: `imports: Missing: <pkg>` even though pip says the package IS installed

**Cause:** A previous `pip install` (often the upstream package
restructuring its module layout between versions) left orphan files
behind -- a sibling `.py` module from the old version coexists with
the new package directory, and a stale `__pycache__` makes Python pick
up an `auth.py` that's missing classes the new `oauth_proxy/proxy.py`
needs. The package directory is there, so `pip show fastmcp` succeeds,
but `import fastmcp` raises `ImportError: cannot import name '...'`.

This first surfaced as: `fastmcp` 2.14.x ships both
`fastmcp/server/auth/oauth_proxy.py` (old single-file module from a
prior install) **and** `fastmcp/server/auth/oauth_proxy/` (new
package), and the package's `proxy.py` imports
`PrivateKeyJWTClientAuthenticator` from `auth.py` -- which only exists
in the new layout.

**Fix:** stop jobs using the environment, move only the old `.venv`
aside and follow the [setup instructions](new-device-setup.md#prerequisites).
Use `-InitialMode skip` or `--initial-mode skip` to avoid an unwanted
download. Do not move or delete your data.

The newer `doctor.ps1` / `bootstrap.ps1` distinguishes
`ModuleNotFoundError` ("really missing → pip install") from other
`ImportError` ("installed but broken → uninstall + force-reinstall")
and shows the actual exception.

### Bootstrap: `[XX] initial_sync: sync exited with code 1` with a PowerShell parser error like `The string is missing the terminator: "` or `Missing closing '}'`

**Cause:** A `scripts/*.ps1` file contains a non-ASCII character (em-dash `—`,
en-dash `–`, smart-quote, unicode arrow `→`, etc.) **and** the bootstrap is
launching it via `powershell.exe` (Windows PowerShell 5.1), which reads
`.ps1` files in the system ANSI codepage rather than UTF-8. The em-dash
gets mojibake'd into `â€"` -- and that stray `"` terminates the string
literal early, so the parser sees an unclosed `{` and bails.

The repo policy is **scripts/\*.ps1 must be pure ASCII** -- enforced by
`tests/test_scripts_encoding.py`. Run that test before pushing any change
to a `.ps1` file.

**Fix if you hit this in the wild:**

1. `git pull` (this section was added together with a guard test plus the
   removal of every non-ASCII character that previously shipped).
2. If you've added a `.ps1` of your own with smart punctuation, replace
   `—`/`–` with `-` or `--`, `→` with `->`, smart quotes with `'`/`"`,
   and `…` with `...`.
3. As a belt-and-braces measure, `bootstrap.py` now prefers `pwsh.exe`
   (PowerShell 7+, UTF-8 native) over `powershell.exe` when both are
   installed -- install [PowerShell 7](https://aka.ms/powershell) and the
   ANSI-codepage reader stops being a factor at all.

### Dashboard: `streamlit: command not found` or import errors

After updating the checkout, stop and restart the dashboard process. A
browser refresh alone can leave an older Python module loaded. If you run
the dashboard as a systemd user service, restart that service instead of
starting a second server.

If imports still fail, check that the project environment uses Python 3.11+
and update its dashboard dependencies (Streamlit 1.68+).

**Fix:**

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dashboard]"
.\scripts\dashboard.ps1
```

On Linux or macOS:

```bash
.venv/bin/python -m pip install -e '.[dashboard]'
./scripts/bash/dashboard.sh
```

If `.venv` is missing or uses an older Python, follow the
[setup instructions](new-device-setup.md#prerequisites).

### Dashboard: pages crash with "no such table: <name>"

**Cause:** Database is empty (no sync has run) or the upstream schema
has drifted.

**Fix:**

```powershell
.\scripts\doctor.ps1
.\scripts\sync.ps1 -Days 30
```

Refresh the dashboard browser tab. Cache invalidates the moment the
DB is updated.

### MCP: Copilot says "no tools available" / can't find `garmin_*`

**Cause:** The MCP config in your client doesn't point at this
machine's venv, or the client wasn't restarted after install.

**Fix:**

```powershell
.\scripts\install-mcp-configs.ps1 -Client copilot -Write
```

For VS Code use `-Client vscode`. Without `-Write` the command only
previews the merged configuration. On Linux use
`./scripts/bash/install-mcp-configs.sh --client copilot --write`.
Then **fully quit and re-open** Copilot CLI (or VS Code) -- MCP
servers are spawned at client startup. From inside the client:

> ping the garmin server

Should return `{ok: true, ts: ...}` from `garmin_ping`.

If still failing, check the client's diagnostics and the doctor's
`mcp:handshake`, `mcp:<client>` and `subprocess` checks. An in-process
ping does not guarantee the external client is using the right config.
See [client setup](../mcp-configs/README.md).

### MCP: query rejected as a write or unsupported statement

**Cause:** The safety layer in
[`src/garmin_mcp/safety.py`](../src/garmin_mcp/safety.py) blocks all
write/DDL operations (INSERT, UPDATE, DELETE, CREATE, DROP, ALTER,
PRAGMA, ATTACH, etc.). `garmin_query` is read-only; the separate
training-plan creation tool does not grant SQL write access.

**Fix:** rewrite the query as a pure `SELECT` (or `WITH ... SELECT`).
If the LLM keeps trying write queries, prompt it more directly:
"This is a read-only data warehouse. Run a SELECT to answer it."

### MCP: query times out

**Cause:** SQLite query hit the watchdog timeout. The query is
probably hitting `activity_ts_metric` without filtering by activity_id
or time range.

**Fix:**

1. Prefer a [purpose-built tool](mcp-tools.md#choosing-the-right-tool).
2. Inspect `garmin_schema()` and limit the query to needed columns,
   activities or dates. Pass bind values as a list.
3. Check `[mcp].query_timeout_sec`. The server enforces the smaller of
   this value and 30 seconds. A larger setting cannot raise the ceiling.

### Backup: verification failed

**Cause:** The `testzip()` or SHA-256 round-trip check after writing
detected corruption. Usually disk full or a flaky external drive.

**Fix:**

* A failed copy may leave `.zip.tmp` or `.zip.failed`. Local staging
  errors may leave no archive at the destination.
* Inspect `backup.log` and the command's error output privately.
* Free up space / swap the drive and re-run. Backups are idempotent
  -- each run produces a fresh ZIP.

### Backup: "directory not writable" / permission denied

**Cause:** OneDrive sometimes file-locks during sync; network shares
need auth; external drives may be mounted read-only.

**Fix:** point `--dest` at a folder you know is writable and re-run.

### Scheduled task: "Status: Ready" but never runs

**Cause:** Common Windows pitfalls -- task set to "only when user is
logged on" but you ran it from an admin shell; battery setting blocks
it on laptops; the script or PowerShell executable moved after the task
was registered. Result `2147942402` (`0x80070002`) means a file was not
found; check the action's executable as well as its script path.

**Fix:**

* Task Scheduler -> "Garmin Analytics Daily Sync" / "Garmin Analytics Weekly Backup" -> right-click
  -> "Run" -- this exposes the immediate failure reason in the
  History tab.
* Refresh the action with an existing PowerShell executable:

  ```powershell
  .\scripts\install-scheduled-task.ps1
  .\scripts\install-backup-task.ps1 -Dest "D:\Backups\Garmin"
  ```

  For an existing backup task, use its current destination, `-KeepLast`,
  and any `-DbOnly` / `-IncludeTokens` flags if you want to retain them.
  Both installers update only the action of an existing task, preserving
  its schedule, principal, and settings. Time/schedule options apply to
  new tasks only; use Task Scheduler to change an existing trigger.
  Installers prefer an existing `pwsh` application on PATH, falling back
  to an existing `powershell` application. Both set an explicit repository
  working directory.

* Confirm "Allow task to be run on demand" is checked.

## Where to look when nothing matches

1. `last_sync.json` (path from `garmin_analytics.toml`, default
   `./last_sync.json`) for the headline `{status, err, latest_date}`.
2. [The relevant output or log](#step-2-read-the-right-log).
3. `.\scripts\doctor.ps1` or `./scripts/bash/doctor.sh`.

## Reporting bugs

Include the project version, OS, Python and SQLite versions, steps using
[synthetic fixtures](../CONTRIBUTING.md) and a short sanitized error.
Never paste logs, full doctor output, paths, account IDs or MCP configs.
Do not attach databases, backups, real screenshots, routes or raw exports.
Use [private reporting](../SECURITY.md) for security and privacy concerns.
