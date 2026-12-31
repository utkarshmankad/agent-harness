#!/usr/bin/env python3
"""Runs in the container, before and after the agent. The host never touches the agent's clone; this does, without a network.

  inside.py prepare   stdin: one line of JSON, then a Git bundle with the branches of GitHub
  inside.py collect   stdout: one line of JSON, then a Git bundle with the agent's new commits, if there are any
  inside.py verdict   stdout: one line of JSON with the two files of a reviewer
The agent could have changed anything here, so the host believes nothing that 'collect' says without checking it.
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

WORK = Path("/work")
REPO, TASK, PULL = WORK / "repo", WORK / "task", WORK / "task/pull-request.md"


def git(*args, check=True, **options):
    return subprocess.run(["git", *args], cwd=REPO, check=check, stdout=subprocess.PIPE, **options).stdout.decode(errors="replace").strip()


def prepare():
    order = json.loads(sys.stdin.buffer.readline())
    for folder in (REPO, WORK / "home", WORK / "session"):
        folder.mkdir(exist_ok=True)
    shutil.rmtree(TASK, ignore_errors=True)
    TASK.mkdir()
    for name, text in order["files"].items():
        (TASK / name).write_text(text, encoding="utf-8")
    bundle = TASK / "github.bundle"
    with bundle.open("wb") as file:
        shutil.copyfileobj(sys.stdin.buffer, file)
    new = not (REPO / ".git").exists()  # also when the storage of an interrupted task was lost
    if new:
        git("init", "-q", "-b", "main")
        git("config", "user.name", order["name"])
        git("config", "user.email", order["email"])
    git("fetch", "-q", "--prune", str(bundle), "+refs/remotes/origin/*:refs/remotes/origin/*")
    bundle.unlink()
    if order["interrupted"] and not new:
        return  # the agent continues exactly where it was
    branch = order["branch"]
    if not branch:
        git("switch", "-q", "--detach", "origin/main")
        return
    if git("rev-parse", "-q", "--verify", f"refs/heads/{branch}", check=False):
        git("switch", "-q", branch)
        git("merge", "-q", "--ff-only", f"origin/{branch}", check=False)
    else:
        git("switch", "-q", "--no-track", "-c", branch, f"origin/{branch}")


def collect():
    order = json.loads(sys.stdin.buffer.readline())
    branch = git("branch", "--show-current")
    if git("status", "--porcelain"):
        if branch in ("", "main", "master"):
            branch = order["spare_branch"]
            git("switch", "-q", "-c", branch)
        git("add", "-A")
        git("commit", "-q", "--no-verify", "-m", f"wip: unfinished work on {order['task']}")
    if branch in ("", "main", "master"):
        branch = ""
    pull = PULL.read_text(encoding="utf-8", errors="replace")[:100_000] if PULL.is_file() else ""
    new = bool(branch) and git("rev-list", "--count", branch, "--not", "--remotes=origin") != "0"
    sys.stdout.write(json.dumps({"branch": branch, "sha": git("rev-parse", "HEAD"), "new": new, "pull": pull}) + "\n")
    sys.stdout.flush()
    if new:
        subprocess.run(["git", "bundle", "create", "-q", "-", f"refs/heads/{branch}", "--not", "--remotes=origin"], cwd=REPO, check=True)


def verdict():
    sys.stdin.buffer.readline()
    found = {}
    for name in ("verdict.json", "acceptance.sh"):
        path = TASK / name
        found[name] = path.read_text(encoding="utf-8", errors="replace")[:200_000] if path.is_file() else ""
    sys.stdout.write(json.dumps(found) + "\n")


if __name__ == "__main__":
    {"prepare": prepare, "collect": collect, "verdict": verdict}[sys.argv[1]]()
