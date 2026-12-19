"""The files that tell agents and registries where pqtools is must agree.

`server.json` (the official MCP Registry), the Claude Code plugin manifest and
`pyproject.toml` each state a version, and the registry verifies ownership of
the PyPI package by finding `mcp-name: <server name>` in the README - the text
PyPI shows. A release that bumps one and not the others publishes a registry
entry pointing at a version that does not exist, or one the registry refuses.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

from pqtools import cli

_ROOT = Path(__file__).resolve().parent.parent
_PYPROJECT = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
_VERSION = _PYPROJECT["project"]["version"]
_SERVER = json.loads((_ROOT / "server.json").read_text(encoding="utf-8"))
_MARKETPLACE = json.loads(
    (_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8")
)


def test_server_json_points_at_this_release() -> None:
    assert _SERVER["version"] == _VERSION
    (package,) = _SERVER["packages"]
    assert package["registryType"] == "pypi"
    assert package["identifier"] == _PYPROJECT["project"]["name"]
    assert package["version"] == _VERSION
    assert package["transport"] == {"type": "stdio"}
    # The registry rejects a longer description outright.
    assert len(_SERVER["description"]) <= 100


def test_the_registry_launch_command_exists() -> None:
    # A registry client runs `<identifier> <packageArguments>`; that only
    # works if the package ships a script named after itself that accepts
    # them.
    (package,) = _SERVER["packages"]
    scripts = _PYPROJECT["project"]["scripts"]
    assert package["identifier"] in scripts
    arguments = [argument["value"] for argument in package["packageArguments"]]
    assert arguments == ["mcp"]
    assert scripts[package["identifier"]] == "pqtools.cli:main"


def test_the_readme_proves_ownership_to_the_registry() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    # The registry needs the marker followed by a boundary, not by text.
    assert re.search(rf"mcp-name: {re.escape(_SERVER['name'])}(\s|-->)", readme), (
        "README.md lacks the MCP Registry ownership marker"
    )


def test_the_plugin_manifest_matches_the_marketplace() -> None:
    (entry,) = _MARKETPLACE["plugins"]
    plugin_dir = _ROOT / entry["source"]
    manifest = json.loads(
        (plugin_dir / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    assert manifest["name"] == entry["name"]
    assert manifest["version"] == _VERSION
    server = manifest["mcpServers"]["pqtools"]
    assert server["args"] == [_SERVER["packages"][0]["identifier"], "mcp"]


def test_the_skill_has_the_frontmatter_agents_read() -> None:
    (entry,) = _MARKETPLACE["plugins"]
    skills = sorted((_ROOT / entry["source"] / "skills").glob("*/SKILL.md"))
    assert skills
    for skill in skills:
        text = skill.read_text(encoding="utf-8")
        assert text.startswith("---\n"), skill
        front = text.split("---\n", 2)[1]
        assert re.search(r"^name: [a-z0-9-]+$", front, re.MULTILINE), skill
        assert re.search(r"^description: .{40,}", front, re.MULTILINE), skill


def test_pq_mcp_reaches_the_server(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main(["mcp", "--version"])
    assert exit_.value.code == 0
    assert capsys.readouterr().out.strip() == f"pqtools-mcp {_VERSION}"


# ------------------------------------------------- other agent clients


def test_the_gemini_extension_starts_the_same_server_at_this_version() -> None:
    extension = json.loads(
        (_ROOT / "gemini-extension.json").read_text(encoding="utf-8")
    )
    assert extension["version"] == _VERSION
    server = extension["mcpServers"]["pqtools"]
    assert [server["command"], *server["args"]] == ["uvx", "pqtools", "mcp"]
    # The context file it names has to be in the repository Gemini clones.
    assert (_ROOT / extension["contextFileName"]).is_file()


def test_the_root_skill_is_the_plugins_skill() -> None:
    # Two copies, because clients look in two places: Claude Code reads the
    # plugin's, Gemini CLI extensions and others read `skills/` at the root.
    # A copy that drifts teaches two agents two different things.
    plugin = _ROOT / "plugins" / "pqtools" / "skills" / "power-query" / "SKILL.md"
    root = _ROOT / "skills" / "power-query" / "SKILL.md"
    assert root.read_bytes() == plugin.read_bytes()


def test_the_citation_file_names_this_version() -> None:
    citation = (_ROOT / "CITATION.cff").read_text(encoding="utf-8")
    assert f"\nversion: {_VERSION}\n" in citation


def test_glama_json_names_the_repository_owner() -> None:
    glama = json.loads((_ROOT / "glama.json").read_text(encoding="utf-8"))
    owner = _SERVER["repository"]["url"].rstrip("/").split("/")[-2]
    assert glama["maintainers"] == [owner]


def test_the_install_guide_gives_the_command_the_package_ships() -> None:
    guide = (_ROOT / "llms-install.md").read_text(encoding="utf-8")
    scripts = _PYPROJECT["project"]["scripts"]
    assert '"args": ["pqtools", "mcp"' in guide
    assert "pqtools-mcp" in guide and "pqtools-mcp" in scripts
    # Its smoke test is a call that works as written.
    from pqtools.io import IOPolicy
    from pqtools.mcp_server import Server

    server = Server(IOPolicy(file_roots=(str(_ROOT),)))
    assert server._eval({"source": "1 + 1"}) == {"result": 2}
    assert '`{"result": 2}`' in guide


def test_pq_version_prints_the_installed_version(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip().startswith("pq ")
