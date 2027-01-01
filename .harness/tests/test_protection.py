"""What a merge must rest on: a gate run that belongs to this commit and this main, and rules that are really active.
Not copied into new projects."""
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / ".harness"), str(ROOT / ".harness/tests"), str(ROOT / ".harness/skills/new-project")]
import protection  # noqa: E402

try:
    import test_autopilot  # noqa: E402
except unittest.SkipTest:
    raise unittest.SkipTest("the autopilot lives only in the template repository")
import new_project  # noqa: E402

RULES = [{**r, "ruleset_id": 5} for r in json.loads((ROOT / ".harness/ruleset.json").read_text())["rules"]]
DONE = {"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "push": True}


def without(kind):
    return [r for r in copy.deepcopy(RULES) if r["type"] != kind]


def changed(kind, **parameters):
    rules = copy.deepcopy(RULES)
    next(r for r in rules if r["type"] == kind)["parameters"].update(parameters)
    return rules


WEAK = {
    "no rules at all, or all of them switched off": [],
    "no answer that makes sense": {"message": "odd"},
    "null": None,
    "a pull request rule that says nothing": changed("pull_request", required_approving_review_count=None),
    "nobody has to open a pull request": without("pull_request"),
    "main may be deleted": without("deletion"),
    "main may be rewritten": without("non_fast_forward"),
    "no check is required": without("required_status_checks"),
    "an old main is good enough": changed("required_status_checks", strict_required_status_checks_policy=False),
    "another check": changed("required_status_checks", required_status_checks=[{"context": "Lint", "integration_id": 15368}]),
    "a check that anybody may report": changed("required_status_checks", required_status_checks=[{"context": "Harness gate"}]),
    "a check from another app": changed("required_status_checks", required_status_checks=[{"context": "Harness gate", "integration_id": 1}]),
    "rules without their settings": [{"type": r["type"], "ruleset_id": 5} for r in RULES],
}


class Merging(test_autopilot.Pilot):
    def refused(self, why):
        self.script(DONE, {"says": "BLOCKED: stop here"})
        self.tick()
        self.assertEqual(self.merged(), [])
        log = (self.home / "autopilot.log").read_text()
        self.assertIn("PR #1 waits for you", log)
        self.assertIn(why, log)

    def test_a_merge_rests_on_a_run_that_is_written_down(self):
        self.script(DONE, {"says": "BLOCKED: stop here"})
        main = self.git("rev-parse", "main", cwd=self.dir / "remote")
        self.tick()
        self.assertEqual(self.merged(), [1])
        head = json.loads((self.dir / "github.json").read_text())["pulls"][0]["headRefOid"]
        self.assertIn(f"evidence: run 7 of .github/workflows/gate.yml, try 1, commit {head}, main {main}, harness 9.9.9", (self.home / "autopilot.log").read_text())

    def test_rules_that_are_weaker_or_unreadable_stop_every_merge(self):
        with mock.patch.object(protection.subprocess, "run") as run:
            run.side_effect = lambda argv, **_: mock.Mock(returncode=0, stdout=json.dumps(RULES if "branches" in argv[2] else {"current_user_can_bypass": "never"}), stderr="")
            self.assertEqual(protection.weaknesses("me/demo"), [])
            for name, rules in WEAK.items():
                with self.subTest(name):
                    run.side_effect = lambda argv, rules=rules, **_: mock.Mock(returncode=0, stdout=json.dumps(rules if "branches" in argv[2] else {"current_user_can_bypass": "never"}), stderr="")
                    self.assertTrue(protection.weaknesses("me/demo"))

    def test_main_without_a_rule(self):
        self.github(rules=without("required_status_checks"))
        self.refused("required_status_checks: no such rule is active")

    def test_a_login_that_may_bypass_the_rules(self):
        self.github(ruleset={"current_user_can_bypass": "always"})
        self.refused("this login may bypass it")

    def test_a_bypass_that_github_does_not_mention(self):
        self.github(ruleset={})
        self.refused("or GitHub does not say")

    def test_a_private_repository_on_the_free_plan(self):
        self.github(rules_error="Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)")
        self.refused("free plan protects main only in public repositories")

    def test_rules_that_may_not_be_read(self):
        self.github(rules_error="Resource not accessible by personal access token (HTTP 403)")
        self.refused("does not let this login read the rules")

    def test_a_network_error_is_tried_again(self):
        self.github(rules_error="Bad gateway (HTTP 502)")
        self.script(DONE, {"says": "BLOCKED: stop here"})
        self.tick()
        self.assertEqual((self.merged(), self.state["network_errors"]), ([], 1))
        self.github(rules_error="")
        self.tick()
        self.assertEqual(self.merged(), [1])

    def test_a_run_that_belongs_to_something_else(self):
        other = "1" * 40
        self.script(DONE, {"says": "BLOCKED: stop here"})
        self.github(gate="pending")
        self.tick()
        head = json.loads((self.dir / "github.json").read_text())["pulls"][0]["headRefOid"]
        main = self.git("rev-parse", "main", cwd=self.dir / "remote")
        for name, run in {"another main": {"display_title": f"PR 1 {head} into {other}"}, "another commit": {"display_title": f"PR 1 {other} into {main}"},
                          "another pull request": {"display_title": f"PR 2 {head} into {main}"}, "a title that a person wrote": {"display_title": "feat(m01): x"},
                          "another workflow": {"path": ".github/workflows/x.yml"}, "a borrowed workflow": {"referenced_workflows": [{"path": "you/x/.github/workflows/y.yml@main"}]},
                          "a commit it does not name": {"head_sha": None}}.items():
            with self.subTest(name):
                self.github(gate="success", run=run)
                (self.home / "state.json").write_text(json.dumps({**self.state, "told": {}}))
                self.tick()
                self.assertEqual(self.merged(), [])
                self.assertIn("does not belong to this commit on this main", (self.home / "autopilot.log").read_text().splitlines()[-1])
        self.github(run={})
        self.tick()
        self.assertEqual(self.merged(), [1])

    def test_an_older_gate_on_main(self):
        self.push_main({".github/workflows/gate.yml": "name: Gate\non: pull_request\n# " + protection.RUN_NAME + "\n"})
        self.refused("is older than this autopilot")


class NewProject(unittest.TestCase):
    def protect(self, names, rules, bypass="never", create=0):
        def answer(argv, *_, **__):
            path = argv[-1] if argv[:2] == ["gh", "api"] and "-X" not in argv and "--jq" not in argv else ""
            if "-X" in argv:
                self.created += 1
                return mock.Mock(returncode=create, stdout="", stderr="gh: no (HTTP 422)" if create else "")
            return mock.Mock(returncode=0, stderr="", stdout="\n".join(names) + "\n" if "--jq" in argv else json.dumps(rules if path.endswith("/main") else {"current_user_can_bypass": bypass}))
        self.created = 0
        with mock.patch.object(subprocess, "run", side_effect=answer):
            return new_project.protect(ROOT, "me/demo")

    def test_protection_is_not_believed_by_its_name(self):
        """A rule set with the right name that is switched off, is empty, or lets this login pass."""
        for name, rules in WEAK.items():
            with self.subTest(name):
                self.assertTrue(self.protect(["main: harness gate"], rules).startswith("NOT protected: "))
        self.assertTrue(self.protect(["main: harness gate"], RULES, bypass="always").startswith("NOT protected: "))
        self.assertTrue(self.protect(["main: harness gate"], RULES).startswith("protected"))
        self.assertEqual(self.created, 0)

    def test_new_rules_are_read_back(self):
        self.assertTrue(self.protect(["other"], RULES).startswith("protected"))
        self.assertEqual(self.created, 1)
        self.assertTrue(self.protect(["other"], []).startswith("NOT protected: "))
        self.assertIn("HTTP 422", self.protect(["other"], RULES, create=1))


if __name__ == "__main__":
    unittest.main()
