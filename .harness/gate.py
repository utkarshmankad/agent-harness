#!/usr/bin/env python3
"""The harness gate. Standard library only, Python 3.9+.

  gate.py verify  [--root DIR] [--only FOLDER | --guards]
                                everything, one module, or only the checks every project shares;
                                writes .harness/results/verify.json
  gate.py modules [--root DIR]  the stack jobs CI should run, as JSON
  gate.py combine               the final verdict over all CI jobs (reads RESULTS)
  gate.py pr      [--root DIR]  pull-request rules (CI only, reads PR_* and *_SHA variables)
  gate.py plan    [--root DIR]  checks plan.md on its own
  gate.py dependabot            prints a .github/dependabot.yml that covers every module in harness.yaml

Design rule: anything the gate does not understand is a failure, never a skip.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import images  # noqa: E402
from common import HARNESS, NOT_PRODUCT, Run, git, owner_of, repo_files, scanner  # noqa: E402

TIERS = ("light", "standard")

# Code we recognise but cannot test yet. A profile claims its own extensions; the rest fail the gate.
OTHER_CODE = (".vue", ".svelte", ".go", ".kt", ".kts", ".scala", ".groovy", ".rb", ".php", ".cs", ".c", ".cc", ".cpp",
              ".h", ".hpp", ".swift", ".dart", ".ex", ".exs", ".lua", ".r", ".pl", ".ipynb", ".js", ".ts", ".rs", ".py",
              ".java")


def load_profiles() -> dict:
    """One file per stack in .harness/profiles. Its name is what harness.yaml uses."""
    found = {}
    for path in sorted((HARNESS / "profiles").glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"profile_{path.stem}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        found[path.stem] = module
    return found


PROFILES = load_profiles()
SOURCE_EXT = {**dict.fromkeys(OTHER_CODE), **{ext: name for name, p in PROFILES.items() for ext in p.EXTENSIONS}}
# Files that define the gate. Only a harness/* branch may change them.
PROTECTED = (".harness/", ".github/", "verify", "harness.yaml",
             "AGENTS.md", "docs/constitution.md", "docs/acceptance/", ".gitleaks.toml", ".trivyignore.yaml")


class ConfigError(Exception):
    pass


# Settings and instructions that agents load by themselves, in any folder.
AGENT_FILES = re.compile(r"(^|/)(\.(claude|codex|agents)(/|$)|(claude|claude\.local|agents|agents\.override)\.md$|\.mcp\.json$|\.gitattributes$)")


def is_protected(path: str) -> bool:
    path = unicodedata.normalize("NFKC", path).casefold()  # macOS opens CLAUDE.md and claude.md as the same file
    # "path + /" also catches a symlink that takes the place of a protected folder.
    return bool(AGENT_FILES.search(path)) or any(
        path == p.casefold() or (p.endswith("/") and (path + "/").startswith(p)) for p in PROTECTED)


# --------------------------------------------------------------------------- config

def parse_config(text: str) -> dict:
    """Parse the small YAML subset used by harness.yaml; reject everything else."""
    cfg: dict = {"modules": {}, "images": {}}
    seen: set = set()
    section = ""
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"(^|\s)#.*$", "", raw).rstrip()
        if not line:
            continue
        match = re.fullmatch(r"(\s*)([A-Za-z0-9_./-]+):(?:\s+(\S.*))?", line)
        if not match:
            raise ConfigError(f"harness.yaml line {number}: cannot read {raw!r}")
        indent, key, value = match.group(1), match.group(2), (match.group(3) or "").strip("\"'")
        if indent:
            if not section or not value:
                raise ConfigError(f"harness.yaml line {number}: only 'folder: profile' and 'image: folder' lines may be indented")
            folder = os.path.normpath(key if section == "modules" else value)
            if folder.startswith("..") or os.path.isabs(folder):
                raise ConfigError(f"harness.yaml line {number}: folder must be inside the repository")
            if folder in cfg["modules"] if section == "modules" else folder in cfg["images"].values() or key in cfg["images"]:
                raise ConfigError(f"harness.yaml line {number}: {folder if section == 'modules' else key!r} is listed twice")
            if section == "images":
                if not re.fullmatch(images.NAME, key):
                    raise ConfigError(f"harness.yaml line {number}: an image name has only small letters, digits and single . _ - between them")
                cfg["images"][key] = folder
                continue
            if value not in PROFILES:
                raise ConfigError(f"harness.yaml line {number}: no profile {value!r} (have: {', '.join(PROFILES)})")
            cfg["modules"][folder] = value
            continue
        if key in seen:
            raise ConfigError(f"harness.yaml line {number}: {key!r} is set twice")
        seen.add(key)
        section = key if key in ("modules", "images") else ""
        if section:
            if value:
                raise ConfigError(f"harness.yaml line {number}: put {key} on indented lines below")
        elif key in ("project", "tier", "coverage", "auto_merge", "isolation", "acceptance", "reviewer"):
            cfg[key] = value
        else:
            raise ConfigError(f"harness.yaml line {number}: unknown setting {key!r}")
    if not cfg.get("project"):
        raise ConfigError("harness.yaml: 'project' is required")
    if cfg.get("tier") not in TIERS:
        raise ConfigError(f"harness.yaml: 'tier' must be one of {', '.join(TIERS)}")
    if cfg.setdefault("auto_merge", "off") not in ("on", "off"):
        raise ConfigError("harness.yaml: 'auto_merge' must be on or off")
    cfg["auto_merge"] = cfg["auto_merge"] == "on"
    if cfg.setdefault("isolation", "container") not in ("container", "none"):
        raise ConfigError("harness.yaml: 'isolation' must be container or none")
    if cfg.setdefault("acceptance", "on") not in ("on", "tests", "off"):
        raise ConfigError("harness.yaml: 'acceptance' must be on, tests or off")
    if not re.fullmatch(r"haiku|sonnet|opus|\.harness(/\w[\w.-]*)+", cfg.setdefault("reviewer", "sonnet")):
        raise ConfigError("harness.yaml: 'reviewer' must be haiku, sonnet, opus or a script in .harness/")
    if not re.fullmatch(r"\d{1,3}", cfg.get("coverage", "")) or not 50 <= int(cfg["coverage"]) <= 100:
        raise ConfigError("harness.yaml: 'coverage' must be a whole number from 50 to 100")
    cfg["coverage"] = int(cfg["coverage"])
    return cfg


def load_config(root: Path) -> dict:
    path = root / "harness.yaml"
    if not path.is_file():
        raise ConfigError("harness.yaml is missing")
    return parse_config(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- guards

FORBIDDEN = re.compile(r"(^|/)\.env(\.[^/]+)?$|\.(pem|key|p12|jks|log)$|(^|/)(target|node_modules|\.venv|\.idea|"
                       r"__pycache__)/|(^|/)\.DS_Store$")
EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b")
PHONE = re.compile(r"(?<![\w.+])(?:\+\d{1,3}[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w.])")
CARD = re.compile(r"(?<![\w-])(?:\d[ -]?){12,18}\d(?![\w-])")


# Files that make a scanner look away. The allowed way is a protected file that needs a harness/* branch.
SCANNER_SETTINGS = {
    ".trivyignore": ".trivyignore.yaml", "trivy.yaml": ".trivyignore.yaml", "trivy.yml": ".trivyignore.yaml",
    ".gitleaksignore": ".gitleaks.toml",
}


def check_forbidden(files: list) -> list:
    errors = [f"{p}: must not be committed" for p in files if FORBIDDEN.search(p) and not p.endswith(".env.example")]
    return errors + [f"{p}: hides findings from a scanner; use {SCANNER_SETTINGS[name]} on a harness/* branch"
                     for p in files for name in [p.rsplit("/", 1)[-1]]
                     if name in SCANNER_SETTINGS and not p.startswith(".harness/")]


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
        if ext not in SOURCE_EXT or path.startswith(NOT_PRODUCT):
            continue
        if not path.endswith(ext):
            errors.append(f"{path}: write the extension in lower case, otherwise the tools pass over it")
            continue
        need = SOURCE_EXT[ext]
        owner = owner_of(path, modules)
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


def check_actionlint(run: Run) -> tuple:
    tool, errors, note = scanner("actionlint")
    if not tool or not list((run.root / ".github" / "workflows").glob("*.y*ml")):
        return errors, note
    paths = sorted((run.root / ".github" / "workflows").glob("*.y*ml"))
    return run.command("actionlint", [tool, "-no-color", *map(str, paths)], run.root, ours=True), ""


def check_secrets(run: Run) -> tuple:
    tool, errors, note = scanner("gitleaks")
    if not tool:
        return errors, note
    if subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=run.root, capture_output=True).returncode:
        return [], "no commits to scan yet"
    # The scanner reads what 'git log' prints. Left to itself, Git leaves out what .gitattributes marks with '-diff',
    # files that look binary, and what was written while merging.
    empty = subprocess.run(["git", "hash-object", "-t", "tree", "--stdin"], cwd=run.root, input=b"", capture_output=True, text=False).stdout.decode().strip()
    if subprocess.run(["git", f"--attr-source={empty}", "rev-parse", "HEAD"], cwd=run.root, capture_output=True).returncode:
        return ["this Git cannot ignore .gitattributes, which can hide a secret; install Git 2.41 or newer"], ""
    return run.command("secrets", [tool, "git", "--redact", "--no-banner", "--ignore-gitleaks-allow",
                                   "--log-opts=--all --full-history --text -m", "."], run.root,
                       {"GIT_ATTR_SOURCE": empty}, ours=True), "whole history"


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
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)|~~.*?~~|^\[[^\]\n]*\]:[^\n]*", re.S | re.M)  # hidden or crossed out on GitHub
# The last line of ./verify when everything passed, at the start of a line. "VERIFIED (only web)" is not the whole project.
VERIFIED = re.compile(r"^[\s>-]*(?:\./verify:\s*)?VERIFIED: ([1-9]\d*)/\1 checks passed\b", re.M)
FAILED = re.compile(r"\bNOT[\W_]+VERIFIED\b|^[\s>-]*FAIL\b", re.M | re.I)
UNCHANGED = re.compile(r"^[\s>*_\d.)-]*Behaviou?r unchanged because:[^\w\n]*\w[^\n]{9,}", re.M | re.I)
HEADING = re.compile(r"\s{0,3}(#{1,6})\s+[^\w\s]*\s*(?:\d+[.)]?\s+)?(\w*)")


def evidence_in(body: str) -> str:
    """Everything under a 'Verification' heading. A line such as '# comment' inside a code block is no heading."""
    found, inside, fence = [], 0, ""
    for line in body.splitlines():
        mark, heading = re.match(r"\s*(```|~~~)", line), HEADING.match(line)
        if mark and fence in ("", mark.group(1)):
            fence = "" if fence else mark.group(1)
        elif heading and not fence:
            level = len(heading.group(1))
            if heading.group(2).lower() == "verification":
                inside = inside or level
            elif level <= inside:
                inside = 0
        elif inside:
            found.append(re.sub(r"[*`]", "", line))
    return "\n".join(found)


def is_source(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in SOURCE_EXT and not path.startswith(NOT_PRODUCT)


def is_test(path: str) -> bool:
    profile = PROFILES.get(SOURCE_EXT.get(os.path.splitext(path)[1].lower()) or "")
    return bool(profile and profile.is_test(path))


def may_update(path: str) -> bool:
    """What Dependabot changes: dependency files, lock files and workflows."""
    if is_protected(path):
        return bool(re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path))
    return any(re.fullmatch(p.MANIFESTS, path.rsplit("/", 1)[-1]) for p in (*PROFILES.values(), images))


def judge_pr(title: str, body: str, ref: str, number: str, changed: list,
             old_plan: str, new_plan: str, bot: bool = False, inline_tests: bool = False,
             deleted: list | None = None) -> list:
    errors = []
    branch = BRANCH.match(ref)
    harness_pr = bool(branch and branch.group("kind") == "harness")
    guarded = [p for p in changed if is_protected(p)]
    if bot:  # Dependabot writes its own titles and bodies, but may touch only what it updates
        return [f"{p}: Dependabot may not change this" for p in changed if not may_update(p)]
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
    body = COMMENT.sub("", body or "")
    evidence = evidence_in(body)
    if FAILED.search(evidence) or any(have != all_ for have, all_ in re.findall(r"\b(\d+)/(\d+) checks passed", evidence)):
        errors.append("'## Verification' shows a failed ./verify; fix the cause and paste only the new result there")
    elif not VERIFIED.search(evidence):
        errors.append("the PR body needs a '## Verification' section with the last line of a passing ./verify, "
                      "such as 'VERIFIED: 9/9 checks passed at 1a2b3c4'")
    product = [p for p in code if not is_test(p)]
    if product and not inline_tests and not any(is_test(p) for p in code if p not in (deleted or ())):
        if branch.group("num") or branch.group("kind") == "fix":
            errors.append("product code changed but no test changed")
        elif not harness_pr and not UNCHANGED.search(body):
            errors.append("product code changed but no test changed; change a test, or add a line "
                          "'Behaviour unchanged because: ...' with the reason to the PR body")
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

def dependabot_needs(modules: dict, built: dict) -> list:
    wanted = [(PROFILES[profile].ECOSYSTEM, folder) for folder, profile in modules.items()] + [(images.ECOSYSTEM, folder) for folder in built.values()]
    return [("github-actions", "/"), *((ecosystem, "/" if folder == "." else "/" + folder) for ecosystem, folder in wanted)]


def dependabot_text(modules: dict, built: dict) -> str:
    """The .github/dependabot.yml that covers these modules and images."""
    return "version: 2\nupdates:\n" + "".join(
        f"  - package-ecosystem: {ecosystem}\n    directory: {folder}\n    schedule:\n      interval: weekly\n"
        f"    commit-message:\n      prefix: {'ci' if ecosystem == 'github-actions' else 'chore'}\n" for ecosystem, folder in dependabot_needs(modules, built))


DEPENDABOT_KEYS = re.compile(r"(package-ecosystem|directory|schedule|commit-message|groups|labels|assignees|reviewers|milestone|ignore|cooldown|"
                             r"versioning-strategy|open-pull-requests-limit):(?: +[\"']?([^\s\"']+)[\"']?)?")


def check_dependabot(root: Path, modules: dict, built: dict) -> list:
    """Every module and image gets its updates. Only this simple layout is read; an entry written in another way does not count."""
    path = root / ".github" / "dependabot.yml"
    rows = [r for r in (re.sub(r"(^|\s)#.*", "", r).rstrip() for r in (path.read_text(encoding="utf-8") if path.is_file() else "").splitlines()) if r]
    found, top = set(), [r for r in rows if not r.startswith(" ")]
    text = "\n".join(rows) if top == ["version: 2", "updates:"] else ""
    for entry in re.split(r"^  - (?=package-ecosystem:)", text, flags=re.M)[1:]:
        keys = [DEPENDABOT_KEYS.fullmatch(r.strip()) for r in ("    " + entry).splitlines() if not r.startswith("     ")]
        values = {} if None in keys else {k.group(1): k.group(2) for k in keys}
        everything = re.search(r"dependency-name:\s*[\"']?\*[\"']?\s*$", entry, re.M)
        if {"directory", "schedule"} <= set(values) and re.fullmatch(r"[1-9]\d*", values.get("open-pull-requests-limit", "1") or "") and not everything:
            found.add((values["package-ecosystem"], "/" + (values["directory"] or "").strip("/")))
    missing = [f"no update of {ecosystem} in {folder}" for ecosystem, folder in dependabot_needs(modules, built) if (ecosystem, folder) not in found]
    return missing and [*missing, "write .github/dependabot.yml with: python3 .harness/gate.py dependabot > .github/dependabot.yml"]


def modules_with_code(cfg: dict, files: list) -> list:
    code = [p for p in files if is_source(p)]
    return [m for m in cfg["modules"] if any(owner_of(p, cfg["modules"]) == m for p in code)]


def guards(run: Run, cfg: dict, files: list) -> None:
    """The checks every project shares, whatever its stack."""
    root = run.root
    run.record("every source file has a test profile", check_ownership(files, cfg["modules"]))
    run.record("forbidden files", check_forbidden(files))
    run.record("personal data", check_pii(root, files))
    run.record("secrets", *check_secrets(run))
    errors, note = check_actionlint(run)
    run.record("workflows", check_workflows(root) + errors, note)
    run.record("dependency updates", check_dependabot(root, cfg["modules"], cfg["images"]), "Dependabot")
    run.record("Docker images", images.listed(root, cfg["images"], files, tuple(SOURCE_EXT)), f"{len(cfg['images']) or 'none'} listed")
    run.record("accepted vulnerabilities", check_exceptions(root, date.today()))
    run.record("plan.md", *check_plan(root))
    run.record("constitution and design", check_constitution(root, any(is_source(p) for p in files)))


def cmd_verify(root: Path, only: str | None, only_guards: bool) -> int:
    run = Run(root)
    scope = "guards only" if only_guards else f"only {only}" if only else ""
    try:
        cfg = load_config(root)
        image = only[len("image:"):] if only and only.startswith("image:") else None
        if image is not None and image not in cfg["images"]:
            raise ConfigError(f"harness.yaml has no image {image!r}")
        if only and image is None and only not in cfg["modules"]:
            raise ConfigError(f"harness.yaml has no module {only!r}")
    except ConfigError as exc:
        run.record("harness.yaml", [str(exc)])
        return finish(run, {}, scope)
    run.record("harness.yaml", [], f"{cfg['project']}, {cfg['tier']}")
    nested = [row.split("\t")[1] for row in git(root, "ls-files", "-s", "-z").split("\0") if row.startswith("160000 ")]
    if nested:  # nothing in it would be checked, and Git obeys the settings inside, which could start a program here
        run.record("no repository inside the repository", [f"{path}: submodules are not supported; use a package instead" for path in nested])
        return finish(run, cfg, scope)
    files = repo_files(root)
    if not only:
        guards(run, cfg, files)
    ready = modules_with_code(cfg, files)
    if not only_guards and image is None:
        run.begin()
        for name in [only] if only else cfg["modules"]:
            if name in ready:
                PROFILES[cfg["modules"][name]].check(run, name, root / name, cfg)
            elif only:
                run.record(name, ["this module has no code, so nothing was checked"])
            else:
                print(f"NOTE  module '{name}' has no code yet, so there is nothing to test")
        if not ready:
            print("NOTE  no code yet: only the guards ran")
    if not only_guards:
        for name in [image] if image else [] if only else cfg["images"]:
            if images.begun(cfg["images"][name], files):
                images.check(run, name, root / cfg["images"][name])
            elif image:
                run.record(only, ["this image has no Dockerfile, so nothing was checked"])
            else:
                print(f"NOTE  image '{name}' has no Dockerfile yet, so there is nothing to check")
    return finish(run, cfg, scope)


def ci_jobs(cfg: dict, files: list) -> list:
    """One CI job for each module with code and each image. Without any, one job that says so: a skipped job proves nothing."""
    return [{"name": f"{cfg['modules'][m]} ({m})", "folder": m, "profile": cfg["modules"][m]}
            for m in modules_with_code(cfg, files)] + [{"name": f"image ({i})", "folder": f"image:{i}", "profile": "image"} for i, folder in cfg["images"].items() if images.begun(folder, files)] or [{"name": "No code yet", "folder": "", "profile": "none"}]


def cmd_modules(root: Path) -> int:
    print(json.dumps(ci_jobs(load_config(root), repo_files(root))))
    return 0


def judge_jobs(results: dict) -> list:
    """Every CI job must have succeeded. None may be skipped."""
    jobs = ("plan", "guards", "stack")
    errors = [f"{job}: {(results.get(job) or {}).get('result', 'missing')}" for job in jobs
              if (results.get(job) or {}).get("result") != "success"]
    return errors + [f"unexpected job {job}" for job in results if job not in jobs]


def finish(run: Run, cfg: dict, scope: str = "") -> int:
    ok = all(c["ok"] for c in run.checks)
    try:
        commit = git(run.root, "rev-parse", "HEAD").strip()
    except subprocess.CalledProcessError:
        commit = None
    result = {"ok": ok, "commit": commit, "uncommitted_changes": bool(git(run.root, "status", "--porcelain", "--ignore-submodules=all").strip()),
              "tier": cfg.get("tier"), "scope": scope or "everything", "gate_version": (HARNESS / "VERSION").read_text().strip(),
              "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"), "checks": run.checks}
    (run.logs / "verify.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    failed = sum(not c["ok"] for c in run.checks)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as page:
            page.write("| | Check | |\n|---|---|---|\n" + "".join(
                f"| {'✅' if c['ok'] else '❌'} | {c['name']} | {c['note'].replace('|', '/')} |\n" for c in run.checks))
            warnings = [f"- {c['name']}: {w}\n" for c in run.checks for w in c["warnings"]]
            if warnings:
                page.write("\n**Warnings: these do not fail the gate**\n\n" + "".join(warnings) + "\n")
    print(f"\n{'VERIFIED' if ok else 'NOT VERIFIED'}{' (' + scope + ')' if scope else ''}: {len(run.checks) - failed}/{len(run.checks)} checks passed"
          f" at {commit[:7] if commit else 'no commit yet'}"
          f"{' plus uncommitted changes' if result['uncommitted_changes'] else ''}")
    return 0 if ok else 1


def show(root: Path, revision: str, path: str) -> str:
    done = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=root, capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else ""


def has_inline_tests(root: Path, base: str, head: str, changed: list) -> bool:
    """Some languages keep tests inside the source file. Look at the changed lines for them."""
    for path in changed:
        profile = PROFILES.get(SOURCE_EXT.get(os.path.splitext(path)[1].lower()) or "")
        pattern = getattr(profile, "INLINE_TEST", None)
        if pattern and re.search(pattern, git(root, "diff", "-U0", base, head, "--", path), re.M):
            return True
    return False


def other_workflow_edits(root: Path, base: str, head: str, changed: list) -> list:
    """Dependabot moves an action to a new version. Any other change to a workflow is not its own."""
    def without_versions(revision: str, path: str) -> bytes | None:
        # Bytes, because YAML ends a line at more characters than git does.
        done = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=root, capture_output=True)
        return re.sub(rb"(?m)^( *(?:- )?uses: *[\w./-]+)@[0-9a-f]{40}(?: +#[ \w./-]*)?$", rb"\1", done.stdout) if done.returncode == 0 else None
    return [f"{path}: Dependabot may only change the version of an action here" for path in changed if path.startswith(".github/workflows/")
            and (without_versions(base, path) is None or without_versions(base, path) != without_versions(head, path))]


SKIPS = re.compile(r"\[(skip ci|ci skip|no ci|skip actions|actions skip)\]|^\W*skip-checks:\s*true", re.I | re.M)


def skips_runs(title: str, messages: str) -> list:
    """After a squash, the title and often every commit message are the message on main. GitHub obeys these words, so main would not be judged."""
    found = SKIPS.search(f"{title}\n{messages}")
    return [f"the title or a commit message holds {found.group().strip()!r}, which makes GitHub skip the gate"] if found else []


def images_dropped(root: Path, base: str, head: str) -> list:
    """Without its files an image counts as planned. Only the owner may bring one back to that, by changing harness.yaml."""
    try:
        wanted = parse_config(show(root, head, "harness.yaml"))["images"]
    except ConfigError:
        return []  # the other checks say so
    # Only plain files count: a link that leads nowhere would be there for Git, and missing for the check.
    had, has = ([row.split("\t", 1)[1] for row in git(root, "ls-tree", "-r", "-z", commit).split("\0") if row.startswith("100")] for commit in (base, head))
    return [f"the image '{name}' would no longer be checked; remove its line from harness.yaml on a harness/* branch"
            for name, folder in wanted.items() if images.begun(folder, had) and not images.begun(folder, has)]


def cmd_pr(root: Path) -> int:
    env = os.environ
    base = git(root, "merge-base", env["BASE_SHA"], env["HEAD_SHA"]).strip()
    names = ("diff", "--name-only", "--no-renames", "-z")
    changed = git(root, *names, base, env["HEAD_SHA"]).split("\0")
    bot = env.get("PR_AUTHOR") == "dependabot[bot]"
    errors = judge_pr(env.get("PR_TITLE", ""), env.get("PR_BODY", ""), env.get("HEAD_REF", ""), env.get("PR_NUMBER", ""),
                      [p for p in changed if p], show(root, base, "plan.md"), show(root, env["HEAD_SHA"], "plan.md"),
                      bot, has_inline_tests(root, base, env["HEAD_SHA"], [p for p in changed if p]),
                      git(root, *names, "--diff-filter=D", base, env["HEAD_SHA"]).split("\0"))
    if bot:
        errors += other_workflow_edits(root, base, env["HEAD_SHA"], changed)
    errors += skips_runs(env.get("PR_TITLE", ""), git(root, "log", "--format=%B", f"{base}..{env['HEAD_SHA']}"))
    errors += images_dropped(root, base, env["HEAD_SHA"])
    print("PASS  pull request rules" if not errors else "FAIL  pull request rules")
    for error in errors:
        print(f"      - {error}")
    return 1 if errors else 0


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("verify", "modules", "combine", "pr", "plan", "dependabot"):
        command = commands.add_parser(name)
        command.add_argument("--root", type=Path, default=Path("."))
        if name == "verify":
            choice = command.add_mutually_exclusive_group()
            choice.add_argument("--only", metavar="FOLDER")
            choice.add_argument("--guards", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "verify":
        return cmd_verify(root, args.only, args.guards)
    if args.command == "modules":
        return cmd_modules(root)
    if args.command == "dependabot":
        cfg = load_config(root)
        print(dependabot_text(cfg["modules"], cfg["images"]), end="")
        return 0
    if args.command == "pr":
        return cmd_pr(root)
    if args.command == "combine":
        errors, note = judge_jobs(json.loads(os.environ["RESULTS"])), "all CI jobs"
    else:
        errors, note = check_plan(root)
    print(f"{'FAIL' if errors else 'PASS'}  {note}", *(f"      - {e}" for e in errors), sep="\n")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
