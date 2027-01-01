"""Maven. Code in src/main/java, tests in src/test/java, one coverage floor per Maven module."""
from __future__ import annotations

import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import sandbox
from common import (HARNESS, Run, blank, check_dependencies, closing, judge_coverage, judge_tests, line_at, never_ran,
                    owned_files, read_junit, rewritten, scanner)

EXTENSIONS = (".java",)
ECOSYSTEM = "maven"  # its name in .github/dependabot.yml
MANIFESTS = r"pom\.xml"  # what Dependabot may change
JACOCO = "org.jacoco:jacoco-maven-plugin:0.8.16"
SPOTBUGS = "com.github.spotbugs:spotbugs-maven-plugin:4.10.5.0"
CATEGORIES = {"BAD_PRACTICE", "MT_CORRECTNESS", "MALICIOUS_CODE"}  # these silence every pattern of their kind
PATTERNS = HARNESS / "profiles" / "spotbugs-patterns.txt"  # every bug pattern of that version, from its findbugs.xml
HELP = "org.apache.maven.plugins:maven-help-plugin:3.5.1"
# What a project may set for SpotBugs: only what finds more, or changes how it runs. Anything else could hide a finding.
SPOTBUGS_SETTINGS = {"effort": {"max"}, "threshold": {"low", "medium", "default"}, **dict.fromkeys((
    "plugins", "xmlOutput", "htmlOutput", "sarifOutput", "includeTests", "fork", "maxHeap", "timeout", "debug", "quiet"))}
TOKEN = re.compile(r'"""(?:\\.|.)*?"""|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])+\'|//[^\n]*|/\*.*?\*/', re.S)
TESTS = {"Test", "ParameterizedTest", "RepeatedTest", "TestFactory", "TestTemplate"}
ANNOTATIONS = r"(?:@(?!interface\b)[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s*|public\s+)*"


SCAN = ["fs", "--skip-dirs", "**/target"]
# Builds, and hands out the descriptions of all packages that this needed.
COLLECT = """"$0" "$@" || exit 1
cd ~/.m2/repository || { echo "Maven must keep its packages in ~/.m2/repository, or they cannot be scanned"; exit 1; }
find . -name '*.pom' -type f -exec cp --parents -t "$KEEP" {} +"""


def descriptions(handed: Path, home: Path) -> None:
    """Copy only plain package descriptions into a home folder that code of the project never could write to. The scanner takes
    settings from its home folder, and some of them name programs that it starts."""
    for folder, _, names in os.walk(handed):  # does not follow links
        for path in (Path(folder) / n for n in names if n.endswith(".pom")):
            if path.is_file() and not path.is_symlink():
                target = home / ".m2" / "repository" / path.relative_to(handed)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)


def layout(path: str, shown: str) -> list:
    if re.search(r"(^|/)src/(main|test)/java/", path):
        return []
    return [f"{shown}: Java code must be in src/main/java or src/test/java, otherwise Maven ignores it"]


def is_test(path: str) -> bool:
    return "/src/test/" in "/" + path


def test_annotations(texts: list) -> set:
    """JUnit's own, and those a project makes from them: '@Tag("slow") @Test @interface SlowTest'."""
    made = [(name, set(re.findall(r"@(?:\w+\.)*(\w+)", above))) for text in texts
            for above, name in re.findall(rf"({ANNOTATIONS})@interface\s+(\w+)", text)]
    names = set(TESTS)
    while True:
        found = {name for name, above in made if above & names} - names
        if not found:
            return names
        names |= found


def read_tests(source: str, names: set = TESTS) -> tuple:
    """([(line, class, method)], {class: names it extends or implements}). A nested class is written Outer$Inner."""
    text = blank(source, TOKEN)
    events = re.compile(r"(?<![.\w])(?:class|interface|enum|record)\s+(?P<type>\w+)(?P<head>[^{;]*)|[{}]"
                        rf"|@(?:\w+\s*\.\s*)*(?P<test>{'|'.join(sorted(names))})\b")
    package = re.search(r"^\s*package\s+([\w.]+)\s*;", text, re.M)
    prefix = package.group(1) + "." if package else ""
    tests, parents, stack, waiting, position = [], {}, [], "", 0
    while True:
        match = events.search(text, position)
        if not match:
            return tests, parents
        position = match.end()
        if match.group("type"):
            waiting = match.group("type")
            above = re.sub(r"<[^<>]*>|\([^()]*\)", "", match.group("head")).partition("permits")[0]
            parents[waiting] = {n.split(".")[-1] for n in re.findall(r"[\w.]+", above)} - {"extends", "implements"}
        elif match.group(0) == "{":
            stack.append(waiting)
            waiting = ""
        elif match.group(0) == "}":
            del stack[-1:]
        else:  # skip the annotation's own brackets, other annotations and the return type; then comes the method's name
            method = None
            while method is None:
                step = re.compile(r"\s*(?:(\()|(@interface\b)|@[\w.]+|(\w+)\s*\(|[\w.<>\[\],?&]+)").match(text, position)
                if not step or step.group(2):  # an annotation made of this one
                    break
                position = closing(text, step.start(1)) if step.group(1) else step.end()
                method = step.group(3)
            if method:
                name = prefix + "$".join(n for n in stack if n)
                tests.append((line_at(text, step.start(3)), name, method))
            elif not step:
                tests.append((line_at(text, match.start()), prefix + "?", "a test the gate cannot read"))


def judge_ran(root: Path, paths: list, reports: list) -> list:
    """Every test method in the source must appear in a report, under its own class or one that inherits it."""
    ran, phrased = set(), {}
    for report in reports:
        for case in ET.parse(report).getroot().iter("testcase"):
            owner, name = case.get("classname", ""), case.get("name", "")
            method = re.match(r"\w+(?=$|[({\[])", name)
            ran.add((owner, method.group(0) if method else ""))
            if not method:  # Surefire can report display names instead
                phrased.setdefault(owner, set()).add(name)
    simple = {(re.split(r"[.$]", owner)[-1], method) for owner, method in ran}
    tests, parents = [], {}
    sources = {path: (root / path).read_text(encoding="utf-8") for path in paths}
    markers = test_annotations([blank(source, TOKEN) for source in sources.values()])
    for path in paths:
        found, above = read_tests(sources[path], markers)
        tests += [(path, *test) for test in found]
        for name, names in above.items():
            parents.setdefault(name, set()).update(names)
    errors = []
    for path, line, owner, method in tests:
        heirs, size = {re.split(r"[.$]", owner)[-1]}, 0
        while len(heirs) != size:
            size = len(heirs)
            heirs |= {name for name, above in parents.items() if above & heirs}
        heirs.discard(re.split(r"[.$]", owner)[-1])
        if (owner, method) not in ran and not any((heir, method) in simple for heir in heirs):
            if len(phrased.get(owner, ())) > 0:  # one report entry stands for one method that has no entry of its own
                phrased[owner].pop()
                continue
            errors.append(never_ran(path, line, method))
    return errors


def judge_measured(root: Path, paths: list, report: ET.Element) -> list:
    """Code that JaCoCo was told to leave out, by its settings or by an annotation it understands."""
    known = {(package.get("name"), file.get("name")) for package in report.iter("package") for file in package.iter("sourcefile")}
    errors = []
    for path in paths:
        folder, _, name = path.partition("src/main/java/")[2].rpartition("/")
        text = blank((root / path).read_text(encoding="utf-8"), TOKEN)
        kept = re.sub(r"@(javax|jakarta)\s*\.\s*annotation\s*\.[\w.\s]*Generated\b", "", text)  # gone after compiling, so harmless
        if re.search(r"\bimport\s+(javax|jakarta)\s*\.\s*annotation\s*\.[\w.\s]*Generated\s*;", text):
            kept = re.sub(r"@Generated\b", "", kept)
        hidden = re.search(r"@(?:\w+\s*\.\s*)*\w*Generated\w*", kept)
        if hidden:
            errors.append(f"{path}:{line_at(text, text.find(hidden.group(0)))}: {hidden.group(0)} hides code from the coverage")
        has_code = re.search(r"\)\s*(?:throws\s+[\w.,\s]+)?\{", re.sub(r"\bprivate\s+\w+\s*\(\s*\)\s*\{\s*\}", "", text))
        if has_code and (folder, name) not in known:
            errors.append(f"{path}: not in the coverage report; remove it from the JaCoCo excludes")
    return errors


def check_suppressions(root: Path, paths: list) -> list:
    """@SuppressFBWarnings may accept named bug patterns on one method or field, never a prefix, a category or a whole class."""
    errors, known = [], set(PATTERNS.read_text(encoding="utf-8").split())
    for path in paths:
        source = (root / path).read_text(encoding="utf-8")
        text = blank(source, TOKEN)
        old = re.search(r"\bfindbugs\s*\.\s*annotations\s*\.\s*(SuppressWarnings\b|\*)", text)
        if old and (old.group(1) != "*" or "@SuppressWarnings" in text):
            errors.append(f"{path}:{line_at(text, old.start())}: use @SuppressFBWarnings with the full bug pattern, not the old SuppressWarnings")
        for match in re.finditer(r"@(?:\w+\s*\.\s*)*SuppressFBWarnings\b\s*(\()?", text):
            where, end = f"{path}:{line_at(source, match.start())}", closing(text, match.start(1)) if match.group(1) else match.end()
            inside = source[match.end():end - 1] if match.group(1) else ""
            inside = re.sub(r'\bjustification\s*=\s*"(?:\\.|[^"\\])*"(?:\s*\+\s*"(?:\\.|[^"\\])*")*', "", inside)
            exact = re.search(r"\bmatchType\s*=\s*(?:\w+\s*\.\s*)*EXACT\b", inside)  # for the patterns of a plugin
            inside = inside.replace(exact.group(0), "") if exact else inside
            values = re.fullmatch(r'[\s,]*(?:value\s*=\s*)?\{?((?:\s*"\w+"\s*,?)+)\s*\}?[\s,]*', inside)
            names = set(re.findall(r"\w+", values.group(1))) if values else {""}
            if not all(n in known or (exact and re.fullmatch(r"[A-Z][A-Z0-9]*(_[A-Z0-9]+)+", n) and n not in CATEGORIES) for n in names):
                errors.append(f"{where}: @SuppressFBWarnings must name the full bug pattern")
            rest = re.compile(rf"\s*{ANNOTATIONS}(?:(?:private|protected|static|final|abstract|sealed|strictfp)\s+)*").match(text, end)
            if re.compile(r"(package|class|@?interface|enum|record)\b").match(text, rest.end()):
                errors.append(f"{where}: @SuppressFBWarnings may not cover a whole class or package; put it on the method or field")
    return errors


def check_bug_settings(run: Run, label: str, folder: Path, maven: str, paths: list) -> list:
    """Read the settings as Maven sees them, with parents and profiles applied."""
    errors = []
    for place in (p for p in (folder, *folder.parents) if p == run.root or run.root in p.parents):  # Maven looks upwards too
        for path in (place / ".mvn" / "maven.config", place / ".mvn" / "jvm.config"):
            for word in re.findall(r"(?:spotbugs|jacoco)\.[\w.]+", path.read_text(encoding="utf-8")) if path.is_file() else []:
                errors.append(f"{path.relative_to(run.root).as_posix()}: {word} may not be set")
    out = run.fresh_dir(f"{label} settings") / "pom.xml"
    failed = run.command(f"{label} settings", [maven, "-B", "-ntp", f"{HELP}:effective-pom", f"-Doutput={out}"], folder, out=out.parent)
    if failed or not out.exists():
        return errors + (failed or ["Maven did not show its settings"])
    root = ET.fromstring(re.sub(r"\sxmlns=\"[^\"]*\"", "", out.read_text(encoding="utf-8")))
    for settings in root.iter("properties"):
        errors += [f"pom.xml: the property {item.tag} may not be set" for item in settings
                   if str(item.tag).startswith("spotbugs.") and not str(item.tag).endswith("version")]
    for plugin in root.iter("plugin"):
        if plugin.findtext("artifactId") == "jacoco-maven-plugin":
            errors += [f"pom.xml: the JaCoCo setting <{item.tag}> could hide code" for settings in plugin.iter("configuration") for item in settings
                       if item.tag in ("excludes", "includes") and len(item)]
        if plugin.findtext("artifactId") != "spotbugs-maven-plugin":
            continue
        for item in (i for settings in plugin.iter("configuration") for i in settings):
            allowed = SPOTBUGS_SETTINGS.get(item.tag, set())
            if allowed is not None and (item.text or "").strip().lower() not in allowed:
                errors.append(f"pom.xml: the SpotBugs setting <{item.tag}> could hide a finding")
    return list(dict.fromkeys(errors + check_suppressions(run.root, paths)))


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
    before = run.before
    if sandbox.wanted():
        # Before the tests can run: what Maven downloads stays in the box, and the scanner needs the descriptions of the packages.
        handed, home = run.fresh_dir(f"{label} handed out"), run.fresh_dir(f"{label} home")
        errors = run.command(f"{label} packages", ["bash", "-c", COLLECT, maven, "-B", "-ntp", "package", "-DskipTests"], folder, {"KEEP": str(handed)}, handed)
        if errors:
            run.record(f"{label}: vulnerable dependencies", errors)
        else:
            descriptions(handed, home)
            check_dependencies(run, label, SCAN + [str(folder)], False, home)
    errors = run.command(f"{label} build", [maven, "-B", "-ntp", *goals], folder)

    prefix = "" if name == "." else name + "/"
    sources = [prefix + p for p in owned_files(run.root, name, cfg, EXTENSIONS)]
    units: dict = {}
    for path in sources:
        match = re.match(r"(.*?)src/(main|test)/java/", path)
        if match:
            units.setdefault(match.group(1).rstrip("/") or ".", []).append(path)
    totals, reports = {"run": 0, "failed": 0, "skipped": 0}, []
    coverage_errors, notes = [], []
    for unit, paths in sorted(units.items()):
        target = run.root / unit / "target"
        unit_reports = list(target.glob("surefire-reports/TEST-*.xml"))
        it_reports = list(target.glob("failsafe-reports/TEST-*.xml"))
        reports += unit_reports + it_reports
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
        measured = ET.parse(report).getroot()
        counts = {c.get("type"): (int(c.get("covered")), int(c.get("covered")) + int(c.get("missed"))) for c in measured.findall("counter")}
        coverage_errors += judge_measured(run.root, [p for p in paths if "/src/main/java/" in "/" + p], measured)
        bad, note = judge_coverage({"line": counts.get("LINE", (0, 0)), "branch": counts.get("BRANCH", (0, 0))},
                                   cfg["coverage"])
        coverage_errors += [f"{unit}: {e}" for e in bad]
        notes.append(f"{unit}: {note}")
    missing = judge_ran(run.root, [p for p in sources if is_test(p)], reports)
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + missing + rewritten(run.root, before) + errors, f"{totals['run']} ran")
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
        hidden = check_bug_settings(run, label, folder, maven, sources)
        run.record(f"{label}: bugs", hidden + run.command(f"{label} spotbugs", [
            maven, "-B", "-ntp", "compile", f"{SPOTBUGS}:check", "-Dspotbugs.threshold=Medium", "-Dspotbugs.effort=Max",
            "-Dspotbugs.skip=false"],
            folder), "SpotBugs")
    # After the build, so Maven has already resolved every version. A project may have no runtime dependencies.
    if not sandbox.wanted():
        check_dependencies(run, label, SCAN + [str(folder)], False)
