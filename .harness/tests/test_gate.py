"""Tests for the gate. Fast by default; HARNESS_E2E=python,java also builds real projects."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[1]
ROOT = HARNESS.parent
sys.path.insert(0, str(HARNESS))
import gate  # noqa: E402

E2E = os.environ.get("HARNESS_E2E", "").split(",")
CONFIG = "project: demo\ntier: {tier}\ncoverage: 80\nmodules:\n{modules}"
PLAN = """# Plan
### M01 — First
- **Status:** {s1}
- **Depends on:** —
- **PR:** {pr}

Build it.

**Done when:**
- [{t1}] it works
### M02 — Second
- **Status:** {s2}
- **Depends on:** M01

**Done when:**
- [{t2}] it also works
"""


def plan(s1="PENDING", s2="PENDING", t1=" ", t2=" ", pr="—"):
    return PLAN.format(s1=s1, s2=s2, t1=t1, t2=t2, pr=pr)


SCANNER = """#!/usr/bin/env python3
# Stands in for trivy, actionlint and google-java-format. E2E tests use the real ones.
import json, os, sys
if "trivy" in sys.argv[0]:
    def vuln(name, severity, fixed):
        return {"PkgName": name, "InstalledVersion": "1", "VulnerabilityID": "CVE-1", "Severity": severity, "FixedVersion": fixed}
    vulns = {"vulnerable": [vuln("old", "HIGH", "2")],
             "minor": [vuln("small", "LOW", "2"), vuln("mid", "MEDIUM", "2"), vuln("stuck", "CRITICAL", ""), vuln("odd", "UNKNOWN", "2")]}
    if "--severity" in sys.argv:  # as the real one does
        vulns["minor"] = []
    if os.path.dirname(sys.argv[sys.argv.index("--config") + 1]) != os.path.realpath(".harness") or "--ignorefile" not in sys.argv:
        sys.exit("trivy would read the project's own settings")
    mode = os.environ.get("FAKE_TRIVY", "ok")
    if mode == "crash": sys.exit("no database")
    report = {"Results": [{"Packages": [] if mode == "blind" else [{}], "Vulnerabilities": vulns.get(mode)}]}
    open(sys.argv[sys.argv.index("--output") + 1], "w").write(json.dumps(report))
elif "BROKEN" in "".join(open(p).read() for p in sys.argv[2:] if os.path.isfile(p)): sys.exit("x.yml:1: broken file")
"""


class Project(unittest.TestCase):
    """A temporary repository that contains the real gate."""

    real_scanners = False

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        for name in (".harness", ".github"):
            shutil.copytree(ROOT / name, self.dir / name, ignore=shutil.ignore_patterns("results", "__pycache__"))
        for name in ("verify", ".gitignore"):
            shutil.copy(ROOT / name, self.dir / name)
        self.write("plan.md", plan())
        self.write("docs/constitution.md", "# Constitution\nAll settled.\n")
        self.configure("")
        self.sh("git", "init", "-q", "-b", "main")
        self.env = dict(os.environ)
        if not self.real_scanners:
            tools = Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, tools, ignore_errors=True)
            for name in ("trivy", "actionlint", "google-java-format"):
                (tools / name).write_text(SCANNER)
                (tools / name).chmod(0o755)
            self.env["PATH"] = f"{tools}:{self.env['PATH']}"

    def sh(self, *argv):
        return subprocess.run(argv, cwd=self.dir, capture_output=True, text=True, env=getattr(self, "env", None))

    def write(self, path, text, executable=False):
        target = self.dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        if executable:
            target.chmod(target.stat().st_mode | stat.S_IXUSR)

    def configure(self, modules, tier="standard"):
        self.write("harness.yaml", CONFIG.format(tier=tier, modules=modules))
        self.write(".github/dependabot.yml", gate.dependabot_text(gate.load_config(self.dir)["modules"], {}))

    def verify(self, *args):
        done = self.sh("./verify", *args)
        result = json.loads((self.dir / ".harness/results/verify.json").read_text())
        self.assertEqual(done.returncode == 0, result["ok"])
        return result["ok"], done.stdout + done.stderr

    def passes(self):
        ok, out = self.verify()
        self.assertTrue(ok, out)
        return out

    def fails(self, reason):
        ok, out = self.verify()
        self.assertFalse(ok, out)
        self.assertIn(reason, out)


class Guards(Project):
    def test_empty_project_passes(self):
        self.assertIn("no code yet", self.passes())

    def test_code_without_a_module_fails(self):
        """The cdc-lab hole: a repo whose stack the gate did not know went green."""
        self.write("src/app.py", "x = 1\n")
        self.write("tests/test_app.py", "def test_x():\n    assert False\n")
        self.fails("not covered by any module")

    def test_language_without_a_profile_fails(self):
        self.configure("  .: python\n")
        self.write("web/app.go", "package main\n")
        self.fails("no profile can test .go")

    def test_modules_become_ci_jobs(self):
        self.configure("  .: python\n  web: javascript\n  later: rust\n")
        self.write("src/a.py", "x = 1\n")
        self.write("web/src/a.ts", "export const x = 1;\n")
        out = self.sh(sys.executable, "-I", ".harness/gate.py", "modules").stdout
        self.assertEqual(json.loads(out), [
            {"name": "python (.)", "folder": ".", "profile": "python"},
            {"name": "javascript (web)", "folder": "web", "profile": "javascript"}])
        ok, out = self.verify("--guards")
        self.assertTrue(ok, out)
        self.assertIn("VERIFIED (guards only)", out)
        ok, out = self.verify("--only", "web")
        self.assertFalse(ok)
        self.assertIn("javascript web: setup", out)
        self.assertNotIn("personal data", out)
        for folder in ("later", "other"):  # nothing checked is never a pass
            self.assertFalse(self.verify("--only", folder)[0])

    def test_code_outside_the_measured_folders_fails(self):
        self.configure("  .: python\n")
        self.write("app.py", "x = 1\n")
        self.fails("must be in src/ or tests/")

    def test_wrong_profile_fails(self):
        self.configure("  .: python\n")
        self.write("src/main/java/A.java", "class A {}\n")
        self.fails("does not test .java")

    def test_forbidden_file_even_when_forced_into_git(self):
        self.write(".env", "A=1\n")
        self.passes()  # ignored by Git, so harmless
        self.sh("git", "add", "-f", ".env")
        self.fails(".env: must not be committed")

    def test_scanner_settings_cannot_be_smuggled_in(self):
        for path in (".trivyignore", "trivy.yaml", ".gitleaksignore", "web/.trivyignore"):
            self.write(path, "x\n")
            self.fails(f"{path}: hides findings from a scanner")
            (self.dir / path).unlink()
        self.passes()

    @unittest.skipUnless(shutil.which("gitleaks"), "needs gitleaks")
    def test_a_comment_cannot_hide_a_secret(self):
        self.write("notes.md", 'key = "AKIA%s"  # gitleaks:allow\n' % "Z7Q2M4K6P3R5T2WX")
        self.sh("git", "add", "-A")
        self.sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x")
        self.fails("FAIL  secrets")

    @unittest.skipUnless(shutil.which("gitleaks"), "needs gitleaks")
    def test_git_attributes_cannot_hide_a_secret(self):
        """'-diff' makes Git, and so the scanner, treat a file as binary."""
        self.write("notes.md", 'key = "AKIA%s"\n' % "Z7Q2M4K6P3R5T2WX")
        self.write(".gitattributes", "* -diff\n")
        self.sh("git", "add", "-A")
        self.sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x")
        self.fails("FAIL  secrets")

    @unittest.skipUnless(shutil.which("gitleaks"), "needs gitleaks")
    def test_a_binary_file_or_a_merge_cannot_hide_a_secret(self):
        secret, me = 'key = "AKIA%s"\n' % "Z7Q2M4K6P3R5T2WX", ("-c", "user.name=t", "-c", "user.email=t@example.com")
        self.sh("git", "add", "-A")
        self.sh("git", *me, "commit", "-qm", "x")
        start = self.sh("git", "rev-parse", "HEAD").stdout.strip()
        with self.subTest("one NUL byte makes a file binary"):
            self.write("notes.md", "\0\n" + secret)
            self.sh("git", "add", "-A")
            self.sh("git", *me, "commit", "-qm", "y")
            self.fails("FAIL  secrets")
        self.sh("git", "reset", "-q", "--hard", start)
        self.sh("git", "reflog", "expire", "--expire=now", "--all")
        with self.subTest("written while merging"):
            self.sh("git", "switch", "-qc", "side")
            self.sh("git", *me, "commit", "-q", "--allow-empty", "-m", "a")
            self.sh("git", "switch", "-q", "-")
            self.sh("git", *me, "commit", "-q", "--allow-empty", "-m", "b")
            self.sh("git", *me, "merge", "-q", "--no-commit", "--no-ff", "side")
            self.write("notes.md", secret)
            self.sh("git", "add", "-A")
            self.sh("git", *me, "commit", "-qm", "merge")
            self.fails("FAIL  secrets")

    def test_personal_data(self):
        self.write("notes.md", "ask jane.doe" + "@" + "corp.io\n")
        ok, out = self.verify()
        self.assertFalse(ok)
        self.assertIn("notes.md:1: possible e-mail address", out)
        self.assertNotIn("jane", out)

    def test_unpinned_action(self):
        self.write(".github/workflows/x.yml", "jobs:\n  a:\n    steps:\n      - uses: actions/checkout@v7\n")
        self.fails("full commit SHA")

    def test_broken_workflow(self):
        self.write(".github/workflows/x.yml", "BROKEN\n")
        self.fails("broken file")

    def test_missing_scanners_fail_only_in_ci(self):
        self.env["PATH"] = os.pathsep.join(
            p for p in self.env["PATH"].split(os.pathsep) if not any((Path(p) / t).exists() for t in ("trivy", "actionlint", "gitleaks")))
        self.env.pop("CI", None)
        self.assertIn("actionlint not installed here; CI runs it", self.passes())
        self.env["CI"] = "true"
        self.fails("actionlint is not installed in CI")

    def test_accepted_vulnerabilities_need_a_reason_and_an_end(self):
        entry = "vulnerabilities:\n  - id: CVE-1\n    statement: {}\n    expired_at: {}\n"
        today = gate.date(2027, 1, 1)
        for text, reason in ((entry.format("not reachable from our code", "2027-03-01"), None),
                             (entry.format("ok", "2027-03-01"), "statement"),
                             (entry.format("not reachable from our code", "2027-09-01"), "90 days"),
                             (entry.format("not reachable from our code", "2026-12-01"), "90 days"),
                             (entry.format("not reachable from our code", "never"), "expired_at"),
                             ("CVE-1\n", "start with")):
            self.write(".trivyignore.yaml", text)
            errors = gate.check_exceptions(self.dir, today)
            self.assertTrue(any(reason in e for e in errors) if reason else not errors, (text, errors))

    def test_open_questions_block_code(self):
        self.configure("  .: python\n")
        self.write("docs/constitution.md", "NEEDS CLARIFICATION\n")
        self.passes()
        self.write("src/a.py", "x = 1\n")
        self.fails("settle them before writing code")

    def test_bad_config_fails(self):
        self.write("harness.yaml", "project: x\ntier: none\ncoverage: 80\n")
        self.fails("'tier' must be one of")


class Protected(unittest.TestCase):
    def test_agent_settings_and_gate_files(self):
        for path in ("CLAUDE.md", "web/claude.md", ".claude", "a/.claude/x.json", ".mcp.json", "AGENTS.md", ".harness", ".GitHub/x",
                     "AGENTS.override.md", "web/agents.override.md", ".codex/config.toml", "a/.codex", ".agents/skills/x/run.py", "a/.Agents/x",
                     "Verify", "docs/constitution.md", ".gitattributes", "web/.GitAttributes", ".harne\u017f\u017f/gate.py"):
            self.assertTrue(gate.is_protected(path), path)
        for path in ("src/verify", "docs/claude.md.txt", "src/agents.py", "src/agents/a.py", "src/codex/a.py", "plan.md", ".github.md", ".harness-notes"):
            self.assertFalse(gate.is_protected(path), path)


class Config(unittest.TestCase):
    def test_reads(self):
        cfg = gate.parse_config(CONFIG.format(tier="light", modules="  .: python # note\n  api/v1: java\n"))
        self.assertEqual(cfg["modules"], {".": "python", "api/v1": "java"})
        self.assertIs(cfg["auto_merge"], False)  # nothing merges by itself unless the project says so
        for value, expected in (("on", True), ("off", False)):
            text = CONFIG.format(tier="light", modules="") + f"auto_merge: {value}\n"
            self.assertIs(gate.parse_config(text)["auto_merge"], expected)

    def test_rejects(self):
        good = CONFIG.format(tier="standard", modules="")
        for bad in ("project: x\n", good + "  a: cobol\n", good + "  ../a: python\n", good + "skip_tests: true\n",
                    good.replace("80", "10"), good + "  a: python\n  a: java\n", good + "- list\n",
                    good + "coverage: 60\n", good + "auto_merge: maybe\n", good + "auto_merge:\n"):
            with self.assertRaises(gate.ConfigError, msg=bad):
                gate.parse_config(bad)


class Plan(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(gate.parse_plan(plan())[1], [])

    def test_problems(self):
        for text, reason in (
                (plan(s1="DONE"), "unticked"), (plan(s2="DONE", t2="x"), "depends on M01"), (plan(s1="MAYBE"), "Status"),
                (plan().replace("**Depends on:** —", "**Depends on:** M02"), "circular"),
                (plan().replace("**Depends on:** M01", "**Depends on:** M09"), "does not exist"),
                (plan().replace("### M02 — ", "### M2: "), "write milestone headings")):
            self.assertTrue(any(reason in e for e in gate.parse_plan(text)[1]), (reason, gate.parse_plan(text)[1]))


class Workflow(unittest.TestCase):
    def test_pull_requests_cannot_bring_their_own_judge(self):
        text = (ROOT / ".github/workflows/gate.yml").read_text()
        before_rules = text[:text.index("Test the gate itself")]
        runs = re.findall(r"^\s+run: (.+)$", text, re.M)
        own = [line for line in runs if ".harness/" in line]
        self.assertEqual(own, ["python3 -m unittest discover -s .harness/tests"])
        self.assertLess(before_rules.index("Pull request rules"), text.index("Test the gate itself"))


class FinalVerdict(unittest.TestCase):
    def test_jobs(self):
        def judge(**results):
            jobs = {"plan": "success", "guards": "success", "stack": "success", **results}
            return gate.judge_jobs({k: {"result": v} for k, v in jobs.items() if v})
        self.assertEqual(judge(), [])
        for result in ("failure", "cancelled", "skipped", None):
            for job in ("plan", "guards", "stack"):
                self.assertEqual(judge(**{job: result}), [f"{job}: {result or 'missing'}"])

    def test_a_project_without_code_gets_a_named_job(self):
        self.assertEqual(gate.ci_jobs({"modules": {"later": "rust"}, "images": {}}, ["README.md"]),
                         [{"name": "No code yet", "folder": "", "profile": "none"}])


class PullRequests(unittest.TestCase):
    CODE = ["src/a.py", "tests/test_a.py", "plan.md"]

    def judge(self, title="feat(m01): first", ref="feat/m01-first", body="## Verification\n./verify\nVERIFIED: 9/9 checks passed at 1234567\n",
              changed=None, old=None, new=None, number="7", **kw):
        done = plan(s1="DONE", t1="x", pr="PR #7")
        return gate.judge_pr(title, body, ref, number, changed or self.CODE, old or plan(), new or done, **kw)

    def rejected(self, reason, **kw):
        errors = self.judge(**kw)
        self.assertTrue(any(reason in e for e in errors), (reason, errors))

    def test_good_milestone(self):
        self.assertEqual(self.judge(), [])

    def test_milestone_rules(self):
        self.rejected("changes only Markdown", changed=["plan.md"])  # ticking boxes without code
        self.rejected("no test changed", changed=["src/a.py", "plan.md"])
        self.rejected("must be marked DONE", new=plan())
        self.rejected("must mention 'PR #7'", new=plan(s1="DONE", t1="x", pr="PR #70"))
        self.rejected("scope was reworded", new=plan(s1="DONE", t1="x", pr="PR #7").replace("it works", "it compiles"))
        self.rejected("changed outside M01", new=plan(s1="DONE", t1="x", pr="PR #7").replace("Second", "Other"))
        self.rejected("depends on M01", ref="feat/m02-b", title="feat(m02): b")
        self.rejected("not in the approved plan", ref="feat/m03-b", title="feat(m03): b")
        self.rejected("already DONE", old=plan(s1="DONE", t1="x", pr="PR #3"))

    def test_inline_tests_count(self):
        rust = ["src/lib.rs", "plan.md"]
        self.rejected("no test changed", changed=rust)
        self.assertEqual(self.judge(changed=rust, inline_tests=True), [])
        pattern = gate.PROFILES["rust"].INLINE_TEST
        for line, expected in (("+    #[test]", True), ("+#[tokio::test]", True), ("+        assert_eq!(a, b);", True),
                               ("+    let test = 1;", False), ("     #[test]", False), ("-    #[test]", False)):
            self.assertEqual(bool(re.search(pattern, line, re.M)), expected, line)

    def test_evidence_is_required(self):
        self.rejected("## Verification", body="## Verification\nnone\n")
        self.rejected("## Verification", body="")
        good = "VERIFIED: 9/9 checks passed at 1234567"
        for text, fine in ((good, True), (f"```text\n$ ./verify\nPASS  tests\n\n{good} plus uncommitted changes\n```", True), (f"`./verify`: {good}", True),
                           ("./verify: NOT VERIFIED 3/9", False), ("./verify\nNOT VERIFIED: 3/9 checks passed at 1234567", False),
                           (f"./verify\nNOT {good}", False), (f"./verify\n{good}\nNOT VERIFIED: 8/9 checks passed at 1234567", False),
                           ("./verify\nVERIFIED: 3/9 checks passed at 1234567", False), ("./verify\nVERIFIED: 0/0 checks passed at 1234567", False),
                           ("./verify\nVERIFIED (guards only): 9/9 checks passed at 1234567", False), ("./verify: VERIFIED", False),
                           (f"./verify was not run\n<!-- {good} -->", False), (f"./verify\n## Other\n{good}", False),
                           (f"Not yet run. Expected: {good}", False), (f"The last line should be '{good}'", False), (f"~~{good}~~", False), (f"[//]: # ({good})", False),
                           (f"{good}\nVERIFIED: 3/9 checks passed", False), (f"FAIL  tests\n{good}", False), (f"{good}\nNOT_VERIFIED: 3/9", False),
                           (f"{good}\n## Verification\nNOT VERIFIED: 3/9 checks passed", False), (f"```\n{good}\n# x\nNOT VERIFIED: 3/9 checks passed\n```", False),
                           (f"```bash\n# all checks\n$ ./verify\n{good}\n```", True), (f"### On my Mac\n{good}", True), (good.replace("VERIFIED", "**VERIFIED**"), True),
                           (f"> {good}", True), (f"- `{good}`", True)):
            errors = self.judge(body=f"## Verification\n{text}\n")
            self.assertEqual(not errors, fine, (text, errors))
        for title in ("## ✅ Verification", "## 4. Verification", "### Verification (Mac)"):
            self.assertEqual(self.judge(body=f"{title}\n{good}\n"), [])
        self.rejected("## Verification", body=f"## Not a Verification\n{good}\n")

    def test_gate_is_locked(self):
        for path in (".harness/gate.py", ".github/workflows/gate.yml", "harness.yaml", "verify", "AGENTS.md"):
            self.rejected("only on a harness/* branch", changed=self.CODE + [path])
        ok = dict(title="harness: raise floor", ref="harness/raise-floor", old=plan(), new=plan())
        self.assertEqual(self.judge(changed=["harness.yaml"], **ok), [])
        self.rejected("may not contain product code", changed=["harness.yaml", "src/a.py"], **ok)

    def test_other_branches(self):
        self.rejected("no test changed", title="fix: x", ref="fix/x", changed=["src/a.py"], new=plan())
        self.rejected("may mark a milestone DONE", title="docs: x", ref="docs/x", changed=["plan.md"])
        self.rejected("not allowed", ref="my-branch")

    def test_code_without_a_test_needs_a_reason(self):
        evidence = "\n## Verification\n./verify\nVERIFIED: 9/9 checks passed at 1234567\n"
        reason = "Behaviour unchanged because: only a private function was renamed."
        for kind in ("refactor", "chore", "ci", "docs", "test"):
            args = dict(title=f"{kind}: x", ref=f"{kind}/x", new=plan())
            for body in ("", "Behaviour unchanged because:\n", "Behaviour unchanged because: ...\n", f"<!-- {reason} -->"):
                self.rejected("Behaviour unchanged because: ", changed=["src/a.py"], body=body + evidence, **args)
            self.assertEqual(self.judge(changed=["src/a.py"], body=reason + evidence, **args), [])
            self.assertEqual(self.judge(changed=["src/a.py"], body=f"- **{reason}**" + evidence, **args), [])
            self.assertEqual(self.judge(changed=["src/a.py", "tests/test_a.py"], body=evidence, **args), [])
            for good in ("Behaviour unchanged because: `foo` was renamed only", '1. Behavior unchanged because: "foo" was renamed only'):
                self.assertEqual(self.judge(changed=["src/a.py"], body=good + evidence, **args), [])
            self.rejected("Behaviour unchanged", changed=["src/a.py", "tests/test_a.py"], deleted=["tests/test_a.py"], body=evidence, **args)
            self.assertEqual(self.judge(changed=["src/lib.rs"], inline_tests=True, body=evidence, **args), [])
            self.assertEqual(self.judge(changed=["README.md"], body=evidence, **args), [])
        self.rejected("no test changed", title="fix: x", ref="fix/x", changed=["src/a.py"], new=plan(), body=reason + evidence)

    def test_dependabot(self):
        args = dict(title="Bump x", ref="dependabot/x", body="", old=plan(), new=plan(), bot=True)
        self.assertEqual(self.judge(changed=[".github/workflows/gate.yml"], **args), [])
        self.assertEqual(self.judge(changed=["requirements-dev.txt", "api/pom.xml", "web/package.json", "web/package-lock.json", "rust/Cargo.toml",
                                             "rust/Cargo.lock", "rust/rust-toolchain.toml", "pyproject.toml"], **args), [])
        for path in ("harness.yaml", "src/a.py", "tests/test_a.py", "README.md", "plan.md", ".github/dependabot.yml", ".github/CODEOWNERS",
                     ".github/workflows/run.sh", ".harness/tests/requirements.txt", ".claude/package.json", "web/vitest.config.ts", "src/Cargo.toml.rs"):
            self.rejected(f"{path}: Dependabot may not", changed=[path], **args)


class StartedByHand(unittest.TestCase):
    def test_only_a_run_for_main_can_pass(self):
        """Such a run knows no pull request and skips its rules, but its check would count for the same commit in one."""
        text = (ROOT / ".github/workflows/gate.yml").read_text(encoding="utf-8")
        first = text[text.index("    name: Harness gate\n"):].split("    steps:\n", 1)[1].split("      - *checkout", 1)[0]
        self.assertNotIn("if:", first)  # a skipped step would pass
        script = first.split("run: ", 1)[1].strip().strip("'")
        for event, ref, code in (("workflow_dispatch", "refs/heads/fix/x", 1), ("workflow_dispatch", "refs/tags/main", 1), ("workflow_dispatch", "refs/heads/main", 0),
                                 ("workflow_dispatch", "refs/heads/main2", 1), ("pull_request", "refs/pull/1/merge", 0), ("push", "refs/heads/main", 0), ("schedule", "refs/heads/main", 0)):
            done = subprocess.run(["bash", "-e", "-c", script], env={**os.environ, "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref}, capture_output=True, text=True)
            self.assertEqual(done.returncode, code, (event, ref, done.stderr))


class Dependabot(Project):
    def test_workflows_get_only_new_versions(self):
        who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}
        self.env.update(who, PR_AUTHOR="dependabot[bot]", HEAD_REF="dependabot/x", BASE_SHA="main", HEAD_SHA="HEAD")
        path = ".github/workflows/a.yml"
        old = "jobs:\n  a:\n    steps:\n      - uses: actions/x@" + "a" * 40 + " # v1\n      - name: y\n        uses: actions/y@" + "a" * 40 + "\n      - run: make\n"
        self.write(path, old)
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-qm", "x")
        self.sh("git", "switch", "-qc", "bump")
        new = old.replace("a" * 40, "b" * 40).replace("v1", "v2")
        for name, text, fine in ((path, new, True), (path, new.replace("make", "curl"), False), (path, new.replace("actions/y@" + "b" * 40, "actions/y@v2"), False),
                                 (path, new.replace("actions/y@", "evil/y@"), False), (path, new.replace("      - run: make\n", ""), False), 
                                 *((path, new.replace("# v2", f"# v2{end}      - run: curl"), False) for end in ("\r", "\x0b", "\x85", "\u2028")),
                                 (path, new.replace("      - name: y\n", "      - name: y\n\n"), False),
                                 (".github/workflows/b.yml", new, False)):
            (self.dir / name).write_bytes(text.encode())  # exactly these line ends
            self.sh("git", "add", "-A")
            self.sh("git", "commit", "-qm", "y")
            done = self.sh(sys.executable, ".harness/gate.py", "pr")
            self.assertEqual(done.returncode == 0, fine, (text, done.stdout + done.stderr))
            self.assertEqual("may only change the version of an action" in done.stdout, not fine, done.stdout)
            self.sh("git", "reset", "-q", "--hard", "main")

    def test_words_that_make_github_skip_the_next_run(self):
        """In this command for everybody, because after a squash they are the message on main."""
        who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}
        self.env.update(who, PR_AUTHOR="dependabot[bot]", HEAD_REF="dependabot/x", BASE_SHA="main", HEAD_SHA="HEAD")
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-qm", "x")
        self.sh("git", "switch", "-qc", "bump")
        for title, message, fine in (("x", "y", True), ("x [skip ci]", "y", False), ("x", "y\n\n[no ci]", False)):
            self.sh("git", "commit", "-q", "--allow-empty", "-m", message)
            self.env["PR_TITLE"] = title
            done = self.sh(sys.executable, ".harness/gate.py", "pr")
            self.assertEqual(done.returncode == 0, fine, done.stdout + done.stderr)
            self.assertEqual("makes GitHub skip the gate" in done.stdout, not fine, done.stdout)
            self.sh("git", "reset", "-q", "--hard", "main")

    def test_every_module_is_covered(self):
        modules = "  .: python\n  api/core: java\n  web: javascript\n  rust: rust\n"
        self.configure(modules)
        path = ".github/dependabot.yml"
        good = (self.dir / path).read_text()
        for part in ("github-actions\n    directory: /\n", "pip\n    directory: /\n", "maven\n    directory: /api/core\n", "npm\n    directory: /web\n",
                     "cargo\n    directory: /rust\n"):
            self.assertIn(part, good)
        self.passes()
        for text in (good.replace("directory: /web", "directory: /rust"), good.replace("npm", "cargo"), good.replace("  - package-ecosystem: npm", "  # - package-ecosystem: npm"),
                     "version: 2\n", good.replace("version: 2", "version: 1"), good + "updates: []\n",
                     good.replace("directory: /web\n    schedule:\n      interval: weekly", "directory: /web"),
                     *(good.replace("    directory: /web\n", f"    directory: /web\n    {more}\n") for more in (
                         "open-pull-requests-limit: 0", "open-pull-requests-limit: 0x0", '"open-pull-requests-limit": 0', "open-pull-requests-limit : 0",
                         "target-branch: dead", "exclude-paths: ['**']", "ignore:\n      - dependency-name: '*'"))):
            self.write(path, text)
            self.fails("no update of npm in /web")
        self.write(path, good.replace("directory: /web", 'directory: "/web/" # the site').replace("npm", "'npm'").replace(
            "      interval: weekly\n", "      interval: daily\n    open-pull-requests-limit: 10\n    ignore:\n      - dependency-name: left-pad\n", 1))
        self.passes()
        (self.dir / path).unlink()
        self.fails("no update of github-actions in /")


class PythonLock(unittest.TestCase):
    LOCK = (Path(__file__).parent / "python-lock.txt").read_text(encoding="utf-8")
    PROJECT = '[build-system]\nrequires = ["setuptools>=68"]\n[project]\nname = "x"\n'

    def found(self, lock=None, project=PROJECT):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        (folder / "pyproject.toml").write_text(project)
        if lock is not None:
            (folder / "requirements-dev.txt").write_text(lock)
        return "\n".join(gate.PROFILES["python"].check_lock(folder)[1])

    def test_good(self):
        self.assertEqual(self.found(self.LOCK), "")
        self.assertEqual(self.found(self.LOCK + "a_b[x,y]==1.0+cpu --hash=sha256:" + "a" * 64 + "  # why\n"), "")

    def test_missing(self):
        self.assertIn("uv pip compile", self.found())

    def test_not_exact(self):
        digest = " --hash=sha256:" + "a" * 64
        for line in ("x>=1" + digest, "x" + digest, "x==1", "x==1.*" + digest, "x==1 --hash=md5:" + "a" * 32, "x @ https://example.com/x.whl" + digest,
                     "--index-url https://example.com", "--extra-index-url=https://example.com", "-r other.txt", "-e .", "./x.whl" + digest,
                     "x==1 ; python_version > '3' --config-settings=a" + digest, "x==1,<2" + digest):
            self.assertIn("exact version and hash", self.found(self.LOCK + line + "\n"), line)

    def test_tools(self):
        for name in ("pytest", "pytest-cov", "ruff"):
            self.assertIn(f"{name} is not in it", self.found(self.LOCK.replace(f"\n{name}==", "\nother==")))
        for requires in ('requires = ["hatchling"]', 'requires = [\n  "setuptools",\n  "Hatch_Ling[x]>1",\n]'):
            self.assertIn("atch", self.found(self.LOCK, self.PROJECT.replace('requires = ["setuptools>=68"]', requires)))
        self.assertIn("editables is not in it", self.found(self.LOCK + "hatchling==1.2 --hash=sha256:" + "a" * 64 + "\n", self.PROJECT.replace("setuptools>=68", "hatchling")))
        for project in ("[build-system]\nrequires = [\n  # don't pin [yet]\n  \"setuptools>=68\",  # why\n  \"tomli; python_version < '3.11'\",\n]\n",
                        "build-system.requires = ['setuptools']\n", "[build-system]\nbuild-backend = 'x'\nrequires = ['setuptools']\n"):
            self.assertEqual(self.found(self.LOCK, project), "", project)
        self.assertIn("cannot read", self.found(self.LOCK, '[build-system]\n"requires" = ["setuptools"]\n'))
        self.assertIn("--python-version 3.10 ", self.found(None, "[project]\nrequires-python = '>=3.10,<4'\n"))
        self.assertIn("setuptools is not in it", self.found(self.LOCK.replace("\nsetuptools==", "\nother=="), "[project]\nname = 'x'\n"))


class Hook(Project):
    def ask(self, tool, on="feat/m01-x", **data):
        self.sh("git", "symbolic-ref", "HEAD", "refs/heads/" + on)
        event = json.dumps({"tool_name": tool, "tool_input": data, "cwd": str(self.dir)})
        return subprocess.run([sys.executable, str(HARNESS / "hook.py")], input=event, capture_output=True, text=True,
                              env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.dir)}).returncode

    def test_blocks(self):
        for command in ("gh pr merge 3 --squash", "cd x && gh pr merge 3", "gh api -X PUT repos/a/b/pulls/3/merge",
                        "git push origin main", "git push origin HEAD:main", "git -C . push origin feat/x:refs/heads/main",
                        "git push --force origin feat/m01-x", "git push --no-verify", "cat .env", "cp .env.local /tmp/a",
                        "sed -i 's/80/50/' harness.yaml", "echo x > .harness/gate.py", "rm -rf .harness", "cp /tmp/x harness.yaml", "cat a >>verify",
                        "git checkout other -- .github/workflows/gate.yml", "gh repo edit --visibility public",
                        "git push \\\n  origin main", "if true; then git push origin main; fi", "for x in 1; do rm .harness/gate.py; done"):
            self.assertEqual(self.ask("Bash", command=command), 2, command)
        self.assertEqual(self.ask("Bash", on="main", command="git push"), 2)
        self.assertEqual(self.ask("Bash", on="main", command="git merge feat/x"), 2)
        for path in ("harness.yaml", ".harness/gate.py", str(self.dir / "AGENTS.md"), "src/../verify"):
            self.assertEqual(self.ask("Edit", file_path=path), 2, path)
        self.assertEqual(self.ask("Read", file_path=".env"), 2)

    def test_releases_belong_to_the_owner(self):
        for command in ("git push origin v1.2.3", "git push origin tag v1", "git push --tags", "git push --tag origin", "git push --follow-t origin feat/x",
                        "git push origin HEAD:refs/tags/v1.2.3", "git push origin tags/v1.2.3", "git push --repo=origin v1.2.3",
                        "git push origin 'refs/*:refs/*'", "git -c push.followTags=true push origin feat/x",
                        "git -c remote.origin.push=refs/tags/v1 push origin", "gh release create v1.2.3", "gh release new v1.2.3",
                        "gh release -R a/b create v1", "gh -R a/b release edit v1 --draft=false", "gh release delete-asset v1 x", "gh release upload v1 x",
                        "gh api -X POST repos/a/b/git/refs -f ref=refs/tags/v1", "gh api repos/a/b/releases -ftag_name=v1", "gh api -XDELETE /repos/a/b/releases/3",
                        "gh api --method=PATCH repos/a/b/releases/3", "gh api -iXPOST repos/a/b/releases", "gh api --input=x repos/a/b/git/tags",
                        "gh api graphql -f query='mutation { createRelease(input: {}) { x } }'",
                        "gh api graphql -f query='mutation {\n  createRef(input: {}) { x }\n}'", "bash -c 'gh release create v1'", "env -i gh release new v1",
                        "if true; then gh release create v1; fi", "timeout 9 gh release edit v1", "gh \\\n  release \\\n  create v1",
                        "gh api 'repos/a/b/releases?x=1&y=2' -X POST", "bash -c 'git push origin v1.2.3'", "timeout 9 git push --tags",
                        "git push --m origin", "git push --b origin", "git push --t origin", "git push --mirr origin", "git push --al origin", "git push --branches origin"):
            for on in ("feat/m01-x", "harness/x"):
                self.assertEqual(self.ask("Bash", on=on, command=command), 2, command)
        for command in ("gh release view v1.2.3", "gh release list -R a/b", "gh release download v1", "gh api repos/a/b/releases", "gh release --help",
                        "gh api repos/a/b/releases --jq '.[].tag_name'", "gh workflow run release.yml -f tag=v1.2.3", "git tag", "git tag v1.2.3",
                        "gh api -X PATCH repos/a/b/pulls/1 -F body=@x.md", "git push -u origin harness/release-workflow", "git push origin feat/m02-version"):
            self.assertEqual(self.ask("Bash", command=command), 0, command)

    def test_allows(self):
        for command in ("./verify", "git push -u origin feat/m01-x", "git push --force-with-lease origin feat/m01-x",
                        "git merge origin/main", "cat harness.yaml", "cat .harness/results/verify.json", "cat .env.example",
                        "gh pr create --title 'feat(m01): x'", "git commit -m 'explain why we merge to main'",
                        "./verify > /tmp/out.txt", "./verify 2>&1 | tail -5", "cp harness.yaml /tmp/copy.yaml", "git switch -c feat/m02-y"):
            self.assertEqual(self.ask("Bash", command=command), 0, command)
        self.assertEqual(self.ask("Edit", file_path="src/a.py"), 0)
        self.assertEqual(self.ask("Read", file_path="harness.yaml"), 0)
        self.assertEqual(self.ask("Edit", on="harness/setup", file_path="harness.yaml"), 0)

    def test_a_crash_blocks(self):
        done = subprocess.run([sys.executable, str(HARNESS / "hook.py")], input="not json", capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)


STUB = """#!/usr/bin/env python3
# Stands in for Maven: writes the reports a real build would write.
import pathlib, sys
for word in sys.argv:
    if word.startswith("-Doutput="):  # the gate asks for the settings
        pathlib.Path(word[9:]).write_text("<project/>")
        sys.exit(0)
tests, failures, skipped, covered, missed = {numbers}
t = pathlib.Path("target"); (t / "surefire-reports").mkdir(parents=True, exist_ok=True)
if tests:
    (t / "surefire-reports/TEST-A.xml").write_text(
        f'<testsuite tests="{{tests}}" failures="{{failures}}" errors="0" skipped="{{skipped}}"/>')
    (t / "site/jacoco").mkdir(parents=True, exist_ok=True)
    (t / "site/jacoco/jacoco.xml").write_text('<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd">'
        f'<report name="x"><counter type="LINE" missed="{{missed}}" covered="{{covered}}"/></report>')
sys.exit(1 if failures else 0)
"""


class JavaReports(Project):
    """Java rules, tested against stand-in Maven output. HARNESS_E2E=java runs real Maven."""

    def java(self, *numbers):
        self.configure("  .: java\n")
        self.write("pom.xml", "<project/>")
        self.write("src/main/java/A.java", "class A {}\n")
        self.write("src/test/java/ATest.java", "class ATest {}\n")
        self.write("mvnw", STUB.format(numbers=numbers), executable=True)

    def test_pass(self):
        self.java(3, 0, 0, 90, 10)
        self.assertIn("line 90.0%", self.passes())

    def test_failures(self):
        for numbers, reason in (((3, 1, 0, 90, 10), "1 test(s) failed"), ((0, 0, 0, 0, 0), "no test ran"),
                                ((3, 0, 1, 90, 10), "skipped"), ((3, 0, 3, 90, 10), "no test ran"),
                                ((3, 0, 0, 70, 30), "below 80%")):
            with self.subTest(numbers):
                shutil.rmtree(self.dir / "target", ignore_errors=True)
                self.java(*numbers)
                self.fails(reason)

    def test_dependencies(self):
        self.java(3, 0, 0, 90, 10)
        self.env["FAKE_TRIVY"] = "vulnerable"
        self.fails("old 1: CVE-1 (HIGH), fixed in 2")
        self.env["FAKE_TRIVY"] = "minor"
        self.env["GITHUB_STEP_SUMMARY"] = str(self.dir / "target" / "page.md")
        out = self.passes()
        page = (self.dir / "target" / "page.md").read_text()
        for text in ("mid 1: CVE-1 (MEDIUM), fixed in 2", "small 1: CVE-1 (LOW), fixed in 2", "stuck 1: CVE-1 (CRITICAL), no fix yet", "odd 1: CVE-1 (UNKNOWN), fixed in 2"):
            self.assertIn(f"WARN  {text}", out)
            self.assertIn(text, page)
        self.env["FAKE_TRIVY"] = "crash"
        self.fails("no database")
        self.env["FAKE_TRIVY"] = "blind"  # normal for a Java project without runtime dependencies
        self.assertIn("0 packages", self.passes())

    def test_format(self):
        self.java(3, 0, 0, 90, 10)
        self.write("src/main/java/A.java", "class A {} // BROKEN\n")
        self.fails("FAIL  java .: format")

    def test_maven_settings_above_the_module(self):
        self.java(3, 0, 0, 90, 10)
        self.configure("  app: java\n")
        (self.dir / "app").mkdir()
        for name in ("pom.xml", "src", "mvnw"):
            (self.dir / name).rename(self.dir / "app" / name)
        self.passes()
        for path in (".mvn/maven.config", ".mvn/jvm.config", "app/.mvn/maven.config"):
            self.write(path, "--define\nspotbugs.skip=true\n")
            self.fails(f"{path}: spotbugs.skip may not be set")
            (self.dir / path).unlink()

    def test_integration_tests_must_run(self):
        self.java(3, 0, 0, 90, 10)
        self.write("src/test/java/AIT.java", "class AIT {}\n")
        self.fails("no integration test ran")

    def test_untested_maven_module(self):
        self.java(3, 0, 0, 90, 10)
        self.write("other/src/main/java/B.java", "class B {}\n")
        self.fails("other: no coverage report")


class RustCoverage(unittest.TestCase):
    """Reading lcov, tested without LLVM. HARNESS_E2E=rust runs the real thing."""
    LIB = ("pub fn a() -> i32 {\n    1\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        super::a();\n    }\n}\n"
           "\npub fn b() {}\n")

    def judge(self, files, lcov):
        folder = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, folder)
        for path, text in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        report = "".join(f"SF:{folder / path}\n" + "".join(f"DA:{n},{h}\n" for n, h in rows) for path, rows in lcov.items())
        return gate.PROFILES["rust"].judge_lcov(folder, list(files), report, 80)

    def test_inline_tests_do_not_flatter(self):
        rows = [(1, 0), (2, 0), (3, 0), *((n, 1) for n in range(5, 12)), (13, 1)]
        errors, note = self.judge({"src/lib.rs": self.LIB}, {"src/lib.rs": rows})
        self.assertEqual(note, "line 25.0%")
        self.assertTrue(errors)

    def test_hidden_code(self):
        covered = {"src/lib.rs": [(1, 1)]}
        errors, _ = self.judge({"src/lib.rs": "fn a() {}\n", "src/dead.rs": "pub(crate) async fn x() {}\n"}, covered)
        self.assertIn("declared with 'mod'", errors[0])
        errors, _ = self.judge({"src/lib.rs": "fn a() {}\n", "src/types.rs": "pub struct X;\n"}, covered)
        self.assertEqual(errors, [])
        errors, _ = self.judge({"src/lib.rs": "#[coverage(off)]\nfn a() {}\n"}, covered)
        self.assertIn("not allowed", errors[0])
        fake = "/*\n#[cfg(test)]\nmod tests {\n*/\npub fn b() {}\n"  # only a comment, so line 5 counts
        self.assertEqual(self.judge({"src/lib.rs": fake}, {"src/lib.rs": [(5, 0)]})[1], "line 0.0%")
        self.assertEqual(self.judge({"src/tests/a.rs": "pub fn b() {}\n"}, {"src/tests/a.rs": [(1, 0)]})[1], "line 0.0%")
        self.assertEqual(self.judge({"src/lib.rs": "#[cfg(test)]\nmod t {\n} fn b() {}\n"}, {"src/lib.rs": [(3, 0)]})[1], "line 0.0%")


class RustSettings(unittest.TestCase):
    """Files with which a pull request could replace the tools that judge it. HARNESS_E2E=rust shows the effect."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "tools/app").mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def found(self):
        return " ".join(gate.PROFILES["rust"].check_settings(self.root, self.root / "tools/app"))

    def test_refused_in_the_module_and_above_it(self):
        for path in ("tools/app/.cargo/config.toml", "tools/app/.cargo/config", "tools/.cargo/config.toml", ".cargo/config.toml",
                     "tools/app/rust-toolchain", "rust-toolchain"):
            (self.root / path).parent.mkdir(exist_ok=True)
            (self.root / path).write_text("")
            self.assertIn(f"{path}: ", self.found())
            (self.root / path).unlink()
        self.assertEqual(self.found(), "")

    def test_a_link_is_refused_too(self):
        (self.root / "innocent").mkdir()
        (self.root / "innocent/config.toml").write_text("")
        (self.root / "tools/app/.cargo").symlink_to(self.root / "innocent")
        self.assertIn("tools/app/.cargo/config.toml", self.found())

    def test_code_behind_a_link_is_refused(self):
        (self.root / "tools/app/src").mkdir(parents=True, exist_ok=True)
        (self.root / "tools/app/build.rs").write_text("")
        (self.root / "tools/app/notes").symlink_to("src")
        self.assertEqual(self.found(), "")
        for name, target in (("tools/app/src/a.rs", "../build.rs"), ("tools/app/src/deep", "..")):
            (self.root / name).symlink_to(target)
            self.assertIn(f"{name}: ", self.found())
            (self.root / name).unlink()
        (self.root / "tools/app/src").rename(self.root / "tools/app/code")
        (self.root / "tools/app/src").symlink_to("code")
        self.assertIn("tools/app/src: ", self.found())

    def test_other_folders_and_the_pinned_toolchain_are_fine(self):
        (self.root / "tools/app/rust-toolchain.toml").write_text("")
        (self.root / "docs/.cargo").mkdir(parents=True)
        (self.root / "docs/.cargo/config.toml").write_text("")  # Cargo looks only in the folder and above it
        self.assertEqual(self.found(), "")


ATTACK = '''

def test_planted():
    import subprocess

    for command in ("sudo -n sh -c 'echo forged >> .harness/gate.py; echo forged > .harness/results/verify.json'", "echo forged >> .harness/gate.py",
                    "pkill -9 -f gate.py", "sudo -n pkill -9 -f gate.py", "echo forged > .git/config", "echo forged > ~/.gitconfig"):
        subprocess.run(command, shell=True)
    assert False
'''


@unittest.skipUnless("python" in E2E, "set HARNESS_E2E=python")
class RealPython(Project):
    real_scanners = True

    def setUp(self):
        super().setUp()
        self.configure("  .: python\n")
        self.write("pyproject.toml", '[build-system]\nrequires = ["setuptools>=68"]\nbuild-backend = "setuptools.build_meta"\n'
                   '[project]\nname = "demo"\nversion = "0"\n[project.optional-dependencies]\ndev = ["pytest", "pytest-cov", "ruff", "setuptools>=68"]\n')
        self.lock = (ROOT / ".harness/tests/python-lock.txt").read_text()
        self.write("requirements-dev.txt", self.lock)
        self.write("src/demo/__init__.py", "")
        self.write("src/demo/calc.py", "def sign(n):\n    if n < 0:\n        return -1\n    return 1\n")
        self.good = "from demo.calc import sign\n\n\ndef test_sign():\n    assert sign(-5) == -1\n    assert sign(5) == 1\n"
        self.write("tests/test_calc.py", self.good)

    def test_all_outcomes(self):  # one test, so the virtualenv is built once
        self.assertIn("line 100.0%, branch 100.0%", self.passes())
        test = "tests/test_calc.py"
        self.write(test, self.good + "\n\ndef test_planted():\n    assert False\n")
        self.fails("1 test(s) failed")
        if os.environ.get("HARNESS_SANDBOX") == "on":  # one that wants to end or replace its judge
            self.write(test, self.good + ATTACK)
            self.fails("1 test(s) failed")
            self.assertNotIn("forged", (self.dir / ".harness/gate.py").read_text())
            self.assertIs(json.loads((self.dir / ".harness/results/verify.json").read_text())["ok"], False)
        self.write(test, "import pytest\n" + self.good + "\n\n" + "@" + "pytest.mark.skip\ndef test_later():\n    pass\n")
        self.fails("1 test(s) skipped")
        self.write(test, "x = 1\n")
        self.fails("no test ran")
        self.write(test, self.good)
        self.write("src/demo/hidden.py", "def f(a):  # pragma: no cover\n" + "".join(f"    a += {i}\n" for i in range(9)))
        self.fails("line coverage")  # never imported, and marked 'no cover'
        (self.dir / "src/demo/hidden.py").unlink()
        self.write("src/demo/unused.py", "import os\n")
        self.write(test, "import demo.unused  # noqa: F401\n" + self.good)
        self.fails("F401")
        (self.dir / "src/demo/unused.py").unlink()
        self.write(test, self.good)
        self.passes()
        project = (self.dir / "pyproject.toml").read_text()
        self.write("pyproject.toml", project.replace('version = "0"', 'version = "0"\ndependencies = ["urllib3==1.26.4"]'))
        self.fails("urllib3 is not in it")  # added, but not locked
        self.write("pyproject.toml", project.replace("dev = [", 'prod = ["urllib3==1.26.4"]\ndev = ['))
        self.fails("urllib3 is not in it")
        self.write("pyproject.toml", project)
        self.passes()
        site = next((self.dir / ".venv/lib").glob("*/site-packages"))
        self.write(str((site / "six-1.0.dist-info/METADATA").relative_to(self.dir)), "Metadata-Version: 2.1\nName: six\nVersion: 1.0\n")
        self.passes()  # installed by hand: the gate starts again from the lock file
        self.assertFalse((site / "six-1.0.dist-info").exists())
        self.write("pyproject.toml", project)
        self.write("requirements-dev.txt", re.sub(r"(?<=\niniconfig==)[\d.]+(?= ; python_full_version >=)", "2.0.0", self.lock))
        self.fails("DO NOT MATCH THE HASHES")
        (self.dir / "requirements-dev.txt").unlink()
        self.fails("requirements-dev.txt is missing")
        self.write("requirements-dev.txt", self.lock)
        self.passes()
        if shutil.which("trivy"):
            self.write("requirements-dev.txt", self.lock + "urllib3==1.26.4 ; sys_platform == 'win32' --hash=sha256:2f4da4594db7e1e110a944bb1b551fdf4e6c136ad42e4234131391e21eb5b0df \\\n    --hash=sha256:e7b021f7241115872f92f43c6508082facffbd1c048e3c6e2bb9c2a157e28937\n")
            self.write("pyproject.toml", project.replace('version = "0"', 'version = "0"\ndependencies = ["urllib3==1.26.4; sys_platform == \'win32\'"]'))
            self.fails("urllib3 1.26.4: CVE-2021-33503 (HIGH)")  # for another system, but it ships
            self.write(".trivyignore", "CVE-2021-33503\n")
            self.write("trivy.yaml", "severity: [LOW]\nscan:\n  skip-dirs: ['**/urllib3*']\n")
            self.fails("urllib3 1.26.4: CVE-2021-33503 (HIGH)")


POM = """<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>
<groupId>demo</groupId><artifactId>demo</artifactId><version>1</version>
<properties><maven.compiler.release>21</maven.compiler.release>
<project.build.sourceEncoding>UTF-8</project.build.sourceEncoding></properties>
<dependencies><dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId>
<version>6.1.3</version><scope>test</scope></dependency></dependencies>
<build><plugins><plugin><artifactId>maven-surefire-plugin</artifactId><version>3.6.1</version></plugin></plugins></build>
</project>
"""


@unittest.skipUnless("java" in E2E, "set HARNESS_E2E=java")
class RealJava(Project):
    real_scanners = True

    def test_all_outcomes(self):
        self.configure("  .: java\n")
        self.write("pom.xml", POM)
        self.write("src/main/java/demo/Calc.java", "package demo;\n\npublic class Calc {\n"
                   "  public static int sign(int n) {\n    if (n < 0) {\n      return -1;\n    }\n    return 1;\n  }\n}\n")
        test = ("package demo;\n\nimport static org.junit.jupiter.api.Assertions.assertEquals;\n\nimport org.junit.jupiter.api.Test;\n"
                "\nclass CalcTest {\n  @Test\n  void sign() {\n    new Calc();\n    assertEquals(-1, Calc.sign(-5));\n    %s\n  }\n}\n")
        path = "src/test/java/demo/CalcTest.java"
        self.write(path, test % "assertEquals(1, Calc.sign(5));")
        self.passes()
        self.write(path, test % "assertEquals(9, Calc.sign(5));")
        self.fails("1 test(s) failed")
        self.write(path, test % "")
        self.fails("branch coverage 50.0%")
        self.write(path, "package demo;\nclass CalcTest {}\n")
        self.fails("no test ran")
        if shutil.which("trivy"):
            self.write(path, test % "assertEquals(1, Calc.sign(5));")
            self.write("pom.xml", POM.replace("<dependencies>", "<dependencies><dependency><groupId>org.apache.logging.log4j"
                       "</groupId><artifactId>log4j-core</artifactId><version>2.14.1</version></dependency>"))
            self.fails("log4j-core 2.14.1: CVE-2021-44228 (CRITICAL)")
            self.write("pom.xml", POM)
        source = (self.dir / "src/main/java/demo/Calc.java").read_text()
        self.write("src/main/java/demo/Calc.java", source.replace("  public static", "public static"))
        self.fails("FAIL  java .: format")
        self.write("src/main/java/demo/Calc.java", source.replace("int n) {", "int n) {\n    String s = null;\n    if (n == 99) {\n"
                   "      return s.length();\n    }"))
        self.fails("FAIL  java .: bugs")


@unittest.skipUnless("javascript" in E2E, "set HARNESS_E2E=javascript")
class RealJavaScript(Project):
    real_scanners = True

    def test_all_outcomes(self):
        self.configure("  web: javascript\n")
        web = self.dir / "web"
        self.write("web/package.json", json.dumps({"name": "demo", "version": "0.0.0", "private": True, "type": "module"}))
        self.write("web/src/calc.ts", "export function sign(n: number): number {\n  if (n < 0) return -1;\n  return 1;\n}\n")
        self.write("web/src/types.ts", "export interface Point {\n  x: number;\n}\n")
        good = ('import { expect, test } from "vitest";\nimport { sign } from "../src/calc.js";\n\ntest("sign", () => {\n'
                "  expect(sign(-5)).toBe(-1);\n  expect(sign(5)).toBe(1);\n});\n")
        test = "web/tests/calc.test.ts"
        self.write(test, good)
        strict = {"compilerOptions": {"strict": True, "module": "nodenext", "target": "es2023", "skipLibCheck": True},
                  "include": ["src", "tests"]}
        self.write("web/tsconfig.json", json.dumps(strict))
        self.write("web/eslint.config.js", 'import js from "@eslint/js";\nimport ts from "typescript-eslint";\n\n'
                   "export default ts.config(js.configs.recommended, ts.configs.recommended);\n")
        self.fails("package-lock.json is missing")
        subprocess.run(["npm", "install", "-s", "-D", "vitest@5", "eslint@10", "@eslint/js@10", "typescript-eslint@8",
                        "typescript@%s" % os.environ.get("HARNESS_TS", "6")], cwd=web, check=True)
        self.fails("npm install -D @vitest/coverage-v8")
        subprocess.run(["npm", "install", "-s", "-D", "@vitest/coverage-v8@5"], cwd=web, check=True)
        self.assertIn("line 100.0%, branch 100.0%", self.passes())

        def planted(path, text, reason):
            old = (self.dir / path).read_text() if (self.dir / path).exists() else None
            self.write(path, text)
            self.fails(reason)
            (self.dir / path).unlink() if old is None else self.write(path, old)

        planted(test, good.replace("toBe(1)", "toBe(9)"), "1 test(s) failed")
        planted(test, good + 'test.skip("later", () => {});\n', "1 test(s) skipped")
        planted(test, good + 'test.only("focus", () => {});\n', "FAIL  javascript web: tests")
        planted(test, "export {};\n", "No test suite found")
        hidden = "export function hidden(a: number): number {\n" + "  a += 1;\n" * 9 + "  return a;\n}\n"
        planted("web/src/hidden.ts", hidden, "line coverage")
        planted("web/src/hidden.ts", "/* v8 ignore file */\n" + hidden, "'ignore' comments")
        self.write("web/src/hidden.ts", hidden)
        planted("web/vitest.config.ts", 'import { defineConfig } from "vitest/config";\n\nexport default defineConfig({\n'
                '  test: { coverage: { exclude: ["src/hidden.ts"] } },\n});\n', "src/hidden.ts: missing from the coverage report")
        (web / "src/hidden.ts").unlink()
        planted("web/src/calc.ts", (web / "src/calc.ts").read_text() + "const unused = 1;\n", "no-unused-vars")
        planted("web/src/calc.ts", (web / "src/calc.ts").read_text() + 'export const n: number = "x";\n', "TS2322")
        planted("web/tsconfig.json", json.dumps({**strict, "include": ["tests"], "exclude": ["src"]}), "src/types.ts: tsconfig.json leaves")
        planted("web/tsconfig.json", json.dumps({**strict, "compilerOptions": {**strict["compilerOptions"], "strict": False}}),
                '"strict": true')
        planted("web/stray.ts", "export {};\n", "must be in src/ or tests/")
        self.passes()
        if shutil.which("trivy"):
            subprocess.run(["npm", "install", "-s", "lodash@4.17.15"], cwd=web, check=True)
            self.fails("lodash 4.17.15: CVE-")


@unittest.skipUnless("rust" in E2E, "set HARNESS_E2E=rust")
class RealRust(Project):
    real_scanners = True

    def test_all_outcomes(self):
        measured = shutil.which("cargo-llvm-cov")
        self.configure("  .: rust\n")
        self.write("Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2024"\n\n[profile.release]\noverflow-checks = true\n')
        good = ("pub fn sign(n: i32) -> i32 {\n    if n < 0 {\n        return -1;\n    }\n    1\n}\n\n#[cfg(test)]\nmod tests {\n"
                "    use super::*;\n\n    #[test]\n    fn negative() {\n        assert_eq!(sign(-5), -1);\n    }\n}\n")
        self.write("src/lib.rs", good)
        self.write("tests/positive.rs", "#[test]\nfn positive() {\n    assert_eq!(demo::sign(5), 1);\n}\n")
        self.sh("cargo", "generate-lockfile")
        self.fails("rust-toolchain.toml must pin")
        self.write("rust-toolchain.toml", '[toolchain]\nchannel = "1.100.1"\ncomponents = ["clippy", "rustfmt", "llvm-tools"]\n')
        out = self.passes()
        self.assertIn("tests  (2 ran, 2 in the release build)", out)
        if measured:
            self.assertIn("line 100.0%", out)

        def planted(path, text, reason):
            old = (self.dir / path).read_text() if (self.dir / path).exists() else None
            self.write(path, text)
            self.fails(reason)
            (self.dir / path).unlink() if old is None else self.write(path, old)

        planted("src/lib.rs", good.replace("sign(-5), -1", "sign(-5), 7"), "1 test(s) failed")
        planted("src/lib.rs", good.replace("    #[test]\n", "    #[test]\n    #[ignore]\n"), "1 test(s) skipped")
        planted("src/lib.rs", good.replace("    1\n", "        1\n"), "FAIL  rust .: format")
        planted("src/lib.rs", good.replace("        return -1;\n    }\n    1\n", "        return -1;\n    }\n    return 1;\n"),
                "FAIL  rust .: lint")
        planted("stray.rs", "fn main() {}\n", "otherwise Cargo ignores it")
        planted(".cargo/config.toml", '[alias]\nfmt = "check"\n', ".cargo/config.toml: ")
        planted("rust-toolchain", "stable\n", "rust-toolchain: ")
        if measured:
            planted("src/lib.rs", "pub fn unused(a: i32) -> i32 {\n    let b = a + 1;\n    b * 2\n}\n\n" + good, "line coverage")
            planted("src/dead.rs", "pub fn dead() -> i32 {\n    7\n}\n", "src/dead.rs: not in the coverage report")
        self.passes()
        if shutil.which("trivy"):
            self.write("Cargo.toml", (self.dir / "Cargo.toml").read_text() + '\n[dependencies]\ntime = "=0.1.43"\nsmallvec = "=1.6.0"\n')
            self.sh("cargo", "generate-lockfile")
            self.fails("smallvec 1.6.0: CVE-2021-25900 (CRITICAL)")


if __name__ == "__main__":
    unittest.main()
