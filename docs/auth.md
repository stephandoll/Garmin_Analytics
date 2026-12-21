# Garmin Connect authentication

> The garmin-health-data CLI handles sign-in and token storage. No `.env`
> file is needed. Do not put credentials in arguments, scripts or chat.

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

On **Windows**, bootstrap skips sign-in. For a fresh install, use
`-InitialMode skip` during [setup](new-device-setup.md#windows-bootstrap),
then run:

```powershell
.\.venv\Scripts\garmin.exe auth
```

You'll be prompted for:

1. **Email** — the address on your Garmin Connect account.
2. **Password** — entered without echo.
3. **MFA code** if prompted by Garmin.

On success, an OAuth token is written to
`~/.garminconnect/<user_id>/garmin_tokens.json` and reused
by subsequent downloads. Sign in again if the session expires or is revoked.
If multiple accounts are present, set `[user].user_id` in the local TOML
and keep each account's warehouse separate.

Use the same sign-in command on a new device or when a login expires.
Token presence does not verify a login. To check connectivity with a
real download but without retention, weather or calendar enrichment:

| Platform | Check local files | Download |
| --- | --- | --- |
| Linux | `./scripts/bash/doctor.sh` | `./scripts/bash/sync.sh --skip-retention --skip-weather --skip-training-plan` |
| Windows | `.\scripts\doctor.ps1` | `.\scripts\sync.ps1 -SkipRetention -SkipWeather -SkipTrainingPlan` |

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

- **First run**: run the [quickstart](../README.md#windows-setup) or a
  chunked multi-year `scripts\backfill.ps1` (see [retrying failed
  chunks](troubleshooting.md#backfill-done-with-n-failed-chunks-exit-code-3)).
- **Daily**: `scripts\sync.ps1` runs `garmin_analytics.extract`, then
  attempts calendar sync and weather backfill. Review the
  [privacy settings](../README.md#privacy) before scheduling via
  `scripts\install-scheduled-task.ps1`.
- **Verification**: `scripts\doctor.ps1` checks for token files, opens the
  database read-only and exercises MCP in process. This is not a live login test.

## Security note

Tokens grant Garmin Connect account access used by sync and, when the
optional training-plan push flow is enabled, workout creation/scheduling.
Keep them out of backups by default (the backup tool's
`--include-tokens` flag is opt-in only). Keep them outside your checkout.
Git ignores `.garminconnect/` and named token files, but ignore rules
cannot remove earlier commits. If exposed, revoke the affected Garmin
sessions immediately and follow [SECURITY.md](../SECURITY.md).
