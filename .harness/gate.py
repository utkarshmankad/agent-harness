#!/usr/bin/env python3
"""The harness gate. Standard library only, Python 3.9+.

  gate.py verify [--root DIR]   guards, tests, coverage; writes .harness/results/verify.json
  gate.py pr     [--root DIR]   pull-request rules (CI only, reads PR_* and *_SHA variables)
  gate.py plan   [--root DIR]   checks plan.md on its own

Design rule: anything the gate does not understand is a failure, never a skip.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HARNESS = Path(__file__).resolve().parent
TIERS = ("light", "standard")
JACOCO = "org.jacoco:jacoco-maven-plugin:0.8.16"

# Extension -> profile that can test it. None = we know it is code but have no profile yet.
SOURCE_EXT = {
    ".py": "python", ".java": "java",
    **dict.fromkeys((
        ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".vue", ".svelte", ".go", ".rs", ".kt", ".kts",
        ".scala", ".groovy", ".rb", ".php", ".cs", ".c", ".cc", ".cpp", ".h", ".hpp", ".swift", ".dart",
        ".ex", ".exs", ".lua", ".r", ".pl", ".ipynb"), None),
}
# Files that define the gate. Only a harness/* branch may change them.
PROTECTED = (".harness/", ".github/", ".claude/settings.json", "verify", "harness.yaml",
             "AGENTS.md", "docs/constitution.md", ".gitleaks.toml", ".trivyignore.yaml")


class ConfigError(Exception):
    pass


def is_protected(path: str) -> bool:
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in PROTECTED)


# --------------------------------------------------------------------------- config

def parse_config(text: str) -> dict:
    """Parse the small YAML subset used by harness.yaml; reject everything else."""
    cfg: dict = {"modules": {}}
    seen: set = set()
    in_modules = False
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"(^|\s)#.*$", "", raw).rstrip()
        if not line:
            continue
        match = re.fullmatch(r"(\s*)([A-Za-z0-9_./-]+):(?:\s+(\S.*))?", line)
        if not match:
            raise ConfigError(f"harness.yaml line {number}: cannot read {raw!r}")
        indent, key, value = match.group(1), match.group(2), (match.group(3) or "").strip("\"'")
        if indent:
            if not in_modules or not value:
                raise ConfigError(f"harness.yaml line {number}: only 'folder: profile' lines may be indented")
            folder = os.path.normpath(key)
            if folder.startswith("..") or os.path.isabs(folder):
                raise ConfigError(f"harness.yaml line {number}: folder must be inside the repository")
            if folder in cfg["modules"]:
                raise ConfigError(f"harness.yaml line {number}: folder {folder!r} is listed twice")
            if value not in PROFILES:
                raise ConfigError(f"harness.yaml line {number}: no profile {value!r} (have: {', '.join(PROFILES)})")
            cfg["modules"][folder] = value
            continue
        if key in seen:
            raise ConfigError(f"harness.yaml line {number}: {key!r} is set twice")
        seen.add(key)
        in_modules = key == "modules"
        if in_modules:
            if value:
                raise ConfigError(f"harness.yaml line {number}: put modules on indented lines below")
        elif key in ("project", "tier", "coverage"):
            cfg[key] = value
        else:
            raise ConfigError(f"harness.yaml line {number}: unknown setting {key!r}")
    if not cfg.get("project"):
        raise ConfigError("harness.yaml: 'project' is required")
    if cfg.get("tier") not in TIERS:
        raise ConfigError(f"harness.yaml: 'tier' must be one of {', '.join(TIERS)}")
    if not re.fullmatch(r"\d{1,3}", cfg.get("coverage", "")) or not 50 <= int(cfg["coverage"]) <= 100:
        raise ConfigError("harness.yaml: 'coverage' must be a whole number from 50 to 100")
    cfg["coverage"] = int(cfg["coverage"])
    return cfg


def load_config(root: Path) -> dict:
    path = root / "harness.yaml"
    if not path.is_file():
        raise ConfigError("harness.yaml is missing")
    return parse_config(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- helpers

def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


def repo_files(root: Path) -> list:
    """Tracked and new files, without ignored ones."""
    out = git(root, "ls-files", "-z", "-c", "-o", "--exclude-standard")
    return sorted({p for p in out.split("\0") if p and (root / p).is_file()})


REDACT = [
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer|basic)?\s*\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), "[REDACTED]"),
    (re.compile(r"(?i)(\w+://)[^:/@\s]+:[^@\s]+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b([\w.-]*(?:password|passwd|secret|token|api[_-]?key)[\w.-]*)(\"?\s*[:=]\s*\"?)[^\s\",;&]+"),
     r"\1\2[REDACTED]"),
]


def redact(text: str) -> str:
    for pattern, replacement in REDACT:
        text = pattern.sub(replacement, text)
    return text


class Run:
    def __init__(self, root: Path):
        self.root = root
        self.checks: list = []
        self.logs = root / ".harness" / "results"
        self.logs.mkdir(parents=True, exist_ok=True)

    def record(self, name: str, errors: list, note: str = "") -> bool:
        ok = not errors
        self.checks.append({"name": name, "ok": ok, "note": note, "errors": errors[:50]})
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  (' + note + ')' if note else ''}", flush=True)
        for error in errors[:20]:
            print(f"      - {error}")
        if len(errors) > 20:
            print(f"      ... and {len(errors) - 20} more")
        return ok

    def command(self, label: str, argv: list, cwd: Path) -> list:
        """Run a command, keep a redacted log, return errors."""
        log = self.logs / (re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-") + ".log")
        try:
            done = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace")
        except OSError as exc:
            return [f"could not run {argv[0]}: {exc.strerror}"]
        text = redact(done.stdout)
        log.write_text(text, encoding="utf-8")
        if done.returncode == 0:
            return []
        tail = [line for line in text.splitlines() if line.strip()][-15:]
        return [f"'{' '.join(map(str, argv[:6]))}' exited {done.returncode}", *tail,
                f"full log: {log.relative_to(self.root)}"]


# --------------------------------------------------------------------------- guards

FORBIDDEN = re.compile(r"(^|/)\.env(\.[^/]+)?$|\.(pem|key|p12|jks|log)$|(^|/)(target|node_modules|\.venv|\.idea|"
                       r"__pycache__)/|(^|/)\.DS_Store$")
EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
PHONE = re.compile(r"(?<![\w.+])(?:\+\d{1,3}[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w.])")
CARD = re.compile(r"(?<![\w-])(?:\d[ -]?){12,18}\d(?![\w-])")


def check_forbidden(files: list) -> list:
    return [f"{p}: must not be committed" for p in files
            if FORBIDDEN.search(p) and not p.endswith(".env.example")]


def luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (1 + index % 2)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def pii_in(line: str) -> list:
    found = []
    for match in EMAIL.finditer(line):
        domain = match.group(1).lower()
        if match.group(0) != "git@github.com" and not re.search(r"(^|\.)example\.(com|org)$", domain):
            found.append("e-mail address")
    if PHONE.search(line):
        found.append("phone number")
    for match in CARD.finditer(line):
        digits = re.sub(r"[ -]", "", match.group(0))
        if 13 <= len(digits) <= 19 and luhn(digits):
            found.append("card number")
    return sorted(set(found))


def check_pii(root: Path, files: list) -> list:
    errors = []
    for path in files:
        raw = (root / path).read_bytes()
        if b"\0" in raw[:8192]:
            continue
        for number, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            found = pii_in(line)
            if found and "pii-guard: allow" not in line:
                errors.append(f"{path}:{number}: possible {', '.join(found)}")  # never print the value
    return errors


def check_ownership(files: list, modules: dict) -> list:
    """Every source file must belong to a module whose profile tests that language."""
    errors = []
    for path in files:
        ext = os.path.splitext(path)[1].lower()
        if ext not in SOURCE_EXT or path.startswith((".harness/", ".claude/")):
            continue
        need = SOURCE_EXT[ext]
        owners = [m for m in modules if m == "." or path.startswith(m + "/")]
        owner = max(owners, key=len) if owners else None
        if need is None:
            errors.append(f"{path}: no profile can test {ext} files yet; add one before adding this code")
        elif owner is None:
            errors.append(f"{path}: not covered by any module in harness.yaml")
        elif modules[owner] != need:
            errors.append(f"{path}: module '{owner}' uses the {modules[owner]} profile, which does not test {ext}")
        else:
            errors.extend(PROFILES[need].layout(path if owner == "." else path[len(owner) + 1:], path))
    return errors


def check_workflows(root: Path) -> list:
    errors = []
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = re.sub(r"(^|\s)#.*$", "", line)
            where = f"{path.name}:{number}"
            uses = re.search(r"\buses:\s*[\"']?([^\s\"']+)", code)
            if uses and not uses.group(1).startswith("./") and not re.search(r"@[0-9a-f]{40}$", uses.group(1)):
                errors.append(f"{where}: pin {uses.group(1)} to a full commit SHA")
            if re.search(r"\b(pull_request_target|workflow_run)\b", code):
                errors.append(f"{where}: this trigger is not allowed")
            if re.search(r"continue-on-error:\s*true", code):
                errors.append(f"{where}: continue-on-error hides failures")
    return errors


def scanner(name: str) -> tuple:
    """(path, errors, note). A scanner may be missing on a laptop, never in CI."""
    tool = shutil.which(name)
    if tool:
        return tool, [], ""
    if os.environ.get("CI"):
        return None, [f"{name} is not installed in CI"], ""
    return None, [], f"{name} not installed here; CI runs it"


def check_actionlint(run: Run) -> tuple:
    tool, errors, note = scanner("actionlint")
    if not tool or not list((run.root / ".github" / "workflows").glob("*.y*ml")):
        return errors, note
    paths = sorted((run.root / ".github" / "workflows").glob("*.y*ml"))
    return run.command("actionlint", [tool, "-no-color", *map(str, paths)], run.root), ""


def check_secrets(run: Run) -> tuple:
    tool, errors, note = scanner("gitleaks")
    if not tool:
        return errors, note
    if subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=run.root, capture_output=True).returncode:
        return [], "no commits to scan yet"
    return run.command("secrets", [tool, "git", "--redact", "--no-banner", "."], run.root), "whole history"


def check_exceptions(root: Path, today: date) -> list:
    """.trivyignore.yaml may hold accepted vulnerabilities, each with a reason and an end date."""
    path = root / ".trivyignore.yaml"
    if not path.is_file():
        return []
    errors = []
    lines = [re.sub(r"(^|\s)#.*$", "", line).rstrip() for line in path.read_text(encoding="utf-8").splitlines()]
    entries = re.split(r"^\s*- id:", "\n".join(lines), flags=re.M)
    if entries[0].strip() != "vulnerabilities:":
        errors.append(".trivyignore.yaml: start with 'vulnerabilities:' and one '- id:' entry per line below it")
    for entry in entries[1:]:
        name = entry.split("\n")[0].strip()
        ends = re.search(r"^\s+expired_at:\s*(\d{4}-\d{2}-\d{2})\s*$", entry, re.M)
        if not re.search(r"^\s+statement:\s*\S.{9,}", entry, re.M):
            errors.append(f".trivyignore.yaml: {name} needs a 'statement' that says why it is safe")
        if not ends:
            errors.append(f".trivyignore.yaml: {name} needs 'expired_at: YYYY-MM-DD'")
        elif not timedelta(0) <= date.fromisoformat(ends.group(1)) - today <= timedelta(days=90):
            errors.append(f".trivyignore.yaml: {name} must expire within the next 90 days")
    return errors


def check_dependencies(run: Run, label: str, scan: list, must_find: bool) -> None:
    """Fail on HIGH or CRITICAL vulnerabilities that have a fix."""
    tool, errors, note = scanner("trivy")
    name = f"{label}: vulnerable dependencies"
    if not tool:
        run.record(name, errors, note)
        return
    out = run.logs / (re.sub(r"\W+", "-", label).strip("-") + "-trivy.json")
    out.unlink(missing_ok=True)
    ignore = run.root / ".trivyignore.yaml"
    errors = run.command(f"{label} trivy", [
        tool, scan[0], "--scanners", "vuln", "--severity", "HIGH,CRITICAL", "--ignore-unfixed", "--list-all-pkgs",
        "--format", "json", "--output", str(out), *(["--ignorefile", str(ignore)] if ignore.is_file() else []),
        *scan[1:]], run.root)
    if errors or not out.exists():
        run.record(name, errors or ["the scanner wrote no report"])
        return
    results = json.loads(out.read_text(encoding="utf-8")).get("Results") or []
    packages = sum(len(r.get("Packages") or []) for r in results)
    found = {(v["PkgName"], v["InstalledVersion"], v["VulnerabilityID"], v["Severity"], v.get("FixedVersion", "?"))
             for r in results for v in r.get("Vulnerabilities") or []}
    errors = [f"{p} {have}: {cve} ({how}), fixed in {fix}" for p, have, cve, how, fix in sorted(found)]
    if must_find and not packages:
        errors.append("the scanner saw no packages, so nothing was checked")
    run.record(name, errors, f"{packages} packages")


# --------------------------------------------------------------------------- reading results

def read_junit(paths: list) -> dict:
    totals = {"run": 0, "failed": 0, "skipped": 0}
    for path in paths:
        node = ET.parse(path).getroot()
        for suite in ([node] if node.tag == "testsuite" else node.iter("testsuite")):
            tests, skipped = int(suite.get("tests", 0)), int(suite.get("skipped", 0))
            totals["run"] += tests - skipped
            totals["skipped"] += skipped
            totals["failed"] += int(suite.get("failures", 0)) + int(suite.get("errors", 0))
    return totals


def judge_tests(totals: dict, tier: str) -> list:
    errors = []
    if totals["run"] == 0:
        errors.append("no test ran")
    if totals["failed"]:
        errors.append(f"{totals['failed']} test(s) failed")
    if totals["skipped"] and tier != "light":
        errors.append(f"{totals['skipped']} test(s) skipped; skipped tests are not allowed")
    return errors


def judge_coverage(covered: dict, floor: int) -> tuple:
    """covered: {'line': (hit, total), 'branch': (hit, total)}"""
    errors, notes = [], []
    if covered["line"][1] == 0:
        return ["coverage report contains no code"], ""
    for kind, (hit, total) in covered.items():
        if total == 0:
            continue
        notes.append(f"{kind} {100 * hit / total:.1f}%")
        if 100 * hit < floor * total:
            errors.append(f"{kind} coverage {100 * hit / total:.1f}% is below {floor}%")
    return errors, ", ".join(notes)


# --------------------------------------------------------------------------- profiles

class Python:
    """src/ holds the code, tests/ holds the tests, pyproject.toml has a 'dev' extra with the test tools."""

    @staticmethod
    def layout(path: str, shown: str) -> list:
        if path.startswith(("src/", "tests/")):
            return []
        return [f"{shown}: Python code must be in src/ or tests/, otherwise its coverage is not measured"]

    @staticmethod
    def is_test(path: str) -> bool:
        return "/tests/" in "/" + path

    @staticmethod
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
        out = run.logs / ("python-" + re.sub(r"\W+", "-", name).strip("-"))
        shutil.rmtree(out, ignore_errors=True)  # never judge an old report
        out.mkdir(parents=True)
        junit, cover = out / "junit.xml", out / "coverage.xml"
        errors = run.command(f"{label} tests", [
            str(python), "-m", "pytest", "tests", "-q", f"--junitxml={junit}", "--cov=src", "--cov-branch",
            f"--cov-config={HARNESS / 'coveragerc'}", f"--cov-report=xml:{cover}", "--cov-fail-under=0"], folder)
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


class Java:
    """Maven. Code in src/main/java, tests in src/test/java, one coverage floor per Maven module."""

    @staticmethod
    def layout(path: str, shown: str) -> list:
        if re.search(r"(^|/)src/(main|test)/java/", path):
            return []
        return [f"{shown}: Java code must be in src/main/java or src/test/java, otherwise Maven ignores it"]

    @staticmethod
    def is_test(path: str) -> bool:
        return "/src/test/" in "/" + path

    @staticmethod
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

        sources = [p for p in repo_files(run.root) if p.endswith(".java")]
        prefix = "" if name == "." else name + "/"
        units: dict = {}
        for path in sources:
            match = re.match(r"(.*?)src/(main|test)/java/", path)
            if match and path.startswith(prefix):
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
        # After the build, so Maven has already resolved every version. A project may have no runtime dependencies.
        check_dependencies(run, label, ["fs", "--skip-dirs", "**/target", str(folder)], False)


PROFILES = {"python": Python, "java": Java}


# --------------------------------------------------------------------------- plan.md

STATUSES = ("PENDING", "IN_PROGRESS", "BLOCKED", "DONE")
MILESTONE = re.compile(r"^### M(\d{2}) — (\S.*)$")


def parse_plan(text: str) -> tuple:
    """Return ({'M01': {...}}, errors). A section ends at the next heading of level 1-3."""
    found: dict = {}
    errors: list = []
    current, fenced = None, False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if not fenced and re.match(r"#{1,3}\s", line):
            match = MILESTONE.match(line)
            if not match and re.match(r"#{1,3}\s+M\d", line):
                errors.append(f"plan.md:{number}: write milestone headings as '### M01 — Title'")
            current = None
            if match:
                current = "M" + match.group(1)
                if current in found:
                    errors.append(f"plan.md:{number}: {current} appears twice")
                found[current] = {"first": number, "last": number, "lines": []}
        if current:
            found[current]["last"] = number
            found[current]["lines"].append(line)
    for name, item in found.items():
        body = "\n".join(item["lines"])
        status = re.search(r"^- \*\*Status:\*\* (\w+)", body, re.M)
        depends = re.search(r"^- \*\*Depends on:\*\* (.+)$", body, re.M)
        done_when = body.partition("**Done when:**")[2]
        item["status"] = status.group(1) if status else None
        item["depends"] = re.findall(r"M\d{2}", depends.group(1)) if depends else []
        item["open"] = len(re.findall(r"^\s*- \[ \]", body, re.M))
        item["ticked"] = len(re.findall(r"^\s*- \[[xX]\]", body, re.M))
        item["body"] = body
        if item["status"] not in STATUSES:
            errors.append(f"{name}: needs '- **Status:** ' with one of {', '.join(STATUSES)}")
        if not depends:
            errors.append(f"{name}: needs '- **Depends on:** ' (use — for none)")
        if not re.search(r"^\s*- \[[ xX]\] \S", done_when, re.M):
            errors.append(f"{name}: needs at least one checkbox under '**Done when:**'")
        if item["status"] == "DONE" and item["open"]:
            errors.append(f"{name}: is DONE but has {item['open']} unticked box(es)")
    for name, item in found.items():
        for other in item["depends"]:
            if other not in found:
                errors.append(f"{name}: depends on {other}, which does not exist")
            elif item["status"] == "DONE" and found[other]["status"] != "DONE":
                errors.append(f"{name}: is DONE but depends on {other}, which is not")
    done: set = set()
    while True:
        ready = {n for n, i in found.items() if n not in done and set(i["depends"]) & set(found) <= done}
        if not ready:
            break
        done |= ready
    if set(found) - done:
        errors.append(f"circular dependency between {', '.join(sorted(set(found) - done))}")
    return found, errors


def check_plan(root: Path) -> tuple:
    path = root / "plan.md"
    if not path.is_file():
        return ["plan.md is missing"], ""
    found, errors = parse_plan(path.read_text(encoding="utf-8"))
    return errors, f"{sum(i['status'] == 'DONE' for i in found.values())}/{len(found)} milestones done"


def check_constitution(root: Path, has_code: bool) -> list:
    path = root / "docs" / "constitution.md"
    if not path.is_file():
        return ["docs/constitution.md is missing"]
    errors = []
    for name in ("constitution.md", "design.md"):  # design.md is optional in projects made before 1.2.0
        doc = root / "docs" / name
        left = doc.read_text(encoding="utf-8").count("NEEDS CLARIFICATION") if doc.is_file() else 0
        if has_code and left:
            errors.append(f"docs/{name}: {left} 'NEEDS CLARIFICATION' left; settle them before writing code")
    return errors


# --------------------------------------------------------------------------- pull requests

TITLE = re.compile(r"^(feat|fix|test|refactor|docs|ci|chore|harness)(\([a-z0-9-]+\))?: \S.*")
BRANCH = re.compile(r"^(?:feat/m(?P<num>\d{2})-[a-z0-9-]+|(?P<kind>fix|test|refactor|docs|ci|chore|harness)/[a-z0-9-]+)$")
VERIFICATION = re.compile(r"^#{1,6}\s*Verification\b[^\n]*\n(.*?)(?=^#{1,6}\s|\Z)", re.M | re.S | re.I)


def is_source(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in SOURCE_EXT and not path.startswith((".harness/", ".claude/"))


def is_test(path: str) -> bool:
    profile = PROFILES.get(SOURCE_EXT.get(os.path.splitext(path)[1].lower()) or "")
    return bool(profile and profile.is_test(path))


def judge_pr(title: str, body: str, ref: str, number: str, changed: list,
             old_plan: str, new_plan: str, bot: bool = False) -> list:
    errors = []
    branch = BRANCH.match(ref)
    harness_pr = bool(branch and branch.group("kind") == "harness")
    guarded = [p for p in changed if is_protected(p)]
    if bot:  # Dependabot writes its own titles and bodies, but may touch only what it updates
        return [f"{p}: Dependabot may not change this" for p in guarded if not p.startswith(".github/workflows/")]
    if guarded and not harness_pr:
        errors += [f"{p}: gate files may change only on a harness/* branch" for p in guarded]
    code = [p for p in changed if is_source(p)]
    if harness_pr and code:
        errors.append("a harness/* branch may not contain product code: " + ", ".join(code[:5]))
    if not TITLE.match(title):
        errors.append(f"title is not a Conventional Commit: {title!r}")
    if not branch:
        errors.append(f"branch name {ref!r} is not allowed; use feat/m01-slug, fix/slug, docs/slug, harness/slug ...")
        return errors
    section = VERIFICATION.search(body or "")
    evidence = section.group(1).strip() if section else ""
    if "./verify" not in evidence:
        errors.append("the PR body needs a '## Verification' section that shows the ./verify result")
    product = [p for p in code if not is_test(p)]
    if (branch.group("num") or branch.group("kind") == "fix") and product and not any(is_test(p) for p in code):
        errors.append("product code changed but no test changed")
    if not branch.group("num"):
        kind = branch.group("kind")
        if not re.match(rf"{kind}[(:]", title):
            errors.append(f"a {kind}/ branch needs a '{kind}:' title")
        if new_plan != old_plan:
            old, new = parse_plan(old_plan)[0], parse_plan(new_plan)[0]
            newly = [n for n, i in new.items() if i["status"] == "DONE" and old.get(n, {}).get("status") != "DONE"]
            if newly:
                errors.append(f"only a feat/mNN- branch may mark a milestone DONE: {', '.join(newly)}")
        return errors
    name = "M" + branch.group("num")
    if not title.startswith(f"feat({name.lower()}): "):
        errors.append(f"the title must start with 'feat({name.lower()}): '")
    if not [p for p in changed if not p.endswith(".md")]:
        errors.append(f"{name} changes only Markdown; ticking boxes is not delivering a milestone")
    old, _ = parse_plan(old_plan)
    new, _ = parse_plan(new_plan)
    if name not in old:
        errors.append(f"{name} is not in the approved plan.md on the base branch")
        return errors
    if name not in new:
        errors.append(f"{name} was removed from plan.md")
        return errors
    if old[name]["status"] == "DONE":
        errors.append(f"{name} is already DONE on the base branch")
    waiting = [d for d in old[name]["depends"] if old.get(d, {}).get("status") != "DONE"]
    if waiting:
        errors.append(f"{name} depends on {', '.join(waiting)}, not DONE yet")
    if new[name]["status"] != "DONE" or not new[name]["ticked"]:
        errors.append(f"{name} must be marked DONE with its boxes ticked in this PR")
    if not re.search(rf"PR #{re.escape(number)}\b", new[name]["body"]):
        errors.append(f"{name} must mention 'PR #{number}' in plan.md")

    def scope(item: dict) -> list:  # the approved wording: everything except ticks, status and evidence
        lines = [re.sub(r"\[[xX]\]", "[ ]", line).rstrip() for line in item["lines"]]
        return [l for l in lines if l and not re.match(r"- \*\*(Status|PR|Verification):\*\*", l)]
    if scope(old[name]) != scope(new[name]):
        errors.append(f"{name}: the approved scope was reworded; only Status, PR, Verification and ticks may change")

    def rest(text: str, item: dict) -> list:
        lines = text.splitlines()
        return [l.rstrip() for l in lines[:item["first"] - 1] + lines[item["last"]:]]
    if rest(old_plan, old[name]) != rest(new_plan, new[name]):
        errors.append(f"plan.md changed outside {name}; change the plan in a docs/ PR")
    return errors


# --------------------------------------------------------------------------- commands

def cmd_verify(root: Path) -> int:
    run = Run(root)
    try:
        cfg = load_config(root)
    except ConfigError as exc:
        run.record("harness.yaml", [str(exc)])
        return finish(run, {})
    run.record("harness.yaml", [], f"{cfg['project']}, {cfg['tier']}")
    files = repo_files(root)
    run.record("every source file has a test profile", check_ownership(files, cfg["modules"]))
    run.record("forbidden files", check_forbidden(files))
    run.record("personal data", check_pii(root, files))
    run.record("secrets", *check_secrets(run))
    errors, note = check_actionlint(run)
    run.record("workflows", check_workflows(root) + errors, note)
    run.record("accepted vulnerabilities", check_exceptions(root, date.today()))
    run.record("plan.md", *check_plan(root))
    code = [p for p in files if is_source(p)]
    run.record("constitution and design", check_constitution(root, bool(code)))
    for name, profile in cfg["modules"].items():
        if any(name == "." or p.startswith(name + "/") for p in code):
            PROFILES[profile].check(run, name, root / name, cfg)
        else:
            print(f"NOTE  module '{name}' has no code yet, so there is nothing to test")
    if not code:
        print("NOTE  no code yet: only the guards ran")
    return finish(run, cfg)


def finish(run: Run, cfg: dict) -> int:
    ok = all(c["ok"] for c in run.checks)
    try:
        commit = git(run.root, "rev-parse", "HEAD").strip()
    except subprocess.CalledProcessError:
        commit = None
    result = {"ok": ok, "commit": commit, "uncommitted_changes": bool(git(run.root, "status", "--porcelain").strip()),
              "tier": cfg.get("tier"), "gate_version": (HARNESS / "VERSION").read_text().strip(),
              "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"), "checks": run.checks}
    (run.logs / "verify.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    failed = sum(not c["ok"] for c in run.checks)
    print(f"\n{'VERIFIED' if ok else 'NOT VERIFIED'}: {len(run.checks) - failed}/{len(run.checks)} checks passed"
          f" at {commit[:7] if commit else 'no commit yet'}"
          f"{' plus uncommitted changes' if result['uncommitted_changes'] else ''}")
    return 0 if ok else 1


def show(root: Path, revision: str, path: str) -> str:
    done = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=root, capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else ""


def cmd_pr(root: Path) -> int:
    env = os.environ
    base = git(root, "merge-base", env["BASE_SHA"], env["HEAD_SHA"]).strip()
    changed = git(root, "diff", "--name-only", "--no-renames", "-z", base, env["HEAD_SHA"]).split("\0")
    errors = judge_pr(env.get("PR_TITLE", ""), env.get("PR_BODY", ""), env.get("HEAD_REF", ""), env.get("PR_NUMBER", ""),
                      [p for p in changed if p], show(root, base, "plan.md"), show(root, env["HEAD_SHA"], "plan.md"),
                      env.get("PR_AUTHOR") == "dependabot[bot]")
    print("PASS  pull request rules" if not errors else "FAIL  pull request rules")
    for error in errors:
        print(f"      - {error}")
    return 1 if errors else 0


def main(argv: list) -> int:
    if not argv or argv[0] not in ("verify", "pr", "plan") or (argv[1:] and (len(argv) != 3 or argv[1] != "--root")):
        print(__doc__)
        return 2
    root = Path(argv[2] if len(argv) == 3 else ".").resolve()
    if argv[0] == "verify":
        return cmd_verify(root)
    if argv[0] == "pr":
        return cmd_pr(root)
    errors, note = check_plan(root)
    print(f"{'FAIL' if errors else 'PASS'}  plan.md  ({note})", *(f"      - {e}" for e in errors), sep="\n")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
