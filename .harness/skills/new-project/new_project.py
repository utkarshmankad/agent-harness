#!/usr/bin/env python3
"""Create a project from the harness. Used by the /new-project skill. Python 3.9+, needs git and gh.

  new_project.py scaffold NAME [--into DIR]       new folder, first commit on main, branch harness/setup
  new_project.py check FOLDER                     is the setup ready for the owner to review?
  new_project.py publish FOLDER --private|--public   GitHub repo, protection, setup pull request
"""
from __future__ import annotations

import argparse
import io
import re
import subprocess
import sys
import tarfile
from pathlib import Path

HARNESS_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(HARNESS_REPO / ".harness"))
import gate  # noqa: E402

# Belongs to the template itself, not to projects made from it.
LEFT_OUT = (".harness/skills/", ".harness/tests/test_new_project.py", ".github/workflows/harness-e2e.yml", "README.md")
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


def problems(folder: Path) -> list:
    """What still stops the owner from reviewing this setup."""
    errors = []
    for path in ("docs/constitution.md", "README.md"):
        if "NEEDS CLARIFICATION" in (folder / path).read_text(encoding="utf-8"):
            errors.append(f"{path} still says NEEDS CLARIFICATION")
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
    changed = run(["git", "diff", "--name-only", "main"], folder).stdout.split()
    gate_edits = [p for p in changed if gate.is_protected(p) and p not in ("harness.yaml", "docs/constitution.md")]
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
    existing = run(["gh", "pr", "view", "harness/setup", "--json", "url", "--jq", ".url"], folder, check=False)
    url = existing.stdout.strip()
    if existing.returncode or not url:
        body = (f"## What this is\nThe setup for {name}. **Merging approves `plan.md` and `docs/constitution.md`.**\n\n"
                f"Read those two first.\n\n## Verification\n`./verify`: {result}\n")
        url = run(["gh", "pr", "create", "--base", "main", "--head", "harness/setup",
                   "--title", f"harness: set up {name}", "--body", body], folder).stdout.strip().splitlines()[-1]
    print(f"REVIEW      {url}")


def protect(folder: Path, repo: str) -> str:
    present = run(["gh", "api", f"repos/{repo}/rulesets", "--jq", ".[].name"], folder, check=False)
    if present.returncode == 0 and "main: harness gate" in present.stdout.splitlines():
        return "protected: a pull request and a green gate are required"
    done = run(["gh", "api", "-X", "POST", f"repos/{repo}/rulesets", "--input", ".harness/ruleset.json"], folder, check=False)
    if done.returncode == 0:
        return "protected: a pull request and a green gate are required"
    if "Upgrade to GitHub Pro" in done.stdout + done.stderr:
        return "NOT protected: GitHub's free plan protects only public repositories"
    return "NOT protected: " + ((done.stderr or done.stdout).strip().splitlines() or ["unknown error"])[-1]


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("scaffold")
    one.add_argument("name")
    one.add_argument("--into", type=Path, default=HARNESS_REPO.parent)
    commands.add_parser("check").add_argument("folder", type=Path)
    three = commands.add_parser("publish")
    three.add_argument("folder", type=Path)
    choice = three.add_mutually_exclusive_group(required=True)
    choice.add_argument("--private", dest="visibility", action="store_const", const="private")
    choice.add_argument("--public", dest="visibility", action="store_const", const="public")
    args = parser.parse_args(argv)
    try:
        if args.command == "scaffold":
            print(scaffold(args.name, args.into))
        elif args.command == "check":
            print(check(args.folder.resolve()))
        else:
            publish(args.folder.resolve(), args.visibility)
    except Stop as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
