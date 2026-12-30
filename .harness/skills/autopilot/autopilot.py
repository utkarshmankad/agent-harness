#!/usr/bin/env python3
"""Works through a project's plan without the owner: runs Claude, merges green pull requests, cleans up, continues.

  autopilot.py start FOLDER    begin, and keep going after restarts and usage limits (macOS launchd)
  autopilot.py status FOLDER   what it is doing, or why it stopped
  autopilot.py resume FOLDER   continue after you fixed what blocked it
  autopilot.py stop FOLDER     stop now; unfinished work is kept
  autopilot.py clean FOLDER    only delete branches whose pull request was merged
  autopilot.py tick KEY        one round; launchd calls this every two minutes

The agent never merges. This script does when harness.yaml on main says `auto_merge: on`, and only
what `held` and `gate_run` below allow. With `auto_merge: off` it does everything else and the owner merges.
The agent works in the clone 'repo', so it never touches files you are editing. Every decision about merging is read from
a second clone, 'control', where the agent does not work. Git and state.json hold everything it needs
to continue after a crash. Python 3.9+, needs git, gh and claude.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import agent_plugins  # noqa: E402
import gate  # noqa: E402

HOME = Path(os.environ.get("HARNESS_AUTOPILOT_HOME", "~/.local/state/agent-harness")).expanduser()
AGENTS = Path("~/Library/LaunchAgents").expanduser()
EVERY = 120                 # seconds between rounds
MAX_ATTEMPTS = 4            # finished runs for one task: the work itself, then repairs
MAX_ERRORS = 6              # crashed runs in a row
LIMIT_RETRY = 15 * 60       # when a usage limit does not say when it ends
ERROR_RETRY = 10 * 60
MAX_RUN = 6 * 60 * 60

RULES = """You run unattended: nobody can answer a question. Follow AGENTS.md.
When a skill wants the user to choose or approve something, the approved plan.md and docs/design.md are the answer.
Decide implementation details yourself, and write them under "Decisions" in the pull request. If a choice would change
the scope, the constitution or what a milestone means, use BLOCKED instead.
Never merge. When the gate is green, the autopilot or the owner merges your pull request, and the branch is deleted.
If CI, a scanner or a security review reports a security finding in this project's code or dependencies, confirm it and
fix it before anything else. If it is in the gate files, describe it under "Decisions" in the pull request instead.
A leaked secret always needs the owner. Never weaken a check or a test.
If you cannot continue without a decision from the owner, end your answer with one line: BLOCKED: <reason>"""


class Stop(Exception):
    """A message for the person at the command line."""


class Blocked(Exception):
    """The autopilot must not continue until the owner has looked."""


def run(argv: list, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run([str(a) for a in argv], cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check and done.returncode:
        raise Stop(f"'{' '.join(map(str, argv[:5]))}' failed: {(done.stderr or done.stdout).strip()[-500:]}")
    return done


def held(branch: str, changed: list) -> str:
    """Why a pull request waits for the owner. Empty when the autopilot may merge it."""
    match = gate.BRANCH.match(branch)
    if not match or match.group("kind") == "harness":
        return "only feat, fix, test, refactor, docs, ci and chore branches merge by themselves"
    guarded = [p for p in changed if gate.is_protected(p)]
    if guarded:
        return f"it changes the gate ({guarded[0]})"
    if "plan.md" in changed and not match.group("num"):
        return "it changes the approved plan"
    return ""


def next_milestone(plan: str) -> tuple:
    """(name, whether every milestone is done)"""
    found, errors = gate.parse_plan(plan)
    if errors:
        raise Blocked(f"plan.md is not valid: {errors[0]}")
    for name in sorted(found):
        if found[name]["status"] in ("PENDING", "IN_PROGRESS") and all(
                found[d]["status"] == "DONE" for d in found[name]["depends"]):
            return name, False
    return None, bool(found) and all(i["status"] == "DONE" for i in found.values())


class Autopilot:
    def __init__(self, key: str):
        self.key, self.dir = key, HOME / key
        self.repo_dir, self.control = self.dir / "repo", self.dir / "control"
        if not (self.dir / "state.json").is_file():
            raise Stop(f"the autopilot was never started for {key}")
        self.state = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        self.repo = self.state["repo"]

    # ------------------------------------------------------------------ small helpers

    def save(self, **changes) -> None:
        self.state.update(changes)
        temporary = self.dir / "state.json.new"
        temporary.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, self.dir / "state.json")

    def log(self, text: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}"
        print(line, flush=True)
        with (self.dir / "autopilot.log").open("a", encoding="utf-8") as log:
            log.write(line + "\n")

    def tell_owner(self, text: str) -> None:
        self.log(f"FOR YOU: {text}")
        if shutil.which("osascript"):
            script = "on run a\ndisplay notification (item 1 of a) with title (item 2 of a)\nend run"
            run(["osascript", "-e", script, text[:200], f"Autopilot: {self.repo}"], check=False)

    def git(self, *args, check: bool = True, cwd: Path | None = None) -> str:
        """Runs in the control clone unless told otherwise, and never runs hooks a project or an agent put there."""
        safe = ["--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
        return run(["git", *safe, *args], cwd or self.control, check).stdout.strip()

    def is_ancestor(self, older: str, newer: str, folder: Path | None = None) -> bool:
        return run(["git", "--no-replace-objects", "merge-base", "--is-ancestor", older, newer], folder or self.control,
                   check=False).returncode == 0

    def api(self, path: str) -> dict:
        return json.loads(run(["gh", "api", f"repos/{self.repo}/{path}"]).stdout)

    def show(self, revision: str, path: str) -> str:
        return run(["git", "--no-replace-objects", "show", f"{revision}:{path}"], self.control, check=False).stdout

    # ------------------------------------------------------------------ one round

    def tick(self) -> None:
        with (self.dir / "lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return  # the previous round is still working
            self.state = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
            if self.state.get("blocked") or self.state.get("wait_until", 0) > time.time():
                return
            try:
                for clone in (self.control, self.repo_dir):
                    if not (clone / ".git").exists():
                        run(["gh", "repo", "clone", self.repo, clone])
                while self.step():
                    pass
                self.save(network_errors=0)
            except Blocked as exc:
                self.save(blocked=str(exc))
                self.tell_owner(f"stopped: {exc}")
            except Stop as exc:  # usually the network; the next round tries again
                self.save(network_errors=self.state.get("network_errors", 0) + 1)
                self.log(f"will retry: {exc}")
                if self.state["network_errors"] == 30:
                    self.tell_owner(f"30 rounds in a row failed: {exc}")
            except Exception as exc:  # a bug here must not start Claude every two minutes
                self.save(blocked=f"the autopilot itself failed: {type(exc).__name__}: {exc}")
                self.tell_owner(self.state["blocked"])
                raise

    def step(self) -> bool:
        """Do the most urgent thing. True means: look again at once."""
        self.git("fetch", "-q", "--prune", "origin")
        try:
            auto_merge = gate.parse_config(self.show("origin/main", "harness.yaml"))["auto_merge"]
        except gate.ConfigError as exc:
            raise Blocked(str(exc)) from exc
        self.clean()

        task = self.state.get("task")
        if task and not task["interrupted"] and self.newest_pull(task).get("state") == "MERGED":
            self.save(task=None)  # the owner merged it
            task = None
        if task and task["interrupted"]:
            return self.work(task, "You were interrupted, for example by a usage limit. Unfinished changes are still here, "
                                   "perhaps in a commit named 'wip'. Check git status and git log, then finish the task.")
        busy = self.pull_requests(auto_merge)
        if busy is not None:
            return busy

        head = self.git("rev-parse", "origin/main")
        verdict, run_id = self.gate_run(head)
        if verdict == "pending" and run_id:
            return False
        if verdict == "failed":
            return self.work(self.task_for("main is red"), (
                f"The gate fails on main: run {run_id}, see `gh run view {run_id} --log-failed`. A new vulnerability in a "
                "dependency is the usual cause. Fix it on a fix/ branch from origin/main and open a pull request."))

        name, finished = next_milestone(self.show("origin/main", "plan.md"))
        if name:
            self.save(finished=False)
            return self.work(self.task_for(name), (
                f"Do milestone {name} from plan.md. If a branch for it exists already, continue there."))
        self.save(task=None)
        if finished and not self.state.get("finished"):
            self.save(finished=True)
            self.tell_owner("every milestone in plan.md is done")
        return False

    # ------------------------------------------------------------------ pull requests

    def gate_run(self, sha: str, branch: str = "main", number: int | None = None) -> tuple:
        """('passed' | 'failed' | 'cancelled' | 'pending', run id) for the newest gate run on this commit.

        For a pull request, only its own runs into main count: the same commit can also be in a pull request with
        another branch or target, which is judged by other rules."""
        runs = [r for r in self.api(f"actions/workflows/gate.yml/runs?head_sha={sha}&per_page=50")["workflow_runs"]
                if r["head_branch"] == branch and (r["event"] == "pull_request") == (branch != "main")
                and r["head_repository"]["full_name"] == self.repo
                and (number is None or any(p["number"] == number and p["base"]["ref"] == "main" for p in r["pull_requests"]))]
        if not runs:
            return "pending", None
        newest = max(runs, key=lambda r: r["run_number"])
        if newest["status"] != "completed":
            return "pending", newest["id"]
        return {"success": "passed", "cancelled": "cancelled"}.get(newest["conclusion"], "failed"), newest["id"]

    def pull_requests(self, auto_merge: bool) -> bool | None:
        """Move open pull requests along. None when there is nothing left to wait for."""
        me = self.state["login"]
        fields = "number,title,body,headRefName,headRefOid,author,isDraft,isCrossRepository"
        pulls = json.loads(run(["gh", "pr", "list", "-R", self.repo, "--state", "open", "--base", "main",
                                "--limit", "100", "--json", fields]).stdout)
        waiting = False
        for pull in sorted(pulls, key=lambda p: p["number"]):
            number, branch, sha = pull["number"], pull["headRefName"], pull["headRefOid"]
            if pull["isCrossRepository"] or pull["isDraft"] or pull["author"]["login"] != me:
                continue
            if self.git("rev-parse", "-q", "--verify", f"origin/{branch}", check=False) != sha:
                return False  # pushed a moment ago; look again next round
            changed = [p for p in self.git("diff", "--name-only", "--no-renames", "-z", f"origin/main...{sha}").split("\0") if p]
            reason = held(branch, changed)
            if reason:
                waiting |= self.leave_to_owner(number, branch, sha, reason)
                continue
            if not self.is_ancestor("origin/main", sha):
                done = run(["gh", "api", "-X", "PUT", f"repos/{self.repo}/pulls/{number}/update-branch",
                            "-f", f"expected_head_sha={sha}"], check=False)
                if done.returncode == 0:
                    self.log(f"PR #{number}: brought up to date with main")
                    waiting = True
                    continue
                if "conflict" not in (done.stdout + done.stderr).lower():
                    raise Stop(f"could not update PR #{number}: {done.stderr.strip()}")
                return self.work(self.task_for(f"PR #{number}", branch), (
                    f"PR #{number} (branch {branch}) conflicts with main. Merge origin/main into it, resolve the conflicts "
                    "without losing either side, run ./verify and push."))
            verdict, run_id = self.gate_run(sha, branch, number)
            if verdict == "passed" and self.aimed_elsewhere(number, branch):
                waiting |= self.leave_to_owner(number, branch, sha, "its branch was also aimed at a branch other than main")
                continue
            if verdict == "passed":
                # The title and description can change after the run, so apply the pull request rules once more.
                errors = gate.judge_pr(
                    pull["title"], pull["body"], branch, str(number), changed, self.show("origin/main", "plan.md"),
                    self.show(sha, "plan.md"), inline_tests=gate.has_inline_tests(self.control, "origin/main", sha, changed))
                if errors:
                    return self.work(self.task_for(f"PR #{number}", branch), (
                        f"Your PR #{number} (branch {branch}) breaks the pull request rules. Fix them:\n- " + "\n- ".join(errors)))
                if not auto_merge:
                    self.leave_to_owner(number, branch, sha, "the gate is green and auto_merge is off")
                    waiting = True  # the next milestone builds on this one
                    continue
                run(["gh", "pr", "merge", number, "-R", self.repo, "--squash", "--match-head-commit", sha])
                self.log(f"PR #{number}: gate green, merged ({branch})")
                self.save(task=None)
                return True
            if verdict == "failed":
                return self.work(self.task_for(f"PR #{number}", branch), (
                    f"The gate failed on your PR #{number} (branch {branch}), run {run_id}. See `gh pr checks {number}` and "
                    f"`gh run view {run_id} --log-failed`. Fix the cause, run ./verify and push to the same branch."))
            if verdict == "cancelled":
                run(["gh", "run", "rerun", run_id, "-R", self.repo])
            waiting = True
        return False if waiting else None

    def aimed_elsewhere(self, number: int, branch: str) -> bool:
        """GitHub lists a run under a pull request's current target, not the one it ran against. The target's gate.yml
        decides what ran, so a branch that ever had another target cannot be trusted to have passed main's gate.
        GitHub has several events for a changed target, some automatic, so any event about a base counts."""
        pulls = json.loads(run(["gh", "pr", "list", "-R", self.repo, "--state", "all", "--head", branch, "--limit", "100",
                                "--json", "number,baseRefName"]).stdout)
        events = run(["gh", "api", "--paginate", f"repos/{self.repo}/issues/{number}/events?per_page=100", "--jq",
                      ".[].event"]).stdout.split()
        return any(p["baseRefName"] != "main" for p in pulls) or any("base" in e for e in events)

    def leave_to_owner(self, number: int, branch: str, sha: str, reason: str) -> bool:
        """Say it once for each commit. True when the current task cannot continue without this pull request."""
        if self.state.setdefault("told", {}).get(str(number)) != sha:
            self.state["told"][str(number)] = sha
            self.save()
            self.tell_owner(f"PR #{number} waits for you: {reason}")
        task = self.state.get("task")
        return bool(task and task.get("branch") == branch)

    # ------------------------------------------------------------------ the agent

    def task_for(self, name: str, branch: str = "") -> dict:
        """The current task when it is the same work, so its session and attempts carry on. Otherwise a new one."""
        task = self.state.get("task")
        if task and (task["name"] == name or (branch and task.get("branch") == branch)):
            return task
        return {"name": name, "branch": branch, "session": str(uuid.uuid4()), "started": False,
                "attempts": 0, "errors": 0, "interrupted": False}

    def work(self, task: dict, request: str) -> bool:
        if task["attempts"] >= MAX_ATTEMPTS:
            raise Blocked(f"{task['name']} is not solved after {MAX_ATTEMPTS} attempts")
        pull = self.newest_pull(task)
        if pull.get("state") == "CLOSED":
            raise Blocked(f"PR #{pull['number']} for {task['name']} was closed without merging")
        if task["interrupted"]:
            request += f"\n\nThe task was: {task['request']}" if task.get("request") else ""
        else:
            self.prepare(task)
            task["request"] = request
        task["interrupted"] = True  # until the agent ends normally; survives a crash or a power cut
        self.save(task=task)
        outcome, detail = self.agent(task, f"{request}\n\n{RULES}")
        try:
            self.keep_work(task)
        except Stop as exc:  # never start Claude again and again on top of this
            raise Blocked(f"could not save the work in {self.repo_dir}: {exc}") from exc
        if outcome == "limit":
            until = detail or time.time() + LIMIT_RETRY
            self.save(task=task, wait_until=until)
            self.log(f"{task['name']}: usage limit reached; continues after {time.strftime('%a %H:%M', time.localtime(until))}")
            return False
        if outcome == "error":
            task["errors"] += 1
            self.save(task=task, wait_until=time.time() + ERROR_RETRY)
            self.log(f"{task['name']}: the agent stopped with an error: {detail}")
            if task["errors"] >= MAX_ERRORS:
                raise Blocked(f"the agent failed {MAX_ERRORS} times in a row: {detail}")
            return False
        task.update(interrupted=False, errors=0, attempts=task["attempts"] + 1)
        self.save(task=task)
        reason = re.search(r"^\W*BLOCKED:\W*(.+)$", detail, re.M)
        if reason:
            raise Blocked(f"{task['name']}: {reason.group(1).strip()}")
        self.log(f"{task['name']}: the agent finished (attempt {task['attempts']})")
        return True

    def newest_pull(self, task: dict) -> dict:
        if not task.get("branch"):
            return {}
        pulls = json.loads(run(["gh", "pr", "list", "-R", self.repo, "--state", "all", "--head", task["branch"],
                                "--json", "number,state"]).stdout)
        return max(pulls, key=lambda p: p["number"], default={})

    def prepare(self, task: dict) -> None:
        """Put the clone on the task's branch, or on the newest main for new work."""
        repo = self.repo_dir
        self.git("fetch", "-q", "--prune", "origin", cwd=repo)
        if not task["branch"]:
            self.git("switch", "-q", "--detach", "origin/main", cwd=repo)
            return
        self.git("switch", "-q", task["branch"], cwd=repo)
        if self.git("rev-parse", "-q", "--verify", f"origin/{task['branch']}", check=False, cwd=repo):
            self.git("merge", "-q", "--ff-only", f"origin/{task['branch']}", check=False, cwd=repo)

    def keep_work(self, task: dict) -> None:
        """Commit whatever the agent left behind, locally, so nothing depends on an open window."""
        repo = self.repo_dir
        branch = self.git("branch", "--show-current", cwd=repo)
        if self.git("status", "--porcelain", cwd=repo):
            if not branch or branch in ("main", "master"):
                branch = f"chore/unfinished-{task['session'][:8]}"
                self.git("switch", "-q", "-c", branch, cwd=repo)
            self.git("add", "-A", cwd=repo)
            self.git("commit", "-q", "-m", f"wip: unfinished work on {task['name']}", cwd=repo)
        if branch and branch not in ("main", "master"):
            task["branch"] = branch

    def agent(self, task: dict, prompt: str) -> tuple:
        """('done', answer), ('limit', when it ends or None) or ('error', reason)"""
        plugins, problems = agent_plugins.install(self.repo_dir)
        if problems:
            return "error", "plugin not installed: " + "; ".join(problems)
        if not plugins:
            self.log(f"{task['name']}: .claude/settings.json does not enable superpowers, so Claude works without it")
        if task["started"]:
            session = ["--resume", task["session"]]
        else:
            session = ["--session-id", task["session"]]
            task["started"] = True
            self.save(task=task)
        argv = ["claude", "-p", prompt, *session, "--output-format", "stream-json", "--verbose",
                "--permission-mode", "auto", "--permission-prompts", "none"]
        if shutil.which("caffeinate"):
            argv = ["caffeinate", "-i", *argv]  # an idle Mac must not fall asleep halfway
        self.log(f"{task['name']}: Claude {'continues' if session[0] == '--resume' else 'starts'}, session {task['session']}")
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        result, resets, limited, tail = None, None, False, ""
        with (self.dir / "agent.log").open("a", encoding="utf-8") as log:
            process = subprocess.Popen(argv, cwd=self.repo_dir, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            timer = threading.Timer(MAX_RUN, process.terminate)
            timer.start()
            try:
                for line in process.stdout:
                    log.write(line)
                    try:
                        event = json.loads(line)
                    except ValueError:
                        tail = line.strip() or tail
                        continue
                    if not isinstance(event, dict):
                        continue
                    info = event.get("rate_limit_info") or {}
                    if event.get("type") == "rate_limit_event":
                        limited = info.get("status") == "rejected"
                        resets = info.get("resetsAt") if limited else None
                    if event.get("type") == "assistant" and event.get("error") == "rate_limit":
                        limited = True
                    if event.get("type") == "result":
                        result = event
                process.wait()
            finally:
                timer.cancel()
        answer = str((result or {}).get("result") or "")
        if result and not result.get("is_error"):
            return "done", answer
        if limited or re.search(r"hit your .*limit", answer):
            return "limit", resets + 60 if resets and resets > time.time() else None
        reason = answer or tail or f"exit code {process.returncode}"
        if "No conversation found" in reason + tail:  # start again; the branch and its commits are still there
            task.update(session=str(uuid.uuid4()), started=False)
        return "error", reason[:300]

    # ------------------------------------------------------------------ branches

    def clean(self) -> None:
        """Delete branches whose pull request was merged, but only when they hold nothing beyond what was merged."""
        merged = json.loads(run(["gh", "pr", "list", "-R", self.repo, "--state", "merged", "--base", "main", "--limit", "200",
                                 "--json", "number,headRefName,headRefOid,isCrossRepository"]).stdout)
        remote = {}
        for line in self.git("ls-remote", "--heads", "origin").splitlines():
            sha, ref = line.split("\t")
            remote[ref.replace("refs/heads/", "", 1)] = sha
        for pull in merged:
            branch, sha = pull["headRefName"], pull["headRefOid"]
            if pull["isCrossRepository"] or branch in ("main", "master"):
                continue
            if remote.get(branch) == sha:
                # the lease makes GitHub refuse if someone pushed in the meantime
                self.git("push", "-q", f"--force-with-lease=refs/heads/{branch}:{sha}", "origin", f":refs/heads/{branch}")
                self.log(f"deleted branch {branch} on GitHub (PR #{pull['number']} is merged)")
            for folder in (self.repo_dir, Path(self.state["folder"])):
                self.clean_local(folder, branch, sha)

    def clean_local(self, folder: Path, branch: str, sha: str) -> None:
        if not (folder / ".git").exists():
            return
        tip = self.git("rev-parse", "-q", "--verify", f"refs/heads/{branch}", check=False, cwd=folder)
        if not tip or not (self.is_ancestor(tip, sha) or self.is_ancestor(tip, sha, folder)):
            return  # gone already, or it has commits that were not merged
        if folder == self.repo_dir and self.git("branch", "--show-current", cwd=folder) == branch \
                and not self.git("status", "--porcelain", cwd=folder):
            self.git("switch", "-q", "--detach", "origin/main", cwd=folder)
        self.git("branch", "-D", branch, check=False, cwd=folder)  # git refuses a checked-out branch
        if not self.git("rev-parse", "-q", "--verify", f"refs/heads/{branch}", check=False, cwd=folder):
            self.log(f"deleted local branch {branch} in {folder}")


# ---------------------------------------------------------------------- commands

def key_of(folder: Path) -> tuple:
    repo = run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], folder).stdout.strip()
    return repo, repo.replace("/", "--")


def plist(key: str) -> Path:
    return AGENTS / f"agent-harness.autopilot.{key}.plist"


def start(folder: Path) -> str:
    if sys.platform != "darwin":
        raise Stop("start needs macOS. Elsewhere, let cron run 'autopilot.py tick KEY' every two minutes.")
    missing = [t for t in ("git", "gh", "claude") if not shutil.which(t)]
    if missing:
        raise Stop(f"not installed: {', '.join(missing)}")
    key = register(folder)
    AGENTS.mkdir(parents=True, exist_ok=True)
    with plist(key).open("wb") as file:
        plistlib.dump({
            "Label": plist(key).stem, "StartInterval": EVERY, "RunAtLoad": True, "ProcessType": "Background",
            "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "tick", key],
            "EnvironmentVariables": {"PATH": os.environ["PATH"], "HARNESS_AUTOPILOT_HOME": str(HOME)},
            "StandardOutPath": "/dev/null", "StandardErrorPath": str(HOME / key / "crash.log")}, file)
    run(["launchctl", "bootout", f"gui/{os.getuid()}/{plist(key).stem}"], check=False)
    run(["launchctl", "bootstrap", f"gui/{os.getuid()}", plist(key)])
    return f"The autopilot runs for {key.replace('--', '/')}. Log: {HOME / key / 'autopilot.log'}"


def register(folder: Path) -> str:
    """Create or refresh the state, keeping an unfinished task."""
    repo, key = key_of(folder)
    login = run(["gh", "api", "user", "--jq", ".login"]).stdout.strip()
    (HOME / key).mkdir(parents=True, exist_ok=True)
    path = HOME / key / "state.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    path.write_text(json.dumps({**old, "repo": repo, "login": login, "folder": str(folder), "blocked": None}, indent=2) + "\n",
                    encoding="utf-8")
    return key


def status(pilot: Autopilot) -> str:
    state, task = pilot.state, pilot.state.get("task")
    if state.get("blocked"):
        now = f"BLOCKED: {state['blocked']}\nFix that, then run: autopilot.py resume {state['folder']}"
    elif state.get("wait_until", 0) > time.time():
        now = f"waiting until {time.strftime('%a %d %b %H:%M', time.localtime(state['wait_until']))}, then continues"
    elif state.get("finished"):
        now = "every milestone is done; still watching main"
    else:
        now = "working or watching"
    lines = [f"{pilot.repo}: {now}", f"running: {'yes' if plist(pilot.key).exists() else 'no, use start'}"]
    if task:
        lines.append(f"task: {task['name']}, branch {task['branch'] or '-'}\n"
                     f"read its session: cd {pilot.repo_dir} && claude --resume {task['session']}")
    log = pilot.dir / "autopilot.log"
    return "\n".join(lines + (log.read_text(encoding="utf-8").splitlines()[-8:] if log.exists() else []))


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("start", "status", "resume", "stop", "clean"):
        commands.add_parser(name).add_argument("folder", type=Path)
    commands.add_parser("tick").add_argument("key")
    args = parser.parse_args(argv)
    try:
        if args.command == "tick":
            Autopilot(args.key).tick()
            return 0
        folder = args.folder.expanduser().resolve()
        if args.command == "start":
            print(start(folder))
            return 0
        pilot = Autopilot(key_of(folder)[1])
        if args.command == "status":
            print(status(pilot))
        elif args.command == "clean":
            pilot.clean()
        elif args.command == "resume":
            task = pilot.state.get("task")
            if task:
                task.update(attempts=0, errors=0)
            pilot.save(blocked=None, wait_until=0, task=task)
            print("It continues within two minutes.")
        else:
            run(["launchctl", "bootout", f"gui/{os.getuid()}/{plist(pilot.key).stem}"], check=False)
            plist(pilot.key).unlink(missing_ok=True)
            print("Stopped. Unfinished work is kept; 'start' continues it.")
    except Stop as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
