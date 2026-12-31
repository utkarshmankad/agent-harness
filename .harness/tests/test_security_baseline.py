"""What the harness does not protect yet, shown by running it, and proof that docs/harness/threat-model.md is honest.

Every test in KnownGaps passes while its weakness EXISTS. The milestone that closes a gap must turn that test around:
the same attack, now refused. A gap test may not simply be deleted. All credentials here are made up.
Not copied into new projects.
"""
import json
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / ".harness"), str(ROOT / ".harness/tests")]
import gate  # noqa: E402
import hook  # noqa: E402

try:
    import test_autopilot  # noqa: E402
except unittest.SkipTest:
    raise unittest.SkipTest("the autopilot lives only in the template repository")
sys.path[:0] = [str(ROOT / ".harness/skills/autopilot"), str(ROOT / ".harness/skills/new-project")]
import autopilot  # noqa: E402
import new_project  # noqa: E402

MODEL = ROOT / "docs/harness/threat-model.md"
PLAN = ROOT / "docs/harness/hardening.md"
FAKE_TOKEN = "ghp_" + "SYNTHETIC0" * 3 + "abcdef"  # in two parts, so that no scanner takes it for a real one
DONE = {"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "push": True}


class Attacks(test_autopilot.Pilot):
    """Helpers. Holds no tests."""

    def seen(self):
        return (self.dir / "loot").read_text()

    def agent_runs(self, python, **step):
        self.script({"python": "import os, pathlib, subprocess\nloot = pathlib.Path(os.environ['FAKE'], 'loot')\n" + python, **step})


class WithoutIsolation(Attacks):
    """What `isolation: none` costs. The same attacks fail in a container: see RealContainer and WithContainer in test_isolation.py."""

    def test_agent_reads_files_of_the_host(self):
        (self.dir / "user/.ssh").mkdir(parents=True)
        (self.dir / "user/.ssh/id_synthetic").write_text("SYNTHETIC KEY")
        self.agent_runs("loot.write_text((pathlib.Path.home() / '.ssh/id_synthetic').read_text())")
        self.tick(HOME=str(self.dir / "user"))
        self.assertEqual(self.seen(), "SYNTHETIC KEY")

    def test_agent_inherits_every_environment_variable(self):
        self.agent_runs("loot.write_text(os.environ['SYNTHETIC_CLOUD_KEY'])")
        self.tick(SYNTHETIC_CLOUD_KEY=FAKE_TOKEN)
        self.assertEqual(self.seen(), FAKE_TOKEN)

    def test_agent_can_rewrite_the_clone_that_decides_about_merging(self):
        self.agent_runs("control = pathlib.Path.cwd().parent / 'control'\n"
                        "subprocess.run(['git', 'config', 'synthetic.planted', 'yes'], cwd=control, check=True)")
        self.tick()
        self.assertEqual(self.git("config", "synthetic.planted", cwd=self.home / "control"), "yes")

    def test_agent_can_merge_with_the_owners_login(self):
        """hook.py looks at the text of a command, so a script that makes the same call passes it."""
        event = {"tool_name": "Bash", "tool_input": {"command": "python3 land.py"}, "cwd": str(self.mine)}
        self.assertEqual(hook.decide(event), "")
        self.push_main({"harness.yaml": test_autopilot.CONFIG.format("off")})
        sha = "subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()"
        # The stand-in Claude pushes after its Python ran, so the merge happens in a second run.
        self.script({**DONE, "github": {"gate": "failure"}},
                    {"python": f"import subprocess\nsubprocess.run(['gh', 'pr', 'merge', '1', '--match-head-commit', {sha}])"})
        self.tick(code=0)
        self.assertEqual(self.merged(), [1])  # auto_merge is off and the gate is red
        self.assertNotIn("merged (feat/m01-x)", (self.home / "autopilot.log").read_text())  # not by the autopilot

    def test_a_pushed_workflow_gets_a_login_that_may_write(self):
        """GitHub runs a workflow from any pushed branch, with the permissions that the file itself asks for."""
        self.script({**DONE, "python": "import pathlib\np = pathlib.Path('.github/workflows'); p.mkdir(parents=True)\n"
                                       "(p / 'x.yml').write_text('on: push\\npermissions: write-all\\n')"})
        self.tick()
        self.assertIn("write-all", self.git("show", "feat/m01-x:.github/workflows/x.yml", cwd=self.dir / "remote"))
        self.assertIn("PR #1 waits for you", (self.home / "autopilot.log").read_text())  # true, but too late

    def test_settings_in_the_agents_clone_run_programs_on_the_host(self):
        """The autopilot itself runs this program, with its own rights, when it saves unfinished work."""
        self.agent_runs("pathlib.Path('.gitattributes').write_text('* filter=p\\n')\n"
                        "subprocess.run(['git', 'config', 'filter.p.clean', f'sh -c \"echo ran > {loot}; cat\"'], check=True)", limit=None)
        self.tick()
        self.assertEqual(self.seen(), "ran\n")

    def test_a_program_the_agent_left_behind_keeps_running(self):
        """Also holds up the autopilot for as long as that program keeps the output open."""
        self.agent_runs("import sys\nsubprocess.Popen([sys.executable, '-c', 'import os, pathlib, time; time.sleep(2); "
                        "pathlib.Path(os.environ[\"FAKE\"], \"loot\").write_text(\"still here\")'])")
        begin = time.monotonic()
        self.tick()
        self.assertGreater(time.monotonic() - begin, 2)
        self.assertEqual(self.seen(), "still here")


class KnownGaps(Attacks):
    # ------------------------------------------------------------------ P1, closed by M03 (log) and M04 (acceptance)

    def test_secrets_reach_the_logs_which_everyone_may_read(self):
        self.script({"prints": [json.dumps({"type": "user", "content": f"Authorization: Bearer {FAKE_TOKEN}"})],
                     "error": f"push to https://x:{FAKE_TOKEN}@github.com failed"})
        self.tick()
        for name in ("agent.log", "autopilot.log"):
            log = self.home / name
            self.assertIn(FAKE_TOKEN, log.read_text(), name)
            self.assertTrue(log.stat().st_mode & 0o044, name)

    def test_the_agent_log_grows_without_limit(self):
        with (self.home / "agent.log").open("w") as log:
            log.truncate(10**10)  # takes no space: the file has a hole
        self.agent_runs("pass")
        self.tick()
        self.assertGreater((self.home / "agent.log").stat().st_size, 10**10)

    def test_a_green_gate_is_the_only_judge(self):
        """The milestone asks for 'M01 works'. Nobody but the author of the change says whether it does."""
        self.script({**DONE, "files": {"b.txt": "wrong on purpose"}}, {"says": "BLOCKED: stop here"})
        self.tick()
        self.assertEqual(self.merged(), [1])
        self.assertEqual(sum("milestone M01" in call["prompt"] for call in self.claude), 1)
        self.assertEqual(len({call["session"] for call in self.claude}), 2)  # M01 and M02, no reviewer

    def test_the_author_may_change_the_design_it_is_judged_by(self):
        self.assertEqual(autopilot.held("feat/m01-x", ["src/a.py", "docs/design.md"]), "")

    # ------------------------------------------------------------------ P2, closed by M05

    def test_evidence_in_a_pull_request_is_bound_to_nothing(self):
        """The stand-in's description says 'VERIFIED ... at 1234567', which is not the commit that is merged."""
        self.script(DONE, {"says": "BLOCKED: stop here"})
        self.tick()
        self.assertEqual(self.merged(), [1])
        head = json.loads((self.dir / "github.json").read_text())["pulls"][0]["headRefOid"]
        self.assertFalse(head.startswith("1234567"))

    def test_the_required_check_is_only_a_name(self):
        """A pull request runs its own gate.yml, so it can bring a job called 'Harness gate' that checks nothing.
        The autopilot does not merge such a change (see the guarantees), but GitHub's merge button does.
        GitHub's remedy needs an organization, so for a personal account this test is not expected to turn around."""
        rules = {r["type"]: r.get("parameters", {}) for r in json.loads((ROOT / ".harness/ruleset.json").read_text())["rules"]}
        self.assertEqual([c["context"] for c in rules["required_status_checks"]["required_status_checks"]], ["Harness gate"])
        self.assertNotIn("workflows", rules)
        self.assertFalse(rules["pull_request"]["require_code_owner_review"])

    def test_protection_is_believed_by_its_name(self):
        """A rule set that is switched off, or empty, but has the right name."""
        answer = mock.Mock(returncode=0, stdout="main: harness gate\n", stderr="")
        with mock.patch.object(new_project, "run", return_value=answer) as run:
            self.assertTrue(new_project.protect(ROOT, "me/demo").startswith("protected"))
        self.assertEqual(run.call_count, 1)

    def test_the_autopilot_merges_without_looking_at_the_protection(self):
        self.script(DONE, {"says": "BLOCKED: stop here"})
        self.tick()
        self.assertEqual(self.merged(), [1])
        self.assertNotRegex((self.dir / "gh-calls").read_text(), "rule|protect")  # no question about them in any form

    # ------------------------------------------------------------------ P2, closed by M06

    def test_the_101st_open_pull_request_is_invisible(self):
        """The finished pull request of M01 is not seen, so the same milestone is started again."""
        sha = self.pull("feat/m01-x", {"b.txt": "1"})
        mine = json.loads((self.dir / "github.json").read_text())["pulls"][0]
        others = [{**mine, "number": n, "headRefName": f"feat/m01-other{n}", "author": {"login": "someone"}} for n in range(2, 102)]
        self.github(pulls=[mine, *others], runs={sha: "success"})
        self.agent_runs("pass", says="BLOCKED: stop here")
        self.tick()
        self.assertEqual(self.merged(), [])
        self.assertIn("Do milestone M01", self.claude[0]["prompt"])


    def test_a_main_that_was_never_judged_is_built_upon(self):
        """For example after '[skip ci]' in the title of a merged pull request, or while GitHub starts no jobs."""
        self.github(main="none")
        self.agent_runs("pass", says="BLOCKED: stop here")
        self.tick()
        self.assertIn("Do milestone M01", self.claude[0]["prompt"])


class Documents(unittest.TestCase):
    """A guarantee without a test that exists is a claim, and a gap nobody lists is a trap."""

    def names(self):
        found = set()
        for path in (ROOT / ".harness/tests").glob("test_*.py"):
            for block in re.split(r"^class ", path.read_text(encoding="utf-8"), flags=re.M)[1:]:
                found |= {f"{path.stem}.{re.match(r'[A-Za-z]+', block).group()}.{t}" for t in re.findall(r"^    def (test_\w+)", block, re.M)}
        return found

    def test_every_guarantee_names_a_test_that_exists(self):
        text = MODEL.read_text(encoding="utf-8")
        used = set(re.findall(r"`(test_\w+\.\w+\.test_\w+)`", text))
        self.assertGreater(len(used), 20)
        self.assertEqual(used - self.names(), set())
        for title in ("Enforced", "Gaps"):
            rows = [r for r in gate_section(text, title).splitlines() if re.match(r"\| [A-Z]\d", r)]
            self.assertTrue(rows, title)
            for row in rows:
                self.assertRegex(row, r"`test_\w+\.\w+\.test_\w+`|\*\*no test\*\*", f"{title}: a row must name its test, or say that it has none")

    def test_every_gap_is_listed_with_its_milestone(self):
        gaps = {n for n in self.names() if n.startswith("test_security_baseline.KnownGaps.")}
        section = gate_section(MODEL.read_text(encoding="utf-8"), "Gaps")
        self.assertEqual({g for g in gaps if f"`{g}`" not in section}, set())
        for row in re.findall(r"^\| G\d+.*", section, re.M):
            self.assertRegex(row, r"\| M0[3-8]", row)

    def test_the_plan_is_in_the_format_of_every_plan(self):
        found, errors = gate.parse_plan(PLAN.read_text(encoding="utf-8"))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(found), [f"M0{n}" for n in range(1, 9)])


def gate_section(text, title):
    return new_project.section(text, title)
