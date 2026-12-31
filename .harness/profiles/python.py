"""src/ holds the code, tests/ holds the tests, pyproject.toml has a 'dev' extra with the test tools."""
from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path

from common import (HARNESS, Run, check_dependencies, fingerprint, git, judge_coverage, judge_tests, never_ran, owned_files, read_junit,
                    rewritten)

EXTENSIONS = (".py",)
ECOSYSTEM = "pip"  # its name in .github/dependabot.yml
MANIFESTS = r"requirements[\w.-]*\.(txt|in)|pyproject\.toml"  # what Dependabot may change
# Ruff's classic defaults. A project may add rules, but these always count.
BASELINE = "E4,E7,E9,F"
NOQA = re.compile(r"#\s*noqa\s*:\s*((?:[A-Z]+[0-9]+[\s,]*)+)", re.I)
# Hooks that cannot change what a test's result means. Leaving tests out is caught by comparing them with the source.
RESULT_HOOK = re.compile(r"pytest_(runtest|pyfunc|report|fixture|collect|collection|pycollect|load|cmdline|exception|internal|make|warning)")
HOOKS = {"pytest_" + name for name in (
    "plugins", "addoption", "addhooks", "configure", "unconfigure", "sessionstart", "sessionfinish", "generate_tests",
    "make_parametrize_id", "runtest_setup", "runtest_teardown", "runtest_logstart", "runtest_logfinish", "collection_modifyitems", "collection_finish", "ignore_collect", "itemcollected", "report_header",
    "terminal_summary", "assertrepr_compare")}


def layout(path: str, shown: str) -> list:
    if path.startswith(("src/", "tests/")):
        return []
    return [f"{shown}: Python code must be in src/ or tests/, otherwise its coverage is not measured"]


def is_test(path: str) -> bool:
    return "/tests/" in "/" + path


def name_of(node: ast.AST) -> str:
    """The last name of 'a.b.c' or 'a.b.c(...)'."""
    node = node.func if isinstance(node, ast.Call) else node
    return getattr(node, "attr", None) or getattr(node, "id", None) or ""


def defined_tests(source: str) -> list:
    """[(first line, line of 'def', name)] of every test function, also inside classes and conditions."""
    found = []

    def visit(body: list, prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fixture = any(name_of(d).endswith("fixture") for d in node.decorator_list)
                if node.name.startswith("test") and not fixture:
                    found.append((min([node.lineno, *(d.lineno for d in node.decorator_list)]), node.lineno, prefix + node.name))
            elif isinstance(node, ast.ClassDef):
                visit(node.body, node.name + ".")
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) and node.value.id in functions:  # test_x = _x
                found.extend((0, node.lineno, prefix + t.id) for t in node.targets if isinstance(t, ast.Name) and t.id.startswith("test"))
            else:  # if, try, with, for, match
                for field in ("body", "orelse", "finalbody", "handlers", "cases"):
                    visit([n for n in getattr(node, field, None) or [] if isinstance(n, ast.AST)], prefix)
    tree = ast.parse(source)
    functions = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    visit(tree.body, "")
    return found


def risky_hooks(source: str) -> list:
    """[(line, name)] of pytest hooks that could change a result."""
    found = []
    for node in ast.walk(ast.parse(source)):
        names = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = [node.name]
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names = [node.id]
        elif isinstance(node, ast.ImportFrom):
            names = [a.asname or a.name for a in node.names]
        elif isinstance(node, ast.keyword) and node.arg == "specname":
            names = [str(getattr(node.value, "value", "pytest_?"))]
        line = getattr(node, "lineno", 0) or getattr(getattr(node, "value", None), "lineno", 0)
        exact = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.keyword))  # any other name may be an ordinary variable
        found += [(line, n) for n in names if n not in HOOKS and (n.startswith("pytest_") if exact else RESULT_HOOK.match(n))]
    return found


def judge_ran(folder: Path, files: list, reports: list) -> list:
    """Every test in the source must have run, and so must every case pytest made of it."""
    found, ran, errors = {}, set(), []
    for path in reports:
        report = json.loads(path.read_text(encoding="utf-8"))
        found.update(report["found"])
        ran.update(report["ran"])
        errors += [f"{n} failed and was run again; a test must pass the first time" for n in report["again"]]
    if not reports:
        return ["pytest did not say which tests it ran"]
    where = {n: {(os.path.realpath(i["file"]), i["line"]), (os.path.realpath(i["in"]), i["name"])} for n, i in found.items()}
    for path in files:
        source, full = (folder / path).read_text(encoding="utf-8-sig"), os.path.realpath(folder / path)
        try:
            tests, hooks = defined_tests(source), risky_hooks(source)
        except SyntaxError as exc:
            errors.append(f"{path}:{exc.lineno}: not valid for Python {sys.version_info[0]}.{sys.version_info[1]}")
            continue
        errors += [f"{path}:{line}: {name} can change the result of a test; it is not allowed" for line, name in hooks]
        if not is_test(path) and not re.search(r"(^|/)(test_[^/]*|[^/]*_test|tests?)\.py$", path):
            continue
        starts = {first for first, _, _ in tests}
        for first, line, name in tests:
            # By line. By name only when a decorator put another function in its place, never when it is another test's line.
            here = {n for n, places in where.items() if (full, first) in places
                    or ((full, name) in places and not any((full, other) in places for other in starts))
                    or (not first and (full, name) in places)}
            if not here & ran:
                errors.append(never_ran(path, line, name))
    seen = " ".join(errors)
    return errors + [f"{n} was collected but never ran" for n in sorted(set(found) - ran)
                     if found[n]["name"] + " never ran" not in seen]


def imports(source: str) -> list:
    try:
        return [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.Import, ast.ImportFrom))]
    except SyntaxError:
        return []


def judge_ruff(folder: Path, findings: list) -> list:
    """Findings made without any 'noqa'. One line may accept one named rule; nothing wider counts."""
    errors = []
    for item in findings:
        path, code = Path(item["filename"]), item["code"] or "syntax"
        text = path.read_text(encoding="utf-8-sig")
        lines = text.split("\n")
        row = item.get("noqa_row") or item["location"]["row"]
        rows = {row, *(n.lineno for n in imports(text) if n.lineno <= item["location"]["row"] <= n.end_lineno)}  # Ruff looks there too
        accepted = [m.group(1).upper() for r in rows if 0 < r <= len(lines) for m in [NOQA.search(lines[r - 1])] if m]
        if code == "RUF100" or any(code in re.split(r"[\s,]+", names) for names in accepted):
            continue
        if code == "F401" and path.name == "__init__.py":  # that is how a package offers its names
            continue
        shown = os.path.relpath(os.path.realpath(path), os.path.realpath(folder))
        errors.append(f"{shown}:{item['location']['row']}: {code} {item['message']}; fix it, or accept it on that line with '# noqa: {code}'")
    return errors


LOCK = "requirements-dev.txt"
PINNED = re.compile(r"([A-Za-z0-9][\w.-]*)(?:\[[\w.,\s-]*\])?==([\w.!+-]+)(?:\s*;(?:(?!\s--?\w).)+?)?(?:\s+--hash=sha(?:256|384|512):[0-9a-f]{64,128})+")


QUIET = {"PIP_DISABLE_PIP_VERSION_CHECK": "1"}
INSTALLED = re.compile(r"^([\w.-]+)(==| @ )(\S+)", re.M)
# Prints what the project itself asks for, also when setup.py or a plugin decides it.
REQUIREMENTS = """
import importlib.metadata as m, json
for d in m.distributions():
    if json.loads(d.read_text("direct_url.json") or "{}").get("dir_info", {}).get("editable"):
        own = d.metadata["Name"]
        print(*(r for r in d.requires or [] if not r.startswith(own + "[")), sep="\\n")
"""


def plain_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_command(project: str) -> str:
    lowest = re.search(r"^requires-python\s*=\s*[\"'][^\"'\n]*>=\s*(3\.\d+)", project, re.M)
    version = lowest.group(1) if lowest else "3.12"  # what CI uses
    return f"uv pip compile --universal --python-version {version} --all-extras --generate-hashes -o {LOCK} pyproject.toml"


STRINGS = r"""(?:[\s,]|#[^\n]*|"[^"\n]*"|'[^'\n]*')*"""
BUILD = re.compile(rf"(?:^\s*\[build-system\]\s*(?:#.*)?\n(?:(?!\s*\[|\s*requires\b).*\n)*\s*requires|^\s*build-system\.requires)\s*=\s*\[({STRINGS})\]", re.M)


def build_tools(project: str) -> list:
    """What [build-system] asks for. None when it cannot be read."""
    found = BUILD.search(project)
    if not found:
        return None if re.search(r"^[^#\n]*build-system", project, re.M) else ["setuptools"]  # what pip uses when nothing is said
    values = [one or two for one, two in re.findall(r"""#[^\n]*|"([^"\n]*)"|'([^'\n]*)'""", found.group(1)) if one or two]
    names = [match.group(0) for match in (re.match(r"[A-Za-z0-9][\w.-]*", v.strip()) for v in values) if match]
    return names + (["editables"] if "hatchling" in names else [])  # hatchling asks for it only while installing


def read_lines(text: str) -> list:
    """The entries of a requirements file, each on one line, without comments."""
    rows = re.sub(r"\\\r?\n", " ", text).splitlines()
    return [row for row in (re.sub(r"(^|\s)#.*", "", row).strip() for row in rows) if row]


def check_lock(folder: Path) -> tuple:
    """({package: versions}, errors). The lock file names every package with its exact version and hashes."""
    path, locked, errors = folder / LOCK, {}, []
    project = (folder / "pyproject.toml").read_text(encoding="utf-8")
    renew = lock_command(project)
    if not path.is_file():
        return {}, [f"{LOCK} is missing. It locks every package, also the ones for tests, to an exact version and hash.",
                    f"put pytest, pytest-cov, ruff and the build tool (such as setuptools) into the 'dev' extra, then run: {renew}"]
    for line in read_lines(path.read_text(encoding="utf-8")):
        match = PINNED.fullmatch(line)
        if match:
            locked.setdefault(plain_name(match.group(1)), set()).add(match.group(2))
        else:
            errors.append(f"{LOCK}: every line needs an exact version and hash, not {line[:80]!r}")
    tools = build_tools(project)
    if tools is None:
        return locked, [*errors, "pyproject.toml: the gate cannot read [build-system]; write requires = [\"...\"] directly below it"]
    for tool in ("pytest", "pytest-cov", "ruff", *tools):
        if plain_name(tool) not in locked:
            errors.append(f"{LOCK}: {tool} is not in it; add {tool} to the 'dev' extra and run: {renew}")
    return locked, errors


def foreign(run: Run, label: str, folder: Path, python: Path, locked: dict, own: set) -> list:
    """Installed packages that the lock file does not name."""
    errors = run.command(f"{label} packages", [str(python), "-m", "pip", "freeze", "--all", "--exclude-editable"], folder, QUIET)
    return errors + [f"{name} {version} is installed but not in {LOCK}" for name, sign, version in INSTALLED.findall(run.output)
                     if (name, sign, version) not in own and (sign != "==" or version not in locked.get(plain_name(name), ()))]


def install(run: Run, label: str, folder: Path, python: Path, locked: dict, lock: Path) -> tuple:
    """Install the locked packages and nothing else. Wheels only: building one would fetch tools that no lock file names."""
    pip, renew = [str(python), "-m", "pip"], lock_command((folder / "pyproject.toml").read_text(encoding="utf-8"))
    errors = run.command(f"{label} virtualenv", [*pip, "freeze", "--all"], folder, QUIET)
    own = set(INSTALLED.findall(run.output))  # pip, and before Python 3.12 setuptools
    old = re.search(r"^pip==(\d+)\.(\d+)", run.output, re.M)
    if errors or not old or (int(old.group(1)), int(old.group(2))) < (21, 3):
        return own, errors or ["the pip of this Python is too old to install from a pyproject.toml; run ./verify with Python 3.10 or newer"]
    errors = run.command(f"{label} install", [*pip, "install", "-q", "--require-hashes", "--only-binary", ":all:", "-r", str(lock)], folder, QUIET)
    if errors:
        return own, [*errors, f"every package must have a ready-made wheel for this Python and system. If one was left out or is outdated, renew the lock file: {renew}"]
    project = [*pip, "install", "-q", "--no-index", "--no-build-isolation"]
    errors = run.command(f"{label} install code", [*project, "--no-deps", "-e", "."], folder, QUIET)
    if errors:
        return own, [*errors, "if the build tool needs another package, add it to the 'dev' extra"]
    errors = run.command(f"{label} requirements", [str(python), "-I", "-c", REQUIREMENTS], folder)
    for row in [] if errors else filter(None, run.output.splitlines()):
        wanted = row.partition(";")[0].strip()
        name = re.match(r"[\w.-]*", wanted).group(0)
        if "@" in wanted:
            errors.append(f"{wanted}: a package from an address cannot be locked")
        elif plain_name(name) not in locked:
            errors.append(f"{LOCK}: {name} is not in it; run: {renew}")
    # --no-index: everything pyproject.toml asks for must be there by now, in a version it accepts.
    errors = errors or run.command(f"{label} install project", [*project, "-e", ".[dev]"], folder, QUIET)
    return own, errors and [*errors, f"if pyproject.toml changed, renew the lock file: {renew}"] or foreign(run, label, folder, python, locked, own)


def prepare(run: Run, label: str, folder: Path, lock: Path) -> tuple:
    """(python, locked packages, errors). Builds .venv again whenever it may differ from the lock file."""
    venv, stamp = folder / ".venv", folder / ".venv" / ".harness-stamp"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if git(folder, "ls-files", "--", ".venv").strip():
        return python, {}, [".venv must not be committed"]
    locked, errors = check_lock(folder)
    if errors:
        return python, locked, errors
    lock.write_text("\n".join(read_lines((folder / LOCK).read_text(encoding="utf-8"))) + "\n", encoding="utf-8")
    # Files that may say what the project needs.
    wanted = {p.name: p.read_text(encoding="utf-8") for g in ("pyproject.toml", "setup.*", "*.txt", "*.in") for p in sorted(folder.glob(g))}
    if python.exists() and stamp.exists() and not os.environ.get("CI"):
        try:
            old = json.loads(stamp.read_text(encoding="utf-8"))
        except ValueError:
            old = {}
        if old.get("files") == wanted and not foreign(run, label, folder, python, locked, {tuple(o) for o in old["own"]}):
            return python, locked, []
    errors = run.command(f"{label} venv", [sys.executable, "-m", "venv", "--clear", ".venv"], folder)
    if not errors:
        own, errors = install(run, label, folder, python, locked, lock)
    if not errors:
        stamp.write_text(json.dumps({"files": wanted, "own": sorted(own)}), encoding="utf-8")
    return python, locked, errors


def lint(run: Run, label: str, folder: Path, python: Path, files: list) -> list:
    ruff = [str(python), "-m", "ruff", "check", "--no-cache"]
    added = ["--extend-select", BASELINE]
    errors = run.command(f"{label} lint", [*ruff, *added, "src", "tests"], folder)
    version = re.search(r"^version\w*\s*=\s*3\.(\d+)", (folder / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8"), re.M)
    baseline = ["--isolated", "--select", BASELINE, *(["--target-version", f"py3{version.group(1)}"] if version else [])]
    out = run.fresh_dir(f"{label} ruff")
    for name, more in (("project", added), ("baseline", baseline)):
        report = out / f"{name}.json"
        failed = run.command(f"{label} lint {name}", [
            *ruff, *more, "--ignore-noqa", "--no-respect-gitignore", "--exit-zero", "--output-format", "json",
            "--output-file", str(report), *files], folder, out=out)
        if failed or not report.exists():
            errors += failed or [f"Ruff wrote no {name} report"]
            continue
        errors += [e for e in judge_ruff(folder, json.loads(report.read_text(encoding="utf-8") or "[]")) if e not in errors]
    return errors


def read_coverage(folder: Path, files: list, report: dict, floor: int) -> tuple:
    """Only the code in src/ counts, and all of it."""
    known = {os.path.realpath(folder / path): item["summary"] for path, item in report["files"].items()}
    errors, line, branch = [], [0, 0], [0, 0]
    for path in files:
        if not path.startswith("src/"):
            continue
        summary = known.get(os.path.realpath(folder / path))
        if summary is None:
            errors.append(f"{path}: not in the coverage report")
            continue
        line = [line[0] + summary["covered_lines"], line[1] + summary["num_statements"]]
        branch = [branch[0] + summary["covered_branches"], branch[1] + summary["num_branches"]]
    below, note = judge_coverage({"line": tuple(line), "branch": tuple(branch)}, floor)
    return errors + below, note


def check(run: Run, name: str, folder: Path, cfg: dict) -> None:
    label = f"python {name}"
    project = folder / "pyproject.toml"
    if not project.is_file():
        run.record(f"{label}: setup", ["pyproject.toml is missing"])
        return
    # pip and trivy get the lines that were checked, so they cannot read the file in another way. trivy knows only this name.
    lock = run.fresh_dir(f"{label} lock") / "requirements.txt"
    python, locked, errors = prepare(run, label, folder, lock)
    if not run.record(f"{label}: setup", errors, f"{len(locked)} packages locked" if locked else ""):
        return
    check_dependencies(run, label, ["fs", str(lock.parent)], True)
    files = owned_files(run.root, name, cfg, EXTENSIONS)
    if cfg["tier"] != "light":
        run.record(f"{label}: lint", lint(run, label, folder, python, files), "Ruff")
    out = run.fresh_dir(f"{label} reports")
    junit, cover = out / "junit.xml", out / "coverage.json"
    plugins = os.pathsep.join(p for p in (str(HARNESS / "plugins"), os.environ.get("PYTHONPATH")) if p)
    before = fingerprint(run.root)
    errors = run.command(f"{label} tests", [
        str(python), "-m", "pytest", "tests", "-q", "-p", "harness_pytest", f"--junitxml={junit}", "--cov=src", "--cov-branch",
        f"--cov-config={HARNESS / 'profiles' / 'python.coveragerc'}", f"--cov-report=json:{cover}", "--cov-fail-under=0"], folder,
        {"PYTHONPATH": plugins, "HARNESS_PYTEST": str(out)}, out)
    totals = read_junit([junit]) if junit.exists() else {"run": 0, "failed": 0, "skipped": 0}
    missing = judge_ran(folder, files, sorted(out.glob("ran-*.json")))
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + missing + rewritten(run.root, before) + errors, f"{totals['run']} ran")
    if cfg["tier"] == "light":
        return
    if not cover.exists():
        run.record(f"{label}: coverage", ["no coverage report was produced"])
        return
    run.record(f"{label}: coverage", *read_coverage(folder, files, json.loads(cover.read_text(encoding="utf-8")), cfg["coverage"]))
