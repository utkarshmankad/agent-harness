"""Long lists, failures, crashes and late changes: nothing is missed, done twice, lost or merged by mistake. Not copied into new projects."""
import ast
import json
import os
import signal
import shutil
import subprocess
import sys
import threading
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
import metrics  # noqa: E402
import test_autopilot  # noqa: E402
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
        self.github(ids=True)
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
                    counted = metrics.report(metrics.Metrics(self.home, "me/demo").read(), "me/demo")["values"]
                    for name, want in (("milestones_started", 1), ("milestones_merged", 1), ("merges_by_the_autopilot", 1), ("merges_by_the_owner", 0), ("gate_runs", 3), ("gate_failures", 0),
                                       ("sessions", len(how)), ("work_not_published", 0)):
                        self.assertEqual(counted[name]["value"], want, name)
                    self.assertEqual(sum(e["event"] == "milestone_started" for e in metrics.Metrics(self.home, "me/demo").read()), 1)
                    self.assertLessEqual(counted["sessions_cut_off"]["value"], len(how) - 1)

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


class Stuck(Recovery):
    """Nothing may stop it for ever, or cost sessions again and again, without a word to the owner."""

    def again_and_again(self, rounds=3):
        return "".join(self.tick(again=True) for _ in range(rounds))

    def test_a_lock_that_a_killed_git_left_is_removed(self):
        self.finished(isDraft=True)
        self.tick()
        for name, age in (("refs/remotes/origin/main.lock", autopilot.MAX_CALL + 60), ("index.lock", 0)):
            lock = self.home / "control/.git" / name
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.write_text("")
            os.utime(lock, (time.time() - age,) * 2)
        self.push_main({"c.txt": "1"})
        self.assertNotIn("will retry", self.tick(again=True))
        self.assertTrue((self.home / "control/.git/index.lock").exists())  # a git that is still at work may hold it

    def test_git_may_tidy_up_while_it_looks_for_locks(self):
        self.finished(isDraft=True)
        self.tick()
        folder, stop = self.home / "control/.git/refs/churn", threading.Event()
        folder.mkdir()

        def churn():
            while not stop.is_set():
                for n in range(30):
                    (folder / str(n) / "x").mkdir(parents=True, exist_ok=True)
                for n in range(30):
                    shutil.rmtree(folder / str(n))
        busy = threading.Thread(target=churn)
        busy.start()
        try:
            for _ in range(150):
                autopilot.Autopilot(self.home.name).unlock()
        finally:
            stop.set()
            busy.join()

    def test_a_draft_that_repairs_main_waits_for_the_owner_too(self):
        self.pull("fix/deps", {"c.txt": "1"}, isDraft=True)
        self.task(name="main is red", branch="fix/deps")
        self.github(main="failure")
        self.assertEqual(self.again_and_again().count("PR #1 waits for you: it is a draft"), 1)
        self.assertEqual((self.calls(), self.state["blocked"]), ([], None))

    def test_a_run_started_by_hand_that_never_ends_is_told_too(self):
        self.github(main="pending", run_started="2020-01-01T00:00:00Z")
        self.set_state(unjudged={self.main(): 0})  # the owner was told that there is none, and started one
        self.assertEqual(self.again_and_again().count("has not finished for 6 hours"), 1)

    def test_a_draft_waits_for_the_owner_without_a_session(self):
        self.finished(isDraft=True)
        self.assertEqual(self.again_and_again().count("PR #1 waits for you: it is a draft"), 1)
        self.assertEqual((self.calls(), self.merged(), self.state["blocked"]), ([], [], None))

    def test_a_pushed_commit_that_skips_runs_waits_for_the_owner_without_a_session(self):
        """Nobody can take the words out without rewriting what is on GitHub."""
        self.finished()
        self.git("switch", "-q", "feat/m01-x")
        self.git("commit", "-q", "--allow-empty", "-m", "more [skip ci]")
        self.git("push", "-q", "origin", "feat/m01-x")
        sha = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        for result in ("success", "failure", "none"):
            self.github(pulls=[{**self.db()["pulls"][0], "headRefOid": sha}], gate=result)
            self.set_state(told={})
            self.assertIn("makes GitHub skip the gate", self.again_and_again())
            self.assertEqual((self.calls(), self.merged(), self.state["blocked"]), ([], [], None))

    def test_a_limit_without_a_time_gets_growing_pauses(self):
        self.github(trouble=[{"on": Failures.LIST, "times": 1000, "status": 403, "says": "You have exceeded a secondary rate limit"}])
        self.set_state(network_errors=5)
        self.tick()
        self.assertGreater(self.state["wait_until"] - time.time(), 40 * 60)

    def test_a_missing_gate_is_told_in_the_second_round(self):
        self.github(trouble=[{"on": "gate.yml/runs", "times": 1000, "status": 404, "says": "Not Found"}])
        self.tick()
        self.assertIsNone(self.state["blocked"])  # right after the first push GitHub may not know it yet
        self.tick()
        self.assertIn("GitHub does not know .github/workflows/gate.yml", self.state["blocked"])

    def test_a_merge_that_github_refuses_is_told_at_once(self):
        self.finished()
        self.github(trouble=[{"on": "PUT .*/merge$", "times": 1000, "status": 405, "says": "At least 1 approving review is required"}])
        self.assertEqual(self.again_and_again().count("PR #1 waits for you: GitHub refuses to merge it: "), 1)
        self.assertEqual((self.calls(), self.state["blocked"]), ([], None))

    def test_a_refusal_that_passes_is_not_told(self):
        self.finished()
        self.github(trouble=[{"on": "PUT .*/merge$", "times": 1, "status": 405, "says": "Base branch was modified. Review and try the merge again."}])
        self.assertNotIn("waits for you", self.again_and_again(2))
        self.assertEqual(self.merged(), [1])

    def test_a_run_that_never_ends_is_told_once(self):
        for where in ("main", "gate"):
            with self.subTest(where):
                self.fresh()
                self.finished()
                self.github(**{"main": "success", "gate": "failure" if where == "main" else "success", where: "pending"}, run_started="2020-01-01T00:00:00Z")
                if where == "main":
                    self.github(pulls=[])
                self.assertEqual(self.again_and_again().count("has not finished for 6 hours"), 1)
                self.assertEqual((self.calls(), self.merged()), ([], []))

    def test_a_damaged_state_is_told(self):
        for text in ("", "{", "{}"):
            (self.home / "state.json").write_text(text)
            (self.dir / "notified").unlink(missing_ok=True)
            with mock.patch.dict(os.environ, self.env), mock.patch.object(autopilot, "hourly", lambda: True):
                self.assertEqual(autopilot.main(["tick", self.home.name]), 1)
            self.assertIn("state.json cannot be read", (self.dir / "notified").read_text())

    def test_a_run_of_a_deleted_fork_is_ignored(self):
        self.finished()
        self.github(run={"head_repository": None})
        self.tick()
        self.assertEqual((self.merged(), self.state.get("blocked")), ([], None))

    def test_the_text_of_a_pull_request_does_not_reach_main(self):
        self.finished(body="Never write [skip ci]." + test_isolation.BODY)
        self.tick()
        message = self.db()["pulls"][0]["message"]
        self.assertEqual(gate.skips_runs(message, ""), [])
        self.assertEqual(message.splitlines()[0], "feat(m01): x (#1)")

    def test_a_merge_that_github_shows_nowhere_yet_starts_nothing_twice(self):
        self.finished()
        self.github(slow=True)
        self.tick()
        self.github(pulls=[])  # not even in the list of closed ones
        self.tick()
        self.assertEqual(self.calls(), [])

    def test_old_pull_requests_are_not_read_again_every_round(self):
        self.finished(state="MERGED")
        mine = self.db()["pulls"][0]
        self.github(pulls=[{**mine, "number": n, "headRefName": f"fix/other{n}", "headRefOid": "0" * 40} for n in range(1, 352)], main="pending")
        self.git("push", "-q", "origin", "main:refs/heads/fix/not-merged")
        asked = []
        for _ in range(2):
            before = len(self.asked("pulls?state=closed"))
            self.tick()
            asked.append(len(self.asked("pulls?state=closed")) - before)
        self.assertEqual(asked, [4, 1])
        self.git("push", "-q", "origin", "main:refs/heads/fix/new")  # it could belong to an old one
        self.tick()
        self.assertEqual(len(self.asked("pulls?state=closed")), 9)


class Output(unittest.TestCase):
    def read(self, code):
        process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        try:
            return list(autopilot.lines(process))
        finally:
            process.kill()
            process.wait()
            process.stdout.close()

    def test_lines_come_whole_and_in_order(self):
        self.assertEqual(self.read("import sys; sys.stdout.write(''.join(f'{n} é\\n' for n in range(50000)) + 'end')"), [*(f"{n} é\n" for n in range(50000)), "end"])

    def test_a_line_that_is_too_long_comes_in_pieces(self):
        with mock.patch.object(autopilot, "MAX_LINE", 100_000):
            found = self.read("print('é' * 120_000); print('next')")
        self.assertEqual([len(x.encode()) >= 100_000 for x in found[:2]], [True, True])
        self.assertEqual(found[-1], "next\n")
        self.assertFalse(found[0].endswith("\n"))


class WithoutContainer(test_autopilot.Pilot):
    """The same for `isolation: none`, where the agent pushes by itself."""

    def test_a_program_that_left_the_group_does_not_hold_up_the_autopilot(self):
        self.script({"python": "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'], start_new_session=True)",
                     "says": "BLOCKED: stop here"})
        begin = time.monotonic()
        self.tick()
        self.assertLess(time.monotonic() - begin, 30)
        self.assertIn("stop here", self.state["blocked"])

    def test_an_old_merged_pull_request_does_not_make_the_work_endless(self):
        """Main stays red, and each session commits to a branch whose name was merged long ago."""
        self.pull("fix/deps", {"c.txt": "1"}, state="MERGED")
        self.github(main="failure")
        self.script(*[{"branch": "fix/deps", "files": {"d.txt": str(n)}} for n in range(9)])
        self.tick()
        self.assertIn("main is red is not solved after 4 attempts", self.state["blocked"])
        self.assertEqual(len(self.claude), 4)
