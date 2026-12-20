# Garmin Connect authentication

> The garmin-health-data CLI handles sign-in and token storage.

## One-time setup

On **Linux**, the `garmin-health-data` Python package installs a native
console command in the project venv. No Windows EXE is needed. After
bootstrap, run this in a terminal, not through a scheduled job or chat:

```bash
./scripts/bash/auth.sh
```

This runs the project's `garmin auth` command without credential arguments.
Interactive Linux bootstrap offers this step when no local tokens exist.
Do not paste credentials or MFA codes into chat, scripts or configuration.

On **Windows**:

```powershell
.\.venv\Scripts\Activate.ps1
garmin auth
```

You'll be prompted for:

1. **Email** — the address on your Garmin Connect account.
2. **Password** — entered without echo.
3. **MFA code** (if enabled) — Garmin texts/emails a 6-digit code; type
   it in. The CLI waits up to 5 minutes.

On success, an OAuth token is written to
`~/.garminconnect/<user_id>/garmin_tokens.json` and reused
for every subsequent `garmin extract`. Tokens are long-lived (months);
you'll only re-auth when they expire or when Garmin invalidates them
during a security event.

Use the same command on a new device or when a login expires. Check local
token discovery with `./scripts/bash/doctor.sh` and verify connectivity
with `./scripts/bash/sync.sh --skip-retention`. The presence of a token
file alone does not verify the login.

## HTTP 429 during sign-in

One `garmin auth` invocation can report several login strategies. A 429
on the initial GET or embed page means the server refused to load that
page before the credential check. It does not indicate a bad password.
The Linux launcher returns exit code 75 for a reported rate limit and
does not start another login. Ignore any generic suggestion to try again
immediately.

1. Stop attempts. Honor `Retry-After` if supplied. Otherwise wait at
   least an hour after the last attempt; the actual limit can last longer.
2. Check [Garmin Connect status](https://connect.garmin.com/status/).
   If sign-in works on the regular Garmin Connect site, try the launcher
   **once** from your terminal. A browser login alone does not sign in the CLI.
3. If only the CLI still gets 429, stop retrying and check
   [upstream support](https://github.com/diegoscarabelli/garmin-health-data/issues).
   Report the client version and redacted error, never credentials,
   cookies, sign-in URLs or tokens. If the site also fails, use
   [Garmin Support](https://support.garmin.com/).

No database restore or password reset is needed for a 429. Keep scheduled
sync disabled until a manual sync succeeds. The dashboard and MCP server
can still use the restored data.

## Sync workflow once auth is set

For Linux, see [migration and systemd timers](new-device-setup.md#linux).
For Windows:

- **First run**: chunked multi-year backfill via `scripts\backfill.ps1`
  (see `docs/backup-and-restore.md` for the resume story).
- **Daily**: `scripts\sync.ps1` runs an incremental `garmin extract`
  followed by weather backfill. Wire it to Windows Task Scheduler via
  `scripts\install-scheduled-task.ps1`.
- **Verification**: `scripts\doctor.ps1` checks tokens exist, the DB is
  writable, and the MCP server starts.

## Security note

Tokens grant Garmin Connect account access used by sync and, when the
optional training-plan push flow is enabled, workout creation/scheduling.
Keep them out of backups by default (the backup tool's
`--include-tokens` flag is opt-in only). Never commit them to git —
`.gitignore` already excludes the whole `~/.garminconnect/` path
pattern. If a token is ever exposed, revoke all sessions in Garmin
Connect → Account Settings → Sign-in & Security → Active Sessions.
