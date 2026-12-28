"""src/ holds the code, tests/ holds the tests, pyproject.toml has a 'dev' extra with the test tools."""
from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from common import HARNESS, Run, check_dependencies, judge_coverage, judge_tests, read_junit

EXTENSIONS = (".py",)


def layout(path: str, shown: str) -> list:
    if path.startswith(("src/", "tests/")):
        return []
    return [f"{shown}: Python code must be in src/ or tests/, otherwise its coverage is not measured"]


def is_test(path: str) -> bool:
    return "/tests/" in "/" + path


def check(run: Run, name: str, folder: Path, cfg: dict) -> None:
    label = f"python {name}"
    project = folder / "pyproject.toml"
    if not project.is_file():
        run.record(f"{label}: setup", ["pyproject.toml is missing"])
        return
    venv, stamp = folder / ".venv", folder / ".venv" / ".harness-stamp"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    wanted = project.read_text(encoding="utf-8")
    if not (python.exists() and stamp.exists() and stamp.read_text(encoding="utf-8") == wanted):
        errors = [] if python.exists() else run.command(f"{label} venv", [sys.executable, "-m", "venv", ".venv"], folder)
        errors = errors or run.command(
            f"{label} install",
            [str(python), "-m", "pip", "install", "-q", "-e", ".[dev]", "pytest", "pytest-cov", "ruff"], folder)
        if not run.record(f"{label}: setup", errors):
            return
        stamp.write_text(wanted, encoding="utf-8")
    # Scan what is installed: trivy finds nothing in a pyproject.toml. pip only installs; it does not ship.
    check_dependencies(run, label, ["rootfs", "--skip-dirs", "**/pip", "--skip-dirs", "**/pip-*.dist-info", str(venv)], True)
    if cfg["tier"] != "light":
        run.record(f"{label}: lint", run.command(f"{label} lint", [str(python), "-m", "ruff", "check", "src", "tests"], folder))
    out = run.fresh_dir(f"{label} reports")
    junit, cover = out / "junit.xml", out / "coverage.xml"
    errors = run.command(f"{label} tests", [
        str(python), "-m", "pytest", "tests", "-q", f"--junitxml={junit}", "--cov=src", "--cov-branch",
        f"--cov-config={HARNESS / 'profiles' / 'python.coveragerc'}", f"--cov-report=xml:{cover}", "--cov-fail-under=0"], folder)
    totals = read_junit([junit]) if junit.exists() else {"run": 0, "failed": 0, "skipped": 0}
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + errors, f"{totals['run']} ran")
    if cfg["tier"] == "light":
        return
    if not cover.exists():
        run.record(f"{label}: coverage", ["no coverage report was produced"])
        return
    node = ET.parse(cover).getroot()
    errors, note = judge_coverage({
        "line": (int(node.get("lines-covered", 0)), int(node.get("lines-valid", 0))),
        "branch": (int(node.get("branches-covered", 0)), int(node.get("branches-valid", 0)))}, cfg["coverage"])
    run.record(f"{label}: coverage", errors, note)
