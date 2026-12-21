# Copilot instructions for Garmin Analytics

## Commands

- Install the package the way CI does: `python -m pip install --upgrade pip` then `pip install -e ".[dev,dashboard,mcp,weather]"`. `.[all]` also includes optional Garmin push support.
- Run offline CI tests: `pytest --maxfail=5 -q -m "not needs_network"`. Plain `pytest -q` includes live provider tests.
- Run a single test: `pytest -q tests\test_config.py::test_defaults_only_when_no_file`.
- Lint and format-check: `ruff check .` and `ruff format --check .`. To apply fixes, run `ruff check . --fix` and `ruff format .`.
- Run all pre-commit hooks: `pre-commit run --all-files`.
- Launch the dashboard on loopback: `.\scripts\dashboard.ps1` or `./scripts/bash/dashboard.sh`.
- Launch the MCP server over stdio: `python -m garmin_mcp.server` or `garmin-mcp`.
- Preview MCP configs: `python -m garmin_mcp.configgen --client copilot` or `.\scripts\install-mcp-configs.ps1 -Client copilot`. Add `--write` or `-Write` to register. Keep merged previews private.

## Architecture

Garmin Analytics is local-first. The upstream `garmin-health-data` CLI writes the git-ignored SQLite warehouse (`garmin_data.db`) and raw files (`garmin_files\`). This repo configures, schedules, backs up, and reads that warehouse; it should not reimplement Garmin extraction.

The SQLite warehouse is the single source of truth. `src\garmin_analytics\` is the dependency-light core used by everything else: config loading, read-only DB helpers, compatibility views, schema introspection, intraday shaping, training metrics, similarity search, weather backfill, backup, bootstrap, and diagnostics. Dashboard and MCP code may import from `garmin_analytics`; the core package should not import dashboard or MCP modules.

`src\garmin_dashboard\` is a Streamlit multipage app. Pages read through `_data.py`, whose cached helpers use `(db_mtime, params)` so Streamlit data invalidates as soon as the warehouse changes.

`src\garmin_mcp\` is a FastMCP stdio server. `server.py` wires thin tool wrappers over `src\garmin_mcp\tools\`. Warehouse reads use a lazy read-only connection. `safety.py` guards `garmin_query`. Plan creation can write local artifacts and optionally push confirmed workouts.

`garmin_analytics.toml` is the single user config source. Defaults live in `garmin_analytics.toml.example`; user-specific config, local DBs, raw Garmin files, logs, sync status, `.env`, and token JSON files are git-ignored.

## Conventions

- Route all settings through `garmin_analytics.config.load_config`. If a new setting belongs in config, add it to the dataclasses and `garmin_analytics.toml.example` instead of adding ad hoc environment reads or CLI-only behavior.
- Open warehouse readers through `garmin_analytics.db.open_read_only` or `read_only_connection`; these set `mode=ro`, `query_only=ON`, WAL/index setup, row factories, and standard PRAGMAs. Use writable connections only for legitimate write paths such as sync/backfill, weather upserts, backup snapshots, and index/view initialization.
- Query compatibility views (`v_activity`, `v_intraday_*`, `v_activity_ts_metric`, `v_personal_record`) instead of raw upstream tables when adding analytics, dashboard, or MCP readers. Real `garmin-health-data` schemas and test fixtures differ; `db_compat_views.py` normalizes them. New activity fields must be added to `_build_v_activity`'s `select_parts` or MCP/dashboard consumers cannot see them.
- Warehouse timestamps are naive UTC strings in SQLite's `YYYY-MM-DD HH:MM:SS` format. Use `garmin_analytics.db.sql_dt()` for SQL range parameters; do not use `datetime.isoformat()` for DB comparisons. User-facing "day" filters mean the configured local calendar day, so dashboard code should use `_data.local_day_to_utc_window()` / local-day loaders.
- Keep analytics read-only and prefer purpose-built tools over `garmin_query`. Preserve the explicit Garmin write gates. Label units/ranges and cap intraday series at the lower configured limit or 500 points. Tool docstrings need `Returns:`, `Args:` when arguments exist, `Use when:`, and `Don't use when:`. Keep `docs/mcp-tools.md` headings aligned with the registered inputs.
- Pytest generates temporary synthetic SQLite databases from `tests\fixtures\build_fixture.py`; never commit a warehouse. No Garmin credentials are required. Use `fastmcp.Client(server)` for in-process tests, not server-side `list_tools()` / `call_tool()`.
- Keep every `scripts\*.ps1` file pure ASCII. `tests\test_scripts_encoding.py` guards this because Windows PowerShell 5.1 reads `.ps1` files through the ANSI codepage.
- `activity_path.path_json` from `garmin-health-data` uses GeoJSON-style `[lon, lat]` pairs; dashboard map parsing accepts both shapes but should prefer `[lon, lat]` when extending GPS path logic.
