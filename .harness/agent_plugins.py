#!/usr/bin/env python3
"""Installs the plugins in PLUGINS that .claude/settings.json enables, for this project folder only.

Claude ignores an enabled plugin until it is installed for that folder. /new-project and the autopilot run this
for theirs. In a folder that you cloned yourself: python3 .harness/agent_plugins.py
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

# A plugin runs with your rights, so a project's settings can switch these off but never add one.
PLUGINS = ("superpowers@claude-plugins-official",)


def install(root: Path) -> tuple:
    """(installed plugins, errors). Running it again changes nothing."""
    settings = root / ".claude" / "settings.json"
    try:
        enabled = json.loads(settings.read_text(encoding="utf-8")).get("enabledPlugins", {}) if settings.is_file() else {}
        names = [name for name in PLUGINS if enabled.get(name) is True]
    except (ValueError, AttributeError) as exc:
        return [], [f"cannot read {settings}: {exc}"]
    done_names, errors = [], []
    for name in names:
        try:
            done = subprocess.run(["claude", "plugin", "install", name, "--scope", "project"], cwd=root, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{name}: {exc}")
            continue
        if done.returncode:
            errors.append(f"{name}: {(done.stderr or done.stdout).strip()[-300:]}")
        else:
            done_names.append(name)
    return done_names, errors


if __name__ == "__main__":
    installed, problems = install(Path(__file__).resolve().parents[1])
    if problems:
        print("\n".join(problems), file=sys.stderr)
    elif installed:
        print(f"Installed: {', '.join(installed)}. Start a new Claude session to use it.")
    else:
        print(f"Nothing to install: .claude/settings.json does not enable {', '.join(PLUGINS)}.")
    sys.exit(1 if problems else 0)
