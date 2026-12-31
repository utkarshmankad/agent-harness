"""JavaScript and TypeScript with npm, ESLint and Vitest. Code in src/, tests in tests/ or next to the code as x.test.ts."""
from __future__ import annotations

import json
import re
from pathlib import Path

from common import (HARNESS, Run, blank, check_dependencies, closing, fingerprint, judge_coverage, judge_tests, line_at, never_ran,
                    owned_files, read_junit, rewritten)

TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts")
EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs", *TYPESCRIPT)
ECOSYSTEM = "npm"  # its name in .github/dependabot.yml
MANIFESTS = r"package(-lock)?\.json"  # what Dependabot may change
TEST = re.compile(r"(^|/)(tests|__tests__)/|[-_.](test|tests|spec)\.[cm]?[jt]sx?$")
# Settings that tools expect in the module's top folder, such as vitest.config.ts.
SETTINGS = re.compile(r"[\w.-]+\.(config|setup)\.[cm]?[jt]s|next-env\.d\.ts")

STRICT = ("noImplicitAny", "noImplicitThis", "strictNullChecks", "strictFunctionTypes", "strictBindCallApply", "strictPropertyInitialization",
          "strictBuiltinIteratorReturn", "useUnknownInCatchVariables", "alwaysStrict")
STRING = r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`'
# Comments, strings and regular expressions.
TOKEN = re.compile(r"//[^\n]*|/\*.*?\*/"
                   r"|(?<=[=(,:;!&|?{}\[\n])[ \t]*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/"
                   rf"|{STRING}", re.S)
NAMES = {"test", "it"}
ALIAS = re.compile(r"\b(?:const|let|var)\s+(\w+)\s*(?::[^=;]+)?=\s*(\w+)\b(?!\s*\()|\b(\w+)\s+as\s+(\w+)")
STATIC = {"concurrent", "sequential", "only", "skip", "todo", "fails"}
DYNAMIC = {"each", "for", "skipIf", "runIf"}


def layout(path: str, shown: str) -> list:
    if path.startswith(("src/", "tests/")) or SETTINGS.fullmatch(path):
        return []
    return [f"{shown}: code must be in src/ or tests/, otherwise its coverage is not measured"]


def is_test(path: str) -> bool:
    return bool(TEST.search(path))


def aliases(text: str, names: set) -> set:
    """Other names for test and it: 'const mine = test.extend(...)', 'import { test as check }'."""
    while True:
        found = {new or renamed for new, old, original, renamed in ALIAS.findall(text) if (old or original) in names} - names
        if not found:
            return names
        names = names | found


def read_tests(source: str, names: set = NAMES) -> list:
    """[(line, column, title, words after 'test', inside brackets?)]. The place is the one Vitest reports for the call.

    The title is None when it is computed. The column is 0 for test.each`table`, where Vitest reports a wrong place.
    """
    text, found = blank(source, TOKEN), []
    calls = re.compile(rf"(?<![\w$.])(?:{'|'.join(sorted(names))})(?P<chain>(?:\s*\.\s*\w+)*)")
    for match in calls.finditer(text):
        chain = re.findall(r"\w+", match.group("chain"))
        start = re.compile(r"\s*(?:<[^;()]*>\s*)?").match(source, match.end()).end()
        if set(chain) - STATIC - DYNAMIC or source[start:start + 1] not in ("(", "`"):  # test.extend(...) defines nothing
            continue
        place, table, title = match.start(), source[start] == "`", None
        if set(chain) & DYNAMIC:  # test.each(...)(title): the second bracket is the test
            end = re.compile(STRING, re.S).match(source, start).end() if table else closing(text, start)
            place = end + len(text[end:]) - len(text[end:].lstrip())
            if text[place:place + 1] != "(":  # only a name for later, such as const maybe = test.runIf(x)
                continue
        elif table:
            continue
        else:
            place = match.start("chain") + match.group("chain").rindex(chain[-1]) if chain else place
            quoted = re.compile(rf"\s*({STRING})\s*[,)]", re.S).match(source, start + 1)
            if quoted and "\\" not in quoted.group(1) and not (quoted.group(1)[0] == "`" and "${" in quoted.group(1)):
                title = quoted.group(1)[1:-1]
        column = 0 if table else place - source.rfind("\n", 0, place)
        depth = sum(text.count(c, 0, match.start()) for c in "({") - sum(text.count(c, 0, match.start()) for c in ")}")
        found.append((line_at(source, place), column, title, set(chain), depth > 0))
    return found


def judge_ran(folder: Path, files: list, report: Path) -> list:
    """Every test in the source must have run at its own place. One in a helper must have run where a test file calls it."""
    places: dict = {}
    if report.exists():
        for suite in json.loads(report.read_text(encoding="utf-8")).get("testResults") or []:
            here = places.setdefault(Path(suite["name"]).resolve(), {})
            for case in suite.get("assertionResults") or []:
                place = case.get("location") or {}
                here.setdefault((place.get("line", 0), place.get("column", 0)), set()).add(" ".join(case["title"].split()))
    errors, tests = [], {}
    sources = {path: (folder / path).read_text(encoding="utf-8") for path in files}
    texts = {path: blank(source, TOKEN) for path, source in sources.items()}
    shared = {name for text in texts.values() for name in re.findall(r"\bexport\s+const\s+(\w+)", text) if name in aliases(text, NAMES)}
    for path, source in sources.items():
        imported = {name for names in re.findall(r"\bimport\s*\{([^}]*)\}", texts[path]) for name in re.findall(r"\w+", names)}
        if is_test(path) or "import.meta.vitest" in source:
            tests[path] = read_tests(source, aliases(texts[path], NAMES | (shared & imported)))
    spare = {}  # runs at a place where the file itself has no test, so a helper made them
    for path in tests:
        known = {(line, column) for line, column, *_ in tests[path]}
        spare[path] = {place: titles for place, titles in places.get((folder / path).resolve(), {}).items() if place not in known}
    for path, found in tests.items():
        source, here = sources[path], places.get((folder / path).resolve())
        for match in re.finditer(r"([\"']?)\bfails\b\1\s*:|[{,]\s*fails\s*[,}]", source):
            errors.append(f"{path}:{line_at(source, match.start())}: 'fails' turns a failing test into a passing one")
        if here is None and re.search(r"\.(test|spec)\.", path):
            errors.append(f"{path}: this test file never ran")
        stem = re.sub(r"(/index)?\.\w+$", "", path).rsplit("/", 1)[-1]
        used = any(re.search(rf"[\"'/]{re.escape(stem)}(\.\w+)?[\"']", sources[other]) for other in tests if other != path)
        rows = len(spare[path])
        for line, column, title, chain, inside in found:
            if "fails" in chain:
                errors.append(f"{path}:{line}: test.fails turns a failing test into a passing one")
            if here is None:  # only a function that a test file calls may hold tests here
                missing = not (inside and used) or (title is not None and not any(
                    " ".join(title.split()) in titles for runs in spare.values() for titles in runs.values()))
                missing = missing or bool(re.search(r"^(describe|suite|test|it)\b", texts[path], re.M))
            elif not column:
                rows -= 1
                missing = rows < 0
            else:
                missing = (line, column) not in here
            if missing:
                errors.append(never_ran(path, line, "a test" if title is None else json.dumps(title, ensure_ascii=False)))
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
    before = fingerprint(run.root)
    errors = run.command(f"{label} tests", [
        str(tools / "vitest"), "run", "--reporter=default", "--reporter=junit", f"--outputFile.junit={junit}",
        "--reporter=json", f"--outputFile.json={places}", "--includeTaskLocation", "--retry=0",
        "--allowOnly=false", "--dangerouslyIgnoreUnhandledErrors=false", "--coverage.ignoreClassMethods=-", "--coverage.enabled", "--coverage.provider=v8", "--coverage.reporter=json-summary",
        f"--coverage.reportsDirectory={out}", "--coverage.clean=false", "--coverage.reportOnFailure",
        "--coverage.include=src/**"], folder, out=out)
    errors += [f"{p}: onUnhandledError can hide an error" for p in files if SETTINGS.fullmatch(p)
               and "onUnhandledError" in (folder / p).read_text(encoding="utf-8")]
    totals = read_junit([junit]) if junit.exists() else {"run": 0, "failed": 0, "skipped": 0}
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + judge_ran(folder, files, places) + rewritten(run.root, before) + errors, f"{totals['run']} ran")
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
