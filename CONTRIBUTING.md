# Contributing to Garmin Analytics

Use a clean checkout with **no Garmin account, tokens, personal configuration
or warehouse**. You do not need bootstrap, scheduled jobs or an MCP client
to run the tests.

## Development setup

Use Python 3.11 or 3.12. From the repository root:

```sh
python -m venv .venv
```

Activate with `source .venv/bin/activate` in Bash or
`.\.venv\Scripts\Activate.ps1` in PowerShell. Then run:

```sh
python -m pip install --upgrade pip
pip install -e ".[dev,dashboard,mcp,weather]"
pre-commit install
```

Installation and initial hook setup download dependencies. The default CI
test selection below uses synthetic data and does not require live services.
Streamlit is needed even for tests that only import the dashboard loaders.

```sh
pre-commit run --all-files
ruff check .
ruff format --check .
pytest --maxfail=5 -q -m "not needs_network"
```

Hooks may format files. Review the resulting diff. Tests marked `needs_network`
can contact external providers; run them only deliberately.

## Updating dependencies

Bootstrap and CI install from `pyproject.toml`. Keep its version bounds
compatible with the pins in `requirements-lock.txt`, the Windows Python
3.12 snapshot for the dashboard, dev, MCP and weather extras. Regenerate
it from any platform using the `uv pip compile` command in its header.
Append `--upgrade-package NAME` for each dependency to refresh. Check
`python -m pip check` and the offline suite in a fresh environment; passing
CI alone does not verify the Windows lock.

## Reproduce with synthetic data

`tests/conftest.py` builds a temporary base database once per test session.
Use `sample_db_copy` or `sample_conn` for changes. Tests that need the
calendar, course and planned workout tables can call
`build_fixture(tmp_path / "garmin_data.db")` from `tests.fixtures.build_fixture`.
Anchor populated reports to the fixture's June 2024 dates. Never replace
these fixtures with a real export, even a cropped or anonymized one.

Keep changes focused and add a regression test for new behavior. Use the
shared config, read-only DB helpers and compatibility views. Display local
times and labeled units; keep stored instants in UTC and measurements in SI.
See [architecture](docs/architecture.md) and keep `scripts/*.ps1` ASCII for
Windows PowerShell 5.1.

For MCP changes, update the [catalog](docs/mcp-tools.md) and client-visible
tool descriptions. Include `Returns:`, `Args:` for tools with parameters,
`Use when:` and `Don't use when:`. The catalog test compares names,
parameters, required arguments and defaults against FastMCP. Verify examples
against synthetic responses separately.

## Before opening a pull request

Use a branch, review `git diff --cached` privately and check your commit
author email. Consider a [GitHub no-reply address](https://docs.github.com/en/account-and-profile/how-tos/email-preferences/setting-your-commit-email-address).
Never force-add ignored files. If a privacy hook fails, inspect the flagged
paths locally; do not upload scanner output or bypass the hook.

Describe the change, user-visible effects and checks performed. Use only
synthetic examples in issues, PRs, screenshots and recordings. Do not attach
logs, config previews, account IDs, routes, health data, raw files, databases
or backups. Follow [SECURITY.md](SECURITY.md) for sensitive reports.
