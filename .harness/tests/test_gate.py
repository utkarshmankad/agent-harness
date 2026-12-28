"""Tests for the gate. Fast by default; HARNESS_E2E=python,java also builds real projects."""
import json
import os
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
# Stands in for trivy and actionlint. E2E tests use the real ones.
import json, os, sys
if "trivy" in sys.argv[0]:
    vulns = [{"PkgName": "old", "InstalledVersion": "1", "VulnerabilityID": "CVE-1", "Severity": "HIGH", "FixedVersion": "2"}]
    mode = os.environ.get("FAKE_TRIVY", "ok")
    if mode == "crash": sys.exit("no database")
    report = {"Results": [{"Packages": [] if mode == "blind" else [{}], "Vulnerabilities": vulns if mode == "vulnerable" else None}]}
    open(sys.argv[sys.argv.index("--output") + 1], "w").write(json.dumps(report))
elif "BROKEN" in "".join(open(p).read() for p in sys.argv[2:]): sys.exit("x.yml:1: broken workflow")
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
            for name in ("trivy", "actionlint"):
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

    def verify(self):
        done = self.sh("./verify")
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
        self.write("web/app.ts", "export {}\n")
        self.fails("no profile can test .ts")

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
        self.fails("broken workflow")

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


class Config(unittest.TestCase):
    def test_reads(self):
        cfg = gate.parse_config(CONFIG.format(tier="light", modules="  .: python # note\n  api/v1: java\n"))
        self.assertEqual(cfg["modules"], {".": "python", "api/v1": "java"})

    def test_rejects(self):
        good = CONFIG.format(tier="standard", modules="")
        for bad in ("project: x\n", good + "  a: cobol\n", good + "  ../a: python\n", good + "skip_tests: true\n",
                    good.replace("80", "10"), good + "  a: python\n  a: java\n", good + "- list\n",
                    good + "coverage: 60\n"):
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


class PullRequests(unittest.TestCase):
    CODE = ["src/a.py", "tests/test_a.py", "plan.md"]

    def judge(self, title="feat(m01): first", ref="feat/m01-first", body="## Verification\n./verify: VERIFIED 9/9\n",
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

    def test_evidence_is_required(self):
        self.rejected("## Verification", body="## Verification\nnone\n")
        self.rejected("## Verification", body="")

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

    def test_dependabot(self):
        args = dict(title="Bump x", ref="dependabot/x", body="", old=plan(), new=plan(), bot=True)
        self.assertEqual(self.judge(changed=[".github/workflows/gate.yml"], **args), [])
        self.rejected("Dependabot may not", changed=["harness.yaml"], **args)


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
                        "git checkout other -- .github/workflows/gate.yml", "gh repo edit --visibility public"):
            self.assertEqual(self.ask("Bash", command=command), 2, command)
        self.assertEqual(self.ask("Bash", on="main", command="git push"), 2)
        self.assertEqual(self.ask("Bash", on="main", command="git merge feat/x"), 2)
        for path in ("harness.yaml", ".harness/gate.py", str(self.dir / "AGENTS.md"), "src/../verify"):
            self.assertEqual(self.ask("Edit", file_path=path), 2, path)
        self.assertEqual(self.ask("Read", file_path=".env"), 2)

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
        self.env["FAKE_TRIVY"] = "crash"
        self.fails("no database")
        self.env["FAKE_TRIVY"] = "blind"  # normal for a Java project without runtime dependencies
        self.assertIn("0 packages", self.passes())

    def test_integration_tests_must_run(self):
        self.java(3, 0, 0, 90, 10)
        self.write("src/test/java/AIT.java", "class AIT {}\n")
        self.fails("no integration test ran")

    def test_untested_maven_module(self):
        self.java(3, 0, 0, 90, 10)
        self.write("other/src/main/java/B.java", "class B {}\n")
        self.fails("other: no coverage report")


@unittest.skipUnless("python" in E2E, "set HARNESS_E2E=python")
class RealPython(Project):
    real_scanners = True

    def setUp(self):
        super().setUp()
        self.configure("  .: python\n")
        self.write("pyproject.toml", '[build-system]\nrequires = ["setuptools>=68"]\nbuild-backend = "setuptools.build_meta"\n'
                   '[project]\nname = "demo"\nversion = "0"\n[project.optional-dependencies]\ndev = []\n')
        self.write("src/demo/__init__.py", "")
        self.write("src/demo/calc.py", "def sign(n):\n    if n < 0:\n        return -1\n    return 1\n")
        self.good = "from demo.calc import sign\n\n\ndef test_sign():\n    assert sign(-5) == -1\n    assert sign(5) == 1\n"
        self.write("tests/test_calc.py", self.good)

    def test_all_outcomes(self):  # one test, so the virtualenv is built once
        self.assertIn("line 100.0%, branch 100.0%", self.passes())
        test = "tests/test_calc.py"
        self.write(test, self.good + "\n\ndef test_planted():\n    assert False\n")
        self.fails("1 test(s) failed")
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
        if shutil.which("trivy"):
            project = (self.dir / "pyproject.toml").read_text()
            self.write("pyproject.toml", project.replace('version = "0"', 'version = "0"\ndependencies = ["urllib3==1.26.4"]'))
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
        self.write("src/main/java/demo/Calc.java", "package demo;\npublic class Calc {\n"
                   "  public static int sign(int n) {\n    if (n < 0) {\n      return -1;\n    }\n    return 1;\n  }\n}\n")
        test = ("package demo;\nimport static org.junit.jupiter.api.Assertions.assertEquals;\nimport org.junit.jupiter.api.Test;\n"
                "class CalcTest {\n  @Test void sign() {\n    new Calc();\n    assertEquals(-1, Calc.sign(-5));\n    %s\n  }\n}\n")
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


if __name__ == "__main__":
    unittest.main()
