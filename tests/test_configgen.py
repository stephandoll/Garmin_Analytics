"""Tests for ``garmin_mcp.configgen``."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from garmin_mcp import configgen


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """A pretend repo with a venv layout so default_python_executable resolves."""
    repo = tmp_path / "Garmin_Analytics"
    venv_python = repo / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("")  # presence is what matters; not executed in tests
    return repo


def _entry(client: str, fake_repo: Path) -> dict:
    return configgen.build_entry(client, repo_root=fake_repo)


def test_build_entry_copilot_uses_stdio_type_and_tools_wildcard(fake_repo):
    e = _entry("copilot", fake_repo)
    assert e["type"] == "stdio"
    assert e["args"] == ["-m", "garmin_mcp.server"]
    assert e["tools"] == ["*"]
    assert Path(e["cwd"]) == fake_repo.resolve()
    assert Path(e["command"]) == fake_repo / ".venv" / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python"
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX venv layout")
def test_venv_symlink_is_not_resolved_to_system_python(tmp_path):
    base = tmp_path / "python3"
    base.touch()
    venv = tmp_path / ".venv/bin/python"
    venv.parent.mkdir(parents=True)
    venv.symlink_to(base)
    for override in (None, venv):
        entry = configgen.build_entry("copilot", repo_root=tmp_path, python_executable=override)
        assert Path(entry["command"]) == venv


def test_build_entry_vscode_no_tools_wildcard(fake_repo):
    e = _entry("vscode", fake_repo)
    assert e["type"] == "stdio"
    assert "tools" not in e
    assert e["args"] == ["-m", "garmin_mcp.server"]


def test_build_entry_claude_has_no_type(fake_repo):
    e = _entry("claude", fake_repo)
    assert "type" not in e
    assert "tools" not in e
    assert e["args"] == ["-m", "garmin_mcp.server"]


def test_build_full_config_uses_correct_root_key(fake_repo):
    assert "mcpServers" in configgen.build_full_config("copilot", repo_root=fake_repo)
    assert "servers" in configgen.build_full_config("vscode", repo_root=fake_repo)
    assert "mcpServers" in configgen.build_full_config("claude", repo_root=fake_repo)


def test_build_entry_unknown_client_raises():
    with pytest.raises(ValueError, match="Unknown client"):
        configgen.build_entry("bogus")


def test_merge_into_existing_preserves_unrelated_servers(fake_repo):
    existing = {
        "mcpServers": {
            "watson": {"type": "http", "url": "https://mcp.example.com/"},
            "garmin-analytics": {"command": "old-path", "args": []},
        }
    }
    merged = configgen.merge_into_existing(existing, "copilot", repo_root=fake_repo)
    assert merged["mcpServers"]["watson"] == existing["mcpServers"]["watson"]
    new_entry = merged["mcpServers"]["garmin-analytics"]
    assert new_entry["type"] == "stdio"
    assert new_entry["args"] == ["-m", "garmin_mcp.server"]
    assert Path(new_entry["cwd"]) == fake_repo.resolve()


def test_merge_into_existing_handles_missing_input(fake_repo):
    merged = configgen.merge_into_existing(None, "copilot", repo_root=fake_repo)
    assert list(merged["mcpServers"].keys()) == ["garmin-analytics"]


def test_merge_into_existing_preserves_other_top_level_keys(fake_repo):
    """VS Code's mcp.json may contain an `inputs` array — keep it intact."""
    existing = {"servers": {}, "inputs": [{"id": "garmin-key", "type": "promptString"}]}
    merged = configgen.merge_into_existing(existing, "vscode", repo_root=fake_repo)
    assert merged["inputs"] == existing["inputs"]
    assert "garmin-analytics" in merged["servers"]


def test_render_config_json_is_stable_and_pretty(fake_repo):
    cfg = configgen.build_full_config("copilot", repo_root=fake_repo)
    s = configgen.render_config_json(cfg)
    assert s.endswith("\n")
    assert json.loads(s) == cfg
    assert '"type": "stdio"' in s


def test_default_config_path_per_client(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))

    copilot = configgen.default_config_path("copilot")
    assert copilot.name == "mcp-config.json"
    assert copilot.parent.name == ".copilot"

    claude = configgen.default_config_path("claude")
    assert claude.name == "claude_desktop_config.json"
    assert claude.parent.name == "Claude"
    assert "Roaming" in claude.as_posix()


def test_cli_print_emits_merged_config(fake_repo, capsys):
    rc = configgen.main(
        [
            "--client",
            "copilot",
            "--repo-root",
            str(fake_repo),
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "GitHub Copilot CLI" in captured.out
    body = captured.out.split("\n", 1)[1]
    parsed = json.loads(body.split("# ", 1)[0] if "# " in body else body)
    assert "garmin-analytics" in parsed["mcpServers"]
    assert parsed["mcpServers"]["garmin-analytics"]["type"] == "stdio"


def test_cli_write_creates_file(fake_repo, tmp_path, monkeypatch):
    target = tmp_path / "copilot" / "mcp-config.json"
    monkeypatch.setattr(configgen, "default_config_path", lambda client: target)
    rc = configgen.main(
        [
            "--client",
            "copilot",
            "--write",
            "--repo-root",
            str(fake_repo),
        ]
    )
    assert rc == 0
    assert target.is_file()
    parsed = json.loads(target.read_text(encoding="utf-8"))
    assert "garmin-analytics" in parsed["mcpServers"]


def test_cli_write_preserves_pre_existing_unrelated_servers(fake_repo, tmp_path, monkeypatch):
    target = tmp_path / "copilot" / "mcp-config.json"
    target.parent.mkdir(parents=True)
    pre = {"mcpServers": {"other-server": {"type": "stdio", "command": "echo", "args": []}}}
    target.write_text(json.dumps(pre), encoding="utf-8")

    monkeypatch.setattr(configgen, "default_config_path", lambda client: target)
    rc = configgen.main(
        [
            "--client",
            "copilot",
            "--write",
            "--repo-root",
            str(fake_repo),
        ]
    )
    assert rc == 0
    parsed = json.loads(target.read_text(encoding="utf-8"))
    assert parsed["mcpServers"]["other-server"] == pre["mcpServers"]["other-server"]
    assert "garmin-analytics" in parsed["mcpServers"]


def test_static_snippets_have_placeholder_and_match_generated_shape(fake_repo):
    """The committed mcp-configs/*.json files use a placeholder path for hand
    editing. They should otherwise mirror the generator's shape, so users
    who paste them by hand get the same result minus the absolute path.
    """
    repo_root = Path(__file__).resolve().parents[1]
    for client, filename in (
        ("copilot", "copilot-cli.json"),
        ("vscode", "vscode-mcp.json"),
        ("claude", "claude-desktop.json"),
    ):
        snippet_path = repo_root / "mcp-configs" / filename
        snippet = json.loads(snippet_path.read_text(encoding="utf-8"))
        spec = configgen.CLIENTS[client]
        root = snippet[spec.root_key]
        assert "garmin-analytics" in root
        entry = root["garmin-analytics"]
        assert entry["args"] == ["-m", "garmin_mcp.server"]
        assert "<ABSOLUTE_PATH_TO_REPO>" in entry["command"]
        assert "<ABSOLUTE_PATH_TO_REPO>" in entry["cwd"]
        if spec.include_type:
            assert entry["type"] == "stdio"
        else:
            assert "type" not in entry
        if spec.include_tools_wildcard:
            assert entry["tools"] == ["*"]
        else:
            assert "tools" not in entry
