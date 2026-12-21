# MCP client configs

The static JSON files are Windows examples. Replace `<ABSOLUTE_PATH_TO_REPO>`
and check the interpreter path before merging the entry into a client.
On Linux and macOS the interpreter is `.venv/bin/python`, not
`.venv/Scripts/python.exe`.

**Prefer the generator.** It selects the checkout's venv interpreter if
present (otherwise the current Python), preserves other entries in valid
JSON and replaces the server named `garmin-analytics` by default. It can
create a config even if the client is not installed. Preview output
includes other configured servers and may contain secrets. Keep it private.

Register only clients you trust. The Copilot example allows all tools,
including read access to the warehouse and gated plan creation. Review
the [data flows](../README.md#privacy) before use.

From the checkout with the project venv activated:

```powershell
# Print every client's merged config (no files written):
python -m garmin_mcp.configgen --client all

# Write one selected client (choose one):
python -m garmin_mcp.configgen --client copilot --write
python -m garmin_mcp.configgen --client vscode  --write
python -m garmin_mcp.configgen --client claude  --write
```

Without activation, the launchers use the project's interpreter directly:

```powershell
.\scripts\install-mcp-configs.ps1 -Client copilot          # preview
.\scripts\install-mcp-configs.ps1 -Client copilot -Write   # save
```

```bash
./scripts/bash/install-mcp-configs.sh --client copilot --write
```

PowerShell exposes `-Client`, `-Write` and `-Name`. Use the Python CLI
for `--python` and `--repo-root`. Omit the write flag to preview. Omitting
the client selects all three, so specify one when saving.

## Per-client config locations

| Client                 | Location                                                       |
| ---------------------- | -------------------------------------------------------------- |
| GitHub Copilot CLI     | `~/.copilot/mcp-config.json`                                   |
| VS Code Copilot Chat   | `<repo>/.vscode/mcp.json`                                      |
| Claude Desktop (Windows) | `%APPDATA%\Claude\claude_desktop_config.json` |
| Claude Desktop (macOS) | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Claude config fallback (Linux) | `~/.config/Claude/claude_desktop_config.json` |

These are generator targets, not guarantees of client availability.

## Verifying the server is reachable

After writing a config, restart your client and ask:

> Use `garmin_ping` to verify the Garmin Analytics server is online.

If the tool isn't found, check the absolute paths and the client's own
diagnostics. `./scripts/bash/doctor.sh` or `.\scripts\doctor.ps1` checks
the configured command path, server import and an in-process ping. It
does not test the external client's connection.
