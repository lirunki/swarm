"""A normal wheel install must carry the Pi extension, not just Python sources."""

import importlib.util
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest


@pytest.mark.skipif(
    importlib.util.find_spec("setuptools") is None, reason="Wheel build tooling optional"
)
def test_wheel_includes_mailbox_extension_and_messages_ui(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    project.mkdir()
    for name in ("README.md", "pyproject.toml"):
        shutil.copy2(repo / name, project / name)
    shutil.copytree(
        repo / "src" / "swarm",
        project / "src" / "swarm",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    result = subprocess.run(
        [sys.executable, "-c", "from setuptools.build_meta import build_wheel;build_wheel('dist')"],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    wheel = next((project / "dist").glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        assert {
            "swarm/extensions/mailbox.js",
            "swarm/extensions/output-spill.js",
            "swarm/extensions/history-reader.js",
            "swarm/history_archive.py",
            "swarm/static/history-archive.js",
            "swarm/extensions/thinking-context-pruner.js",
            "swarm/extensions/passive-square.js",
            "swarm/extensions/passive-square-bus.js",
            "swarm/extensions/observational-memory-squares.js",
            "swarm/extensions/compact-tool-calls.js",
            "swarm/extensions/decision.js",
            "swarm/extensions/decision-core.js",
            "swarm/extensions/decision-backends.js",
            "swarm/skills/decision/SKILL.md",
            "swarm/pi-decision/package.json",
            "swarm/pi-decision/index.js",
            "swarm/static/agent-messages.js",
            "swarm/static/agent-broadcast.js",
            "swarm/static/agent-groups.js",
            "swarm/static/agent-archives.js",
            "swarm/static/bulk-agent-archive.js",
            "swarm/agent_archives.py",
            "swarm/static/tab-preferences.js",
            "swarm/starred_tabs.py",
            "swarm/static/remote-browser.js",
            "swarm/browser_settings.py",
            "swarm/browser_registry.py",
            "swarm/remote_browser.py",
            "swarm/edgemcp_browser.py",
            "swarm/edgemcp_launcher.py",
            "swarm/wsl_edge.py",
            "swarm/pychrome_compat.py",
            "swarm/static/terminal-wheel.js",
            "swarm/static/agent-limits.js",
            "swarm/agent_limits.py",
            "swarm/static/agent-search.js",
            "swarm/static/grouping-mode.js",
            "swarm/grouping.py",
            "swarm/messaging.py",
        }.issubset(archive.namelist())
