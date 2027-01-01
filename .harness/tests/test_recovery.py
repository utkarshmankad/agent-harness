"""Long lists, failures, crashes and late changes: nothing is missed, done twice, lost or merged by mistake. Not copied into new projects."""
import ast
import json
import os
import signal
import subprocess
import sys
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
import gate  # noqa: E402
import github  # noqa: E402
import test_isolation  # noqa: E402

DONE = {"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "pull": "feat(m01): x" + test_isolation.BODY}


class Recovery(test_isolation.Flow):
    """Helpers. Holds no tests."""

    def setUp(self):
        super().setUp()
        self.push_main({"harness.yaml": (self.mine / "harness.yaml").read_text() + "acceptance: off\n"})  # the review has tests of its own
        self.patch(github, "PAUSE", 0.01)
        self.agent_does(["", {"says": "BLOCKED: nothing may start here"}])

    def finished(self, **extra):
        """A pull request of milestone M01 that is ready."""
        plan = (self.mine / "plan.md").read_text()
        return self.pull("feat/m01-x", {"b.txt": "1", "plan.md": plan.replace("PENDING", "DONE", 1).replace("[ ] M01", "[x] M01").replace("PR of M01", "PR #1")}, **extra)

    def fresh(self):
        self.doCleanups()
        self.setUp()

    def db(self):
        return json.loads((self.dir / "github.json").read_text())

    def asked(self, what=""):
        path = self.dir / "gh-calls"
        calls = [" ".join(json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []
        return [c for c in calls if what in c]

    def main(self):
        return self.git("rev-parse", "main", cwd=self.dir / "remote")

    def set_state(self, **changes):
        (self.home / "state.json").write_text(json.dumps({**self.state, **changes}))

    def task(self, **more):
        self.set_state(task={"name": "M01", "branch": "feat/m01-x", "given": "", "session": "s", "started": True, "attempts": 1, "errors": 0, "interrupted": False, **more})


class LongLists(Recovery):
    def test_an_old_pull_request_behind_150_others_is_found(self):
        self.finished()
        mine = self.db()["pulls"][0]
        self.github(pulls=[mine, *({**mine, "number": n, "headRefName": f"feat/m01-other{n}", "author": {"login": "someone"}} for n in range(2, 152))])
        self.tick()
        self.assertEqual(self.merged(), [1])
        self.assertIn("Do milestone M02", self.state["task"]["request"])

    def test_a_branch_merged_before_250_others_is_cleaned(self):
        self.finished(state="MERGED")
        mine = self.db()["pulls"][0]
        self.github(pulls=[mine, *({**mine, "number": n, "headRefName": f"fix/other{n}", "headRefOid": "0" * 40} for n in range(2, 252))])
        self.git("push", "-q", "origin", "main:refs/heads/fix/not-merged")
        self.tick()
        self.assertEqual(self.remote_branches(), ["fix/not-merged", "main"])

    def test_a_red_run_behind_120_others_is_found(self):
        self.finished()
        self.github(others=120, gate="failure")
        self.tick()
        self.assertEqual(self.merged(), [])
        self.assertIn("The gate failed on your PR #1", self.state["task"]["request"])

    def test_a_list_that_github_does_not_show_in_full_decides_nothing(self):
        self.finished()
        self.github(total=1500)
        self.assertIn("will retry: GitHub's list changed while it was read, or GitHub shows only a part of it", self.tick())
        self.assertEqual(self.merged(), [])


class Lists(unittest.TestCase):
    """How a list of several pages is read."""

    def pages(self, *rounds):
        """Each round is a list of pages; each page a list of numbers."""
        asked = iter([(page, n < len(pages)) for pages in rounds for n, page in enumerate(pages, 1)])

        def ask(_):
            page, more = next(asked)
            return {"link": '<x>; rel="next"'} if more else {}, [{"id": n} for n in page]
        return sorted(e["id"] for e in github.collect(ask))

    def test_an_entry_that_moved_between_two_pages_is_not_lost(self):
        self.assertEqual(self.pages([[1, 2], [4]], [[2, 3], [4]], [[2, 3], [4]]), [2, 3, 4])

    def test_a_list_that_never_stands_still_is_refused(self):
        with self.assertRaises(github.Incomplete):
            self.pages(*([[n], [n + 1]] for n in range(0, 20, 2)))

    def test_a_list_without_an_end_is_refused(self):
        asked = []
        with self.assertRaises(github.Incomplete):
            github.collect(lambda page: asked.append(page) or ({"link": 'rel="next"'}, [{"id": page}]))
        self.assertEqual(len(asked), github.MAX_PAGES)


class Limits(unittest.TestCase):
    """What GitHub says about waiting, and how long the autopilot waits by itself."""

    def test_what_github_asks_for_is_kept(self):
        now = 1_000_000
        for status, headers, said, want in (
                (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(now + 900)}, "API rate limit exceeded", now + 905),
                (429, {"retry-after": "120", "x-ratelimit-remaining": "0", "x-ratelimit-reset": str(now + 900)}, "", now + 120),
                (403, {"retry-after": "30"}, "", now + 30),
                (403, {"x-ratelimit-remaining": "4000"}, "You have exceeded a secondary rate limit", now + 60),
                (429, {}, "", now + 60),
                (429, {"retry-after": "999999999"}, "", now + github.LONGEST),  # a wrong answer cannot stop it for ever
                (429, {"retry-after": "-5"}, "", now + 60),
                (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"}, "", now + 5),
                (403, {"x-ratelimit-remaining": "4000"}, "Resource not accessible by personal access token", None),
                (404, {}, "Not Found", None), (502, {}, "Server Error", None)):
            self.assertEqual(github.wait_until(status, headers, said, now), want, (status, headers, said))

    def test_pauses_grow_are_random_and_end(self):
        for pause, longest in ((github.pause, github.PAUSE * 4 * 1.25), (lambda n: github.round_pause(n + 1, autopilot.EVERY), github.ROUND * 1.25)):
            few = [[pause(n) for _ in range(50)] for n in (1, 2)]
            self.assertLess(max(few[0]), min(few[1]))
            self.assertGreater(len(set(few[0])), 10)
            self.assertLessEqual(max(few[1]), longest)
        self.assertEqual(github.round_pause(1, 120), 0)
        self.assertLessEqual(github.round_pause(10_000, 120), github.ROUND * 1.25)


class Failures(Recovery):
    LIST = r"GET .*pulls\?state=open"

    def test_a_short_failure_is_repeated_at_once(self):
        self.finished()
        self.github(trouble=[{"on": self.LIST, "times": 2, "status": 502, "says": "Server Error"}])
        self.assertNotIn("will retry", self.tick())
        self.assertEqual(self.merged(), [1])

    def test_a_failure_that_stays_is_given_up_and_pauses_grow(self):
        self.github(trouble=[{"on": self.LIST, "times": 1000, "status": 502, "says": "Server Error"}])
        waits = []
        for _ in range(4):
            before = len(self.asked("pulls?state=open"))
            self.assertIn("will retry", self.tick(again=True))
            self.assertEqual(len(self.asked("pulls?state=open")) - before, github.TRIES)
            waits.append(self.state["wait_until"] - time.time())
        self.assertLess(waits[0], 1)
        self.assertTrue(waits[1] < waits[2] < waits[3], waits)
        calls = len(self.asked())
        self.tick()
        self.assertEqual(len(self.asked()), calls)  # it really waits
        self.set_state(network_errors=autopilot.MAX_ROUNDS - 1)
        self.tick(again=True)
        self.assertIn("30 rounds in a row failed", self.state["blocked"])
        with mock.patch.dict(os.environ, self.env):
            autopilot.main(["resume", str(self.mine)])
        self.assertEqual((self.state["blocked"], self.state["network_errors"]), (None, 0))

    def test_a_refusal_is_not_repeated(self):
        self.github(trouble=[{"on": self.LIST, "times": 1000, "status": 404, "says": "Not Found"}])
        self.tick()
        self.assertEqual(len(self.asked("pulls?state=open")), 1)

    def test_githubs_limit_is_waited_for(self):
        reset = int(time.time()) + 900
        self.github(trouble=[{"on": self.LIST, "times": 1000, "status": 403, "says": "API rate limit exceeded",
                              "headers": ["X-Ratelimit-Remaining: 0", f"X-Ratelimit-Reset: {reset}"]}])
        self.assertIn("GitHub's limit is reached until", self.tick())
        self.assertEqual(self.state["wait_until"], reset + 5)
        self.tick()
        self.assertEqual(len(self.asked("pulls?state=open")), 1)

    def test_an_order_that_github_carried_out_unheard_is_not_given_twice(self):
        """Opening a pull request and merging it: each time GitHub has done it, and the answer is lost."""
        self.agent_does(["Do milestone M01", DONE], ["", {"says": "BLOCKED: nothing may start here"}])
        for order in ("POST .*/pulls$", "PUT .*/merge$"):
            self.github(unheard=order)
            self.assertIn("will retry", self.tick(again=True))
            self.assertEqual(self.db()["unheard"], "")
        self.tick(again=True)
        self.assertEqual((len(self.db()["pulls"]), self.merged()), (1, [1]))
        self.assertEqual((len(self.asked("pulls -i -X POST")), len(self.asked("/merge -i -X PUT"))), (1, 1))

    def test_an_answer_that_never_comes_ends(self):
        self.patch(autopilot, "MAX_ASK", 1)
        self.github(trouble=[{"on": self.LIST, "times": 1000, "sleep": 60}])
        begin = time.monotonic()
        self.assertIn("timed out after 1 seconds", self.tick())
        self.assertLess(time.monotonic() - begin, 30)

    def test_what_a_hanging_call_started_ends_too(self):
        begin, mark = time.monotonic(), self.dir / "child"
        with self.assertRaisesRegex(autopilot.Stop, "timed out"):
            autopilot.run(["sh", "-c", f"sleep 61 & echo $! > {mark}; wait"], check=False, limit=1)
        self.assertLess(time.monotonic() - begin, 20)
        for _ in range(50):
            state = subprocess.run(["ps", "-o", "stat=", "-p", mark.read_text().strip()], capture_output=True, text=True).stdout.strip()
            if not state or state.startswith("Z"):
                return
            time.sleep(0.1)
        self.fail("it still runs")

    def test_no_call_in_the_source_goes_without_a_limit(self):
        """`run` has one of its own. A program that is only started must be in a function that is known to end it."""
        ends = {"run", "follow", "try_test", "inside", "session"}
        for path in (*PILOT.glob("*.py"), ROOT / ".harness/protection.py"):
            for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(function, ast.FunctionDef):
                    continue
                for call in ast.walk(function):
                    if isinstance(call, ast.Call) and ast.unparse(call.func) in ("subprocess.run", "subprocess.check_output", "subprocess.call", "subprocess.check_call"):
                        self.assertIn("timeout", [k.arg for k in call.keywords], f"{path.name}:{call.lineno}")
                    elif isinstance(call, ast.Call) and ast.unparse(call.func) == "subprocess.Popen":
                        self.assertIn(function.name, ends, f"{path.name}:{call.lineno}")


class Crashes(Recovery):
    """A real SIGKILL right before or right after each step that changes something, then a restart."""

    def killed_round(self, crash, after):
        """One round in a process of its own. How many steps that change something it took, or None when it was killed."""
        reader, writer = os.pipe()
        pid = os.fork()
        if not pid:
            os.close(reader)
            count, real_run, real_save = [0], autopilot.run, autopilot.Autopilot.save

            def step(real, *args, **more):
                count[0] += 1
                number = count[0]
                if number == crash and not after:
                    os.kill(os.getpid(), signal.SIGKILL)
                result = real(*args, **more)
                if number == crash:
                    os.kill(os.getpid(), signal.SIGKILL)
                return result

            def run(argv, *args, **more):
                words = [str(a) for a in argv]
                changes = {"push", "update-ref", "-X", "clone"} & set(words)
                return step(real_run, argv, *args, **more) if changes else real_run(argv, *args, **more)
            try:
                with mock.patch.object(autopilot, "run", run), mock.patch.object(autopilot.Autopilot, "save", lambda *a, **k: step(real_save, *a, **k)):
                    self.tick()
                os.write(writer, str(count[0]).encode())
            finally:
                os._exit(0)
        os.close(writer)
        with os.fdopen(reader) as file:
            said = file.read()
        os.waitpid(pid, 0)
        return int(said) if said else None

    def one_milestone(self):
        """A fresh project with one milestone, and a branch that nobody has merged."""
        self.fresh()
        plan = (self.mine / "plan.md").read_text()
        self.push_main({"plan.md": plan[:plan.index("### M02")]})
        self.git("push", "-q", "origin", "main:refs/heads/fix/not-merged")
        self.agent_does(["You were interrupted", DONE], ["Do milestone M01", DONE])

    def part(self, which, parts=4):
        self.one_milestone()
        steps = self.killed_round(0, False)
        self.assertEqual(self.merged(), [1])
        self.assertGreater(steps, 12)
        for crash in range(1, steps + 1):
            for after in (False, True):
                if (2 * crash + after) % parts != which:
                    continue
                with self.subTest(crash=crash, after=after):
                    self.one_milestone()
                    self.assertIsNone(self.killed_round(crash, after))
                    for _ in range(3):
                        self.tick(again=True)
                    self.assertIsNone(self.state["blocked"])
                    self.assertTrue(self.state["finished"])
                    self.assertEqual([(p["number"], p["state"]) for p in self.db()["pulls"]], [(1, "MERGED")])
                    self.assertEqual(len(self.asked("/merge -i -X PUT")), 1)
                    how = [c[1] for c in self.calls()]
                    self.assertIn(how, (["--session-id"], ["--session-id", "--resume"], ["--resume"]))  # one session, continued at most once
                    self.assertEqual(self.remote_branches(), ["fix/not-merged", "main"])
                    self.assertEqual(self.git("show", "main:b.txt", cwd=self.dir / "remote"), "1")

    def test_first_quarter(self):
        self.part(0)

    def test_second_quarter(self):
        self.part(1)

    def test_third_quarter(self):
        self.part(2)

    def test_fourth_quarter(self):
        self.part(3)

    def test_a_clone_that_was_cut_off_is_made_again(self):
        self.finished()
        self.github(trouble=[{"on": "clone", "times": 1, "half": True}])
        self.assertIn("will retry", self.tick())
        self.tick()
        self.assertEqual(self.merged(), [1])


class Main(Recovery):
    def test_nothing_starts_on_a_main_that_was_never_judged(self):
        self.github(main="none")
        self.tick()
        self.tick()
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.dir / "notified").exists())  # GitHub needs a moment to start one
        self.set_state(unjudged={self.main(): time.time() - autopilot.NO_RUN - 1})
        self.assertIn("GitHub has started no gate run for main", self.tick())
        self.assertNotIn("no gate run", self.tick())  # once
        self.assertEqual(self.calls(), [])
        self.github(main="success")
        self.tick()
        self.assertEqual(len(self.calls()), 1)

    def test_nothing_starts_while_main_is_judged(self):
        self.github(main="pending")
        self.tick()
        self.assertEqual(self.calls(), [])

    def test_a_cancelled_run_on_main_is_repeated_a_few_times(self):
        self.github(main="cancelled")
        self.tick()
        self.assertEqual((self.calls(), len(self.asked("runs/7/rerun"))), ([], 1))
        self.github(attempt=autopilot.MAX_RERUNS)
        self.tick()
        self.assertEqual(len(self.asked("runs/7/rerun")), 1)
        self.assertIn("the gate on main was cancelled 3 times", self.state["blocked"])

    def test_a_merge_that_main_does_not_show_yet_starts_nothing_twice(self):
        self.finished()
        self.github(slow=True)
        self.tick()
        self.assertEqual((self.merged(), self.calls()), ([1], []))
        self.git("update-ref", "refs/heads/main", "refs/later", cwd=self.dir / "remote")
        self.tick()
        self.assertIn("Do milestone M02", self.state["task"]["request"])

    def test_a_pull_request_that_the_list_does_not_show_yet_starts_nothing_twice(self):
        self.finished()
        self.task()
        self.github(hidden=True)
        self.tick()
        self.assertEqual((self.merged(), self.calls()), ([], []))

    def test_a_pull_request_aimed_elsewhere_is_told(self):
        self.finished(baseRefName="old")
        self.task()
        self.assertIn("PR #1 waits for you: it is aimed at old, not at main", self.tick())
        self.assertEqual((self.merged(), self.calls()), ([], []))

    def test_work_that_the_owner_merged_meanwhile_is_not_done_again(self):
        """The task still waits for a repair or to be published, but nobody needs that any more."""
        for left in ({"refused": "its commits touch the gate"}, {"publish": ["feat/m01-x", "0" * 40, "feat(m01): x" + test_isolation.BODY, 0]}):
            with self.subTest(left):
                self.fresh()
                self.finished(state="MERGED", merge=self.main())
                self.task(**left)
                self.tick()
                self.assertNotIn("did not publish", self.state["task"]["request"])
                self.assertNotEqual(self.state["task"]["session"], "s")


class SkippedRuns(Recovery):
    WORDS = ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]", "[actions skip]", "[SKIP CI]")

    def test_every_form_is_known(self):
        for words in self.WORDS:
            self.assertTrue(gate.skips_runs(f"feat(m01): x {words}", ""), words)
            self.assertTrue(gate.skips_runs("feat(m01): x", f"work\n\nmore {words} text\n"), words)
        for trailer in ("skip-checks: true", "skip-checks:true", "Skip-Checks: True"):
            self.assertTrue(gate.skips_runs("x", f"work\n\n\n{trailer}\n"), trailer)
        for harmless in ("skip ci", "feat: [skip] ci", "docs: how skip-checks work", "no ci here"):
            self.assertEqual(gate.skips_runs(harmless, harmless), [], harmless)

    def test_such_a_pull_request_is_not_merged(self):
        self.finished(title="feat(m01): x [skip ci]")
        self.tick()
        self.assertEqual(self.merged(), [])
        self.assertIn("makes GitHub skip the gate", self.state["task"]["request"])

    def test_such_a_commit_is_not_published(self):
        self.agent_does(["Do milestone M01", {**DONE, "commit": False, "shell": "git commit -q --allow-empty -m 'work [no ci]'"}],
                        ["did not publish your work", {"says": "BLOCKED: stop here"}])
        self.tick()
        self.assertEqual((self.db()["pulls"], self.remote_branches()), ([], ["main"]))
        self.assertIn("makes GitHub skip the gate", self.state["task"]["request"])


class LateChanges(Recovery):
    """Everything was fine when it was judged, and changes right before the merge."""
    LOOK = r"GET .*pulls/1$"

    def refused(self, then, on=LOOK):
        """What the round said. `then` is what GitHub answers from that moment on; in "pull" the changes of the pull request."""
        with self.subTest(then=then, on=on):
            self.fresh()
            self.finished()
            if "pull" in then:
                then = {"pulls": [{**self.db()["pulls"][0], **then["pull"]}]}
            self.github(trouble=[{"on": on, "times": 1, "then": then}])
            out = self.tick()
            self.assertEqual(self.merged(), [], out)
            self.assertEqual(self.db()["trouble"][0]["times"], 0)  # it did happen
            self.assertEqual(len(self.asked("/merge -i -X PUT")), 0 if on == self.LOOK else 1)
            return out

    def test_a_push(self):
        self.assertIn("so it is judged again", self.refused({"pull": {"headRefOid": "1" * 40}}))
        self.assertIn("will retry", self.refused({"pull": {"headRefOid": "1" * 40}}, on="PUT .*/merge$"))  # even later: GitHub itself refuses

    def test_another_target_title_text_or_state(self):
        for change in ({"baseRefName": "old"}, {"title": "feat(m01): y"}, {"body": "nothing"}, {"isDraft": True}, {"state": "CLOSED"}):
            self.refused({"pull": change})

    def test_it_was_aimed_elsewhere_for_a_moment(self):
        self.refused({"events": ["base_ref_changed"]})

    def test_a_cancelled_repeated_or_other_run(self):
        for change in ({"gate": "cancelled"}, {"gate": "pending"}, {"gate": "failure"}, {"gate": "none"}, {"run": {"id": 8, "run_number": 2}}, {"attempt": 2}):
            self.refused(change)

    def test_a_newer_main(self):
        self.finished()
        tree = self.git("rev-parse", "main^{tree}")
        self.git("push", "-q", "origin", self.git("commit-tree", tree, "-p", "main", "-m", "newer") + ":refs/heads/fix/newer")
        self.github(trouble=[{"on": self.LOOK, "times": 1, "git": ["update-ref", "refs/heads/main", "refs/heads/fix/newer"]}])
        self.assertIn("so it is judged again", self.tick())
        self.assertEqual((self.merged(), self.db()["trouble"][0]["times"]), ([], 0))

    def test_without_a_change_it_merges(self):
        self.finished()
        self.github(trouble=[{"on": self.LOOK, "times": 1}])
        self.tick()
        self.assertEqual((self.merged(), self.db()["trouble"][0]["times"]), ([1], 0))
