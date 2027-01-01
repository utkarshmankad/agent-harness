#!/usr/bin/env python3
"""Create a project from the harness. Used by the /new-project skill. Python 3.9+, needs git and gh.

  new_project.py stacks                           the stacks the gate can test
  new_project.py scaffold NAME [--into DIR]       new folder, first commit on main, branch harness/setup
  new_project.py check FOLDER                     is the setup ready for the owner to review?
  new_project.py describe FOLDER                  print the pull request description
  new_project.py publish FOLDER --private|--public   GitHub repo, protection, setup pull request
                                                  (run again after a change to update the pull request)
"""
from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

HARNESS_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(HARNESS_REPO / ".harness"))
import agent_plugins  # noqa: E402
import gate  # noqa: E402
import protection  # noqa: E402

# Belongs to the template itself, not to projects made from it.
LEFT_OUT = (".harness/skills/", ".harness/tests/test_new_project.py", ".harness/tests/test_autopilot.py",
            ".harness/tests/test_security_baseline.py", ".harness/tests/test_isolation.py", ".harness/tests/test_journal.py", ".harness/tests/test_acceptance.py", ".harness/tests/test_protection.py", ".harness/ruleset-tags.json", "docs/harness/", ".github/workflows/harness-e2e.yml",
            "README.md", "CHANGELOG.md", "smoke-test.sh")
README = """# {name}

NEEDS CLARIFICATION: what this is and who it is for.

`docs/constitution.md` says what must never break, `plan.md` says what comes next, and `./verify` decides what is done.
"""


class Stop(Exception):
    pass


def run(argv: list, cwd: Path, check: bool = True, **kw) -> subprocess.CompletedProcess:
    done = subprocess.run([str(a) for a in argv], cwd=cwd, capture_output=True, **{"text": True, **kw})
    if check and done.returncode:
        detail = done.stderr if isinstance(done.stderr, str) else done.stderr.decode(errors="replace")
        raise Stop(f"'{' '.join(map(str, argv[:4]))}' failed:\n{detail.strip()}")
    return done


def approved_harness() -> str:
    """The version on GitHub's main, so an unmerged local edit never reaches a new project."""
    run(["git", "fetch", "-q", "origin", "main"], HARNESS_REPO, check=False)
    found = run(["git", "rev-parse", "-q", "--verify", "origin/main"], HARNESS_REPO, check=False)
    return found.stdout.strip() or run(["git", "rev-parse", "HEAD"], HARNESS_REPO).stdout.strip()


def scaffold(name: str, into: Path) -> Path:
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) or len(name) > 60:
        raise Stop(f"{name!r}: use lowercase letters, digits and single hyphens")
    folder = into.expanduser().resolve() / name
    if folder.exists():
        raise Stop(f"{folder} already exists")
    revision = approved_harness()
    archive = run(["git", "archive", "--format=tar", revision], HARNESS_REPO, text=False).stdout
    folder.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar.getmembers():
            if not member.isfile() or any(member.name == p or member.name.startswith(p) for p in LEFT_OUT):
                continue
            target = folder / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(tar.extractfile(member).read())
            target.chmod(0o755 if member.mode & 0o100 else 0o644)
    config = folder / "harness.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("project: my-project", f"project: {name}"), encoding="utf-8")
    (folder / "README.md").write_text(README.format(name=name), encoding="utf-8")
    version = (folder / ".harness" / "VERSION").read_text().strip()
    run(["git", "init", "-q", "-b", "main"], folder)
    run(["git", "add", "-A"], folder)
    run(["git", "commit", "-q", "-m", f"chore: start from agent-harness {version} ({revision[:7]})"], folder)
    run(["git", "switch", "-q", "-c", "harness/setup"], folder)
    return folder


def read(folder: Path, path: str) -> str:
    return (folder / path).read_text(encoding="utf-8") if (folder / path).is_file() else ""


def section(text: str, title: str) -> str:
    """The text under '## title', up to the next heading of that level."""
    found = re.search(rf"^## {re.escape(title)}\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return found.group(1).strip() if found else ""


def describe(folder: Path, repo: str, result: str) -> str:
    """The pull request description: everything the owner needs to decide, taken from the files themselves."""
    constitution, design = read(folder, "docs/constitution.md"), read(folder, "docs/design.md")
    found, _ = gate.parse_plan(read(folder, "plan.md"))

    def link(path: str) -> str:
        return f"[`{path}`](https://github.com/{repo}/blob/harness/setup/{path})" if repo else f"`{path}`"
    try:
        automatic = gate.load_config(folder)["auto_merge"]
    except gate.ConfigError:
        automatic = False
    rows, arrows = [], []
    for name, item in found.items():
        title = gate.MILESTONE.match(item["lines"][0]).group(2)
        prose = [line for line in item["body"].partition("**Done when:**")[0].split("\n\n")[1:]
                 if line.strip() and not line.lstrip().startswith(("-", "```", "|"))]
        summary = re.split(r"(?<=[.!?])\s+(?=[A-Z`])", " ".join(prose[0].split()))[0] if prose else ""
        checks = item["open"] + item["ticked"]
        rows.append(f"| **{name}** | {title} | {summary.replace('|', '/')} | {checks} |")
        arrows += [f"  {other} --> {name}" for other in item["depends"]] or [f"  {name}"]
    total = sum(i["open"] + i["ticked"] for i in found.values())
    parts = [
        f"**Merging this approves the plan below.** {len(found)} milestones, {total} checks. No product code yet.",
        *(["**Pull requests then merge without you** when the gate is green, once the autopilot runs (`auto_merge: on` in "
           + link("harness.yaml") + "). Changes to the gate or to this plan still wait for you."] if automatic else []),
        "## Problem\n" + section(constitution, "Problem"),
        "## Please confirm these guesses\nA wrong one is cheapest to fix now.\n\n"
        + section(constitution, "Assumptions"),
        "## What must never break\n" + section(constitution, "Must always be true"),
        "## Milestones\n| | Delivers | In short | Checks |\n|---|---|---|---|\n" + "\n".join(rows)
        + "\n\n```mermaid\nflowchart LR\n" + "\n".join(arrows) + "\n```\n\nExact checks: " + link("plan.md"),
        "## Design\n" + section(design, "Shape") + "\n\n**Decisions**\n\n" + section(design, "Decisions")
        + "\n\n**Risks**\n\n" + section(design, "Risks") + "\n\nFull design: " + link("docs/design.md"),
    ]
    for title in ("Out of scope", "Limits"):
        if section(constitution, title):
            parts.append(f"<details><summary><b>{title}</b></summary>\n\n{section(constitution, title)}\n\n</details>")
    parts += ["## To change something\nTell the agent session that made this. It updates the files and this description. "
              "It does not see comments made here.",
              f"## Verification\n`./verify`: {result}"]
    return "\n\n".join(parts) + "\n"


def problems(folder: Path) -> list:
    """What still stops the owner from reviewing this setup."""
    errors = []
    for path in ("docs/constitution.md", "docs/design.md", "README.md"):
        text = read(folder, path)
        if not text:
            errors.append(f"{path} is missing")
        elif "NEEDS CLARIFICATION" in text:
            errors.append(f"{path} still says NEEDS CLARIFICATION")
    for path, wanted in (("docs/constitution.md", ("Problem", "Must always be true", "Assumptions")),
                         ("docs/design.md", ("Shape", "Parts", "Decisions", "Risks"))):
        errors += [f"{path} needs a '## {title}' section with content" for title in wanted
                   if not section(read(folder, path), title)]
    found, plan_errors = gate.parse_plan((folder / "plan.md").read_text(encoding="utf-8"))
    errors += plan_errors
    if len(found) < 2:
        errors.append("plan.md needs at least 2 milestones")
    if any(m["status"] != "PENDING" or m["ticked"] for m in found.values()):
        errors.append("every milestone must be PENDING with no box ticked")
    try:
        if not gate.load_config(folder)["modules"]:
            errors.append("harness.yaml lists no modules")
    except gate.ConfigError as exc:
        errors.append(str(exc))
    code = [p for p in gate.repo_files(folder) if gate.is_source(p)]
    if code:
        errors.append("setup must not contain product code: " + ", ".join(code[:5]))
    return errors


def check(folder: Path) -> str:
    """Return the last line of ./verify, or stop."""
    if run(["git", "branch", "--show-current"], folder).stdout.strip() != "harness/setup":
        raise Stop("the folder must be on the branch harness/setup")
    try:  # one entry for each module, so Dependabot updates all of them
        (folder / ".github" / "dependabot.yml").write_text(gate.dependabot_text(*(gate.load_config(folder)[k] for k in ("modules", "images"))), encoding="utf-8")
    except gate.ConfigError:
        pass  # problems() reports it
    changed = run(["git", "diff", "--name-only", "main"], folder).stdout.split()
    gate_edits = [p for p in changed if gate.is_protected(p) and p not in ("harness.yaml", "docs/constitution.md", ".github/dependabot.yml")]
    errors = problems(folder) + [f"{p}: setup may not change the gate" for p in gate_edits]
    if errors:
        raise Stop("not ready for review:\n" + "\n".join(f"  - {e}" for e in errors))
    done = run(["./verify"], folder, check=False)
    if done.returncode:
        raise Stop("./verify failed:\n" + done.stdout)
    return done.stdout.strip().splitlines()[-1]


def publish(folder: Path, visibility: str) -> None:
    name = gate.load_config(folder)["project"]
    check(folder)
    if not run(["git", "remote", "get-url", "origin"], folder, check=False).returncode:
        seen = run(["gh", "pr", "view", "harness/setup", "--json", "state", "--jq", ".state"], folder, check=False)
        if seen.stdout.strip() in ("MERGED", "CLOSED"):
            raise Stop(f"the setup pull request is already {seen.stdout.strip().lower()}; change the plan in a docs/ PR")
    run(["git", "add", "-A"], folder)
    if run(["git", "status", "--porcelain"], folder).stdout.strip():
        run(["git", "commit", "-q", "-m", f"harness: set up {name}"], folder)
    result = check(folder)  # again, so the evidence names the commit being reviewed
    if run(["git", "remote", "get-url", "origin"], folder, check=False).returncode:
        run(["gh", "repo", "create", name, f"--{visibility}", "--source", ".", "--remote", "origin"], folder)
    run(["git", "push", "-q", "-u", "origin", "main"], folder)  # before protection, which refuses it
    repo = run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], folder).stdout.strip()
    print(f"REPOSITORY  https://github.com/{repo}  ({visibility})")
    print(f"MAIN        {protect(folder, repo)}")
    run(["git", "push", "-q", "-u", "origin", "harness/setup"], folder)
    body = describe(folder, repo, result)
    seen = run(["gh", "pr", "view", "harness/setup", "--json", "number,url,state"], folder, check=False)
    if seen.returncode == 0:
        pull = json.loads(seen.stdout)
        run(["gh", "api", "-X", "PATCH", f"repos/{repo}/pulls/{pull['number']}", "--input", "-"], folder,
            input=json.dumps({"body": body}))
        print(f"REVIEW      {pull['url']}  (updated)")
        return
    url = run(["gh", "pr", "create", "--base", "main", "--head", "harness/setup",
               "--title", f"harness: set up {name}", "--body", body], folder).stdout.strip().splitlines()[-1]
    print(f"REVIEW      {url}")


def protect(folder: Path, repo: str) -> str:
    """Make the rules of main, or find them. What counts is what GitHub says is active afterwards, not a name."""
    names = run(["gh", "api", f"repos/{repo}/rulesets", "--jq", ".[].name"], folder, check=False)
    if names.returncode or "main: harness gate" not in names.stdout.splitlines():
        done = run(["gh", "api", "-X", "POST", f"repos/{repo}/rulesets", "--input", ".harness/ruleset.json"], folder, check=False)
        if "Upgrade to GitHub Pro" in done.stdout + done.stderr:
            return "NOT protected: GitHub's free plan protects only public repositories"
        if done.returncode:
            return "NOT protected: " + ((done.stderr or done.stdout).strip().splitlines() or ["unknown error"])[-1]
    try:
        missing = protection.weaknesses(repo)
    except protection.Unreachable as exc:
        missing = [str(exc)]
    return "NOT protected: " + "; ".join(missing) if missing else "protected: a pull request and a green gate are required"


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("stacks")
    one = commands.add_parser("scaffold")
    one.add_argument("name")
    one.add_argument("--into", type=Path, default=HARNESS_REPO.parent)
    commands.add_parser("check").add_argument("folder", type=Path)
    commands.add_parser("describe").add_argument("folder", type=Path)
    three = commands.add_parser("publish")
    three.add_argument("folder", type=Path)
    choice = three.add_mutually_exclusive_group(required=True)
    choice.add_argument("--private", dest="visibility", action="store_const", const="private")
    choice.add_argument("--public", dest="visibility", action="store_const", const="public")
    args = parser.parse_args(argv)
    try:
        if args.command == "stacks":
            for name, profile in gate.PROFILES.items():
                print(f"{name}: {profile.__doc__.strip()}")
        elif args.command == "scaffold":
            folder = scaffold(args.name, args.into)
            print(folder)
            for problem in agent_plugins.install(folder)[1]:
                print(f"NOTE  plugin not installed: {problem}\n      Later, in that folder: python3 .harness/agent_plugins.py")
        elif args.command == "check":
            print(check(args.folder.resolve()))
        elif args.command == "describe":
            print(describe(args.folder.resolve(), "", "(not run)"))
        else:
            publish(args.folder.resolve(), args.visibility)
    except Stop as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
