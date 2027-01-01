#!/usr/bin/env python3
"""What really protects main on GitHub, read from the rules themselves and not from the name of a rule set.

  protection.py OWNER/REPO     says it for the owner. Agents may not: hook.py keeps repository settings from them.

Used by the autopilot before every merge, and by /new-project. Whatever cannot be read counts as missing."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

WANTED = Path(__file__).resolve().parent / "ruleset.json"
# GitHub itself writes these two commits into the name of a gate run. No job can change it.
RUN_NAME = "run-name: ${{ github.event_name == 'pull_request' && format('PR {0} {1} into {2}', github.event.number, github.event.pull_request.head.sha, github.event.pull_request.base.sha) || format('{0} {1}', github.event_name, github.sha) }}"
GATE = ".github/workflows/gate.yml"


class Unreachable(Exception):
    """GitHub gave no answer, which says nothing about the rules. Try again later."""


def ask(path: str, login: dict) -> tuple:
    """(answer, reason why there is none)"""
    try:
        done = subprocess.run(["gh", "api", path], capture_output=True, text=True, stdin=subprocess.DEVNULL, env={**os.environ, **login}, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise Unreachable("GitHub gave no answer about the rules: timed out") from exc
    if done.returncode == 0:
        try:
            return json.loads(done.stdout), ""
        except ValueError as exc:
            raise Unreachable("GitHub's answer about the rules is no JSON") from exc
    said = done.stdout + done.stderr
    if "Upgrade to GitHub Pro" in said:
        return None, "GitHub's free plan protects main only in public repositories"
    if "HTTP 403" in said and "rate limit" not in said.lower() or "HTTP 404" in said:
        return None, "GitHub does not let this login read the rules"
    raise Unreachable(f"could not read the rules of main: {done.stderr.strip()[:200]}")


def short_of(kind: str, wanted: dict, have: dict) -> str:
    """What one active rule lacks. Empty when it is at least as strict as the harness's own."""
    if kind == "pull_request":
        approvals = have.get("required_approving_review_count")
        if not isinstance(approvals, int) or approvals < wanted["required_approving_review_count"]:
            return "it asks for fewer approvals"
    if kind == "required_status_checks":
        if have.get("strict_required_status_checks_policy") is not True:
            return "a pull request may merge without the newest main"
        checks = have.get("required_status_checks") or []
        for check in wanted["required_status_checks"]:
            if not any(c.get("context") == check["context"] and c.get("integration_id") == check["integration_id"] for c in checks):
                return f"the check '{check['context']}' from GitHub Actions is not required"
    return ""


def weaknesses(repo: str, login: dict | None = None) -> list:
    """Why main is protected less than .harness/ruleset.json asks for. Empty when it is not.

    'login' holds the variables of the login that will merge: whether the rules can be bypassed depends on who asks."""
    login = login or {}
    rules, reason = ask(f"repos/{repo}/rules/branches/main", login)  # only what is active now, whatever it is called
    if reason:
        return [reason]
    if not isinstance(rules, list):
        return ["GitHub's answer about the rules is not understood"]
    may_pass: dict = {}

    def bypassed(rule: dict) -> bool:
        number = rule.get("ruleset_id")
        if number not in may_pass:
            found = ask(f"repos/{repo}/rulesets/{number}", login)[0] if isinstance(number, int) else None
            may_pass[number] = not isinstance(found, dict) or found.get("current_user_can_bypass") != "never"
        return may_pass[number]
    missing = []
    for want in json.loads(WANTED.read_text(encoding="utf-8"))["rules"]:
        kind, reasons = want["type"], []
        for rule in (r for r in rules if isinstance(r, dict) and r.get("type") == kind):
            lacks = short_of(kind, want.get("parameters") or {}, rule.get("parameters") or {})
            reasons.append(lacks or ("this login may bypass it, or GitHub does not say" if bypassed(rule) else ""))
        if "" not in reasons:
            missing.append(f"{kind}: {reasons[0] if reasons else 'no such rule is active'}")
    return missing


def main(argv: list) -> int:
    if len(argv) != 1 or argv[0].count("/") != 1:
        print(__doc__.strip())
        return 2
    try:
        missing = weaknesses(argv[0])
    except Unreachable as exc:
        missing = [str(exc)]
    print("main is protected as .harness/ruleset.json asks" if not missing else "main is NOT protected as .harness/ruleset.json asks:\n- " + "\n- ".join(missing))
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
