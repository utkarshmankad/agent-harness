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
elif a[0] == "api" and "PATCH" in a: (state / "pr").write_text(json.load(sys.stdin)["body"])
elif a[0] == "api": print("main: harness gate" if (state / "ruleset").exists() else "")
elif a[:2] == ["pr", "view"]:
    if not (state / "pr").exists(): sys.exit(1)
    status = os.environ.get("GH_PR", "OPEN")
    print(status if "--jq" in a else json.dumps({"number": 1, "url": "https://pr/1", "state": status}))
elif a[:2] == ["pr", "create"]:
    if os.environ.get("GH_BREAK"): sys.exit("network down")
    (state / "pr").write_text(a[a.index("--body") + 1]); print("https://pr/1")
"""
CLAUDE = """#!/usr/bin/env python3
import json, os, pathlib, sys
if os.environ.get("CLAUDE_BREAK"): sys.exit("cannot reach the marketplace")
with open(pathlib.Path(os.environ["GH_STATE"]) / "claude-calls", "a") as fh: fh.write(json.dumps([os.getcwd(), *sys.argv[1:]]) + "\\n")
"""
SUPERPOWERS = "superpowers@claude-plugins-official"
CONSTITUTION = "# C\n## Problem\nCount things.\n## Must always be true\n1. Exact.\n## Assumptions\n- One user.\n## Limits\n- Small.\n"
DESIGN = "# D\n## Shape\nin to out\n## Parts\ncli\n## Decisions\nplain files\n## Risks\nbad rows\n"
PLAN = "\n### M0{n} — Step {n}\n- **Status:** PENDING\n- **Depends on:** {d}\n\nPrints {n}. Then stops.\n\n**Done when:**\n- [ ] prints {n}\n"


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
        (self.state / "claude").write_text(CLAUDE)
        (self.state / "claude").chmod(0o755)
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
        (self.project / "docs/constitution.md").write_text(CONSTITUTION)
        (self.project / "docs/design.md").write_text(DESIGN)
        (self.project / "README.md").write_text("# demo\n")
        with open(self.project / "plan.md", "a") as fh:
            fh.write(PLAN.format(n=1, d="—") + PLAN.format(n=2, d="M01"))
        with open(self.project / "harness.yaml", "a") as fh:
            fh.write("  .: python\n  web/app: javascript\n")

    def test_stacks(self):
        self.assertEqual([line.split(":")[0] for line in self.tool("stacks").splitlines()], ["java", "javascript", "python", "rust"])

    def test_scaffold(self):
        self.assertIn(str(self.project.name), self.tool("scaffold", "demo"))
        files = self.git("ls-files").split()
        self.assertIn(".harness/gate.py", files)
        self.assertIn(".harness/profiles/rust.py", files)
        self.assertTrue(os.access(self.project / "verify", os.X_OK))
        self.assertTrue(os.access(self.project / ".harness/install-tools.sh", os.X_OK))
        self.assertFalse([f for f in files if ".harness/skills" in f or "e2e" in f or "test_new_project" in f], files)
        self.assertIn("project: demo", (self.project / "harness.yaml").read_text())
        self.assertEqual(self.git("branch", "--show-current").strip(), "harness/setup")
        self.assertIn("already exists", self.tool("scaffold", "demo", ok=False))
        self.assertIn("lowercase", self.tool("scaffold", "../Demo", ok=False))

    def test_new_projects_get_the_skills(self):
        """Claude reads name and description only, until it uses a skill. Without them the skill does not exist for it."""
        self.tool("scaffold", "demo")
        found = {p.parent.name: p.read_text() for p in (self.project / ".claude/skills").glob("*/SKILL.md")}
        self.assertEqual(set(found), {"source-driven-development", "api-and-interface-design", "login-and-permission-checks"})
        for name, text in found.items():
            _, front, body = text.split("---\n", 2)
            fields = dict(line.split(": ", 1) for line in front.splitlines())
            self.assertEqual(set(fields), {"name", "description"})  # another field can switch a skill off
            self.assertNotRegex(fields["description"], r": | #|^[^A-Za-z]")  # not valid YAML without quotes
            self.assertEqual(fields["name"], name)
            self.assertTrue(fields["description"].startswith("Use when "), name)
            self.assertLessEqual(len(front), 1024, name)
            self.assertLess(len(body.split()), 400, f"{name}: every word is read each time it is used")
            self.assertIn("## Done when", body)

    def test_superpowers_is_installed_for_the_new_folder(self):
        """Enabling a plugin in settings.json does nothing until it is installed for that folder."""
        self.tool("scaffold", "demo")
        self.assertTrue(json.loads((self.project / ".claude/settings.json").read_text())["enabledPlugins"][SUPERPOWERS])
        calls = [json.loads(line) for line in (self.state / "claude-calls").read_text().splitlines()]
        self.assertEqual(calls, [[str(self.project.resolve()), "plugin", "install", SUPERPOWERS, "--scope", "project"]])
        self.assertEqual(self.git("status", "--porcelain"), "")
        shutil.rmtree(self.project)
        out = self.tool("scaffold", "demo", CLAUDE_BREAK="1")  # offline: the project is still made, and the owner is told
        self.assertIn("NOTE", out)
        self.assertIn("cannot reach the marketplace", out)

    def test_only_known_plugins_are_installed(self):
        self.tool("scaffold", "demo")
        (self.state / "claude-calls").unlink()
        run = lambda: subprocess.run([sys.executable, str(self.project / ".harness/agent_plugins.py")], cwd=self.dir, env=self.env, capture_output=True, text=True)
        others = {"x@somewhere": True, "--config=a@claude-plugins-official": True, "other@claude-plugins-official": True}
        for enabled, installed in (({**others, SUPERPOWERS: True}, 1), ({**others, SUPERPOWERS: False}, 0), (others, 0)):
            (self.project / ".claude/settings.json").write_text(json.dumps({"enabledPlugins": enabled}))
            self.assertEqual(run().returncode, 0)
            calls = (self.state / "claude-calls").read_text().splitlines() if (self.state / "claude-calls").exists() else []
            self.assertEqual([json.loads(c)[3] for c in calls], [SUPERPOWERS] * installed)
            (self.state / "claude-calls").unlink(missing_ok=True)
        (self.project / ".claude/settings.json").write_text("not json")
        self.assertEqual(run().returncode, 1)

    def test_unmerged_harness_edits_are_not_used(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.harness)
        (self.harness / "AGENTS.md").write_text("tampered")
        self.git("commit", "-qam", "local only", cwd=self.harness)
        self.tool("scaffold", "demo")
        self.assertNotIn("tampered", (self.project / "AGENTS.md").read_text())

    def test_check(self):
        self.tool("scaffold", "demo")
        out = self.tool("check", self.project, ok=False)
        for reason in ("constitution.md still says", "design.md still says", "README.md still says", "needs a '## Assumptions'", "at least 2 milestones", "no modules"):
            self.assertIn(reason, out)
        self.fill()
        self.assertIn("VERIFIED: ", self.tool("check", self.project))
        updates = (self.project / ".github/dependabot.yml").read_text()
        for part in ("github-actions\n    directory: /\n", "pip\n    directory: /\n", "npm\n    directory: /web/app\n"):
            self.assertIn(part, updates)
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
        for part in ("Count things.", "- One user.", "1. Exact.", "| **M02** | Step 2 | Prints 2. | 1 |", "M01 --> M02",
                     "in to out", "plain files", "bad rows", "2 milestones, 2 checks", "me/demo/blob/harness/setup/plan.md"):
            self.assertIn(part, body)
        head = self.git("rev-parse", "--short=7", "HEAD").strip()
        self.assertIn(f"checks passed at {head}\n", body)
        self.assertEqual(self.git("rev-parse", "origin/harness/setup").strip()[:7], head)
        # the real pull-request rules accept what was published
        env = {"BASE_SHA": "main", "HEAD_SHA": "HEAD", "HEAD_REF": "harness/setup", "PR_NUMBER": "1",
               "PR_TITLE": "harness: set up demo", "PR_BODY": body}
        done = subprocess.run([sys.executable, ".harness/gate.py", "pr"], cwd=self.project, env={**self.env, **env},
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_publish_again_updates_the_pull_request(self):
        self.tool("scaffold", "demo")
        self.fill()
        self.tool("publish", self.project, "--private")
        (self.project / "docs/constitution.md").write_text(CONSTITUTION.replace("One user", "Two users"))
        self.assertIn("(updated)", self.tool("publish", self.project, "--private"))
        self.assertIn("- Two users.", (self.state / "pr").read_text())
        self.assertIn("already merged", self.tool("publish", self.project, "--private", ok=False, GH_PR="MERGED"))

    def test_free_plan_is_reported(self):
        self.tool("scaffold", "demo")
        self.fill()
        self.assertIn("NOT protected: GitHub's free plan", self.tool("publish", self.project, "--private", GH_FREE="1"))


if __name__ == "__main__":
    unittest.main()
