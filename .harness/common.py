"""Shared by the gate and the profiles. Standard library only, Python 3.9+."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

HARNESS = Path(__file__).resolve().parent
sys.path.insert(0, str(HARNESS))
import sandbox  # noqa: E402
# Scripts for the harness and for agents. They are not part of the product, and only a harness/* branch may change them.
NOT_PRODUCT = (".harness/", ".claude/", ".codex/", ".agents/")


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, timeout=600).stdout


def repo_files(root: Path) -> list:
    """Tracked and new files, without ignored ones."""
    out = git(root, "ls-files", "-z", "-c", "-o", "--exclude-standard")
    return sorted({p for p in out.split("\0") if p and (root / p).is_file()})


def owner_of(path: str, modules: dict) -> str | None:
    owners = [m for m in modules if m == "." or path.startswith(m + "/")]
    return max(owners, key=len) if owners else None


def owned_files(root: Path, name: str, cfg: dict, extensions: tuple) -> list:
    """This module's own source files, relative to the module. Nested modules keep theirs."""
    return [p if name == "." else p[len(name) + 1:] for p in repo_files(root)
            if p.endswith(extensions) and not p.startswith(NOT_PRODUCT) and owner_of(p, cfg["modules"]) == name]


# Between two characters of a secret that was split over lines, also as \n inside JSON.
BREAK = r"(?:[ \t]{0,40}(?:\r?\n|\\{1,8}[nr])[ \t]{0,40})?"
# Before a value: the next line only when it is indented, or when it is a single word. Otherwise "the token:" would swallow the heading after it.
SPACE = r"[ \t]*(?:(?:\r?\n|\\{1,8}[nr])[ \t]+|\r?\n(?=[^\s#*>|-]\S{5,200}(?<!:)[ \t]*(?:\r?\n|\Z)))?"
QUOTE = r"(?:\\{0,8}[\"'])"
REST = r"[^\r\n]*"
# Colours and other codes for a terminal, also inside JSON. They may stand between a name and its value.
COLOUR = re.compile(r"(?:\x1b|\\{1,8}(?:u001b|x1b|033))(?:\[[0-?]{0,40}[ -/]{0,4}[@-~]|\][^\x07\x1b\r\n]{0,200}?(?:\x07|\\{1,8}(?:u0007|x07|007)|(?:\x1b|\\{1,8}(?:u001b|x1b|033))\\{1,16}))", re.I)
MORE = REST + r"(?:\r?\n" + REST + "){0,20}"  # when a quote is never closed
# Where a token may begin. In JSON the n of \n stands right before it.
START = r"(?:(?<![A-Za-z0-9])|(?<=\\[nrtbf]))"
NAME = (r"(?:passw(?:or)?d|passphrase|secret|token|(?:api|access|private|account)[_-]?key|credentials?|[_-]pass(?![a-z])|[_-]pwd\b|\bpwd\b(?!(?:(?<=\n(?-i:PWD))|(?<=\A(?-i:PWD)))=/)|_auth\b|bearer_auth"
        r"|(?<=[\"'])auth(?=\\{0,8}[\"']))")
TYPE = r"(?::[\w.'&\[\]<>|, \t]{0,40}?\b(?:str|string|bytes|any|SecretStr|Final|Option|Optional)\b[\w.'\[\]<>|, \t]{0,40}=(?!=))"
IS = r"(?:" + QUOTE + r"?\]?[ \t]*(?:" + TYPE + r"|:=|===?|=>|[:=])" + SPACE + ")"
# Without quotes up to a space. In quotes up to the same quote, however deep the JSON is nested. What looks like code, such as
# b'...', Secret('...') or 'a'+'b', to the end of the line or beyond: rather too much than a part of the secret.
VALUE = (r"(?:(?:[bruf]{1,2}|[\w.]{1,60}\()?(?P<three>(?P<one>\\{0,8}[\"'])(?P=one){2})(?:.{0,4000}?(?P=three)" + REST + "|" + MORE + ")"
         r"|(?:[bruf]{1,2}|[\w.]{1,60}\()(?P<code>\\{0,8}[\"'])(?:(?:(?!(?<!\\)(?P=code)).){0,1000}?(?<!\\)(?P=code)" + REST + "|" + MORE + ")"
         r"|(?P<quote>\\{0,8}[\"'])(?:(?:(?!(?<!\\)(?P=quote)).){0,1000}?(?<!\\)(?P=quote)(?:(?=[\w+(]|[\"'][^\s,:;}\])])" + REST + ")?|" + REST + ")"
         r"|\[(?:(?P<item>\\{0,8}[\"'])(?:(?!(?<!\\)(?P=item)).){0,1000}?(?<!\\)(?P=item)|[^\]\"'\\\r\n]|(?:\r?\n|\\{1,8}[nr])(?=[ \t]*(?:" + QUOTE + r"|\])))*"
         r"(?:\](?=[\s,;}\])]|\\{0,8}[\"']|\\{1,8}[nr]|\Z)|" + REST + ")"  # a list
         r"|\$\(" + REST + ""  # a command in a shell
         # A block of YAML: every line that is indented.
         r"|[|>][-+\d]{0,2}[ \t]*(?:\r?\n[ \t]+[^\r\n]*){1,50}"
         # A quote inside, but not the one that ends the string around it. It ends at a line break, also at one that is written as \n.
         r"|(?:\\{0,8}(?P<inner>[\"'])(?![\s,:;&}\])]|\\{1,8}[nrt\"']|\Z)(?:(?!(?P=inner)|\\{1,8}[nr])[^\r\n])*(?P=inner)?"
         # Separators belong to it, unless the next name=value begins there.
         r"|[,;&](?![\w.-]{1,40}[=:]|[\s\"'\\]|\Z)|[^\s\"',;&])+)")
TOKEN = r"(?:gh[pousr]_|github_pat_|sk-(?=[a-z_-]{0,40}[A-Z0-9])|[sr]k_(?:live|test)_|whsec_|xox[a-z]-|xapp-|npm_|pypi-|gl(?:pat|rt|dt)-|hf_|AIza|GOCSPX-|ya29\.|dckr_pat_|SG\.)"
TAIL = r"[\w.-]{0,60}(?![\w.-])"  # the rest of the name, all of it: trying every shorter one takes long
KEY = r"PRIVATE KEY(?: BLOCK)?-----"
REDACT = [(re.compile(pattern, re.I | re.S if flags else re.S), replacement) for pattern, flags, replacement in (
    # Without an end: what looks like lines of a key, not the messages after it.
    (r"-----BEGIN [A-Z0-9 ]{0,40}" + KEY + r"(?:(?:(?!-----BEGIN ).){0,20000}?-----END [A-Z0-9 ]{0,40}" + KEY +
     r"|(?:\s*(?:\\{1,8}[nr])?(?:[A-Za-z0-9+/=]{9,}|[A-Za-z0-9+/=]+(?=[ \t]*(?:\r?\n|\Z))|(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset|MessageID): [^\r\n]*)"
     # In a log every line may begin with a time.
     r"|\r?\n[^\r\n]{0,200}?[A-Za-z0-9+/=]{48,}(?=[ \t]*(?:\r?\n|\Z))"
     r"|\r?\n[^\r\n]{0,200}?\d{4}-\d\d-\d\dT[\d:.]{8,20}Z[ \t]*(?:[A-Za-z0-9+/=]*(?=[ \t]*(?:\r?\n|\Z))|(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset|MessageID): [^\r\n]*))*)", 0, "[REDACTED]"),
    (r"((?:authorization|cookie|x-api-key)" + QUOTE + r"?\]?[ \t]*(?::=|===?|=>|[:=]|,(?=[ \t]*" + QUOTE + "))" + SPACE + r"(?:\[[ \t]*)?(?:[bruf]{0,2}" + QUOTE + ")?)"
     r"(?:\s*(?:bearer|basic|digest|token)(?:\s|\\{1,8}[nrt])+)?"
     r"(?:=" + QUOTE + r"[^\"'\r\n]*[\"']?|[^\r\n\"'\\])+(?:\r?\n[ \t]+[A-Za-z0-9._~+/=-]+(?=\s|\Z))?", 1, r"\1[REDACTED]"),
    (r"\bbearer(?:\s|\\{1,8}[nrt])+[A-Za-z0-9._~+/=-]+", 1, "Bearer [REDACTED]"),
    (START + TOKEN +
     r"(?:[A-Za-z0-9_-]" + BREAK + r"){16,}(?:\.[\w-]+)*", 0, "[REDACTED]"),
    (START + "(?:AKIA|ASIA)(?:[A-Z0-9]" + BREAK + r"){12,}(?:[ \t]*,[ \t]*[A-Za-z0-9/+=]+)?", 0, "[REDACTED]"),
    (START + r"eyJ(?:[\w-]" + BREAK + r"){2,1000}\.(?:[\w-]" + BREAK + r")+(?:\.(?:[\w-]" + BREAK + ")*)?", 0, "[REDACTED]"),
    (r"(hooks\.slack\.com/)[\w/-]+", 1, r"\1[REDACTED]"),
    (r"://(?:[^:/@\s\"']{0,200}:[^\s\"]{1,500}|[^/@\s\"']{1,1000})@", 0, "://[REDACTED]@"),
    (r"((?:[?&;]|\\{1,8}u0026)(?:x-(?:amz|goog)-)?(?:sig|signature|code)=)(?:[^&\s\"'\\]|\\{1,8}(?!u0026|[\"'\\]|[nrt](?![\w])))+", 1, r"\1[REDACTED]"),
    (r"(--[a-z-]{0,30}" + NAME + r"[a-z-]{0,20}\s+)(?!-)" + VALUE, 1, r"\1[REDACTED]"),
    (r"(\blogin\s+\S{1,200}\s+password\s+)\S+", 1, r"\1[REDACTED]"),
    (r"(<[\w.:-]{0,60}" + NAME + TAIL + r">)[^<]{1,4000}", 1, r"\1[REDACTED]"),
    (r"((?:(?-i:ENV|ARG)|set[ \t]+-\w{1,4})[ \t]+\w{0,60}" + NAME + r"\w{0,60}[ \t]+)(?!=)[^\r\n]+", 1, r"\1[REDACTED]"),
    # name: DB_PASSWORD, and then its value; setenv("API_KEY", "...")
    (r"(" + NAME + TAIL + QUOTE + r"?,?\s{0,40}(?:\\{1,8}[nr][ \t]*)?" + QUOTE + "?value" + QUOTE + r"?[ \t]*:[ \t]*)" + VALUE, 1, r"\1[REDACTED]"),
    (r"(" + NAME + TAIL + QUOTE + r"[ \t]*,[ \t]*(?=" + QUOTE + "))" + VALUE, 1, r"\1[REDACTED]"),
    (r"(" + NAME + TAIL + IS + ")" + VALUE, 1, r"\1[REDACTED]"),
    (r"(" + NAME + TAIL + r"\([ \t]*(?=" + QUOTE + "))" + VALUE, 1, r"\1[REDACTED]"),
)]


def plain(text: str) -> str:
    """Without the codes for a terminal. Where a token follows, a space takes their place, so that it still begins a word."""
    text = re.sub("(?:" + COLOUR.pattern + ")(?=" + TOKEN + "|eyJ|AKIA|ASIA)", " ", text, flags=re.I)
    return COLOUR.sub("", text)


def redact(text: str) -> str:
    text = plain(text)
    for pattern, replacement in REDACT:
        text = pattern.sub(replacement, text)
    return text


class Run:
    def __init__(self, root: Path):
        self.root = root
        self.checks: list = []
        self.logs = root / ".harness" / "results"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.before: dict = {}  # the project's files before any of its code ran
        self.clean = root  # where the scanner reads them: in CI a copy, because code of the project could hide something from it
        self.output = ""  # of the last command, not redacted: for reading results, never for printing

    def record(self, name: str, errors: list, note: str = "", warnings: list | None = None) -> bool:
        """Errors fail the gate. Warnings are only shown."""
        ok, warnings = not errors, warnings or []
        self.checks.append({"name": name, "ok": ok, "note": note, "errors": errors[:50], "warnings": warnings})
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  (' + note + ')' if note else ''}", flush=True)
        for error in errors[:20]:
            print(f"      - {error}")
        if len(errors) > 20:
            print(f"      ... and {len(errors) - 20} more")
        for warning in warnings:
            print(f"WARN  {warning}")
        return ok

    def log_path(self, label: str) -> Path:
        return self.logs / (re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-") + ".log")

    def fresh_dir(self, label: str) -> Path:
        """An empty folder for reports, so an old one is never judged."""
        out = self.log_path(label).with_suffix("")
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        return out

    def begin(self) -> None:
        """Before any code of the project runs."""
        self.before = fingerprint(self.root)
        if sandbox.wanted():
            # Outside the project: a test tool would run the tests in the copy as well.
            self.clean = Path(tempfile.mkdtemp(prefix="harness-clean-", dir=os.environ["RUNNER_TEMP"])).resolve()
            for path in self.before:
                (self.clean / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.root / path, self.clean / path)

    def remember(self, place: Path, text: str) -> None:
        """A note in a folder of the project, so that the next ./verify is quicker. Not in CI: code of the project ran there before,
        and a link in its place would make the gate write to wherever that points."""
        if not sandbox.wanted():
            place.write_text(text, encoding="utf-8")

    def command(self, label: str, argv: list, cwd: Path, env: dict | None = None, out: Path | None = None, ours: bool = False) -> list:
        """Run a command, keep a redacted log, return errors.

        In CI it is shut off from the gate (sandbox.py), unless it is 'ours': a tool of the gate that runs nothing of the project.
        'out' is the folder where it may leave reports for the gate."""
        log, env, given = self.log_path(label), {**os.environ, **(env or {})}, {"stdin": subprocess.DEVNULL}
        try:
            start = argv
            if sandbox.wanted() and not ours:
                start, order = sandbox.wrap(argv, cwd, env, self.root, cwd, out, HARNESS)
                given = {"input": order}
            done = subprocess.run(start, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True, errors="replace", **given)
        except OSError as exc:
            self.output = ""
            return [f"could not run {argv[0]}: {exc.strerror}"]
        self.output = done.stdout
        text = redact(done.stdout)
        log.write_text(text, encoding="utf-8")
        if done.returncode == 0:
            return []
        tail = [line for line in text.splitlines() if line.strip()][-15:]
        return [f"'{' '.join(map(str, argv[:6]))}' exited {done.returncode}", *tail,
                f"full log: {log.relative_to(self.root)}"]


def scanner(name: str) -> tuple:
    """(path, errors, note). A scanner may be missing on a laptop, never in CI."""
    tool = shutil.which(name)
    if tool:
        return tool, [], ""
    if os.environ.get("CI"):
        return None, [f"{name} is not installed in CI"], ""
    return None, [], f"{name} not installed here; CI runs it"


def check_dependencies(run: Run, label: str, scan: list, must_find: bool, home: Path | None = None) -> None:
    """Fail on HIGH or CRITICAL vulnerabilities that have a fix. Show the others as warnings.

    'scan' ends with the folder. 'home' is a home folder with what Maven downloaded, when it is not the real one."""
    tool, errors, note = scanner("trivy")
    name = f"{label}: vulnerable dependencies"
    if not tool:
        run.record(name, errors, note)
        return
    place = Path(scan[-1])
    if run.logs not in place.parents:
        place = run.clean / place.relative_to(run.root)
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "trivy"
    out = run.logs / (re.sub(r"\W+", "-", label).strip("-") + "-trivy.json")
    out.unlink(missing_ok=True)
    # Name every settings file ourselves. Otherwise trivy also reads trivy.yaml and .trivyignore from the project,
    # which any pull request could add.
    ignore = run.clean / ".trivyignore.yaml"
    errors = run.command(f"{label} trivy", [
        tool, scan[0], "--config", str(HARNESS / "trivy.yaml"),
        "--ignorefile", str(ignore) if ignore.is_file() else "", "--scanners", "vuln", "--list-all-pkgs",
        "--format", "json", "--output", str(out), *scan[1:-1], str(place)], run.root,
        {"HOME": str(home), "TRIVY_CACHE_DIR": os.environ.get("TRIVY_CACHE_DIR") or str(cache)} if home else None, ours=True)
    if errors or not out.exists():
        run.record(name, errors or ["the scanner wrote no report"])
        return
    errors, warnings, packages = judge_vulnerabilities(json.loads(out.read_text(encoding="utf-8")), must_find)
    run.record(name, errors, f"{packages} packages" + (f", {len(warnings)} to know about" if warnings else ""), warnings)


def judge_vulnerabilities(report: dict, must_find: bool) -> tuple:
    """(errors, warnings, number of packages) in a report of trivy"""
    results = report.get("Results") or []
    packages = sum(len(r.get("Packages") or []) for r in results)
    found = {(v["PkgName"], v["InstalledVersion"], v["VulnerabilityID"], v["Severity"], v.get("FixedVersion") or "")
             for r in results for v in r.get("Vulnerabilities") or []}
    errors, warnings = [], []
    for package, have, cve, how, fix in sorted(found):
        (errors if how in ("HIGH", "CRITICAL") and fix else warnings).append(
            f"{package} {have}: {cve} ({how}), {'fixed in ' + fix if fix else 'no fix yet'}")
    if must_find and not packages:
        errors.append("the scanner saw no packages, so nothing was checked")
    return errors, warnings, packages


def run_script(script: Path, args: list, cwd: Path, env: dict, limit: int) -> tuple:
    """Run a test script of the project with Bash. (ok, what it said). Whatever it leaves running is stopped."""
    with tempfile.TemporaryFile() as log:  # not a pipe: a server left running would keep it open
        started = subprocess.Popen(["bash", "-eu", "-o", "pipefail", str(script), *map(str, args)], cwd=cwd, env=env,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            ok, late = started.wait(timeout=limit) == 0, ""
        except subprocess.TimeoutExpired:
            ok, late = False, f"\nit did not end within {limit // 60} minutes"
        try:
            os.killpg(started.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # nothing is left; macOS says it the second way
            pass
        started.wait()
        log.seek(0)
        return ok, log.read().decode(errors="replace") + late


def blank(text: str, token: re.Pattern) -> str:
    """Replace comments and strings with spaces, so that every position and line number stays the same."""
    return token.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def closing(text: str, start: int) -> int:
    """The position just after the bracket that closes the one at 'start'. Give it blanked text."""
    depth = 0
    for index in range(start, len(text)):
        depth += (text[index] in "([{") - (text[index] in ")]}")
        if not depth:
            return index + 1
    return len(text)


def line_at(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def fingerprint(root: Path) -> dict:
    return {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in repo_files(root)}


def rewritten(root: Path, before: dict) -> list:
    """Tests that update their own expected results always pass."""
    after = fingerprint(root)
    return [f"{path}: building or testing changed this file; tests may not update what they expect"
            for path in sorted(before) if after.get(path) != before[path]]


def never_ran(path: str, line: int, name: str) -> str:
    return f"{path}:{line}: {name} never ran; a setting, a condition or its place hides it from the test tool"


def read_junit(paths: list) -> dict:
    totals = {"run": 0, "failed": 0, "skipped": 0}
    for path in paths:
        node = ET.parse(path).getroot()
        for suite in ([node] if node.tag == "testsuite" else node.iter("testsuite")):
            tests, skipped = int(suite.get("tests", 0)), int(suite.get("skipped", 0))
            totals["run"] += tests - skipped
            totals["skipped"] += skipped
            totals["failed"] += int(suite.get("failures", 0)) + int(suite.get("errors", 0))
        # Surefire can run a failed test again and report it as passed.
        totals["failed"] += sum(1 for case in node.iter("testcase") if case.find("flakyFailure") is not None or case.find("flakyError") is not None)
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
