# MCP client configs

This folder contains paste-ready MCP server entries that point at this
project's `garmin_mcp.server` over stdio. The static files use the
placeholder `<ABSOLUTE_PATH_TO_REPO>` so you can copy them by hand into
your client config if you prefer.

**Prefer the generator** — it produces the same entries with the correct
absolute paths derived from the current device, and merges into any
existing config without touching other servers:

```powershell
# Print every client's merged config (no files written):
python -m garmin_mcp.configgen --client all

# Write every client's config to its conventional location:
python -m garmin_mcp.configgen --client all --write

# Just one client:
python -m garmin_mcp.configgen --client copilot --write
python -m garmin_mcp.configgen --client vscode  --write
python -m garmin_mcp.configgen --client claude  --write
```

The PowerShell wrapper `scripts/install-mcp-configs.ps1` activates the
venv first and forwards every flag.

## Per-client config locations

| Client                 | Location                                                       |
| ---------------------- | -------------------------------------------------------------- |
| GitHub Copilot CLI     | `~/.copilot/mcp-config.json`                                   |
| VS Code Copilot Chat   | `<repo>/.vscode/mcp.json`                                      |
| Claude Desktop         | `%APPDATA%\Claude\claude_desktop_config.json` (Windows) /      |
|                        | `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) |

## Verifying the server is reachable

After writing a config, restart your client and ask:

> Use `garmin_ping` to verify the Garmin Analytics server is online.

If the tool isn't found, re-check the absolute paths in your config and
make sure the venv exists. `scripts/doctor.ps1` will tell you exactly
which check failed.
