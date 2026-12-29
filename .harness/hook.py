#!/usr/bin/env python3
"""Claude Code PreToolUse hook: stops the agent before it breaks a rule.

Exit 2 blocks the call and shows the reason to the agent. Any crash here also blocks,
because every other exit code would let the call through.
This is a seat belt, not a wall: CI and the GitHub ruleset are what cannot be talked around.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gate import is_protected  # noqa: E402

MAIN = ("main", "master")
SECRET = re.compile(r"(^|/)\.env(\.(?!example$)[^/]+)?$|\.(pem|key|p12|jks)$")
WRITERS = {"rm", "mv", "cp", "tee", "truncate", "ln", "install", "dd", "patch", "chmod", "touch"}
GIT_WRITERS = {"rm", "mv", "restore", "checkout", "apply"}


def branch(cwd: str) -> str:
    done = subprocess.run(["git", "branch", "--show-current"], cwd=cwd, capture_output=True, text=True)
    return done.stdout.strip()


def words(segment: str) -> list:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def git_args(tokens: list) -> list:
    """Arguments after 'git', without global options such as -C DIR."""
    rest = tokens[1:]
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in ("-C", "-c", "--git-dir", "--work-tree") else rest[1:]
    return rest


def relative(path: str, root: str) -> str:
    full = os.path.realpath(os.path.join(root, os.path.expanduser(path)))
    return os.path.relpath(full, os.path.realpath(root)).replace(os.sep, "/")


def check_bash(command: str, root: str, on: str) -> str:
    if re.search(r"\bgh\s+pr\s+merge\b", command) or re.search(r"\bpulls/\d+/merge\b|mergePullRequest", command):
        return "You never merge. Open the PR and stop; the owner or the autopilot merges it."
    if re.search(r"\bgh\s+(ruleset|repo\s+(edit|delete))\b|\bgh\s+api\b.*\b(rulesets|protection)\b", command):
        return "Repository settings belong to the owner."
    if re.search(r"\bgh\s+release\s+(create|edit|delete|upload)", command) or (
            re.search(r"\bgh\s+api\b.*/(releases|git/refs|git/tags)\b", command) and re.search(r"\s(-X|--method|-f|-F|--field|--raw-field|--input)\b", command)):
        return "Releases belong to the owner. Prepare the version and CHANGELOG.md in a PR; docs/releasing.md says how."
    for segment in re.split(r"&&|\|\||[;|\n&()`]", command):
        tokens = words(segment)
        while tokens and (re.fullmatch(r"\w+=.*", tokens[0]) or tokens[0] in ("sudo", "env", "command", "time", "$")):
            tokens = tokens[1:]
        if not tokens:
            continue
        name = os.path.basename(tokens[0])
        if any(SECRET.search(t) for t in tokens[1:]):
            return "Secret files (.env, keys) are off limits. Use .env.example."
        if name == "git":
            args = git_args(tokens)
            verb, rest = (args[0], args[1:]) if args else ("", [])
            if "--no-verify" in rest:
                return "--no-verify skips checks."
            if verb == "merge" and on in MAIN:
                return "Never merge locally into main. Push the branch and open a PR."
            if verb == "push":
                flags = [t for t in rest if t.startswith("-")]
                targets = [t.lstrip("+").split(":")[-1].replace("refs/heads/", "")
                           for t in rest if not t.startswith("-")][1:]
                if any(t in MAIN for t in targets) or (on in MAIN and (not targets or "HEAD" in targets)):
                    return "Never push to main. Create a branch and open a PR."
                if any(f in ("--tags", "--follow-tags") for f in flags) or any(re.match(r"v\d|refs/tags/", t) for t in targets) or "tag" in rest:
                    return "A version tag starts a release, so only the owner pushes one."
                if any(f in ("--all", "--mirror") for f in flags):
                    return "Push one branch at a time."
                if any(f in ("-f", "--force") for f in flags) or any(t.startswith("+") for t in rest):
                    return "Use --force-with-lease, on your own branch only."
        if on.startswith("harness/"):
            continue
        written = re.findall(r">+\s*([^\s>&]+)", segment)
        edits = (name in WRITERS or (name in ("sed", "perl") and any(re.match(r"-\w*i", t) for t in tokens))
                 or (name == "git" and git_args(tokens)[:1] and git_args(tokens)[0] in GIT_WRITERS))
        if edits:
            written += tokens[-1:] if name == "cp" else tokens[1:]
        for token in written:
            path = relative(token.strip("\"'"), root)
            if is_protected(path):
                return f"{path} is part of the gate. It may change only on a harness/* branch."
    return ""


def decide(event: dict) -> str:
    tool, data = event.get("tool_name", ""), event.get("tool_input") or {}
    root = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or os.getcwd()
    cwd = event.get("cwd") or root
    if tool == "Bash":
        return check_bash(data.get("command", ""), cwd, branch(cwd))
    path = data.get("file_path") or data.get("notebook_path") or ""
    if SECRET.search(path):
        return "Secret files (.env, keys) are off limits. Use .env.example."
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit") and is_protected(relative(path, root)):
        if not branch(root).startswith("harness/"):
            return f"{relative(path, root)} is part of the gate. It may change only on a harness/* branch."
    return ""


if __name__ == "__main__":
    try:
        reason = decide(json.load(sys.stdin))
    except Exception as exc:  # fail closed
        reason = f"harness hook could not check this call ({type(exc).__name__}: {exc})"
    if reason:
        print(f"Blocked by the harness: {reason}", file=sys.stderr)
        sys.exit(2)
