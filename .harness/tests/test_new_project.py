"""Tests for /new-project with a stand-in for GitHub's gh command. Not copied into new projects."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ".harness/skills/new-project/new_project.py"
GH = """#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
state = pathlib.Path(os.environ["GH_STATE"]); a = sys.argv[1:]
with open(state / "calls", "a") as fh: fh.write(json.dumps(a) + "\\n")
if a[:2] == ["repo", "create"]:
    subprocess.run(["git", "init", "-q", "--bare", str(state / "remote")], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(state / "remote")], check=True)
elif a[:2] == ["repo", "view"]: print("me/demo")
elif a[0] == "api" and "POST" in a:
    if os.environ.get("GH_FREE"): sys.exit("gh: Upgrade to GitHub Pro or make this repository public to enable this feature.")
    json.loads(pathlib.Path(a[a.index("--input") + 1]).read_text()); (state / "ruleset").touch()
elif a[0] == "api": print("main: harness gate" if (state / "ruleset").exists() else "")
elif a[:2] == ["pr", "view"]: print("https://pr/1") if (state / "pr").exists() else sys.exit(1)
elif a[:2] == ["pr", "create"]:
    if os.environ.get("GH_BREAK"): sys.exit("network down")
    (state / "pr").write_text(a[a.index("--body") + 1]); print("https://pr/1")
"""
PLAN = "\n### M0{n} — Step {n}\n- **Status:** PENDING\n- **Depends on:** —\n\n**Done when:**\n- [ ] prints {n}\n"


class NewProject(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.harness, self.state = self.dir / "agent-harness", self.dir / "state"
        shutil.copytree(ROOT, self.harness, ignore=shutil.ignore_patterns(".git", "results", "__pycache__", ".venv"))
        self.state.mkdir()
        (self.state / "gh").write_text(GH)
        (self.state / "gh").chmod(0o755)
        who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}
        self.env = {**os.environ, **who, "GH_STATE": str(self.state), "PATH": f"{self.state}:{os.environ['PATH']}"}
        self.env.pop("CI", None)
        self.git("init", "-q", "-b", "main", cwd=self.harness)
        self.git("add", "-A", cwd=self.harness)
        self.git("commit", "-q", "-m", "x", cwd=self.harness)
        self.project = self.dir / "demo"

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.project, env=self.env, check=True, capture_output=True, text=True).stdout

    def tool(self, *args, ok=True, **env):
        done = subprocess.run([sys.executable, str(self.harness / TOOL), *map(str, args)], cwd=self.dir,
                              env={**self.env, **env}, capture_output=True, text=True)
        self.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def fill(self):
        (self.project / "docs/constitution.md").write_text("# Constitution\nSettled.\n")
        (self.project / "README.md").write_text("# demo\n")
        with open(self.project / "plan.md", "a") as fh:
            fh.write(PLAN.format(n=1) + PLAN.format(n=2))
        with open(self.project / "harness.yaml", "a") as fh:
            fh.write("  .: python\n")

    def test_scaffold(self):
        self.assertIn(str(self.project.name), self.tool("scaffold", "demo"))
        files = self.git("ls-files").split()
        self.assertIn(".harness/gate.py", files)
        self.assertTrue(os.access(self.project / "verify", os.X_OK))
        self.assertFalse([f for f in files if "skills" in f or "e2e" in f or "test_new_project" in f], files)
        self.assertIn("project: demo", (self.project / "harness.yaml").read_text())
        self.assertEqual(self.git("branch", "--show-current").strip(), "harness/setup")
        self.assertIn("already exists", self.tool("scaffold", "demo", ok=False))
        self.assertIn("lowercase", self.tool("scaffold", "../Demo", ok=False))

    def test_unmerged_harness_edits_are_not_used(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.harness)
        (self.harness / "AGENTS.md").write_text("tampered")
        self.git("commit", "-qam", "local only", cwd=self.harness)
        self.tool("scaffold", "demo")
        self.assertNotIn("tampered", (self.project / "AGENTS.md").read_text())

    def test_check(self):
        self.tool("scaffold", "demo")
        out = self.tool("check", self.project, ok=False)
        for reason in ("constitution.md still says", "README.md still says", "at least 2 milestones", "no modules"):
            self.assertIn(reason, out)
        self.fill()
        self.assertIn("VERIFIED: ", self.tool("check", self.project))
        (self.project / "verify").write_text("#!/bin/sh\necho VERIFIED\n")
        self.assertIn("verify: setup may not change the gate", self.tool("check", self.project, ok=False))
        self.git("checkout", "verify")
        (self.project / "src").mkdir()
        (self.project / "src/a.py").write_text("x = 1\n")
        self.assertIn("must not contain product code", self.tool("check", self.project, ok=False))

    def test_publish_and_resume(self):
        self.tool("scaffold", "demo")
        self.assertIn("not ready", self.tool("publish", self.project, "--private", ok=False))
        self.assertFalse((self.state / "calls").exists())  # nothing reached GitHub
        self.fill()
        self.tool("publish", self.project, "--private", ok=False, GH_BREAK="1")
        out = self.tool("publish", self.project, "--private")
        self.assertIn("REVIEW      https://pr/1", out)
        self.assertIn("MAIN        protected", out)
        calls = [json.loads(line) for line in (self.state / "calls").read_text().splitlines()]
        self.assertEqual(sum(c[:2] == ["repo", "create"] for c in calls), 1)
        self.assertTrue(all("--public" not in c and c[:2] != ["pr", "merge"] for c in calls))
        body = (self.state / "pr").read_text()
        head = self.git("rev-parse", "--short=7", "HEAD").strip()
        self.assertIn(f"checks passed at {head}\n", body)
        self.assertEqual(self.git("rev-parse", "origin/harness/setup").strip()[:7], head)
        # the real pull-request rules accept what was published
        env = {"BASE_SHA": "main", "HEAD_SHA": "HEAD", "HEAD_REF": "harness/setup", "PR_NUMBER": "1",
               "PR_TITLE": "harness: set up demo", "PR_BODY": body}
        done = subprocess.run([sys.executable, ".harness/gate.py", "pr"], cwd=self.project, env={**self.env, **env},
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_free_plan_is_reported(self):
        self.tool("scaffold", "demo")
        self.fill()
        self.assertIn("NOT protected: GitHub's free plan", self.tool("publish", self.project, "--private", GH_FREE="1"))


if __name__ == "__main__":
    unittest.main()
