"""Checks that keep the plugin manifests for each agent client in step.

The repository root is one plugin, ``essdive``, described once per client:

- ``plugin.json`` and ``mcp.json``: Agent Plugins 1.0.0 (Copilot CLI, Codex, Cursor)
- ``.claude-plugin/plugin.json``: Claude Code
- ``gemini-extension.json``: Gemini CLI
- ``.claude-plugin/marketplace.json`` and ``.agents/plugins/marketplace.json``:
  catalogs that list the plugin
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_NAME = "essdive"
SERVER_NAME = "essdive-mcp"
SKILLS = {"essdeepdive", "essdive-data-citations", "essdive-datasets", "essdive-identifiers"}

# Where each client's manifest keeps the plugin root, for the server launch line.
ROOT_PLACEHOLDERS = {
    "mcp.json": "${PLUGIN_ROOT}",
    ".claude-plugin/plugin.json": "${CLAUDE_PLUGIN_ROOT}",
    "gemini-extension.json": "${extensionPath}",
}


def _load(relative: str) -> dict:
    return json.loads((ROOT / relative).read_text(encoding="utf-8"))


def _package_version() -> str:
    # tomllib is not in Python 3.10, which the project still supports.
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project = text.split("[project]", 1)[1].split("\n[", 1)[0]
    return re.search(r'^version = "([^"]+)"$', project, re.M).group(1)


def _servers(relative: str) -> dict:
    return _load(relative)["mcpServers"]


@pytest.mark.parametrize(
    "relative", ["plugin.json", ".claude-plugin/plugin.json", "gemini-extension.json"]
)
def test_manifest_names_the_plugin_and_package_version(relative):
    manifest = _load(relative)
    assert manifest["name"] == PLUGIN_NAME
    assert manifest["version"] == _package_version()


def test_agent_plugins_manifest_uses_the_1_0_0_schema():
    assert _load("plugin.json")["$schema"] == (
        "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    )
    assert _load("mcp.json")["$schema"] == (
        "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
    )
    # The 1.0.0 manifest schema is closed; component paths are not allowed in it.
    assert not {"skills", "mcpServers"} & set(_load("plugin.json"))
    assert re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,62}[a-z0-9])?", PLUGIN_NAME)


@pytest.mark.parametrize("relative, placeholder", sorted(ROOT_PLACEHOLDERS.items()))
def test_every_client_starts_the_server_from_the_plugin_copy(relative, placeholder):
    servers = _servers(relative)
    assert set(servers) == {SERVER_NAME}
    server = servers[SERVER_NAME]
    assert server["command"] == "uvx"
    assert server["args"] == ["--from", placeholder, SERVER_NAME]


def test_claude_plugin_passes_the_optional_token_masked():
    manifest = _load(".claude-plugin/plugin.json")
    option = manifest["userConfig"]["essdive_api_token"]
    assert option["sensitive"] is True
    assert option["required"] is False
    env = manifest["mcpServers"][SERVER_NAME]["env"]
    assert env == {"ESSDIVE_API_TOKEN": "${user_config.essdive_api_token}"}


def test_gemini_extension_declares_the_token_variable():
    settings = _load("gemini-extension.json")["settings"]
    assert [(s["envVar"], s["sensitive"]) for s in settings] == [("ESSDIVE_API_TOKEN", True)]


def test_skills_sit_where_every_client_looks():
    found = {p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")}
    assert found == SKILLS
    for name in SKILLS:
        text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        front = text.split("---")[1]
        assert re.search(rf"^name: {re.escape(name)}$", front, re.M)
        assert re.search(r"^description: \S", front, re.M)
        # Plugin users have no source checkout, so setup must not assume one.
        assert "src/essdive_mcp/main.py" not in text
    assert (ROOT / "skills" / "references" / "essdive_projects.yaml").is_file()


@pytest.mark.parametrize(
    "relative", [".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"]
)
def test_catalogs_list_the_plugin_from_the_repository_root(relative):
    catalog = _load(relative)
    entries = catalog["plugins"]
    assert [entry["name"] for entry in entries] == [PLUGIN_NAME]
    source = entries[0]["source"]
    path = source if isinstance(source, str) else source["path"]
    assert path == "./"
    assert ".." not in json.dumps(catalog)


def test_claude_plugin_icon_meets_the_directory_rules():
    # The directory wants a square PNG or JPEG, 512 to 2048 px a side, under 2 MB.
    relative = _load(".claude-plugin/plugin.json")["icon"]
    icon = ROOT / relative
    data = icon.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    assert width == height
    assert 512 <= width <= 2048
    assert len(data) < 2 * 1024 * 1024
