"""JavaScript and TypeScript with npm, ESLint and Vitest. Code in src/, tests in tests/ or next to the code as x.test.ts."""
from __future__ import annotations

import json
import re
from pathlib import Path

from common import Run, check_dependencies, judge_coverage, judge_tests, owned_files, read_junit

TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts")
EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs", *TYPESCRIPT)
TEST = re.compile(r"(^|/)tests/|\.(test|spec)\.[cm]?[jt]sx?$")
# Settings that tools expect in the module's top folder, such as vitest.config.ts.
SETTINGS = re.compile(r"[\w.-]+\.(config|setup)\.[cm]?[jt]s|next-env\.d\.ts")


def layout(path: str, shown: str) -> list:
    if path.startswith(("src/", "tests/")) or SETTINGS.fullmatch(path):
        return []
    return [f"{shown}: code must be in src/ or tests/, otherwise its coverage is not measured"]


def is_test(path: str) -> bool:
    return bool(TEST.search(path))


def install(run: Run, label: str, folder: Path, typed: bool) -> list:
    if not (folder / "package-lock.json").is_file():
        return ["package-lock.json is missing; run npm install and commit it"]
    stamp = folder / "node_modules" / ".harness-stamp"
    wanted = (folder / "package.json").read_text(encoding="utf-8") + (folder / "package-lock.json").read_text(encoding="utf-8")
    if not (stamp.is_file() and stamp.read_text(encoding="utf-8") == wanted):
        errors = run.command(f"{label} install", ["npm", "ci", "--no-audit", "--no-fund"], folder)
        if errors:
            return errors
        stamp.write_text(wanted, encoding="utf-8")
    needed = ["eslint", "vitest", "@vitest/coverage-v8", *(["typescript"] if typed else [])]
    missing = [p for p in needed if not (folder / "node_modules" / p / "package.json").is_file()]
    return [f"missing tools; run: npm install -D {' '.join(missing)}"] if missing else []


def check_types(run: Run, label: str, folder: Path, typed: list) -> list:
    if not (folder / "tsconfig.json").is_file():
        return ["tsconfig.json is missing"]
    tsc = str(folder / "node_modules" / ".bin" / "tsc")
    errors = run.command(f"{label} types config", [tsc, "--showConfig"], folder)
    if errors:
        return errors
    shown = run.log_path(f"{label} types config").read_text(encoding="utf-8")
    if not re.search(r'"strict":\s*true', shown):
        errors.append('tsconfig.json must set "strict": true')
    errors += run.command(f"{label} types files", [tsc, "--listFilesOnly"], folder)
    seen = {Path(line.strip()).resolve() for line in run.log_path(f"{label} types files").read_text(encoding="utf-8").splitlines()}
    errors += [f"{p}: tsconfig.json leaves it out, so its types are never checked"
               for p in typed if not SETTINGS.fullmatch(p) and (folder / p).resolve() not in seen]
    return errors or run.command(f"{label} types", [tsc, "--noEmit"], folder)


def check(run: Run, name: str, folder: Path, cfg: dict) -> None:
    label = f"javascript {name}"
    if not (folder / "package.json").is_file():
        run.record(f"{label}: setup", ["package.json is missing"])
        return
    files = owned_files(run.root, name, cfg, EXTENSIONS)
    typed = [p for p in files if p.endswith(TYPESCRIPT)]
    if not run.record(f"{label}: setup", install(run, label, folder, bool(typed))):
        return
    # Test tools count too, as they do for Python: they run on your machine and in CI.
    check_dependencies(run, label, ["fs", "--include-dev-deps", "--skip-dirs", "**/node_modules", str(folder)], True)
    tools = folder / "node_modules" / ".bin"
    if cfg["tier"] != "light":
        folders = [d for d in ("src", "tests") if (folder / d).is_dir()]
        run.record(f"{label}: lint", run.command(f"{label} lint", [
            str(tools / "eslint"), *folders, "--max-warnings", "0"], folder), "ESLint")
        if typed:
            run.record(f"{label}: types", check_types(run, label, folder, typed), "tsc, strict")

    out = run.fresh_dir(f"{label} reports")
    junit, summary = out / "junit.xml", out / "coverage-summary.json"
    errors = run.command(f"{label} tests", [
        str(tools / "vitest"), "run", "--reporter=default", "--reporter=junit", f"--outputFile.junit={junit}",
        "--allowOnly=false", "--coverage.enabled", "--coverage.provider=v8", "--coverage.reporter=json-summary",
        f"--coverage.reportsDirectory={out}", "--coverage.clean=false", "--coverage.reportOnFailure",
        "--coverage.include=src/**"], folder)
    totals = read_junit([junit]) if junit.exists() else {"run": 0, "failed": 0, "skipped": 0}
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + errors, f"{totals['run']} ran")
    if cfg["tier"] == "light":
        return
    if not summary.exists():
        run.record(f"{label}: coverage", ["no coverage report was produced"])
        return
    report = {Path(path).resolve(): counts for path, counts in json.loads(summary.read_text(encoding="utf-8")).items()
              if path != "total"}
    errors, line, branch = [], [0, 0], [0, 0]
    for path in files:
        if not path.startswith("src/") or is_test(path) or path.endswith(".d.ts"):
            continue
        if re.search(r"\b(v8|c8|istanbul) ignore\b", (folder / path).read_text(encoding="utf-8")):
            errors.append(f"{path}: 'ignore' comments that hide code from coverage are not allowed")
            continue
        counts = report.get((folder / path).resolve())
        if counts is None:  # the project's own Vitest settings can hide a file; the report would still say 100%
            errors.append(f"{path}: missing from the coverage report; remove it from coverage.exclude")
            continue
        for total, kind in ((line, "lines"), (branch, "branches")):
            total[0] += counts[kind]["covered"]
            total[1] += counts[kind]["total"]
    below, note = judge_coverage({"line": tuple(line), "branch": tuple(branch)}, cfg["coverage"])
    run.record(f"{label}: coverage", errors + below, note)
