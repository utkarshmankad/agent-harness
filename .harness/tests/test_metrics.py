"""Tests for the autopilot's metrics: what is counted, that it counts once, and what may not be in them. Not copied into new projects."""
import ast
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
PILOT = ROOT / ".harness/skills/autopilot"
if not PILOT.exists():
    raise unittest.SkipTest("the autopilot lives only in the template repository")
sys.path[:0] = [str(PILOT), str(ROOT / ".harness"), str(ROOT / ".harness/tests")]
import autopilot  # noqa: E402
import metrics  # noqa: E402
import test_isolation  # noqa: E402
import test_recovery  # noqa: E402

ONE, TWO = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def spent(tokens, usd):
    """The end of a session as Claude Code writes it. `usage` leaves subagents out, so it must not be used."""
    model = {"inputTokens": tokens, "outputTokens": 2 * tokens, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 5, "costUSD": usd}
    return {"modelUsage": {"claude-a": model, "claude-b": {**model, "inputTokens": 1}}, "usage": {"input_tokens": 999_999}, "total_cost_usd": usd}


class Folder(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.file = self.dir / metrics.NAME

    def new(self):
        return metrics.Metrics(self.dir, "me/demo")

    def values(self):
        return metrics.report(self.new().read(), "me/demo")["values"]


class Events(Folder):
    def test_the_same_event_counts_once(self):
        first = self.new()
        for which in (first, first, self.new()):
            which.record("merged", "4", pr=4, by="autopilot", seconds=60)
        self.file.write_text(self.file.read_text() * 3)  # however it got there
        self.assertEqual(self.values()["merges_by_the_autopilot"]["value"], 1)

    def test_a_line_that_a_crash_cut_off_costs_only_itself(self):
        self.new().record("merged", "1", pr=1, by="owner")
        with open(self.file, "a") as file:
            file.write('{"v": 1, "id": "merged:2", "at": 17')
        self.new().record("merged", "3", pr=3, by="owner")
        self.assertEqual([e["pr"] for e in self.new().read()], [1, 3])

    def test_lines_of_a_newer_version_and_damaged_ones_are_passed_over(self):
        self.new().record("merged", "1", pr=1, by="owner")
        good = json.loads(self.file.read_text())
        for odd in ({**good, "v": 2, "id": "a"}, {**good, "event": "x", "id": "b"}, {**good, "id": 7}, {**good, "at": "now", "id": "c"}, {**good, "at": float("nan"), "id": "d"}, [], None, 5):
            with open(self.file, "a") as file:
                file.write(json.dumps(odd) + "\n")
        self.file.write_bytes(self.file.read_bytes() + b"\xff\xfe\n" + b"[" * 100_000 + b"\n")
        self.assertEqual(len(self.new().read()), 1)

    def test_only_values_that_fit_are_kept(self):
        """Parts of an event come from the agent."""
        self.new().record("session_ended", f"{ONE}:1", session="ghp_" + "x" * 36, milestone="M01 and a secret", role="author", outcome="done", turn=True, usd=-1, tokens_input=1.5,
                          seconds=float("inf"), branch="feat/x", tokens_output=7)
        event = json.loads(self.file.read_text())
        self.assertEqual({k: v for k, v in event.items() if k not in ("v", "id", "at", "event", "project")}, {"role": "author", "outcome": "done", "tokens_output": 7})
        self.file.write_text(json.dumps({**event, "why": "text", "role": "anybody", "note": "text"}) + "\n")
        self.assertNotIn("text", str(self.new().read()))
        self.assertNotIn("anybody", str(self.new().read()))

    def test_every_event_is_described(self):
        for kind, fields in metrics.EVENTS.items():
            self.assertEqual(set(fields) - set(metrics.FIELDS), set(), kind)

    def test_old_events_and_too_many_are_dropped(self):
        pilot = self.new()
        for n, age in enumerate((metrics.DAYS + 1, metrics.DAYS - 1, 0)):
            with mock.patch.object(metrics.time, "time", lambda now=time.time() - age * 86400: now):
                pilot.record("merged", f"{n}", pr=n, by="owner")
        pilot.tidy(autopilot.private)
        self.assertEqual([e["pr"] for e in self.new().read()], [1, 2])
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        with mock.patch.object(metrics, "SIZE", 200):
            pilot.tidy(autopilot.private)
        self.assertEqual([e["pr"] for e in self.new().read()], [2])
        pilot.record("merged", "1", pr=1, by="owner")  # it does not remember what it dropped
        self.assertEqual(len(self.new().read()), 2)

    def test_the_file_is_private_and_never_a_link(self):
        self.new().record("merged", "1", pr=1, by="owner")
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        target = self.dir / "elsewhere"
        target.write_text("mine")
        self.file.unlink()
        self.file.symlink_to(target)
        pilot = self.new()
        pilot.record("merged", "2", pr=2, by="owner")
        pilot.tidy(autopilot.private)
        self.assertEqual((target.read_text(), bool(pilot.broken)), ("mine", True))


class Report(Folder):
    def test_without_events_everything_is_unavailable(self):
        for name, row in self.values().items():
            self.assertEqual((row["value"], row["status"]), (None, "unavailable"), name)
        self.assertIn("nothing was recorded yet", metrics.shown(metrics.report([], "me/demo")))

    def test_a_continued_session_is_not_paid_twice(self):
        """Claude Code reports the sum of a session so far when it is continued, and zeros after a crash."""
        pilot = self.new()
        for session, turn, tokens, usd in ((ONE, 1, 100, 1.0), (ONE, 2, 150, 1.5), (ONE, 3, 0, 0), (TWO, 1, 10, 0.25)):
            pilot.record("session_started", f"{session}:{turn}", session=session, turn=turn, role="author")
            said = spent(tokens, usd) if tokens else {"modelUsage": {}, "total_cost_usd": 0}
            pilot.record("session_ended", f"{session}:{turn}", session=session, turn=turn, role="author", outcome="done", seconds=10, **metrics.usage(said))
        found = self.values()
        self.assertEqual((found["cost_usd"]["value"], found["cost_usd"]["status"]), (1.75, "estimated"))
        self.assertEqual((found["tokens_input"]["value"], found["tokens_input"]["status"]), (151 + 11, "measured"))  # both models, not `usage`
        self.assertEqual(found["author_seconds"]["value"], 40)

    def test_zeros_and_nonsense_are_no_answer(self):
        """After a crash Claude Code can write zeros, and the output is not to be trusted anyway."""
        for result in (None, [], {}, {"modelUsage": {"a": {"inputTokens": 0, "outputTokens": 0}}, "total_cost_usd": 0}, {"modelUsage": [1]}, {"modelUsage": {"a": 5, "b": {"inputTokens": "9"}}},
                       {"modelUsage": {"a": {"inputTokens": -5, "outputTokens": True}}, "total_cost_usd": 3}, {"usage": {"input_tokens": 5}, "total_cost_usd": 3}):
            self.assertEqual(metrics.usage(result), {}, result)

    def test_what_is_missing_is_said(self):
        pilot = self.new()
        for session in (ONE, TWO):
            pilot.record("session_started", f"{session}:1", session=session, role="author")
        pilot.record("session_ended", f"{TWO}:1", session=TWO, role="author", outcome="done", seconds=5)
        found = self.values()
        self.assertEqual((found["cost_usd"]["status"], found["tokens_output"]["status"]), ("unavailable", "unavailable"))
        self.assertEqual(found["sessions_cut_off"]["value"], 1)
        self.assertIn("without 1 session(s)", found["author_seconds"]["note"])
        self.assertEqual(found["merge_seconds"]["status"], "unavailable")
        self.assertEqual(found["blocked_network_requests"]["status"], "unavailable")
        self.assertEqual((found["merges_by_the_owner"]["value"], found["merges_by_the_owner"]["status"]), (0, "measured"))

    def test_a_session_that_still_runs_is_not_cut_off(self):
        self.new().record("session_started", f"{ONE}:1", session=ONE, role="author")
        self.assertEqual(self.values()["sessions_cut_off"]["value"], 0)

    def test_checks_come_from_a_fixed_list(self):
        log = ("Guards\tx\t2026-12-31T21:38:01.41Z FAIL  pull request rules\nStack\tx\tT FAIL  my-secret-folder: tests  (3 of 9)\nStack\tx\tT FAIL  a: vulnerable dependencies\n"
               "Stack\tx\tT FAIL  something private\nHarness gate\tx\tT FAIL  all CI jobs\nStack\tx\tT AssertionFAIL x\n")
        self.assertEqual(metrics.failed_checks(log), ["other", "pull request rules", "tests", "vulnerable dependencies"])
        self.assertEqual(metrics.failed_checks("GitHub gave no log"), [])

    def test_every_rule_has_a_word(self):
        for text, want in (("its commits touch the gate (x), which", "gate files"), ("/work/task/pull-request.md, line 3, holds what looks like a secret.", "secret"),
                           ("a commit message holds '[no ci]', which makes GitHub skip the gate", "skipped run"), ("the branch name 'x' is not allowed.", "branch name"),
                           ("branch x on GitHub is not yours.", "foreign branch"), ("the open pull request of branch x belongs to someone else.", "foreign branch"), ("the branch has no commit of yours.", "other")):
            self.assertEqual(metrics.why_refused(text), want)


class WholeWay(test_recovery.Recovery):
    """What a real round leaves behind, with stand-ins for GitHub and Claude."""

    def report(self, *options):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(out):
            self.assertEqual(autopilot.main(["metrics", str(self.mine), *options]), 0)
        return json.loads(out.getvalue()) if options else out.getvalue()

    def value(self, name):
        return self.report("--json")["values"][name]["value"]

    def test_a_usage_limit_a_red_gate_and_two_milestones(self):
        self.agent_does(["You were interrupted", {"branch": "feat/m01-x", "files": {"b.txt": "whole"}, "done": "M01", "pull": "feat(m01): x" + test_isolation.BODY, "report": spent(200, 2.0)}],
                        ["gate failed on your PR #1", {"branch": "feat/m01-x", "files": {"b.txt": "repaired"}, "report": spent(300, 3.0)}],
                        ["Do milestone M01", {"branch": "feat/m01-x", "files": {"b.txt": "half"}, "commit": False, "limit": int(time.time()) + 3600, "report": spent(100, 1.0)}],
                        ["Do milestone M02", {"branch": "feat/m02-x", "files": {"c.txt": "2"}, "done": "M02", "pull": "feat(m02): x" + test_isolation.BODY, "report": spent(50, 0.5)}])
        self.github(ids=True, gate="failure", log="Stack\tx\t2026-12-31T21:38:01Z FAIL  .: tests\n")
        self.tick()
        real = autopilot.Autopilot.publish

        def then_green(pilot, task, *work):
            if task["attempts"] == 2:
                self.github(gate="success")
            return real(pilot, task, *work)
        with mock.patch.object(autopilot.Autopilot, "publish", then_green):
            self.tick(again=True)
        self.assertEqual(self.merged(), [1, 2])
        data = self.report("--json")
        have = {name: row["value"] for name, row in data["values"].items()}
        want = {"milestones_started": 2, "milestones_merged": 2, "milestones_without_the_owner": 2, "sessions": 4, "sessions_that_ended": 3, "sessions_stopped_by_a_usage_limit": 1, "sessions_cut_off": 0,
                "cost_usd": 3.5, "tokens_input": 301 + 51, "gate_failures": 1, "gate_failures_by_check": {"tests": 1}, "merges_by_the_autopilot": 2, "merges_by_the_owner": 0, "owner_was_asked": 0, "work_not_published": 0}
        self.assertEqual({name: have[name] for name in want}, want)
        self.assertEqual([(m["milestone"], m["pr"], m["without_the_owner"]) for m in data["milestones"]], [("M01", 1, True), ("M02", 2, True)])
        text = self.report()
        for line in ("cost", "$3.50  estimated", "M02  merged"):
            self.assertIn(line, text)
        for event in metrics.Metrics(self.home, "me/demo").read():  # the ids that connect events
            self.assertEqual(event["project"], "me/demo")
        merged = [e for e in metrics.Metrics(self.home, "me/demo").read() if e["event"] == "gate_ended" and e.get("pr") == 2]
        self.assertEqual([set(e) >= {"milestone", "pr", "commit", "run", "attempt"} for e in merged], [True])

    def test_the_owner_merges_and_helps(self):
        self.finished(state="MERGED", merge=self.main())
        self.task()
        self.set_state(blocked="x")
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()):
            autopilot.main(["resume", str(self.mine)])
        self.tick()
        self.assertEqual((self.value("merges_by_the_owner"), self.value("merges_by_the_autopilot"), self.value("owner_helped")), (1, 0, 2))

    def test_a_merge_that_github_refused_and_the_owner_did(self):
        self.finished()
        self.task()
        self.github(trouble=[{"on": "PUT .*/merge$", "times": 1, "status": 405, "says": "At least 1 approving review is required"}])
        self.tick()
        self.github(pulls=[{**self.db()["pulls"][0], "state": "MERGED", "merge": self.main()}])
        self.tick()
        self.assertEqual((self.value("merges_by_the_owner"), self.value("merges_by_the_autopilot")), (1, 0))

    def test_an_own_merge_whose_answer_was_lost(self):
        self.finished()
        self.task()
        self.github(unheard="PUT .*/merge$")
        self.tick()
        self.tick()
        self.assertEqual((self.value("merges_by_the_owner"), self.value("merges_by_the_autopilot")), (0, 1))
        self.assertEqual(self.value("github_calls_failed"), 1)

    def test_a_round_that_works_again(self):
        self.github(main="pending", trouble=[{"on": r"GET .*pulls\?state=open", "times": 3, "status": 502, "says": "Server Error"}])
        for _ in range(3):
            self.tick()
        self.assertEqual((self.value("recoveries_from_failed_rounds"), self.value("github_calls_failed"), self.value("github_calls_repeated")), (1, 3, 2))

    def test_work_that_breaks_a_rule(self):
        self.agent_does(["Do milestone M01", {"branch": "feat/m01-x", "files": {".harness/x": "1"}, "pull": "feat(m01): x" + test_isolation.BODY}], ["did not publish", {"says": "BLOCKED: stop here"}])
        self.tick()
        self.assertEqual((self.value("security_rules_broken"), self.value("work_not_published"), self.value("owner_was_asked")), ({"gate files": 1}, 1, 1))

    def test_repeated_calls(self):
        self.github(trouble=[{"on": r"GET .*pulls\?state=open", "times": 2, "status": 502, "says": "Server Error"}])
        self.tick()
        self.assertEqual((self.value("github_calls_failed"), self.value("github_calls_repeated")), (2, 2))

    def test_metrics_that_cannot_be_written_stop_nothing(self):
        self.finished()
        (self.home / metrics.NAME).mkdir()
        self.assertIn("the metrics miss something", self.tick())
        self.assertEqual(self.merged(), [1])

    def test_rounds_without_news_write_nothing(self):
        self.finished(isDraft=True)
        self.tick()
        before = (self.home / metrics.NAME).read_text()
        for _ in range(3):
            self.tick()
        self.assertEqual((self.home / metrics.NAME).read_text(), before)

    def test_nothing_goes_out(self):
        """The module can reach no network, and the command asks GitHub only which project the folder belongs to."""
        tree = ast.parse((PILOT / "metrics.py").read_text())
        used = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(used, {"__future__", "json", "os", "re", "statistics", "time", "pathlib", "journal"})
        self.tick()
        before = len(self.asked())
        self.report("--json")
        self.assertEqual(self.asked()[before:], ["repo view --json nameWithOwner --jq .nameWithOwner"])


class Reviews(test_isolation.Flow):
    """With `acceptance: on`: the reviewer's sessions count as such."""

    def test_an_accepted_and_a_rejected_review(self):
        no = {"files": {"../task/verdict.json": json.dumps({"verdict": "reject", "findings": ["b.txt is wrong"], "criteria": [{"number": 1, "met": False, "evidence": "b.txt"}]}), "../task/acceptance.sh": "exit 1"}}
        self.agent_does(["You are the independent", no], ["did not accept your PR", {"says": "BLOCKED: stop here"}],
                        ["Do milestone M01", {"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "pull": "feat(m01): x" + test_isolation.BODY}])
        self.tick()
        found = metrics.report(metrics.Metrics(self.home, "me/demo").read(), "me/demo")["values"]
        self.assertEqual((found["reviews_rejected"]["value"], found["reviews_accepted"]["value"]), (1, 0), (self.home / "autopilot.log").read_text())
        self.assertGreater(found["reviewer_seconds"]["value"] + 1, 0)
        roles = [e.get("role") for e in metrics.Metrics(self.home, "me/demo").read() if e["event"] == "session_ended"]
        self.assertEqual((roles[:2], roles.count("author")), (["author", "reviewer"], 2))
