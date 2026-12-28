"""Maven. Code in src/main/java, tests in src/test/java, one coverage floor per Maven module."""
from __future__ import annotations

import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from common import Run, check_dependencies, judge_coverage, judge_tests, owned_files, read_junit, scanner

EXTENSIONS = (".java",)
JACOCO = "org.jacoco:jacoco-maven-plugin:0.8.16"
SPOTBUGS = "com.github.spotbugs:spotbugs-maven-plugin:4.10.5.0"


def layout(path: str, shown: str) -> list:
    if re.search(r"(^|/)src/(main|test)/java/", path):
        return []
    return [f"{shown}: Java code must be in src/main/java or src/test/java, otherwise Maven ignores it"]


def is_test(path: str) -> bool:
    return "/src/test/" in "/" + path


def check(run: Run, name: str, folder: Path, cfg: dict) -> None:
    label = f"java {name}"
    if not (folder / "pom.xml").is_file():
        run.record(f"{label}: setup", ["pom.xml is missing"])
        return
    wrapper = folder / ("mvnw.cmd" if os.name == "nt" else "mvnw")
    maven = str(wrapper) if wrapper.exists() else shutil.which("mvn")
    if not maven:
        run.record(f"{label}: setup", ["no ./mvnw wrapper and mvn is not installed"])
        return
    own_jacoco = "jacoco-maven-plugin" in (folder / "pom.xml").read_text(encoding="utf-8")
    goals = ["clean", "verify"] if own_jacoco else [
        "clean", f"{JACOCO}:prepare-agent", "verify", f"{JACOCO}:report"]
    errors = run.command(f"{label} build", [maven, "-B", "-ntp", *goals], folder)

    prefix = "" if name == "." else name + "/"
    sources = [prefix + p for p in owned_files(run.root, name, cfg, EXTENSIONS)]
    units: dict = {}
    for path in sources:
        match = re.match(r"(.*?)src/(main|test)/java/", path)
        if match:
            units.setdefault(match.group(1).rstrip("/") or ".", []).append(path)
    totals = {"run": 0, "failed": 0, "skipped": 0}
    coverage_errors, notes = [], []
    for unit, paths in sorted(units.items()):
        target = run.root / unit / "target"
        unit_reports = list(target.glob("surefire-reports/TEST-*.xml"))
        it_reports = list(target.glob("failsafe-reports/TEST-*.xml"))
        for key, value in read_junit(unit_reports + it_reports).items():
            totals[key] += value
        if any(p.endswith("IT.java") for p in paths) and read_junit(it_reports)["run"] == 0:
            errors.append(f"{unit}: *IT.java files exist but no integration test ran (configure maven-failsafe-plugin)")
        if not any("/src/main/java/" in "/" + p for p in paths):
            continue
        report = target / "site" / "jacoco" / "jacoco.xml"
        if not report.exists():
            coverage_errors.append(f"{unit}: no coverage report, so none of its code was tested")
            continue
        counts = {c.get("type"): (int(c.get("covered")), int(c.get("covered")) + int(c.get("missed")))
                  for c in ET.parse(report).getroot().findall("counter")}
        bad, note = judge_coverage({"line": counts.get("LINE", (0, 0)), "branch": counts.get("BRANCH", (0, 0))},
                                   cfg["coverage"])
        coverage_errors += [f"{unit}: {e}" for e in bad]
        notes.append(f"{unit}: {note}")
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + errors, f"{totals['run']} ran")
    if cfg["tier"] != "light":
        run.record(f"{label}: coverage", coverage_errors or ([] if notes else ["no Java code was measured"]),
                   "; ".join(notes))
    # Style and bugs. Run last: they need the compiled classes, and a failing test matters more.
    tool, errors, note = scanner("google-java-format")
    if tool and cfg["tier"] != "light":
        mine = [str(run.root / p) for p in sources]
        errors = run.command(f"{label} format", [tool, "--dry-run", "--set-exit-if-changed", *mine], folder)
    if cfg["tier"] != "light":
        run.record(f"{label}: format", errors, note or "google-java-format")
        run.record(f"{label}: bugs", run.command(f"{label} spotbugs", [
            maven, "-B", "-ntp", "compile", f"{SPOTBUGS}:check", "-Dspotbugs.threshold=Medium", "-Dspotbugs.effort=Max"],
            folder), "SpotBugs")
    # After the build, so Maven has already resolved every version. A project may have no runtime dependencies.
    check_dependencies(run, label, ["fs", "--skip-dirs", "**/target", str(folder)], False)
