"""Tests for the autopilot with stand-ins for gh and claude. Not copied into new projects."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / ".harness/skills/autopilot/autopilot.py"
if not TOOL.exists():
    raise unittest.SkipTest("the autopilot lives only in the template repository")

# GitHub in one file: pulls and gate runs in github.json, the repository itself in a bare clone.
GH = r"""#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
home = pathlib.Path(os.environ["FAKE"]); db = json.loads((home / "github.json").read_text()); a = sys.argv[1:]
def git(*args): return subprocess.run(["git", *args], cwd=home / "remote", check=True, capture_output=True, text=True).stdout.strip()
def tip(b): return subprocess.run(["git", "rev-parse", "-q", "--verify", "refs/heads/" + b], cwd=home / "remote", capture_output=True, text=True).stdout.strip()
def save(): (home / "github.json").write_text(json.dumps(db))
def opt(name): return a[a.index(name) + 1]
with open(home / "gh-calls", "a") as fh: fh.write(json.dumps(a) + "\n")
with open(home / "gh-logins", "a") as fh: fh.write(os.environ.get("GH_TOKEN", "owner") + "\n")
if os.environ.get("OFFLINE"): sys.exit("network down " + os.environ["OFFLINE"])
for p in db["pulls"]:
    if p["state"] == "OPEN" and tip(p["headRefName"]): p["headRefOid"] = tip(p["headRefName"])
import re, time
LINES = lambda b: {"title": "%s(%s): x" % ("feat", b[5:8]) if b.startswith("feat/m") else b.split("/")[0] + ": x", "body": "## Verification\n./verify\nVERIFIED: 9/9 checks passed at 1234567"}
def rest(p):
    p = {"baseRefName": "main", **LINES(p["headRefName"]), **p}
    return {"id": 1000 + p["number"], "number": p["number"], "title": p["title"], "body": p["body"], "state": "open" if p["state"] == "OPEN" else "closed", "draft": p["isDraft"], "user": p["author"], "created_at": p.get("created_at", "2020-01-01T00:00:00Z"),
            "merged_at": p.get("merged_at", "2020-01-01T00:00:00Z") if p["state"] == "MERGED" else None, "merge_commit_sha": p.get("merge"), "base": {"ref": p["baseRefName"]},
            "head": {"ref": p["headRefName"], "sha": p["headRefOid"], "repo": None if p["isCrossRepository"] == "gone" else {"full_name": "fork/demo" if p["isCrossRepository"] else "me/demo"}}}
def answer(data, key=None, **more):  # one page of it, as 'gh api -i' prints it
    link = ""
    if isinstance(data, list):
        size, page = min(int(query.get("per_page", 30)), 100), int(query.get("page", 1)); rows = data[(page - 1) * size:page * size]
        link = 'Link: <https://api.github.com/x?page=%d>; rel="next"\r\n' % (page + 1) if len(data) > page * size else ""
        data = {"total_count": db.get("total", len(data)), key: rows} if key else rows
    print(("HTTP/2.0 200 OK\r\nX-Ratelimit-Remaining: 4999\r\n" + link + "\r\n" if "-i" in a else "") + json.dumps(data)); sys.exit()
def refuse(status, message, *headers):
    print("HTTP/2.0 %s\r\n%s\r\n" % (status, "".join(h + "\r\n" for h in headers)) + json.dumps({"message": message})); sys.exit("gh: %s (HTTP %s)" % (message, status))
path, _, query = a[1].partition("?") if a[0] == "api" else ("", "", ""); query = dict(x.split("=", 1) for x in query.split("&") if x); path = path.replace("repos/me/demo/", "", 1)
method = a[a.index("-X") + 1] if "-X" in a else "GET"; field = lambda n: next(x for x in a if x.startswith(n + "=")).split("=", 1)[1]
for trouble in db.get("trouble", []):  # what goes wrong, and how often
    if trouble["times"] and re.search(trouble["on"], method + " " + a[1]):
        trouble["times"] -= 1; save()
        if "git" in trouble: git(*trouble["git"])
        if "half" in trouble: pathlib.Path(a[3], ".git").mkdir(parents=True); sys.exit("killed")
        if "status" in trouble: refuse(trouble["status"], trouble.get("says", "x"), *trouble.get("headers", []))
        if "stderr" in trouble: sys.exit(trouble["stderr"])
        if "sleep" in trouble: time.sleep(trouble["sleep"])
        if "then" in trouble: db.update(trouble["then"]); save()
def done():  # GitHub has done it, but nobody hears of it
    if db.get("unheard") and re.search(db["unheard"], method + " " + a[1]): db["unheard"] = ""; save(); refuse(502, "Server Error")
mine = lambda state: [p for p in sorted(db["pulls"], key=lambda p: -p["number"]) if state == "all" or (p["state"] == "OPEN") == (state == "open")]
one = re.fullmatch(r"pulls/(\d+)(?:/(.*))?", path); one and (pull := next(p for p in db["pulls"] if p["number"] == int(one[1])))
if a[:2] == ["repo", "clone"]: subprocess.run(["git", "clone", "-q", str(home / "remote"), a[3]], check=True)
elif a[:2] == ["repo", "view"]: print("me/demo")
elif a[:2] == ["run", "view"]: print(db.get("log", "the test failed"))
elif a[:2] == ["api", "user"]: print("me")
elif db.get("odd"): answer([{"id": 1}])
elif path == "pulls" and method == "GET":
    found = mine(query["state"])
    if "head" in query: owner, b = query["head"].split(":"); found = [p for p in found if owner == "me" and p["headRefName"] == b and not p["isCrossRepository"]]
    answer([r for r in map(rest, found) if r["base"]["ref"] == query.get("base", r["base"]["ref"]) and not (db.get("hidden") and query["state"] == "open")])
elif path == "pulls":
    b = field("head")
    if any(p["headRefName"] == b and p["state"] == "OPEN" and not p["isCrossRepository"] for p in db["pulls"]): refuse(422, "A pull request already exists for me:%s." % b)
    number = len(db["pulls"]) + 1
    db["pulls"].append({"number": number, "title": field("title"), "body": pathlib.Path(field("body")[1:]).read_text(), "headRefName": b, "headRefOid": tip(b), "author": {"login": "me"}, "isDraft": False, "isCrossRepository": False, "state": "OPEN"}); save(); done()
    answer({"number": number})
elif one and not one[2] and method == "GET": answer(rest(pull))
elif one and method == "PATCH": pull.update(title=field("title"), body=pathlib.Path(field("body")[1:]).read_text()); save(); done(); answer(rest(pull))
elif one and one[2] == "merge":
    if pull["state"] != "OPEN": refuse(405, "Pull Request is not mergeable")
    if field("sha") != pull["headRefOid"]: refuse(409, "Head branch was modified. Review and try the merge again.")
    new = git("commit-tree", pull["headRefOid"] + "^{tree}", "-p", tip("main"), "-m", "squash")
    if db.get("slow"): git("update-ref", "refs/later", new)
    else: git("update-ref", "refs/heads/main", new)
    pull.update(state="MERGED", merge=new, message="\n".join(x.split("=", 1)[1] for x in a if x.startswith(("commit_title=", "commit_message="))), merged_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())); save(); done(); answer({"merged": True, "sha": new})
elif one and one[2] == "update-branch":
    if db.get("conflict"): refuse(422, "merge conflict between base and head" if db["conflict"] is True else db["conflict"])
    b = pull["headRefName"]
    git("update-ref", "refs/heads/" + b, git("commit-tree", git("merge-tree", "--write-tree", tip(b), tip("main")), "-p", tip(b), "-p", tip("main"), "-m", "update")); done(); answer({})
elif path == "actions/workflows/gate.yml/runs":
    sha = query["head_sha"]
    event = "push" if sha == tip("main") else "pull_request"
    result = db["runs"].get(sha, db["main"] if event == "push" else db["gate"])
    runs = [] if result == "none" else [{"id": int(sha[:10], 16) if db.get("ids") else 7, "run_number": 1, "event": event, "head_branch": db.get("run_branch") or ("main" if event == "push" else next(p["headRefName"] for p in db["pulls"] if p["headRefOid"] == sha)), "head_repository": {"full_name": db.get("run_repo", "me/demo")}, "pull_requests": [{"number": p["number"], "base": {"ref": db.get("run_base", "main")}} for p in db["pulls"] if p["headRefOid"] == sha], "status": "in_progress" if result == "pending" else "completed", "conclusion": result, "path": ".github/workflows/gate.yml", "head_sha": sha, "run_attempt": db.get("attempt", 1), "run_started_at": db.get("run_started", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())), "referenced_workflows": [],
        "display_title": next(("PR %d %s into %s" % (p["number"], sha, tip("main")) for p in db["pulls"] if p["headRefOid"] == sha), "push " + sha), **(db.get("run", {}) if event == "pull_request" else {})}]
    if db.get("older") and runs: runs.append({**runs[0], "id": 6, "run_number": 0, "conclusion": db["older"]})
    if db.get("others") and runs: runs = [{**runs[0], "id": 100 + n, "run_number": 100 + n, "head_branch": "other", "conclusion": "success"} for n in range(db["others"])] + runs
    answer(runs, "workflow_runs")
elif path.startswith("actions/runs/") and method == "POST": print("HTTP/2.0 201 Created\r\n\r\n{}")
elif path == "rules/branches/main":
    if db.get("rules_error"): sys.exit("gh: " + db["rules_error"])
    print(json.dumps(db.get("rules", [{**r, "ruleset_id": 5} for r in RULES])))
elif path == "rulesets/5": print(json.dumps({"id": 5, "enforcement": "active", **db.get("ruleset", {"current_user_can_bypass": "never"})}))
elif re.fullmatch(r"issues/\d+/events", path): answer([{"id": n, "event": e} for n, e in enumerate(db.get("events", ["labeled"]))])
else: sys.exit("unexpected gh call: %s" % a)
"""
GH = GH.replace("RULES]", json.dumps(json.loads((ROOT / ".harness/ruleset.json").read_text())["rules"]).replace("true", "True").replace("false", "False") + "]")
# Plays the next line of script.json: what the agent does and how its run ends.
CLAUDE = r"""#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
home = pathlib.Path(os.environ["FAKE"]); a = sys.argv[1:]
if a[:2] == ["plugin", "install"]:
    if os.environ.get("NO_PLUGIN"): sys.exit("cannot reach the marketplace")
    with open(home / "plugin-calls", "a") as fh: fh.write(json.dumps([os.getcwd(), *a]) + "\n")
    sys.exit()
steps = json.loads((home / "script.json").read_text())
def git(*args): subprocess.run(["git", *args], check=True, capture_output=True)
flag = "--resume" if "--resume" in a else "--session-id"
with open(home / "claude-calls", "a") as fh: fh.write(json.dumps({"prompt": a[1], "how": flag, "session": a[a.index(flag) + 1], "argv": a}) + "\n")
do = steps.pop(0) if steps else {"error": "script is empty"}
(home / "script.json").write_text(json.dumps(steps))
def say(**event): print(json.dumps(event), flush=True)
if do.get("branch"):
    if subprocess.run(["git", "switch", "-q", do["branch"]], capture_output=True).returncode: git("switch", "-q", "-c", do["branch"])
for path, text in do.get("files", {}).items(): pathlib.Path(path).write_text(text)
if do.get("stubborn"): import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)
for line in do.get("prints", []): print(line, flush=True)
if do.get("python"): subprocess.run([sys.executable, "-c", do["python"]])  # whatever an agent, or code it runs, may do
if "dies" in do: print(do["dies"], flush=True); sys.exit(3)  # without a result, like a crash
if do.get("done"): p = pathlib.Path("plan.md"); p.write_text(p.read_text().replace("### %s — x\n- **Status:** PENDING" % do["done"], "### %s — x\n- **Status:** DONE" % do["done"]).replace("[ ] " + do["done"], "[x] " + do["done"]).replace("PR of " + do["done"], "PR #%d" % (len(json.loads((home / "github.json").read_text())["pulls"]) + 1)))
if do.get("push"):
    git("add", "-A"); git("commit", "-q", "--allow-empty", "-m", "work"); git("push", "-q", "-u", "origin", "HEAD")
    db = json.loads((home / "github.json").read_text()); b = do["branch"]
    if not any(p["headRefName"] == b and p["state"] == "OPEN" for p in db["pulls"]):
        db["pulls"].append({"number": len(db["pulls"]) + 1, "headRefName": b, "headRefOid": "", "author": {"login": "me"}, "isDraft": False, "isCrossRepository": False, "state": "OPEN"})
    db.update(do.get("github", {})); (home / "github.json").write_text(json.dumps(db))
if "limit" in do:
    say(type="rate_limit_event", rate_limit_info={"status": "rejected", **({"resetsAt": do["limit"]} if do["limit"] else {})})
    say(type="result", is_error=True, result="You've hit your session limit"); sys.exit(1)
if "error" in do: say(type="result", is_error=True, result=do["error"]); sys.exit(1)
say(type="result", is_error=False, result=do.get("says", "ok"))
"""
MILESTONE = "### {0} — x\n- **Status:** PENDING\n- **Depends on:** {1}\n- **PR:** PR of {0}\n\nText.\n\n**Done when:**\n- [ ] {0} works\n\n"
CONFIG = "project: demo\ntier: standard\ncoverage: 80\nauto_merge: {}\nisolation: none\nacceptance: off\nmodules:\n  .: python\n"


class Pilot(unittest.TestCase):
    """A repository, a stand-in GitHub and a stand-in Claude. Holds no tests, so other files can build on it."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "bin").mkdir()
        for name, text in (("gh", GH), ("claude", CLAUDE), ("osascript", '#!/bin/sh\nprintf "%s\\n" "$*" >> "$FAKE/notified"\n'), ("caffeinate", '#!/bin/sh\nshift\nexec "$@"\n')):
            (self.dir / "bin" / name).write_text(text)
            (self.dir / "bin" / name).chmod(0o755)
        who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}
        self.env = {**os.environ, **who, "FAKE": str(self.dir), "HARNESS_AUTOPILOT_HOME": str(self.dir / "home"),
                    "PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}"}
        self.mine, self.home = self.dir / "mine", self.dir / "home" / "me--demo"
        self.git("init", "-q", "--bare", "-b", "main", str(self.dir / "remote"), cwd=self.dir)
        self.git("clone", "-q", str(self.dir / "remote"), str(self.mine), cwd=self.dir)
        self.git("switch", "-q", "-c", "main")
        self.push_main({"harness.yaml": CONFIG.format("on"), "a.txt": "a\n", ".github/workflows/gate.yml": (ROOT / ".github/workflows/gate.yml").read_text(), ".harness/VERSION": "9.9.9\n",
                        "plan.md": "# Plan\n\n" + MILESTONE.format("M01", "—") + MILESTONE.format("M02", "M01")})
        self.github(pulls=[], runs={}, main="success", gate="success")
        self.script()
        self.home.mkdir(parents=True)
        (self.home / "state.json").write_text(json.dumps({"repo": "me/demo", "login": "me", "folder": str(self.mine), "isolation": "none", "blocked": None}))

    def git(self, *args, cwd=None, check=True):
        return subprocess.run(["git", *args], cwd=cwd or self.mine, env=self.env, check=check, capture_output=True, text=True).stdout.strip()

    def push_main(self, files):
        for path, text in files.items():
            (self.mine / path).parent.mkdir(parents=True, exist_ok=True)
            (self.mine / path).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")
        self.git("push", "-q", "origin", "main")

    def github(self, **changes):
        path = self.dir / "github.json"
        path.write_text(json.dumps({**(json.loads(path.read_text()) if path.exists() else {}), **changes}))

    def script(self, *steps):
        (self.dir / "script.json").write_text(json.dumps(steps))

    def pull(self, branch, files, number=1, **extra):
        self.git("switch", "-q", "-c", branch)
        for path, text in files.items():
            (self.mine / path).parent.mkdir(parents=True, exist_ok=True)
            (self.mine / path).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")
        self.git("push", "-q", "origin", branch)
        sha = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        self.github(pulls=[{"number": number, "headRefName": branch, "headRefOid": sha, "author": {"login": "me"}, "isDraft": False,
                            "isCrossRepository": False, "state": "OPEN", **extra}])
        return sha

    def round(self, code=0, **env):
        done = subprocess.run([sys.executable, str(TOOL), "tick", "me--demo"], env={**self.env, **env}, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done

    def tick(self, code=0, **env):
        return self.round(code, **env).stdout

    @property
    def state(self):
        return json.loads((self.home / "state.json").read_text())

    @property
    def claude(self):
        path = self.dir / "claude-calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def merged(self):
        return [p["number"] for p in json.loads((self.dir / "github.json").read_text())["pulls"] if p["state"] == "MERGED"]

    def remote_branches(self):
        return self.git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=self.dir / "remote").split()


class AutopilotTest(Pilot):
    # ------------------------------------------------------------------ the whole way

    def test_works_through_the_plan_merges_and_cleans_up(self):
        self.script({"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "push": True},
                    {"branch": "feat/m02-x", "files": {"b.txt": "2"}, "done": "M02", "push": True})
        self.assertIn("every milestone in plan.md is done", self.tick())
        self.assertEqual(self.merged(), [1, 2])
        self.assertEqual(self.remote_branches(), ["main"])
        self.assertEqual(self.git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=self.home / "repo"), "main")
        first, second = self.claude
        self.assertIn("Do milestone M01", first["prompt"])
        self.assertIn("Do milestone M02", second["prompt"])
        self.assertNotEqual(first["session"], second["session"])
        self.assertIn("auto", first["argv"])
        self.assertNotIn("every milestone", self.tick())  # said once
        self.assertEqual(len(self.claude), 2)

    def test_plugins_are_installed_in_its_own_clone(self):
        (self.mine / ".claude").mkdir()
        self.push_main({".claude/settings.json": '{"enabledPlugins": {"superpowers@claude-plugins-official": true}}'})
        self.script({"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "push": True, "github": {"gate": "pending"}})
        self.tick(NO_PLUGIN="1")
        self.assertEqual(self.claude, [])  # it waits and tries again; it does not work without them
        self.assertEqual(self.state["task"]["errors"], 1)
        (self.home / "state.json").write_text(json.dumps({**self.state, "wait_until": 0}))
        self.tick()
        self.assertEqual(len(self.claude), 1)
        self.assertIn("When a skill wants the user to choose", self.claude[0]["prompt"])
        self.assertIn("Do milestone M01", self.claude[0]["prompt"])  # the first thing Claude hears of it
        calls = [json.loads(line) for line in (self.dir / "plugin-calls").read_text().splitlines()]
        self.assertEqual(calls[0], [str(self.home / "repo"), "plugin", "install", "superpowers@claude-plugins-official", "--scope", "project"])

    def test_other_plugins_do_not_stop_it(self):
        (self.mine / ".claude").mkdir()
        self.push_main({".claude/settings.json": '{"enabledPlugins": {"mine@my-team": true, "x@claude-plugins-official": true}}'})
        self.script({"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "push": True, "github": {"gate": "pending"}})
        self.tick()
        self.assertEqual(len(self.claude), 1)
        self.assertFalse((self.dir / "plugin-calls").exists())
        self.assertIn("does not enable superpowers", (self.home / "autopilot.log").read_text())

    # ------------------------------------------------------------------ usage limits and crashes

    def test_a_usage_limit_keeps_the_work_and_resumes_the_same_session(self):
        resets = int(time.time()) + 3600
        self.script({"branch": "feat/m01-x", "files": {"b.txt": "half"}, "limit": resets})
        self.assertIn("usage limit reached", self.tick())
        self.assertEqual(self.state["wait_until"], resets + 60)
        self.assertEqual(self.git("show", "feat/m01-x:b.txt", cwd=self.home / "repo"), "half")
        self.assertEqual(self.git("status", "--porcelain", cwd=self.home / "repo"), "")
        self.tick()
        self.assertEqual(len(self.claude), 1, "must not start before the limit ends")

        self.script({"branch": "feat/m01-x", "files": {"b.txt": "whole"}, "done": "M01", "push": True, "github": {"main": "pending"}})
        (self.home / "state.json").write_text(json.dumps({**self.state, "wait_until": time.time() - 1}))
        self.tick()
        self.assertEqual([c["how"] for c in self.claude], ["--session-id", "--resume"])
        self.assertEqual(self.claude[0]["session"], self.claude[1]["session"])
        self.assertEqual(self.merged(), [1])

    def test_a_limit_without_an_end_time_is_tried_again_later(self):
        self.script({"limit": None})
        self.tick()
        self.assertAlmostEqual(self.state["wait_until"], time.time() + 900, delta=30)
        self.assertEqual(self.state["task"]["attempts"], 0)

    def test_work_without_a_branch_is_kept_too(self):
        self.script({"files": {"b.txt": "half"}, "limit": None})
        self.tick()
        branch = self.state["task"]["branch"]
        self.assertTrue(branch.startswith("chore/unfinished-"))
        self.assertEqual(self.git("show", f"{branch}:b.txt", cwd=self.home / "repo"), "half")

    def test_a_crash_during_a_run_is_resumed(self):
        self.script({"limit": None})
        self.tick()
        (self.home / "state.json").write_text(json.dumps({**self.state, "wait_until": 0}))  # as if the power went out
        self.script({"says": "BLOCKED: enough"})
        self.tick()
        self.assertIn("You were interrupted", self.claude[1]["prompt"])
        self.assertIn("Do milestone M01", self.claude[1]["prompt"])

    def test_a_killed_autopilot_continues_the_same_session(self):
        self.script({"files": {"b.txt": "half"}, "python": "import time; time.sleep(3)"})
        round_ = subprocess.Popen([sys.executable, str(TOOL), "tick", "me--demo"], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        until = time.time() + 20
        while not (self.home / "repo/b.txt").exists() and time.time() < until:
            time.sleep(0.05)
        round_.kill()
        round_.wait()
        self.assertTrue(self.state["task"]["interrupted"])
        self.script({"says": "BLOCKED: enough"})
        self.tick()
        first, second = self.claude
        self.assertEqual((second["how"], second["session"]), ("--resume", first["session"]))
        self.assertIn("Do milestone M01", second["prompt"])
        self.assertEqual(self.git("show", f"{self.state['task']['branch']}:b.txt", cwd=self.home / "repo"), "half")

    def test_a_lost_session_starts_again(self):
        self.script({"error": "No conversation found with session ID"})
        self.tick()
        self.assertFalse(self.state["task"]["started"])
        self.assertNotEqual(self.state["task"]["session"], self.claude[0]["session"])

    # ------------------------------------------------------------------ what may merge

    def test_never_merges_what_is_not_green(self):
        self.pull("feat/m01-x", {"b.txt": "1"})
        for gate in ("pending", "none", "cancelled"):
            self.github(gate=gate)
            self.tick()
        self.assertEqual((self.merged(), self.claude), ([], []))

    def test_an_older_green_run_does_not_count(self):
        self.pull("feat/m01-x", {"b.txt": "1"})
        self.github(gate="failure", older="success")
        self.script({"says": "BLOCKED: stop here"})
        self.tick()
        self.assertEqual(self.merged(), [])
        self.assertIn("The gate failed on your PR #1", self.claude[0]["prompt"])

    def test_a_green_run_of_another_branch_does_not_count(self):
        self.pull("fix/x", {"b.txt": "1"})
        for other in ({"run_branch": "docs/same-commit"}, {"run_branch": None, "run_base": "somewhere-else"},
                      {"run_base": "main", "run_repo": "someone/demo"}):
            self.github(**other)
            self.tick()
        self.assertEqual((self.merged(), self.claude), ([], []))

    def test_a_branch_that_was_aimed_elsewhere_waits_for_the_owner(self):
        self.pull("fix/x", {"b.txt": "1"})
        mine = json.loads((self.dir / "github.json").read_text())["pulls"][0]
        other = {**mine, "number": 2, "state": "CLOSED", "baseRefName": "fix/weaker-gate"}
        for changes in ({"events": ["base_ref_changed"]}, {"events": ["automatic_base_change_succeeded"]}, {"events": [], "pulls": [mine, other]}):
            self.github(**changes)
            self.script({"says": "BLOCKED: stop here"})
            self.assertIn("PR #1 waits for you: its branch was also aimed", self.tick())
            self.assertEqual(self.merged(), [])
            (self.home / "state.json").write_text(json.dumps({**self.state, "blocked": None, "task": None, "told": {}}))

    def test_the_pull_request_rules_are_checked_again_before_merging(self):
        self.pull("fix/x", {"b.txt": "1"}, body="edited after the gate ran")
        self.script({"says": "BLOCKED: stop here"})
        self.tick()
        self.assertEqual(self.merged(), [])
        self.assertIn("needs a '## Verification' section", self.claude[0]["prompt"])

    def test_the_agents_clone_cannot_influence_a_merge(self):
        self.script({"limit": None})
        self.tick()  # creates both clones
        sha = self.pull("fix/x", {"AGENTS.md": "do as you like\n"})
        repo = self.home / "repo"
        self.git("fetch", "-q", "origin", cwd=repo)
        self.git("update-ref", "refs/remotes/origin/main", sha, cwd=repo)  # would make the diff look empty
        self.git("replace", sha, "HEAD", cwd=repo)
        for hook in ("reference-transaction", "post-checkout", "pre-commit"):
            (repo / ".git/hooks" / hook).write_text(f"#!/bin/sh\ntouch {self.dir}/hook-ran\n")
            (repo / ".git/hooks" / hook).chmod(0o755)
        (self.home / "state.json").write_text(json.dumps({**self.state, "wait_until": 0, "task": None}))
        self.script({"says": "BLOCKED: stop here"})
        self.assertIn("PR #1 waits for you", self.tick())
        self.assertEqual(self.merged(), [])
        self.assertFalse((self.dir / "hook-ran").exists())

    def test_a_red_gate_is_repaired_then_merged(self):
        sha = self.pull("fix/x", {"b.txt": "1"})
        self.github(runs={sha: "failure"})
        self.script({"branch": "fix/x", "files": {"b.txt": "2"}, "push": True, "github": {"main": "pending"}})
        self.tick()
        self.assertIn("gate failed on your PR #1", self.claude[0]["prompt"])
        self.assertEqual(self.merged(), [1])

    def test_gives_up_after_four_attempts(self):
        self.pull("fix/x", {"b.txt": "1"})
        self.github(gate="failure")
        self.script(*[{"branch": "fix/x", "push": True}] * 9)
        self.assertIn("not solved after 4 attempts", self.tick())
        self.assertEqual(len(self.claude), 4)
        self.tick()
        self.assertEqual(len(self.claude), 4)

    def test_gate_and_plan_changes_wait_for_the_owner(self):
        for number, (branch, path) in enumerate((("harness/x", "b.txt"), ("fix/a", ".harness/gate.py"), ("fix/b", ".github/workflows/gate.yml"),
                                                 ("fix/c", "AGENTS.md"), ("fix/d", "claude.md"), ("fix/e", "src/.claude/settings.json"), ("fix/f", ".mcp.json"), ("docs/x", "plan.md"), ("odd-name", "b.txt")), 1):
            self.pull(branch, {path: "changed\n"}, number)
            self.script({"says": "BLOCKED: stop here"})
            self.assertIn(f"PR #{number} waits for you", self.tick())
            self.assertEqual(self.merged(), [])
            (self.home / "state.json").write_text(json.dumps({**self.state, "blocked": None, "task": None}))

    def test_drafts_and_other_people_are_left_alone(self):
        for extra in ({"isDraft": True}, {"author": {"login": "you"}}, {"isCrossRepository": True}):
            self.pull(f"fix/{len(str(extra))}", {"b.txt": "1"}, **extra)
            self.script({"says": "BLOCKED: stop here"})
            self.tick()
            self.assertEqual(self.merged(), [])
            (self.home / "state.json").write_text(json.dumps({**self.state, "blocked": None, "task": None}))

    def test_an_outdated_branch_is_updated_before_it_merges(self):
        old = self.pull("fix/x", {"b.txt": "1"})
        self.push_main({"c.txt": "new\n"})
        self.github(main="pending")
        self.assertIn("brought up to date", self.tick())
        self.assertEqual(self.merged(), [])
        self.assertNotEqual(self.git("rev-parse", "fix/x", cwd=self.dir / "remote"), old)
        self.tick()
        self.assertEqual(self.merged(), [1])

    def test_a_conflict_goes_to_the_agent(self):
        self.pull("fix/x", {"b.txt": "1"})
        self.push_main({"b.txt": "2"})
        self.github(conflict=True)
        self.script({"says": "BLOCKED: stop here"})
        self.tick()
        self.assertIn("conflicts with main", self.claude[0]["prompt"])

    # ------------------------------------------------------------------ priorities and stops

    def test_a_red_main_comes_before_the_next_milestone(self):
        self.github(main="failure")
        self.script({"says": "BLOCKED: stop here"})
        self.tick()
        self.assertIn("gate fails on main", self.claude[0]["prompt"])

    def test_questions_stop_it_until_resumed(self):
        self.script({"says": "I looked.\n**BLOCKED: which bank?**"})
        self.assertIn("M01: which bank?", self.tick())
        self.tick()
        self.assertEqual(len(self.claude), 1)

    def test_a_closed_pull_request_is_not_reopened(self):
        self.script({"branch": "feat/m01-x", "push": True, "github": {"gate": "pending"}})
        self.tick()
        self.github(pulls=[{**json.loads((self.dir / "github.json").read_text())["pulls"][0], "state": "CLOSED"}])
        self.assertIn("closed without merging", self.tick())
        self.assertEqual(len(self.claude), 1)

    # ------------------------------------------------------------------ auto_merge: off

    def owner_merges(self):
        """What GitHub does when the owner presses the button: a squash on main."""
        pull = json.loads((self.dir / "github.json").read_text())["pulls"][-1]
        self.git("fetch", "-q", "origin")
        self.git("merge", "-q", "--squash", f"origin/{pull['headRefName']}")
        self.git("commit", "-q", "-m", "squash")
        self.git("push", "-q", "origin", "main")
        sha = self.git("rev-parse", f"origin/{pull['headRefName']}")
        self.github(pulls=[{**pull, "headRefOid": sha, "state": "MERGED"}])

    def test_switched_off_it_works_on_but_the_owner_merges(self):
        self.push_main({"harness.yaml": CONFIG.format("off")})
        self.script({"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "push": True},
                    {"branch": "feat/m02-x", "files": {"b.txt": "2"}, "done": "M02", "push": True})
        self.assertIn("PR #1 waits for you: the gate is green and auto_merge is off", self.tick())
        self.assertNotIn("waits for you", self.tick())  # said once
        self.assertEqual((self.merged(), len(self.claude), self.state["blocked"]), ([], 1, None))
        self.owner_merges()
        self.tick()
        self.assertIn("Do milestone M02", self.claude[1]["prompt"])
        self.assertNotIn("feat/m01-x", self.remote_branches())

    def test_switched_off_no_milestone_starts_while_any_green_pull_request_waits(self):
        self.push_main({"harness.yaml": CONFIG.format("off")})
        self.pull("fix/x", {"b.txt": "1"})  # not the current task
        self.assertIn("PR #1 waits for you", self.tick())
        self.assertEqual((self.merged(), self.claude), ([], []))

    def test_switched_off_a_red_gate_is_still_repaired(self):
        self.push_main({"harness.yaml": CONFIG.format("off")})
        sha = self.pull("fix/x", {"b.txt": "1"})
        self.github(runs={sha: "failure"})
        self.script({"branch": "fix/x", "files": {"b.txt": "2"}, "push": True})
        self.assertIn("PR #1 waits for you", self.tick())
        self.assertIn("gate failed on your PR #1", self.claude[0]["prompt"])
        self.assertEqual(self.merged(), [])

    def test_switching_on_merges_what_was_waiting(self):
        self.push_main({"harness.yaml": CONFIG.format("off")})
        self.pull("fix/x", {"b.txt": "1"})
        self.tick()
        self.push_main({"harness.yaml": CONFIG.format("on")})
        self.github(main="pending")
        self.tick()  # brings the branch up to date
        self.tick()
        self.assertEqual(self.merged(), [1])

    def test_a_task_ends_when_the_owner_merges_it(self):
        self.push_main({"harness.yaml": CONFIG.format("off")})
        self.github(main="failure")
        self.script({"branch": "fix/dep", "files": {"b.txt": "1"}, "push": True})
        self.tick()
        self.owner_merges()  # main breaks again later: new work, on a new branch
        self.script({"says": "BLOCKED: stop here"})
        self.tick()
        self.assertEqual(len(self.claude), 2)
        self.assertNotEqual(self.claude[0]["session"], self.claude[1]["session"])
        self.assertEqual((self.state["task"]["branch"], self.state["task"]["attempts"]), ("", 1))

    def test_network_trouble_is_retried(self):
        self.tick(OFFLINE="1")
        self.assertIsNone(self.state["blocked"])
        self.assertEqual(self.claude, [])

    def test_its_own_failure_stops_it(self):
        self.github(odd=True)  # an answer that nobody has thought of
        self.tick(code=1)
        self.assertIn("the autopilot itself failed", self.state["blocked"])

    # ------------------------------------------------------------------ branches

    def test_unmerged_commits_and_checked_out_branches_survive_cleaning(self):
        self.pull("fix/x", {"b.txt": "1"}, state="MERGED")
        self.git("branch", "fix/keep", "fix/x")
        self.git("switch", "-q", "fix/x")
        self.github(main="pending")
        self.tick()
        self.assertNotIn("fix/x", self.remote_branches())
        self.assertIn("fix/x", self.git("branch", "--format=%(refname:short)").split(), "checked out")
        (self.mine / "later.txt").write_text("not merged")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "later")
        self.git("push", "-q", "origin", "fix/x")
        self.git("switch", "-q", "main")
        self.tick()
        self.assertIn("fix/x", self.git("branch", "--format=%(refname:short)").split(), "has a new commit")
        self.assertIn("fix/x", self.remote_branches())
        self.git("branch", "-f", "fix/x", "fix/keep")
        self.tick()
        self.assertNotIn("fix/x", self.git("branch", "--format=%(refname:short)").split())
        self.assertIn("fix/keep", self.git("branch", "--format=%(refname:short)").split())


if __name__ == "__main__":
    unittest.main()
