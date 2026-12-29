#!/usr/bin/env python3
"""Installs the Claude Code plugins that .claude/settings.json enables, for this project folder only.

Claude ignores an enabled plugin until it is installed for that folder. /new-project and the autopilot run this
for theirs. In a folder that you cloned yourself: python3 .harness/agent_plugins.py
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

TRUSTED = "@claude-plugins-official"  # a plugin runs with your rights, so only from Anthropic's own marketplace


def install(root: Path) -> list:
    """Errors, or an empty list. Running it again changes nothing."""
    settings = root / ".claude" / "settings.json"
    try:
        enabled = json.loads(settings.read_text(encoding="utf-8")).get("enabledPlugins", {}) if settings.is_file() else {}
        names = [name for name, on in enabled.items() if on]
    except (ValueError, AttributeError) as exc:
        return [f"cannot read {settings}: {exc}"]
    errors = [f"{name}: only plugins from {TRUSTED[1:]} are installed" for name in names if not name.endswith(TRUSTED)]
    for name in names if not errors else []:
        try:
            done = subprocess.run(["claude", "plugin", "install", name, "--scope", "project"], cwd=root, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{name}: {exc}")
            continue
        if done.returncode:
            errors.append(f"{name}: {(done.stderr or done.stdout).strip()[-300:]}")
    return errors


if __name__ == "__main__":
    problems = install(Path(__file__).resolve().parents[1])
    print("\n".join(problems) or "The plugins are ready. Start a new Claude session to use them.", file=sys.stderr if problems else sys.stdout)
    sys.exit(1 if problems else 0)
