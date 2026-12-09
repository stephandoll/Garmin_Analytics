# Garmin Connect authentication

> The garmin-health-data CLI handles auth. This doc explains the one-time
> setup, the March 2026 Cloudflare lockdown workaround, and what to do
> when auth breaks.

## One-time setup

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
`%USERPROFILE%\.garminconnect\<user_id>\garmin_tokens.json` and reused
for every subsequent `garmin extract`. Tokens are long-lived (months);
you'll only re-auth when they expire or when Garmin invalidates them
during a security event.

**`scripts/bootstrap.ps1` runs this for you** during first-time setup.
Running it manually only makes sense after a re-auth event.

## March 2026 Cloudflare lockdown

In March 2026 Garmin tightened its Cloudflare WAF + bot-detection rules.
This broke the community libraries `garth` and `python-garminconnect`.
**`garmin-health-data` 2.11+** ships a self-contained client with the
following defenses:

- A **30–45 second pre-submit delay** before posting credentials (mimics
  human form-fill timing).
- Browser-style headers and a real TLS fingerprint.
- Retry-with-backoff on 429 / 503 responses.

You won't see anything special in normal use — auth just feels slow on
the first attempt (~40 s) and instant after that.

## When auth breaks

Garmin can change their gauntlet at any time. If `garmin auth` starts
returning 403/429 errors consistently:

1. **Wait an hour** — Cloudflare WAF rules often have short cooldowns,
   and persistent retries make it worse.
2. **Upgrade the package**:
   ```powershell
   .\.venv\Scripts\python.exe -m pip install --upgrade "garmin-health-data>=2.11,<3.0"
   ```
3. **Delete cached tokens** if upgrade alone doesn't help:
   ```powershell
   Remove-Item -Recurse -Force "$env:USERPROFILE\.garminconnect"
   garmin auth
   ```
4. **Check upstream**: <https://github.com/garmin-health-data/garmin-health-data>.

While auth is broken, the local warehouse keeps working — the dashboard,
MCP server, and all analytics queries are happy to operate against
whatever data you already have.

## Sync workflow once auth is set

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
