"""JavaScript and TypeScript with npm, ESLint and Vitest. Code in src/, tests in tests/ or next to the code as x.test.ts."""
from __future__ import annotations

import json
import re
from pathlib import Path

from common import HARNESS, Run, check_dependencies, judge_coverage, judge_tests, line_at, never_ran, owned_files, read_junit

TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts")
EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs", *TYPESCRIPT)
TEST = re.compile(r"(^|/)tests/|\.(test|spec)\.[cm]?[jt]sx?$")
# Settings that tools expect in the module's top folder, such as vitest.config.ts.
SETTINGS = re.compile(r"[\w.-]+\.(config|setup)\.[cm]?[jt]s|next-env\.d\.ts")

STRICT = ("noImplicitAny", "noImplicitThis", "strictNullChecks", "strictFunctionTypes", "strictBindCallApply", "strictPropertyInitialization",
          "strictBuiltinIteratorReturn", "useUnknownInCatchVariables", "alwaysStrict")
STRING = r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`'
# Comments, calls of test and it, regular expressions and strings, in the order they appear.
CODE = re.compile(r"//[^\n]*|/\*.*?\*/"
                  rf"|(?<![\w$.])(?:test|it)(?P<chain>(?:\s*\.\s*\w+)*)\s*\(\s*(?P<title>{STRING})?"
                  r"|(?<=[=(,:;!&|?{}\[\n])[ \t]*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/"
                  rf"|{STRING}", re.S)
STATIC = {"concurrent", "sequential", "only", "skip", "todo", "fails"}
DYNAMIC = {"each", "for", "skipIf", "runIf"}


def layout(path: str, shown: str) -> list:
    if path.startswith(("src/", "tests/")) or SETTINGS.fullmatch(path):
        return []
    return [f"{shown}: code must be in src/ or tests/, otherwise its coverage is not measured"]


def is_test(path: str) -> bool:
    return bool(TEST.search(path))


def read_tests(source: str) -> list:
    """[(line, title or None when it is computed, words after 'test')]"""
    found = []
    for match in CODE.finditer(source):
        if match.group("chain") is None:
            continue
        chain, title = set(re.findall(r"\w+", match.group("chain"))), match.group("title")
        if chain - STATIC - DYNAMIC:  # such as test.extend, which defines nothing
            continue
        if chain & DYNAMIC or not title or (title[0] == "`" and "${" in title):
            title = None
        else:
            title = re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), title[1:-1])
        found.append((line_at(source, match.start()), title, chain))
    return found


def judge_ran(folder: Path, files: list, report: Path) -> list:
    """Every test in the source must have run: at its own place in the file or, for a helper, by its title in another file."""
    titles, places = set(), {}
    if report.exists():
        for suite in json.loads(report.read_text(encoding="utf-8")).get("testResults") or []:
            path = Path(suite["name"]).resolve()
            for case in suite.get("assertionResults") or []:
                title, place = " ".join(case["title"].split()), case.get("location") or {}
                titles.add(title)
                places.setdefault(path, {}).setdefault((place.get("line", 0), place.get("column", 0)), set()).add(title)
    errors = []
    for path in files:
        source = (folder / path).read_text(encoding="utf-8")
        if not is_test(path) and "import.meta.vitest" not in source:
            continue
        here = places.get((folder / path).resolve(), {})
        helper = not here and not re.search(r"\.(test|spec)\.", path)  # its tests may run in the files that import it
        free = sorted(here)  # each place belongs to one test in the source, however often it ran
        for match in re.finditer(r"\bfails\s*:\s*true\b", source):
            errors.append(f"{path}:{line_at(source, match.start())}: 'fails: true' turns a failing test into a passing one")
        tests = read_tests(source)
        ends = [line for line, _, _ in tests[1:]] + [source.count("\n") + 2]
        for (line, title, chain), end in zip(tests, ends):
            if "fails" in chain:
                errors.append(f"{path}:{line}: test.fails turns a failing test into a passing one")
            wanted = None if title is None else " ".join(title.split())
            if helper:
                missing = wanted is not None and wanted not in titles
            else:  # Vitest names the line of the last bracket, so test.each([...])("title") may end a few lines further down
                place = next((p for p in free if line <= p[0] < max(end, line + 1) and (wanted is None or wanted in here[p])), None)
                missing = place is None
                free = [p for p in free if p != place]
            if missing:
                errors.append(never_ran(path, line, "a test" if wanted is None else json.dumps(wanted, ensure_ascii=False)))
    return errors


def lint(run: Run, label: str, folder: Path, files: list) -> list:
    """The project's own settings first. Then ESLint's recommended rules, whatever those settings and comments say."""
    eslint = str(folder / "node_modules" / ".bin" / "eslint")
    folders = [d for d in ("src", "tests") if (folder / d).is_dir()]
    errors = run.command(f"{label} lint", [eslint, *folders, "--max-warnings", "0"], folder)
    judged = [p for p in files if p.startswith(("src/", "tests/")) and not p.endswith(".d.ts")]
    return errors + run.command(f"{label} lint baseline", ["node", str(HARNESS / "plugins" / "eslint_baseline.mjs"), *judged], folder)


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
    errors += [f"tsconfig.json: {name} may not be false; it is part of strict" for name in STRICT if re.search(rf'"{name}":\s*false', shown)]
    errors += [f"{p}:{line_at(text, m.start())}: @ts-nocheck switches the type check off for the whole file" for p in typed
               for text in [(folder / p).read_text(encoding="utf-8")] for m in re.finditer(r"@ts-nocheck\b", text, re.I)]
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
        run.record(f"{label}: lint", lint(run, label, folder, files), "ESLint")
        if typed:
            run.record(f"{label}: types", check_types(run, label, folder, typed), "tsc, strict")

    out = run.fresh_dir(f"{label} reports")
    junit, places, summary = out / "junit.xml", out / "tests.json", out / "coverage-summary.json"
    errors = run.command(f"{label} tests", [
        str(tools / "vitest"), "run", "--reporter=default", "--reporter=junit", f"--outputFile.junit={junit}",
        "--reporter=json", f"--outputFile.json={places}", "--includeTaskLocation",
        "--allowOnly=false", "--dangerouslyIgnoreUnhandledErrors=false", "--coverage.ignoreClassMethods=-", "--coverage.enabled", "--coverage.provider=v8", "--coverage.reporter=json-summary",
        f"--coverage.reportsDirectory={out}", "--coverage.clean=false", "--coverage.reportOnFailure",
        "--coverage.include=src/**"], folder)
    totals = read_junit([junit]) if junit.exists() else {"run": 0, "failed": 0, "skipped": 0}
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + judge_ran(folder, files, places) + errors, f"{totals['run']} ran")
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
        if re.search(r"\b(v8|c8|istanbul|node:coverage)\s+(ignore|disable)\b", (folder / path).read_text(encoding="utf-8")):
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
