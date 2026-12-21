"""Generate MCP client configs with correct per-device absolute paths.

Three MCP clients are supported out of the box:

* **GitHub Copilot CLI** — ``~/.copilot/mcp-config.json``, schema
  ``{"mcpServers": {"<name>": {"type": "stdio", "command": ..., "args": [...], "tools": ["*"]}}}``.
* **VS Code Copilot Chat** — ``.vscode/mcp.json`` in this repo, schema
  ``{"servers": {"<name>": {"type": "stdio", "command": ..., "args": [...]}}}``.
* **Claude Desktop** — ``%APPDATA%/Claude/claude_desktop_config.json``
  on Windows, ``~/Library/Application Support/Claude/claude_desktop_config.json``
  on macOS or ``~/.config/Claude/claude_desktop_config.json`` elsewhere, schema
  ``{"mcpServers": {"<name>": {"command": ..., "args": [...]}}}``.

The generator computes the absolute path to the project's Python
interpreter (the venv if present, else the current ``sys.executable``)
and produces:

* A standalone JSON snippet — for printing or for pasting into a fresh
  config file.
* A safe merge into an existing config — leaves unrelated server entries
  alone, replaces only the entry matching ``--name``.

It is invoked by :mod:`garmin_analytics.bootstrap` for selected clients, and
is exposed as a standalone CLI for users who want to re-emit configs
after moving the repo:

.. code-block:: shell

   python -m garmin_mcp.configgen --client all --print
   python -m garmin_mcp.configgen --client copilot --write
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "CLIENTS",
    "ClientSpec",
    "build_entry",
    "build_full_config",
    "default_config_path",
    "default_python_executable",
    "main",
    "merge_into_existing",
    "render_config_json",
]


_REPO_ROOT: Path = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class ClientSpec:
    """Static metadata for a supported MCP client config format."""

    key: str
    display_name: str
    root_key: str  # "mcpServers" (Copilot CLI / Claude) or "servers" (VS Code)
    include_type: bool  # whether to emit a "type" field on entries
    include_tools_wildcard: bool  # whether to emit "tools": ["*"]


CLIENTS: dict[str, ClientSpec] = {
    "copilot": ClientSpec(
        key="copilot",
        display_name="GitHub Copilot CLI",
        root_key="mcpServers",
        include_type=True,
        include_tools_wildcard=True,
    ),
    "vscode": ClientSpec(
        key="vscode",
        display_name="VS Code Copilot Chat",
        root_key="servers",
        include_type=True,
        include_tools_wildcard=False,
    ),
    "claude": ClientSpec(
        key="claude",
        display_name="Claude Desktop",
        root_key="mcpServers",
        include_type=False,
        include_tools_wildcard=False,
    ),
}


def default_python_executable(repo_root: Path | None = None) -> Path:
    """Return the Python interpreter the server should launch under.

    Prefers a venv inside the repo (``./.venv``) since that's what
    ``bootstrap.ps1`` creates. Falls back to ``sys.executable`` for
    contributors running outside a venv (e.g., system Python).
    """
    repo = (repo_root or _REPO_ROOT).resolve()
    candidates: Iterable[Path]
    if platform.system() == "Windows":
        candidates = [repo / ".venv" / "Scripts" / "python.exe"]
    else:
        candidates = [repo / ".venv" / "bin" / "python"]
    for cand in candidates:
        if cand.is_file():
            # On Linux the venv executable is a symlink. Its target has no project packages.
            return cand
    return Path(sys.executable).absolute()


def default_config_path(client: str) -> Path:
    """Return the conventional on-disk location for *client* on this OS.

    Used by ``--write`` and by the bootstrap wizard. For VS Code the
    canonical location is project-local (``<repo>/.vscode/mcp.json``)
    so multi-device users get the right configuration when they open
    the repo.
    """
    spec = _client_spec(client)
    home = Path.home()
    system = platform.system()
    if spec.key == "copilot":
        # Copilot CLI: ~/.copilot/mcp-config.json on every platform.
        return home / ".copilot" / "mcp-config.json"
    if spec.key == "vscode":
        return _REPO_ROOT / ".vscode" / "mcp.json"
    if spec.key == "claude":
        if system == "Windows":
            appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
            return appdata / "Claude" / "claude_desktop_config.json"
        if system == "Darwin":
            return (
                home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
            )
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    msg = f"Unknown client: {client!r}"
    raise ValueError(msg)


def build_entry(
    client: str,
    *,
    python_executable: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Build the per-server entry dict for *client*.

    The entry launches ``<python> -m garmin_mcp.server`` from the repo
    root with the correct absolute paths. Only the fields recognized by
    each client's config schema are emitted (no extra keys that would
    look like typos).
    """
    spec = _client_spec(client)
    repo = Path(repo_root).resolve() if repo_root else _REPO_ROOT
    python = (
        Path(python_executable).expanduser().absolute()
        if python_executable
        else default_python_executable(repo)
    )

    entry: dict[str, Any] = {
        "command": str(python),
        "args": ["-m", "garmin_mcp.server"],
        "cwd": str(repo),
    }
    if spec.include_type:
        entry = {"type": "stdio", **entry}
    if spec.include_tools_wildcard:
        entry["tools"] = ["*"]
    return entry


def build_full_config(
    client: str,
    *,
    name: str = "garmin-analytics",
    python_executable: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Build the full config-file dict for *client* (single Garmin entry)."""
    spec = _client_spec(client)
    return {
        spec.root_key: {
            name: build_entry(
                client,
                python_executable=python_executable,
                repo_root=repo_root,
            )
        }
    }


def merge_into_existing(
    existing: dict[str, Any] | None,
    client: str,
    *,
    name: str = "garmin-analytics",
    python_executable: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Merge our entry into *existing*, leaving other servers untouched.

    A missing or empty config is replaced with a fresh one. An existing
    entry with the same ``name`` is overwritten with the freshly
    generated values (so re-running after moving the repo updates the
    paths). Top-level keys other than the client's ``root_key`` are
    preserved as-is — VS Code mcp.json, for example, may contain an
    ``inputs`` array.
    """
    spec = _client_spec(client)
    base: dict[str, Any] = dict(existing) if existing else {}
    servers = dict(base.get(spec.root_key, {}))
    servers[name] = build_entry(
        client,
        python_executable=python_executable,
        repo_root=repo_root,
    )
    base[spec.root_key] = servers
    return base


def render_config_json(config: dict[str, Any]) -> str:
    """Stable, human-readable serialization of a config dict."""
    return json.dumps(config, indent=2, sort_keys=False) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m garmin_mcp.configgen``."""
    parser = argparse.ArgumentParser(
        prog="python -m garmin_mcp.configgen",
        description="Generate MCP client configs with this device's absolute paths.",
    )
    parser.add_argument(
        "--client",
        choices=[*CLIENTS.keys(), "all"],
        default="all",
        help="Which MCP client(s) to generate for (default: all).",
    )
    parser.add_argument(
        "--name",
        default="garmin-analytics",
        help="Server entry name (default: garmin-analytics).",
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=None,
        help="Override the Python executable (defaults to .venv if present).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Override the repo root (defaults to this checkout).",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="Print merged configs (default). Keep previews private: other entries may contain secrets.",
    )
    group.add_argument(
        "--write",
        action="store_true",
        help="Write the merged config to the conventional location for the client.",
    )
    args = parser.parse_args(argv)

    clients = list(CLIENTS.keys()) if args.client == "all" else [args.client]
    rc = 0
    for client in clients:
        try:
            rc |= _emit_for(
                client,
                name=args.name,
                python_exec=args.python,
                repo_root=args.repo_root,
                write=args.write,
            )
        except Exception as exc:  # surface per-client errors but keep going
            print(f"[{client}] ERROR: {exc}", file=sys.stderr)
            rc = 1
    return rc


def _emit_for(
    client: str,
    *,
    name: str,
    python_exec: Path | None,
    repo_root: Path | None,
    write: bool,
) -> int:
    spec = _client_spec(client)
    target = default_config_path(client)
    existing = _read_existing(target)
    merged = merge_into_existing(
        existing,
        client,
        name=name,
        python_executable=python_exec,
        repo_root=repo_root,
    )
    rendered = render_config_json(merged)

    if write:
        target.parent.mkdir(parents=True, exist_ok=True)
        # Atomic-ish write: write to .tmp then rename.
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(rendered, encoding="utf-8")
        tmp.replace(target)
        print(f"[{spec.display_name}] wrote {target}", file=sys.stderr)
    else:
        print(f"# {spec.display_name} -> {target}")
        print(rendered, end="")
    return 0


def _read_existing(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        msg = f"existing config at {path} is not valid JSON: {exc}"
        raise ValueError(msg) from exc


def _client_spec(client: str) -> ClientSpec:
    try:
        return CLIENTS[client]
    except KeyError:
        msg = f"Unknown client: {client!r}. Valid: {sorted(CLIENTS.keys())}"
        raise ValueError(msg) from None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
