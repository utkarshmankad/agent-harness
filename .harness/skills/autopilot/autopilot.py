#!/usr/bin/env python3
"""Works through a project's plan without the owner: runs Claude, merges green pull requests, cleans up, continues.

  autopilot.py login FOLDER    store the two logins it needs; do this first
  autopilot.py start FOLDER    begin, and keep going after restarts and usage limits (macOS launchd)
  autopilot.py status FOLDER   what it is doing, or why it stopped
  autopilot.py resume FOLDER   continue after you fixed what blocked it
  autopilot.py stop FOLDER     stop now; unfinished work is kept
  autopilot.py log FOLDER      show or set the limits of its logs: --mb, --files, --days, --transcript
  autopilot.py metrics FOLDER  how well it works and what it costs; --json for programs. Nothing is sent anywhere
  autopilot.py clean FOLDER    only delete branches whose pull request was merged
  autopilot.py tick KEY        one round; launchd calls this every two minutes

The agent never merges. This script does when harness.yaml on main says `auto_merge: on`, and only
what `held` and `gate_run` below allow. With `auto_merge: off` it does everything else and the owner merges.
Before a merge, a second session that did not write the change reviews it, and a test it wrote has to pass (acceptance.py).
The agent works in a container (isolation.py) without your files and without any login. It hands over its commits; this
script checks them, pushes them and opens the pull request. Every decision is read from the clone 'control', which the
agent cannot reach. Git and state.json hold everything it needs to continue after a crash.
Only `isolation: none` in harness.yaml on main lets the agent work on this computer, in the clone 'repo', with your rights.
Python 3.9+, needs git, gh and docker (on macOS also colima).
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import hashlib
import itertools
import json
import os
import plistlib
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import acceptance  # noqa: E402
import agent_plugins  # noqa: E402
import common  # noqa: E402
import gate  # noqa: E402
import github  # noqa: E402
import isolation  # noqa: E402
import journal  # noqa: E402
import metrics  # noqa: E402
import protection  # noqa: E402

HOME = Path(os.environ.get("HARNESS_AUTOPILOT_HOME", "~/.local/state/agent-harness")).expanduser()
AGENTS = Path("~/Library/LaunchAgents").expanduser()
EVERY = 120                 # seconds between rounds
MAX_ATTEMPTS = 4            # finished runs for one task: the work itself, then repairs
MAX_ERRORS = 6              # crashed runs in a row
LIMIT_RETRY = 15 * 60       # when a usage limit does not say when it ends
ERROR_RETRY = 10 * 60
MAX_RUN = 6 * 60 * 60
MAX_REVIEW = 2 * 60 * 60
MAX_TEST = 30 * 60
MAX_DIFF = 2_000_000
MAX_TURNS = 4               # of the reviewer in one review: a test, then its verdict or a better test
MAX_LIMITS = 5              # reviews of one change that a usage limit cut off
MAX_TRIES = 3               # reviews without a usable answer, for one change
MAX_WAIT = 8 * 24 * 60 * 60  # no usage limit lasts longer, whatever the agent's output says
MAX_LINE = 10_000_000
MAX_CALL = 10 * 60          # one call of git or gh
MAX_ASK = 60                # one question to GitHub
MAX_ROUNDS = 30             # that fail in a row, about a day
MAX_RERUNS = 3              # of a gate run that was cancelled
NO_RUN = 30 * 60            # GitHub usually starts a run within seconds
LONG_RUN = 6 * 60 * 60      # GitHub ends a job after this time, so a run that takes longer is waiting for something
LEFT_OPEN = 5               # seconds to read on when a program has ended, but something it started keeps its output open
LAG = 10 * 60               # how long GitHub may show a merge in one place and not yet in another
THIS = "PR #THIS"           # what the agent writes in plan.md, because it cannot know the number

# What follows a word such as 'token' in ordinary text: a sentence after a colon, a variable, or a stand-in for a value.
ORDINARY = re.compile(r"(?i)(" + common.NAME + r"[\w.-]{0,60})(?::[ \t]+`?(?-i:[A-Z]?[a-z]{1,12}(?=[ \t]+[\w(]{1,20}\b)|(?:string|str|required|optional|missing|empty|hashed|unchanged|no|yes))(?![\w@$!%&*#/+=:-]|[ \t]*[=|\[<'\"])|[ \t]*[:=][ \t]*`?"
                      r"(?:none|null|nil|undefined|true|false|\.\.\.|\$\{\{ ?[a-z]{1,20}\.\w{1,60} ?\}\}|(?-i:\$\{?[A-Z][A-Z0-9_]{0,60}\}?)|<[a-z -]{1,60}>)(?![\w@$!%&*#/+=:-]))")

RULES = """You run unattended: nobody can answer a question. Follow AGENTS.md.
When a skill wants the user to choose or approve something, the approved plan.md and docs/design.md are the answer.
Decide implementation details yourself, and write them under "Decisions" in the pull request. If a choice would change
the scope, the constitution or what a milestone means, use BLOCKED instead.
Somebody who does not know your reasons reviews the result against plan.md, the constitution and docs/design.md of main,
with a test of their own. A pull request that changes docs/design.md waits for the owner: change it only when it would be wrong otherwise.
Never merge. When the gate is green, the autopilot or the owner merges your pull request, and the branch is deleted.
If CI, a scanner or a security review reports a security finding in this project's code or dependencies, confirm it and
fix it before anything else. If it is in the gate files, describe it under "Decisions" in the pull request instead.
A leaked secret always needs the owner. Never weaken a check or a test.
If you cannot continue without a decision from the owner, end your answer with one line: BLOCKED: <reason>"""


BOXED = """You work in a container. You have no GitHub login and no `gh`: do not try to push. Only the package registries of
this project's stacks can be reached: no web pages and no web search. This replaces the steps of AGENTS.md about pushing and opening the pull request:
- Commit your finished work on a branch with the right name.
- Write the pull request to /work/task/pull-request.md: the title on the first line, an empty line, then the description
  with every section of the template. Write it again whenever title or description must change.
- For a milestone, set it to DONE and tick its boxes at the same time, and write `PR #THIS` as its pull request.
The autopilot checks your commits, pushes them, opens the pull request and fills in the number. It refuses a branch if any of
its commits touches a gate file, also when a later commit takes that back."""


BUSY = "the autopilot is working right now. Try again later, or stop it first."


class Stop(Exception):
    """A message for the person at the command line."""


class GitHubSays(Stop):
    """GitHub did not do what was asked. `said` is its whole answer."""

    def __init__(self, path: str, text: str, said: str):
        super().__init__(f"GitHub refused {path}: {text}")
        self.text, self.said = text, said


class Limited(Stop):
    def __init__(self, until: float):
        super().__init__(f"GitHub's limit is reached until {time.strftime('%H:%M', time.localtime(until))}")
        self.until = until


class Refused(Exception):
    """What the agent did cannot be used. It is told why, and tries again."""


class UsageLimit(Exception):
    def __init__(self, until, counts):
        super().__init__("usage limit")
        self.until, self.counts = until, counts


class Blocked(Exception):
    """The autopilot must not continue until the owner has looked."""


LOGIN: dict = {}  # the variables with which git and gh use the autopilot's own token; empty with isolation: none


def stored(name: str, prefix: str, what: str) -> str:
    """A login from its file. Refused when others may read it, or when it is another kind of login."""
    path = HOME / name
    how = "Run: autopilot.py login FOLDER"
    if not path.is_file():
        raise Blocked(f"{what} is missing. {how}")
    if path.stat().st_mode & 0o077:
        raise Blocked(f"others may read {path}. Run: chmod 600 {path}")
    text = path.read_text(encoding="utf-8").strip()
    if not text.startswith(prefix):
        raise Blocked(f"{path} does not hold {what}. {how}")
    return journal.remember(text)


def github_login(key: str) -> dict:
    """A token for one repository, not the owner's own login, which could change every repository."""
    token = stored(f"{key}/github-token", "github_pat_", "the fine-grained GitHub token for this repository")
    return {"GH_TOKEN": token, "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_1": "!gh auth git-credential",
            "GIT_SSH_COMMAND": "false"}  # never the owner's SSH key


def run(argv: list, cwd: Path | None = None, check: bool = True, env: dict | None = None, limit: int | None = None) -> subprocess.CompletedProcess:
    """Without an answer in time it is always a Stop, also with check=False: silence is not a 'no'."""
    argv, limit = [str(a) for a in argv], limit or MAX_CALL
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:  # not pipes: what it leaves running would keep them open
        process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env={**os.environ, **LOGIN, **(env or {})})
        try:
            process.wait(limit)
        except subprocess.TimeoutExpired:
            end_tree(process, False)
            raise Stop(f"'{journal.clean(' '.join(argv[:3]))}' timed out after {limit} seconds") from None
        except BaseException:
            end_tree(process, False)
            raise
        said = []
        for file in (out, err):
            file.seek(0)
            said.append(file.read().decode("utf-8", "replace").replace("\r\n", "\n"))
    done = subprocess.CompletedProcess(argv, process.returncode, *said)
    if check and done.returncode:
        raise Stop(f"'{journal.clean(' '.join(map(str, argv[:5])))}' failed: {journal.ending(done.stderr or done.stdout).strip()[-500:]}")
    return done


def held(branch: str, changed: list) -> str:
    """Why a pull request waits for the owner. Empty when the autopilot may merge it."""
    match = gate.BRANCH.match(branch)
    if not match or match.group("kind") == "harness":
        return "only feat, fix, test, refactor, docs, ci and chore branches merge by themselves"
    guarded = [p for p in changed if gate.is_protected(p)]
    if guarded:
        return f"it changes the gate ({guarded[0]})"
    if any(unicodedata.normalize("NFKC", p).casefold() == "docs/design.md" for p in changed):
        return "it changes docs/design.md, which work is judged by"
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


def notice(title: str, text: str) -> None:
    text = journal.brief(text)
    if shutil.which("osascript"):
        script = "on run a\ndisplay notification (item 1 of a) with title (item 2 of a)\nend run"
        run(["osascript", "-e", script, text[:200], title], check=False)


def awake(argv: list) -> list:
    """An idle Mac must not fall asleep halfway."""
    return ["caffeinate", "-i", *argv] if shutil.which("caffeinate") else argv


OWN_GROUP = False  # whether this program leads a process group with nothing in it but what it started itself


def hourly() -> bool:
    """For a message that comes back every round, because nothing can be stored about it."""
    return time.time() % 3600 < EVERY


def end_tree(process: subprocess.Popen, group: bool = True) -> None:
    """End a program and everything it started, also when it does not want to. `group`: also what was left in the background."""
    listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60).stdout
    children, found = {}, [process.pid]
    for pid, parent, leader in (map(int, line.split()) for line in listing.splitlines()):
        children.setdefault(parent, []).append(pid)
        if group and OWN_GROUP and leader == os.getpgrp() and pid not in (os.getpid(), process.pid):
            found.append(pid)  # left in the background: its parent is gone, but the group is still this program's
    for pid in found:
        found += [p for p in children.get(pid, []) if p not in found]
    for how in (signal.SIGTERM, signal.SIGKILL):
        for pid in found[process.poll() is not None:]:  # its number may belong to another program by now
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, how)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(3)
    process.wait()


def private(path: Path, text: str) -> None:
    """Replace a file at once, readable for the owner only."""
    new = path.with_name(path.name + ".new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())  # otherwise a power cut can leave an empty file under the new name
    os.replace(new, path)


def lines(process: subprocess.Popen):
    """What a program prints, line by line, in pieces of at most MAX_LINE. It ends with the program, also when something
    the program started keeps the output open."""
    rest, ended, output = b"", None, process.stdout.fileno()
    while True:
        if ended is None and process.poll() is not None:
            ended = time.monotonic()
        if ended is not None and time.monotonic() - ended > LEFT_OPEN:
            break
        if not select.select([output], [], [], 0.5)[0]:
            continue
        part = os.read(output, 65536)
        if not part:
            break
        rest += part
        while b"\n" in part and b"\n" in rest[:MAX_LINE] or len(rest) >= MAX_LINE:
            size = rest.find(b"\n", 0, MAX_LINE) + 1 or MAX_LINE
            yield rest[:size].decode("utf-8", "replace")
            rest = rest[size:]
    if rest:
        yield rest.decode("utf-8", "replace")


def milestone_of(branch: str) -> str:
    found = gate.BRANCH.match(branch)
    return f"M{found.group('num')}" if found and found.group("num") else ""


def hashes(names: set) -> set:
    """To know names again without storing them: the agent chooses some, and they could hold a secret."""
    return {hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:16] for name in names}


class Autopilot:
    def __init__(self, key: str):
        self.key, self.dir = key, HOME / key
        self.repo_dir, self.control = self.dir / "repo", self.dir / "control"
        if not (self.dir / "state.json").is_file():
            raise Stop(f"the autopilot was never started for {key}")
        self.state = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        self.repo = self.state["repo"]
        self.boxed, self.modules, self.told, self.config, self.open = True, {}, False, {}, []
        self.drafts: dict = {}
        self.newest_run: dict = {}
        self.listed: set | None = None
        self.metrics, self.calls, self.usage = metrics.Metrics(self.dir, self.repo), {"failed": 0, "repeated": 0, "limited": 0}, {}
        for folder in (HOME, self.dir):
            folder.chmod(0o700)
        try:
            self.journal = journal.Journal(self.dir, self.state.get("log"))
        except ValueError as exc:
            raise Stop(f"{self.dir / 'state.json'}: {exc}") from exc

    # ------------------------------------------------------------------ small helpers

    def save(self, **changes) -> None:
        self.state.update(changes)
        private(self.dir / "state.json", json.dumps(self.state, indent=2) + "\n")

    def log(self, text: str) -> None:
        print(self.journal.write("autopilot.log", text), flush=True)  # when it cannot be written, it is not shown either

    def tell_owner(self, text: str) -> None:
        self.log(f"FOR YOU: {text}")
        self.notify(text)

    def stopped(self, reason: str) -> None:
        """Nothing happens from here on until the owner has looked. The owner hears of it even when the log is what failed."""
        reason = journal.brief(reason)
        self.save(blocked=reason)  # on a full disk this fails, and 'main' tells the owner
        try:
            self.metrics.record("owner_asked", uuid.uuid4().hex, state="stopped")
            self.log(f"FOR YOU: stopped: {reason}")
        except journal.Unwritable as exc:
            if "cannot write the log" not in reason:
                reason += f"; {exc}"
            with contextlib.suppress(OSError):
                self.save(blocked=reason)
        self.notify(f"stopped: {reason}")
        self.told = True

    def notify(self, text: str) -> None:
        notice(f"Autopilot: {self.repo}", text)

    def clone(self, folder: Path) -> None:
        """Under another name first: a clone that was cut off halfway must not look like a whole one."""
        if (folder / ".git").exists():
            return
        new = folder.with_name(folder.name + ".new")
        shutil.rmtree(new, ignore_errors=True)
        run(["gh", "repo", "clone", self.repo, new], limit=3 * MAX_CALL)
        new.rename(folder)

    def unlock(self) -> None:
        """A git that was killed leaves lock files, and every later one refuses to work. None of ours runs as long as this."""
        for folder in (self.control, self.repo_dir):
            for place, inner, files in os.walk(folder / ".git"):  # it takes no notice when a folder disappears meanwhile
                if "objects" in inner:
                    inner.remove("objects")  # only Git's own housekeeping locks something there, and it may take longer
                for lock in (Path(place, name) for name in files if name.endswith(".lock")):
                    with contextlib.suppress(FileNotFoundError):
                        if time.time() - lock.lstat().st_mtime > MAX_CALL:
                            lock.unlink()

    def git(self, *args, check: bool = True, cwd: Path | None = None, env: dict | None = None) -> str:
        """Runs in the control clone unless told otherwise, and never runs hooks a project or an agent put there."""
        safe = ["--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
        ask = lambda: run(["git", *safe, *args], cwd or self.control, check, env).stdout.strip()  # noqa: E731
        return self.patiently(ask) if "fetch" in args or args[0] == "ls-remote" else ask()

    def patiently(self, ask):
        """Ask again after a failure that usually passes. Only for what changes nothing when it is done twice."""
        for tries in itertools.count(1):
            try:
                return ask()
            except Stop as exc:
                self.calls["limited" if isinstance(exc, Limited) else "failed"] += 1
                if tries == github.TRIES or not github.TRANSIENT.search(f"{exc} {getattr(exc, 'said', '')}"):
                    raise
            self.calls["repeated"] += 1
            time.sleep(github.pause(tries))

    def is_ancestor(self, older: str, newer: str, folder: Path | None = None) -> bool:
        return run(["git", "--no-replace-objects", "merge-base", "--is-ancestor", older, newer], folder or self.control,
                   check=False).returncode == 0

    def api(self, path: str, method: str = "GET", *fields: str, patient: bool = True) -> tuple:
        """(headers, answer). A question is repeated after a short failure, an order never: the next round looks what became of it."""
        def ask() -> tuple:
            done = run(["gh", "api", f"repos/{self.repo}/{path}", "-i", *([] if method == "GET" else ["-X", method]), *fields], check=False, limit=MAX_ASK)
            status, headers, body = github.parse(done.stdout)
            if done.returncode:
                said = f"{body}\n{done.stderr}"
                until = github.wait_until(status, headers, said, time.time())
                if until:
                    raise Limited(until)
                raise GitHubSays(f"{method} {path.split('?')[0]}", journal.ending(done.stderr or body).strip()[-300:], said)
            try:
                return headers, json.loads(body) if body.strip() else None
            except ValueError as exc:
                raise Stop("GitHub's answer is no JSON: unexpected EOF") from exc
        if method == "GET" and patient:
            return self.patiently(ask)
        try:
            return ask()
        except Stop as exc:  # a conflict, for example, is an answer and no failure
            self.calls["limited" if isinstance(exc, Limited) else "failed"] += isinstance(exc, Limited) or bool(github.TRANSIENT.search(f"{exc} {getattr(exc, 'said', '')}"))
            raise

    def every(self, path: str, key: str | None = None) -> list:
        """A whole list, however long. A part of one is never used: what is missing could be what matters."""
        try:
            return github.collect(lambda page: self.api(f"{path}{'&' if '?' in path else '?'}per_page={github.PAGE}&page={page}"), key)
        except github.Incomplete as exc:
            raise Stop(f"{exc} ({path.split('?')[0]})") from exc

    def show(self, revision: str, path: str) -> str:
        return run(["git", "--no-replace-objects", "show", f"{revision}:{path}"], self.control, check=False).stdout

    # ------------------------------------------------------------------ one round

    def tick(self) -> None:
        with self.lock() as lock:
            if not lock:
                return  # the previous round is still working
            self.state = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
            idle = self.state.get("blocked") or self.state.get("wait_until", 0) > time.time()
            try:
                self.journal.tidy_all()
                self.metrics.tidy(private)
                if idle:
                    return
                self.choose_login()
                self.clone(self.control)
                self.unlock()
                if self.boxed and re.match(r"(ssh://)?git@github\.com[:/]", self.git("remote", "get-url", "origin")):
                    self.git("remote", "set-url", "origin", f"https://github.com/{self.repo}.git")  # where the token counts
                while self.step():
                    pass
                if self.state.get("network_errors"):
                    self.metrics.record("recovered", self.state.get("outage") or uuid.uuid4().hex, rounds=self.state["network_errors"])
                self.save(network_errors=0)
                self.settle()
            except Blocked as exc:
                self.stopped(str(exc))
            except journal.Unwritable as exc:
                if not self.state.get("blocked"):
                    self.stopped(str(exc))
            except isolation.Unavailable as exc:  # nothing ran, and nothing may run on this computer instead
                self.stopped(f"no container for the agent: {exc}")
            except Stop as exc:  # usually the network; a later round tries again
                failures = self.state.get("network_errors", 0) + 1
                until = max(exc.until if isinstance(exc, Limited) else 0, time.time() + github.round_pause(failures, EVERY))
                self.save(network_errors=failures, outage=uuid.uuid4().hex if failures == 1 else self.state.get("outage"), wait_until=max(until, self.state.get("wait_until", 0)))
                try:
                    self.log(f"will retry: {exc}")
                    if failures >= MAX_ROUNDS:
                        self.stopped(f"{failures} rounds in a row failed: {exc}")
                except journal.Unwritable as problem:
                    self.stopped(str(problem))
            except Exception as exc:  # a bug here must not start Claude every two minutes
                where = " < ".join(f"{Path(f.filename).name}:{f.lineno} in {f.name}" for f in reversed(traceback.extract_tb(exc.__traceback__)[-5:]))
                self.stopped(f"the autopilot itself failed in {where}: {type(exc).__name__}: {journal.brief(exc)[:200]}")
                raise
            finally:
                if any(self.calls.values()):
                    self.metrics.record("github_trouble", uuid.uuid4().hex, **self.calls)
                if self.metrics.broken != self.state.get("metrics_broken", "") and (self.metrics.broken or self.metrics.wrote):  # once, not in every round
                    with contextlib.suppress(journal.Unwritable, OSError):
                        self.log(f"the metrics miss something: {self.metrics.broken}" if self.metrics.broken else "the metrics can be written again")
                        self.save(metrics_broken=self.metrics.broken)

    @contextlib.contextmanager
    def lock(self):
        """Yields False when another round is working."""
        with os.fdopen(os.open(self.dir / "lock", os.O_WRONLY | os.O_CREAT, 0o600), "w") as file:
            os.fchmod(file.fileno(), 0o600)
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True

    def step(self) -> bool:
        """Do the most urgent thing. True means: look again at once."""
        self.git("fetch", "-q", "--prune", "origin")
        try:
            config = gate.parse_config(self.show("origin/main", "harness.yaml"))
        except gate.ConfigError as exc:
            raise Blocked(str(exc)) from exc
        self.config = config
        auto_merge, self.modules = config["auto_merge"], config["modules"]
        if (config["isolation"] == "container") != self.boxed:
            self.save(isolation=config["isolation"])
            self.choose_login()
        self.clean()

        task = self.state.get("task")
        merged = self.is_merged(task) if task and not task["interrupted"] else {}
        if merged:
            self.landed(merged, task["branch"])
            self.save(task=None)
            task = None
        if task and task["interrupted"]:
            return self.work(task, "You were interrupted, for example by a usage limit. Unfinished changes are still here, "
                                   "perhaps in a commit named 'wip'. Check git status and git log, then finish the task.")
        if task and task.get("publish"):  # the network failed after the agent had finished
            self.publish_saved(task)
            return True
        if task and task.get("refused"):
            return self.work(task, f"The autopilot did not publish your work: {task['refused']}")
        busy = self.pull_requests(auto_merge)
        if busy is not None:
            return busy

        head = self.git("rev-parse", "origin/main")
        verdict, run_id = self.gate_run(head)
        if verdict == "pending":  # nothing is built on a main that nobody has judged
            self.no_run("main", head, run_id)
            return False
        if verdict == "cancelled":
            if self.newest_run.get("run_attempt", 1) >= MAX_RERUNS:
                raise Blocked(f"the gate on main was cancelled {MAX_RERUNS} times, run {run_id}. Run it again on GitHub")
            self.api(f"actions/runs/{run_id}/rerun", "POST")
            return False
        if verdict == "failed":
            if task and self.wait_for_drafts(task["branch"] or " "):
                return False
            return self.work(self.task_for("main is red"), (
                f"The gate fails on main: run {run_id}, see {self.log_of(run_id)}. A new vulnerability in a "
                "dependency is the usual cause. Fix it on a fix/ branch from origin/main and open a pull request."))

        name, finished = next_milestone(self.show("origin/main", "plan.md"))
        if name:
            mine = self.newest_pull(task) if task else {}
            if mine.get("state") == "OPEN" and mine["base"] != "main":
                self.leave_to_owner(mine["number"], task["branch"], "aimed elsewhere", f"it is aimed at {mine['base']}, not at main")
            if self.wait_for_drafts(f"feat/{name.lower()}-") or mine.get("state") == "OPEN" or any(b.startswith(f"feat/{name.lower()}-") for b in self.open) or self.merge_on_its_way():
                return False  # done already, and GitHub does not show it everywhere yet, or it waits for the owner
            self.save(finished=False)
            self.metrics.record("milestone_started", name, milestone=name)
            return self.work(self.task_for(name), (
                f"Do milestone {name} from plan.md. If a branch for it exists already, continue there."))
        self.save(task=None)
        if finished:
            self.all_done()
        return False

    def all_done(self) -> None:
        if not self.state.get("finished"):
            self.save()  # when nothing can be stored, it would be said in every round
            self.tell_owner("every milestone in plan.md is done")
            self.save(finished=True)  # after it, so that it is said again when it could not be written

    # ------------------------------------------------------------------ pull requests

    def gate_run(self, sha: str, branch: str = "main", number: int | None = None) -> tuple:
        """('passed' | 'failed' | 'cancelled' | 'pending', run id) for the newest gate run on this commit.

        For a pull request, only its own runs into main count: the same commit can also be in a pull request with
        another branch or target, which is judged by other rules."""
        try:
            found = self.every(f"actions/workflows/gate.yml/runs?head_sha={sha}", "workflow_runs")
        except GitHubSays as exc:
            if "HTTP 404" in exc.said and self.state.get("network_errors"):  # not in the first round: a new project's can take a moment
                raise Blocked(f"GitHub does not know {protection.GATE} in this repository, or the autopilot's login may not read its runs") from exc
            raise
        runs = [r for r in found
                if r["head_branch"] == branch and (r["event"] == "pull_request") == (branch != "main")
                and (r["head_repository"] or {}).get("full_name") == self.repo
                and (number is None or any(p["number"] == number and p["base"]["ref"] == "main" for p in r["pull_requests"]))]
        if not runs:
            return "pending", None
        newest = self.newest_run = max(runs, key=lambda r: (r["run_number"], r.get("run_attempt", 1)))
        if newest["status"] != "completed":
            return "pending", newest["id"]
        verdict = {"success": "passed", "cancelled": "cancelled"}.get(newest["conclusion"], "failed")
        self.metrics.record("gate_ended", self.run_key(), run=newest["id"], attempt=newest.get("run_attempt", 1), commit=sha, pr=number, milestone=milestone_of(branch), verdict=verdict)
        return verdict, newest["id"]

    def run_key(self) -> str:
        return f"{self.newest_run.get('id')}:{self.newest_run.get('run_attempt', 1)}"

    def no_run(self, what: str, sha: str, run_id: int | None) -> None:
        """Say it once when GitHub does not start a run or never ends it, for example because the account has no machines."""
        seen = self.state.get("unjudged", {})
        if run_id:
            if github.age(self.newest_run.get("run_started_at")) > LONG_RUN and f"{sha} long" not in seen:
                self.metrics.record("owner_asked", f"{sha}:long", commit=sha, state="waits")
                self.tell_owner(f"the gate run {run_id} for {what}, commit {sha[:12]}, has not finished for 6 hours, so nothing goes on there. Look at the Actions page")
                self.save(unjudged={**dict(list(seen.items())[-20:]), f"{sha} long": 0})
        elif sha not in seen:
            self.save(unjudged={**dict(list(seen.items())[-20:]), sha: time.time()})
        elif seen[sha] and time.time() - seen[sha] > NO_RUN:
            self.metrics.record("owner_asked", f"{sha}:no run", commit=sha, state="waits")
            self.tell_owner(f"GitHub has started no gate run for {what}, commit {sha[:12]}, so nothing goes on there. Look at the Actions page" + (
                ", or run: gh workflow run gate.yml --ref main. The nightly run counts too" if what == "main" else ", or push to it again"))
            self.save(unjudged={**seen, sha: 0})

    def wait_for_drafts(self, start: str) -> bool:
        """The owner made a draft of it, so nobody else works on it."""
        found = {n: b for n, b in self.drafts.items() if b.startswith(start)}
        for number, branch in found.items():
            self.leave_to_owner(number, branch, "draft", "it is a draft, so its work is not started again")
        return bool(found)

    def merge_on_its_way(self) -> bool:
        """Whether a pull request was merged a moment ago and main does not have it yet. Its milestone would be started twice."""
        mine = self.state.get("merged", {})
        if mine and time.time() - mine["at"] < LAG and not self.is_ancestor(mine["sha"], "origin/main"):
            return True  # GitHub said so itself, whatever its lists say
        _, pulls = self.api("pulls?state=closed&base=main&sort=updated&direction=desc&per_page=50")
        return any(github.age(p["merged_at"]) < LAG and not self.is_ancestor(p["merge_commit_sha"], "origin/main") for p in pulls if p["merged_at"])

    def unproven(self, number: int, sha: str) -> str:
        """Why the newest gate run does not prove that main's own gate judged exactly this commit on exactly this main.
        Empty when it does. Everything it looks at comes from GitHub or from main, nothing from a job."""
        base, found = self.git("rev-parse", "origin/main"), self.newest_run
        if protection.RUN_NAME not in self.show(base, protection.GATE).splitlines():
            return f"{protection.GATE} on main is older than this autopilot, so its runs do not say which main they judged. Update the harness of the project"
        if self.git("rev-parse", f"{base}:.github") != self.git("rev-parse", f"{sha}:.github", check=False):
            return "its workflows are not those of main"
        for what, have, want in (("workflow", found.get("path"), protection.GATE), ("commits", found.get("display_title"), f"PR {number} {sha} into {base}"),
                                 ("commit", found.get("head_sha"), sha), ("borrowed workflows", found.get("referenced_workflows"), [])):
            if have != want:
                return f"the gate run does not belong to this commit on this main: {what} {have!r}, not {want!r}. Push to it again, or merge it yourself"
        self.log(f"PR #{number}: evidence: run {found['id']} of {protection.GATE}, try {found.get('run_attempt')}, commit {sha}, main {base}, "
                 f"harness {self.show(base, '.harness/VERSION').strip() or 'unknown'}")
        return ""

    def pull_requests(self, auto_merge: bool) -> bool | None:
        """Move open pull requests along. None when there is nothing left to wait for."""
        me = self.state["login"]
        found = [p for p in self.every("pulls?state=open&base=main") if (p["head"]["repo"] or {}).get("full_name") == self.repo and p["user"]["login"] == me]
        pulls = [{"number": p["number"], "title": p["title"], "body": p["body"] or "", "headRefName": p["head"]["ref"], "headRefOid": p["head"]["sha"], "created": p.get("created_at")}
                 for p in found if not p["draft"]]
        self.drafts = {p["number"]: p["head"]["ref"] for p in found if p["draft"]}
        self.listed = {p["number"] for p in found}
        self.open = [p["headRefName"] for p in pulls]
        waiting = False
        for pull in sorted(pulls, key=lambda p: p["number"]):
            number, branch, sha = pull["number"], pull["headRefName"], pull["headRefOid"]
            if self.git("rev-parse", "-q", "--verify", f"origin/{branch}", check=False) != sha:
                return False  # pushed a moment ago; look again next round
            changed = [p for p in self.git("diff", "--name-only", "--no-renames", "-z", f"origin/main...{sha}").split("\0") if p]
            reason = held(branch, changed)
            if reason:
                waiting |= self.leave_to_owner(number, branch, sha, reason)
                continue
            skips = gate.skips_runs("", self.messages(sha))
            if skips:  # no session can take them out of commits that are on GitHub
                waiting |= self.leave_to_owner(number, branch, sha, f"{skips[0]}. Put the work into new commits, or merge it yourself with another message")
                continue
            if not self.is_ancestor("origin/main", sha):
                try:
                    self.api(f"pulls/{number}/update-branch", "PUT", "-f", f"expected_head_sha={sha}")
                    self.log(f"PR #{number}: brought up to date with main")
                    waiting = True
                    continue
                except GitHubSays as exc:
                    problem = exc
                if "workflow" in problem.said.lower():  # its token may not write workflows, not even those of main
                    waiting |= self.leave_to_owner(number, branch, sha, "main changed a workflow; press 'Update branch' on GitHub")
                    continue
                if "conflict" not in problem.said.lower():
                    raise problem
                return self.work(self.task_for(f"PR #{number}", branch), (
                    f"PR #{number} (branch {branch}) conflicts with main. Merge origin/main into it, resolve the conflicts "
                    "without losing either side, run ./verify and commit."))
            verdict, run_id = self.gate_run(sha, branch, number)
            judged = self.newest_run if run_id else {}
            if verdict == "passed" and self.aimed_elsewhere(number, branch):
                waiting |= self.leave_to_owner(number, branch, sha, "its branch was also aimed at a branch other than main")
                continue
            if verdict == "passed":
                # The title and description can change after the run, so apply the pull request rules once more.
                errors = gate.judge_pr(
                    pull["title"], pull["body"], branch, str(number), changed, self.show("origin/main", "plan.md"),
                    self.show(sha, "plan.md"), inline_tests=gate.has_inline_tests(self.control, "origin/main", sha, changed))
                errors += gate.skips_runs(pull["title"], "")
                if errors:
                    return self.work(self.task_for(f"PR #{number}", branch), (
                        f"Your PR #{number} (branch {branch}) breaks the pull request rules. Fix them:\n- " + "\n- ".join(errors)))
                if not auto_merge:
                    self.leave_to_owner(number, branch, sha, "the gate is green and auto_merge is off")
                    waiting = True  # the next milestone builds on this one
                    continue
                reason = self.unproven(number, sha)
                if not reason:
                    try:
                        weak = protection.weaknesses(self.repo, LOGIN)
                    except protection.Unreachable as exc:
                        raise Stop(str(exc)) from exc
                    reason = weak and "main is not protected as the harness asks, so nothing merges by itself: " + "; ".join(weak)
                if reason:  # before the review, which costs something
                    self.leave_to_owner(number, branch, sha, reason)
                    waiting = True
                    continue
                if self.config["acceptance"] == "off":
                    self.log(f"PR #{number}: WITHOUT ACCEPTANCE (harness.yaml says acceptance: off): nobody but the author checked what it does")
                elif not self.boxed:
                    self.leave_to_owner(number, branch, sha, "a review needs `isolation: container`. With `acceptance: off` in harness.yaml it merges without one")
                    waiting = True
                    continue
                else:
                    result = self.accepted(pull, changed)
                    if result is None:
                        return False  # later
                    if "owner" in result:
                        self.leave_to_owner(number, branch, sha, result["owner"])
                        waiting = True
                        continue
                    if result["fresh"]:
                        return True  # it took a while, so look at everything again
                    if not result["accepted"]:
                        self.files = {"review.txt": result["why"]}
                        return self.work(self.task_for(f"PR #{number}", branch), (
                            f"The independent review did not accept your PR #{number} (branch {branch}). /work/task/review.txt says why. "
                            "Repair what is wrong, with a test of your own for it, run ./verify and commit to the same branch."))
                if self.changed_meanwhile(pull, judged):
                    self.log(f"PR #{number}: it, its gate run or main changed while it was judged, so it is judged again")
                    return False
                try:
                    merged = self.merge(pull)
                except GitHubSays as exc:
                    if "HTTP 405" not in exc.said or "try the merge again" in exc.said:
                        raise
                    self.leave_to_owner(number, branch, sha, f"GitHub refuses to merge it: {exc.text}")
                    waiting = True
                    continue
                self.landed(pull, branch, True)
                self.save(task=None, merged={"sha": merged, "at": time.time()})
                self.log(f"PR #{number}: merged ({branch})")
                return True
            if verdict == "failed":
                return self.work(self.task_for(f"PR #{number}", branch), (
                    f"The gate failed on your PR #{number} (branch {branch}), run {run_id}. See {self.log_of(run_id)}. "
                    "Fix the cause, run ./verify and commit to the same branch."))
            if verdict == "cancelled":
                if self.newest_run.get("run_attempt", 1) >= MAX_RERUNS:
                    waiting |= self.leave_to_owner(number, branch, sha, f"its gate run was cancelled {MAX_RERUNS} times")
                    continue
                self.api(f"actions/runs/{run_id}/rerun", "POST")
            if verdict == "pending":
                self.no_run(f"PR #{number}", sha, run_id)
            waiting = True
        return False if waiting else None

    def landed(self, pull: dict, branch: str, ours: bool = False) -> None:
        """A pull request is on main. Found out later, it can also be our own merge whose answer was lost."""
        number, ago = pull["number"], 0 if ours else github.age(pull.get("merged"))
        self.metrics.record("merged", f"{number}", pr=number, milestone=milestone_of(branch), merged_at=time.time() - ago, seconds=github.age(pull.get("created")) - ago,
                            by="autopilot" if ours or self.metrics.ordered(number, pull.get("head")) else "owner")

    def settle(self) -> None:
        """Only for the metrics, so after the work and never in its way: what became of pull requests that were judged here and are not open any more."""
        for number in sorted(self.metrics.unsettled() - self.listed) if self.listed is not None else []:
            try:
                _, pull = self.api(f"pulls/{number}", patient=False)
                if pull["merged_at"]:
                    self.landed({"number": number, "created": pull["created_at"], "merged": pull["merged_at"], "head": pull["head"]["sha"]}, pull["head"]["ref"])
                else:  # closed, or aimed at another branch. A new gate run makes it count again
                    self.metrics.record("closed", uuid.uuid4().hex, pr=number)
            except GitHubSays as exc:
                if "HTTP 404" not in exc.said:
                    return
                self.metrics.record("closed", uuid.uuid4().hex, pr=number)
            except (Stop, AttributeError, KeyError, TypeError):
                return  # a later round asks again

    def messages(self, sha: str) -> str:
        return self.git("log", "--reverse", "--format=* %B", f"origin/main..{sha}")

    def merge(self, pull: dict) -> str:
        """The new commit on main. Its message is given, because otherwise settings of the repository decide whether the text
        of the pull request gets into it, where its words could make GitHub skip the run on main."""
        number, sha = pull["number"], pull["headRefOid"]
        self.log(f"PR #{number}: gate green, merging")  # first: no merge that is not written down
        message, order = self.messages(sha)[:60_000], uuid.uuid4().hex
        self.metrics.record("merge_ordered", order, order=order, pr=number, commit=sha, milestone=milestone_of(pull["headRefName"]))
        try:
            _, answer = self.api(f"pulls/{number}/merge", "PUT", "-f", f"sha={sha}", "-f", "merge_method=squash",  # GitHub refuses when there is a newer commit
                                 "-f", f"commit_title={pull['title']} (#{number})", "-f", f"commit_message={message}")
        except (GitHubSays, Limited) as exc:
            if isinstance(exc, Limited) or re.search(r"HTTP 4(?!08)\d\d|resolve host|no such host|connection refused|error connecting", exc.said, re.I):  # a clear no, or never sent
                self.metrics.record("merge_refused", order, order=order, pr=number, commit=sha)
            raise
        return (answer or {}).get("sha") or ""

    def changed_meanwhile(self, pull: dict, judged: dict) -> bool:
        """A last look at everything that the decision rests on and that somebody else can change."""
        number, branch, sha = pull["number"], pull["headRefName"], pull["headRefOid"]
        _, now = self.api(f"pulls/{number}")
        have = (now["state"], now["draft"], now["base"]["ref"], now["head"]["sha"], now["title"], now["body"] or "")
        main = self.git("ls-remote", "origin", "refs/heads/main").split("\t")[0]
        return have != ("open", False, "main", sha, pull["title"], pull["body"]) or main != self.git("rev-parse", "origin/main") \
            or self.gate_run(sha, branch, number) != ("passed", judged["id"]) or self.newest_run.get("run_attempt") != judged.get("run_attempt") \
            or self.aimed_elsewhere(number, branch)

    # ------------------------------------------------------------------ independent acceptance

    def accepted(self, pull: dict, changed: list) -> dict | None:
        """The result for exactly this commit, this main and these criteria. None when there is none yet: look again later."""
        number, branch, sha = pull["number"], pull["headRefName"], pull["headRefOid"]
        base, plan = self.git("rev-parse", "origin/main"), self.show("origin/main", "plan.md")
        found, name = gate.parse_plan(plan)[0], "M" + (gate.BRANCH.match(branch).group("num") or "")
        milestone = found.get(name)
        own = {}
        for path in self.git("ls-tree", "-r", "-z", "--name-only", base, "docs/acceptance/").split("\0"):
            match = acceptance.OWN_TEST.fullmatch(path)
            if match and (f"M{match[1]}" == name or found.get(f"M{match[1]}", {}).get("status") == "DONE"):
                own[path] = self.show(base, path)
            elif path and path != "docs/acceptance/README.md" and not (match and f"M{match[1]}" in found):
                raise Blocked(f"{path} on main belongs to no milestone. Your own tests are called docs/acceptance/m01.sh and so on")
        reviewer, only_tests = self.config["reviewer"], self.config["acceptance"] == "tests"
        mine = f"docs/acceptance/{name.lower()}.sh" if milestone else ""
        documents = bool(changed) and all(acceptance.DOCUMENTS.fullmatch(p) for p in changed)
        if only_tests and not documents and mine not in own:
            return {"owner": (f"there is no {mine}" if mine else "the change belongs to no milestone, so no test is about it") + ", and harness.yaml says acceptance: tests"}
        script = "no model" if only_tests or documents else \
            self.show(base, reviewer) if "/" in reviewer else acceptance.command(reviewer)
        if not script.strip():
            raise Blocked(f"harness.yaml names a reviewer that main does not have: {reviewer}")
        ask, untitled = (acceptance.request(
            name, milestone, title, self.show(base, "docs/constitution.md"), self.show(base, "docs/design.md"),
            "The gate passed on this change: format, lint, the author's tests, coverage and scans. It cannot know whether the change does "
            "what the criteria ask.") for title in ("" if milestone else pull["title"], ""))
        spec = acceptance.specification(sha, base, ask, own, script)
        with tempfile.TemporaryDirectory() as folder:
            files = acceptance.specification(self.neutral_tree(sha, base, folder), base, untitled, own, script)
        reviews = self.state.get("reviews", {})
        kept = reviews.get(str(number), {})
        if kept.get("for") != spec:
            if kept.get("files") == files and kept.get("accepted") is False:
                kept = {**kept, "for": spec, "head": sha}  # the same files get no second opinion, whatever the author calls them
            else:
                earlier = acceptance.so_far(kept)
                kept = {"for": spec, "files": files, "head": sha, "base": base, "tries": 0, "limits": 0, "earlier": earlier}
        if "accepted" in kept:
            return {**kept, "fresh": False}
        if kept["tries"] >= MAX_TRIES:
            raise Blocked(f"PR #{number} could not be reviewed in {MAX_TRIES} tries: {kept.get('last') or 'they were cut off'}. Merge it yourself, or run resume to try again")
        if kept["limits"] >= MAX_LIMITS:
            raise Blocked(f"a usage limit cut off the review of PR #{number} {MAX_LIMITS} times. Merge it yourself, or run resume to try again")
        self.diff(base, sha)  # stops when it is too large to show
        kept["tries"] += 1  # before it starts, so that a crash counts too
        how = "review" if script != "no model" else "tests" if own else ""  # a document without a test is judged by nobody
        judged = (lambda result: how and self.metrics.record("review_ended", uuid.uuid4().hex, pr=number, commit=sha, milestone=milestone_of(branch), how=how, result=result))
        self.save(reviews={**dict(list(reviews.items())[-20:]), str(number): kept})
        need_test = bool(milestone) or not all(p.endswith(".md") for p in changed)
        self.log(f"PR #{number}: the independent {'check' if script == 'no model' else 'review'} starts, for {sha[:12]} on main {base[:12]}")
        try:
            why = self.own_tests(number, sha, own, mine if only_tests and not documents else "")
            how = "tests" if why else how
            if not why and script != "no model":
                why = self.review(number, sha, {"review.md": ask, "reviewer.sh": script, **({"earlier.md": kept["earlier"]} if kept["earlier"] else {})}, len(acceptance.criteria(milestone)), need_test, bool(milestone))
        except acceptance.Unclear as exc:
            judged("unclear")
            self.log(f"PR #{number}: no usable review: {exc}")
            kept["last"] = journal.clean(exc)[:300]
            self.save(wait_until=time.time() + ERROR_RETRY)
            return None
        except UsageLimit as exc:
            judged("limit")
            kept["tries"] -= 1
            kept["limits"] += exc.counts  # without an end, and in the first turn, it can be the same limit as before
            until = exc.until or time.time() + LIMIT_RETRY
            self.save(wait_until=until)
            self.log(f"PR #{number}: usage limit reached during the review; continues after {time.strftime('%a %H:%M', time.localtime(until))}")
            return None
        judged("rejected" if why else "accepted")
        kept.update(accepted=not why, earlier=kept["earlier"] if why else "", why=journal.clean(why)[:60_000])
        self.log(f"PR #{number}: " + (f"not accepted: {why.splitlines()[0]}" if why else "accepted: " + (
            "the review found nothing, and its test passes" if script != "no model" else "the tests of the owner pass" if only_tests else "only documentation changed, so no model was asked")))
        self.save()
        return {**kept, "fresh": True}

    def own_tests(self, number: int, sha: str, own: dict, proof: str) -> str:
        """Why the change is not accepted. Empty when it is. These come first: they cost nothing and need no opinion."""
        for path, test in own.items():
            code, output = self.try_test(number, sha, test)
            if code:
                return f"{path}, a test of the owner, fails with exit code {code}.\n\n{acceptance.quoted(output)}"
        if proof and not self.try_test(number, "", own[proof])[0]:  # nothing else decides, and only the owner can repair it
            raise Blocked(f"{proof} also passes without the change of PR #{number}, so it proves nothing. Repair it on main, or merge the pull request yourself")
        return ""

    def review(self, number: int, sha: str, given: dict, count: int, need_test: bool, proof: bool) -> str:
        """Why the reviewer or its test does not accept the change. Empty when both do."""
        box, test, files, session = None, "", {**given, "request.md": acceptance.FIRST}, str(uuid.uuid4())  # its own is the same for every review
        try:
            for turn in range(MAX_TURNS):
                box = self.new_box(sha, files, box)
                argv, end = box.session(["bash", "/work/task/reviewer.sh"], stored("claude-token", "sk-ant-oat", "the login for Claude"), self.registries())
                with self.measured("reviewer", session, turn, pr=number, commit=sha) as ended:
                    outcome, detail = ended["outcome"], _ = self.follow(f"review of PR #{number}", argv, self.dir, isolation.environment(), end, MAX_REVIEW, plain=True)
                if outcome == "limit":
                    raise UsageLimit(detail, bool(detail or turn))
                if outcome == "error":
                    raise acceptance.Unclear(f"the reviewer stopped with an error: {detail}")
                verdict, wrote = box.verdict()
                if turn and wrote == test:  # it has seen how this very test ended
                    break
                test, results = wrote, []
                if need_test and not test.strip():
                    raise acceptance.Unclear("the reviewer wrote no test")
                if test.strip():
                    box.sweep()
                    results = [self.try_test(number, commit, test) for commit in (sha, "")]
                if acceptance.expected(verdict, results, count, proof):
                    break
                files = {**files, "request.md": acceptance.AGAIN, "acceptance.sh": test, "result.txt": acceptance.report(results)}
            else:
                raise acceptance.Unclear(f"the reviewer changed its test {MAX_TURNS - 1} times")
        finally:
            if box:
                box.drop()
        findings = acceptance.read(verdict, count)
        if findings:
            return "\n\n".join(findings)
        if results and results[0][0]:
            code, output = results[0]
            return f"The reviewer's own test fails with exit code {code}.\n\n{acceptance.quoted(output)}\n\nThe test:\n{test}"
        if proof and not results[1][0]:
            raise acceptance.Unclear("the reviewer's test also passes without the change, so it proves nothing")
        return ""

    def registries(self) -> list:
        return sorted({n for stack in self.modules.values() for n in isolation.REGISTRIES[stack]})

    def new_box(self, sha: str, files: dict, old: isolation.Box | None = None) -> isolation.Box:
        """A container that has never seen the author's, or one more turn in the same one. With the change as one commit without the author's words. Without `sha`: main."""
        box, ref = old or isolation.Box(self.key, uuid.uuid4().hex, isolation.ready()), "harness-review"
        new = self.git("rev-parse", "origin/main")
        with tempfile.TemporaryDirectory() as folder:
            if sha:
                tree = self.neutral_tree(sha, "origin/main", folder)
                new = self.git("-c", "user.name=agent-harness", "-c", "user.email=agent-harness@localhost", "commit-tree", tree, "-p", "origin/main", "-m", "the change to review")
                if "review.md" in files:
                    files = {**files, "change.diff": self.diff("origin/main", new)}
            self.git("update-ref", f"refs/remotes/origin/{ref}", new)
            bundle = Path(folder, "github")
            try:
                self.git("bundle", "create", "-q", bundle, "refs/remotes/origin/main", f"refs/remotes/origin/{ref}")
            finally:
                self.git("update-ref", "-d", f"refs/remotes/origin/{ref}")
            try:
                box.prepare({"branch": ref, "interrupted": bool(old), "files": files, "name": "agent-harness", "email": "agent-harness@localhost"}, bundle.read_bytes())
            except BaseException:
                box.drop()
                raise
        return box

    def neutral_tree(self, sha: str, base: str, folder: str) -> str:
        """The files of a change with the plan.md of main, because ticked boxes are what the author thinks of its work."""
        return self.tree_with_plan(sha, self.git("rev-parse", "-q", "--verify", f"{base}:plan.md", check=False), folder)

    def diff(self, old: str, new: str) -> str:
        """All of a change, also of files that look binary, because anything left out could hide code."""
        plain = ["git", "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", old, new]
        parts = [subprocess.run([*plain, how], cwd=self.control, capture_output=True, check=True, stdin=subprocess.DEVNULL, timeout=MAX_CALL).stdout for how in ("--name-status", "--text")]
        text = b"\n\n".join(parts).decode(errors="replace").replace("\r", "\\r")  # not as a new line, which could look like Git's own
        if len(text) > MAX_DIFF:
            raise Blocked(f"the change from {old[:12]} to {new[:12]} is too large to review: more than {MAX_DIFF} characters. Merge its pull request yourself, "
                          "or make it smaller, then run resume")
        return text

    def try_test(self, number: int, sha: str, test: str) -> tuple:
        """(exit code, end of the output) of a test in a container of its own, which has no login for the model.

        The test is an argument and not a file, so that the code it starts cannot rewrite the rest of it."""
        if len(test.encode()) > 100_000:  # Linux takes no longer argument
            raise acceptance.Unclear("a test is longer than 100 kB")
        if "\0" in test:
            raise acceptance.Unclear("a test is not plain text")
        box = self.new_box(sha, {})
        late, tail = threading.Event(), b""
        try:
            argv, end = box.session(["bash", "-c", test], "none", self.registries())
            process = subprocess.Popen(awake(argv), cwd=self.dir, env=isolation.environment(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

            def stop() -> None:
                late.set()
                with contextlib.suppress(Exception):
                    end()
                process.kill()
            timer = threading.Timer(MAX_TEST, stop)
            timer.start()
            try:
                for part in iter(lambda: process.stdout.read1(65536), b""):
                    tail = (tail + part)[-20_000:]
                code = process.wait()
            finally:
                timer.cancel()
                process.stdout.close()
                if process.poll() is None:
                    end_tree(process)
        finally:
            box.drop()
        if late.is_set():
            raise acceptance.Unclear(f"a test gave no answer in {MAX_TEST // 60} minutes")
        if code in (125, 137, 143) or code < 0:  # Docker's own error, or it was killed
            raise acceptance.Unclear("the container for a test did not run, or was killed, for example because it needed too much memory")
        self.log(f"PR #{number}: a test {'with' if sha else 'without'} the change ended with {code}")
        return code, journal.ending(tail.decode(errors="replace"))

    def aimed_elsewhere(self, number: int, branch: str) -> bool:
        """GitHub lists a run under a pull request's current target, not the one it ran against. The target's gate.yml
        decides what ran, so a branch that ever had another target cannot be trusted to have passed main's gate.
        GitHub has several events for a changed target, some automatic, so any event about a base counts."""
        return any(p["base"] != "main" for p in self.pulls_of(branch)) or any("base" in e["event"] for e in self.every(f"issues/{number}/events"))

    def leave_to_owner(self, number: int, branch: str, sha: str, reason: str) -> bool:
        """Say it once for each commit. True when the current task cannot continue without this pull request."""
        told = self.state.get("told", {})
        if told.get(str(number)) != sha:
            self.save()  # when nothing can be stored, it would be said in every round
            self.metrics.record("owner_asked", f"{number}:{sha}", pr=number, commit=sha, milestone=milestone_of(branch), state="waits")
            self.tell_owner(f"PR #{number} waits for you: {reason}")
            self.save(told={**told, str(number): sha})
        task = self.state.get("task")
        return bool(task and task.get("branch") == branch)

    # ------------------------------------------------------------------ the agent

    def task_for(self, name: str, branch: str = "") -> dict:
        """The current task when it is the same work, so its session and attempts carry on. Otherwise a new one."""
        task = self.state.get("task")
        if task and (task["name"] == name or (branch and task.get("branch") == branch)):
            return task
        return {"name": name, "branch": branch, "given": branch, "session": str(uuid.uuid4()), "started": False,
                "attempts": 0, "errors": 0, "interrupted": False}

    def work(self, task: dict, request: str) -> bool:
        if task["attempts"] >= MAX_ATTEMPTS:
            raise Blocked(f"{task['name']} is not solved after {MAX_ATTEMPTS} attempts")
        pull = self.newest_pull(task)
        if pull.get("state") == "CLOSED":
            raise Blocked(f"PR #{pull['number']} for {task['name']} was closed without merging")
        if not task["interrupted"]:
            task["files"] = self.__dict__.pop("files", {})  # kept, because each session gets a new task folder
        if self.boxed:
            self.prepare_box(task)
        if task["interrupted"]:
            request += f"\n\nThe task was: {task['request']}" if task.get("request") else ""
        else:
            if not self.boxed:
                self.prepare(task)
            task["request"] = journal.clean(request)
        task["interrupted"] = True  # until the agent ends normally; survives a crash or a power cut
        self.save(task=task)
        outcome, detail = self.agent(task, f"{request}\n\n{RULES}" + (f"\n\n{BOXED}" if self.boxed else ""))
        try:
            work, refused = self.take_work(task) if self.boxed else self.keep_work(task), ""
        except Refused as exc:
            work, refused = None, str(exc)
            self.refusal(task, refused)
            self.log(f"{task['name']}: not published: {refused}")
        except Stop as exc:  # never start Claude again and again on top of this
            raise Blocked(f"could not save the agent's work: {exc}") from exc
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
        task.update(interrupted=False, errors=0, attempts=task["attempts"] + 1, refused=refused)
        blocked = re.search(r"^\W*BLOCKED:", detail, re.M)  # in the answer itself: cleaning it could take the word out
        if work and not blocked:
            task["publish"] = work
            self.publish_saved(task)
        self.save(task=task)
        if blocked:
            reason = re.search(r"^\W*BLOCKED:\W*(.+)$", journal.clean(detail), re.M)
            raise Blocked(f"{task['name']}: {reason.group(1).strip() if reason else 'the agent stopped, and its reason looks like a secret'}")
        self.log(f"{task['name']}: the agent finished (attempt {task['attempts']})")
        return True

    def publish_saved(self, task: dict) -> None:
        """Publish what the agent handed over. When the network fails, the next round tries this again, not the agent."""
        if len(task["publish"]) == 3:  # stored by a version that did not look for secrets
            task["publish"] = [*task["publish"][:2], *self.presentable(task["publish"][2])]
        self.save(task=task)
        task["refused"] = journal.clean(self.publish(task, *task["publish"]))
        del task["publish"]
        if task["refused"]:
            self.refusal(task, task["refused"])
        self.save(task=task)
        if task["refused"]:
            self.log(f"{task['name']}: not published: {task['refused']}")

    def refusal(self, task: dict, text: str) -> None:
        self.metrics.record("work_refused", f"{task.get('session')}:{task.get('turn', 0)}", session=task.get("session"), turn=task.get("turn"), milestone=task["name"], why=metrics.why_refused(text))

    def pulls_of(self, branch: str) -> list:
        """Every pull request from this branch of this repository, ours or not. GitHub itself leaves out forks here:
        anybody can open many pull requests from a fork whose branch has the same name."""
        found = self.every(f"pulls?state=all&head={self.repo.split('/')[0]}:{branch}")
        return [{"number": p["number"], "base": p["base"]["ref"], "state": "MERGED" if p["merged_at"] else p["state"].upper(), "draft": p["draft"],
                 "ours": p["user"]["login"] == self.state["login"], "created": p.get("created_at"), "merged": p["merged_at"], "head": p["head"]["sha"]}
                for p in found if (p["head"]["repo"] or {}).get("full_name") == self.repo]

    def newest_pull(self, task: dict) -> dict:
        pulls = [p for p in self.pulls_of(task["branch"]) if p["ours"]] if task.get("branch") else []
        return max(pulls, key=lambda p: p["number"], default={})

    def is_merged(self, task: dict) -> dict:
        """The pull request that finished the task, if any. Not one that was merged before the task took a branch of the same name."""
        pull = self.newest_pull(task)
        return pull if pull.get("state") == "MERGED" and pull["number"] > task.get("old", 0) else {}

    def prepare(self, task: dict) -> None:
        """Only with isolation: none. Put the agent's clone on the task's branch, or on the newest main for new work."""
        repo = self.repo_dir
        self.clone(repo)
        self.git("fetch", "-q", "--prune", "origin", cwd=repo)
        if not task["branch"]:
            self.git("switch", "-q", "--detach", "origin/main", cwd=repo)
            return
        self.git("switch", "-q", task["branch"], cwd=repo)
        if self.git("rev-parse", "-q", "--verify", f"origin/{task['branch']}", check=False, cwd=repo):
            self.git("merge", "-q", "--ff-only", f"origin/{task['branch']}", check=False, cwd=repo)

    def keep_work(self, task: dict) -> None:
        """Only with isolation: none. Commit whatever the agent left behind, locally, so nothing depends on an open window."""
        repo = self.repo_dir
        branch = self.git("branch", "--show-current", cwd=repo)
        if self.git("status", "--porcelain", cwd=repo):
            if not branch or branch in ("main", "master"):
                branch = f"chore/unfinished-{task['session'][:8]}"
                self.git("switch", "-q", "-c", branch, cwd=repo)
            self.git("add", "-A", cwd=repo)
            self.git("commit", "-q", "-m", f"wip: unfinished work on {task['name']}", cwd=repo)
        if branch and branch not in ("main", "master"):
            if self.allowed(branch) != task["branch"]:
                task["branch"] = branch
                with contextlib.suppress(Stop):  # the work is safe here
                    old = self.newest_pull(task)
                    task["old"] = old["number"] if old.get("state") == "MERGED" else 0

    def allowed(self, branch: str) -> str:
        """Its name goes into the log, the state and to GitHub as it is."""
        if journal.clean(branch) != branch:
            raise Refused("your branch has a name that looks like a secret. Give the same work a branch with another name.")
        return branch

    # ------------------------------------------------------------------ the agent's container

    def choose_login(self) -> None:
        """The last known answer, by 'start' or by the last round. The next look at main corrects it, before any work."""
        self.boxed = self.state.get("isolation", "container") == "container"
        LOGIN.clear()
        if self.boxed:
            LOGIN.update(github_login(self.key))

    def log_of(self, run_id: int) -> str:
        """Where the agent finds the log of a failed run. In the container it has no login to fetch it with."""
        if not self.boxed:
            return f"`gh run view {run_id} --log-failed`"
        text = run(["gh", "run", "view", run_id, "-R", self.repo, "--log-failed"], check=False).stdout
        self.metrics.record("gate_failed", self.run_key(), run=run_id, attempt=self.newest_run.get("run_attempt", 1), checks=metrics.failed_checks(text))
        self.files = {"failed.log": journal.ending(text)[-200_000:] or "GitHub gave no log for this run.\n"}
        return "/work/task/failed.log"

    def prepare_box(self, task: dict) -> None:
        """Hand the branches of GitHub, and work that was kept but never pushed, to the task's container."""
        if not task.get("box") and task["started"] and (self.repo_dir / ".git").exists():
            raise Blocked(f"unfinished work of an older version is in {self.repo_dir} (branch {task['branch'] or 'none'}). Push what you want to "
                          "keep, then rename or delete that folder")
        self.model_login = stored("claude-token", "sk-ant-oat", "the login for Claude")
        self.box = isolation.Box(self.key, task["session"] if not task.get("box") else task["box"], isolation.ready())
        task["box"] = task.get("box") or task["session"]
        kept = self.git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/agent").split()
        for branch in kept:  # shown to the agent as if it were on GitHub, unless GitHub has something else
            if not self.git("rev-parse", "-q", "--verify", f"origin/{branch}", check=False):
                self.git("update-ref", f"refs/remotes/origin/{branch}", f"refs/agent/{branch}")
        who = [self.git("config", key, check=False) for key in ("user.name", "user.email")]
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder, "github")
            self.git("bundle", "create", "-q", bundle, "--remotes=origin")
            new = self.box.prepare({"branch": task["branch"], "interrupted": task["interrupted"], "files": task.get("files", {}),
                              "name": who[0] or "agent-harness", "email": who[1] or "agent-harness@localhost"}, bundle.read_bytes())
        self.box.forget_others()
        if new and task["started"]:
            self.log(f"{task['name']}: the container's storage is gone; the agent starts again from the last commit that was kept")
            task.update(started=False, session=str(uuid.uuid4()))
        self.git("fetch", "-q", "--prune", "origin")  # takes the kept branches out again

    def take_work(self, task: dict) -> tuple | None:
        """(branch, commit, text of the pull request) in the control clone. Everything here comes from the agent."""
        said, bundle = self.box.collect({"task": task["name"], "spare_branch": f"chore/unfinished-{task['box'][:8]}"})
        branch = said["branch"]
        if not branch:
            return None
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,150}", branch) or run(["git", "check-ref-format", "--branch", branch], check=False).returncode:
            raise Blocked("the agent's branch has a name that is not allowed")
        self.allowed(branch)
        if said["new"]:
            # Git would follow a file that only names another repository of this computer.
            if not bundle.startswith(b"# v2 git bundle\n"):
                raise Stop("the container did not hand over a Git bundle")
            with tempfile.TemporaryDirectory() as folder:
                file = Path(folder, "work")
                file.write_bytes(bundle)
                self.git("-c", "fetch.fsckObjects=true", "fetch", "-q", "--no-tags", file, f"+refs/heads/{branch}:refs/agent/{branch}")
        try:
            if not self.not_ours(task, branch):
                task["branch"] = branch
        except Stop as exc:  # the work is safe here; 'publish' asks again
            self.log(f"{task['name']}: could not ask GitHub about branch {branch}: {exc}")
        sha = self.git("rev-parse", "-q", "--verify", f"refs/agent/{branch}", check=False) or \
            self.git("rev-parse", "-q", "--verify", f"origin/{branch}", check=False)
        return (branch, sha, *self.presentable(said["pull"])) if sha else None

    @staticmethod
    def presentable(text: str) -> tuple:
        """The text of the pull request, which GitHub may show to everybody, and the first line with a secret or 0. A cleaned
        text is never published: what the gate looks for could be missing, and the agent would not know why."""
        def excuse(match) -> str:  # but not a token that is written like a variable
            value = match.group()[len(match.group(1)):]
            return match.group(1) + "-" if common.redact(value) == value else match.group()
        plain = ORDINARY.sub(excuse, text) if journal.Redactor().known_out(text) == text else text
        cleaned = journal.clean(plain)
        if cleaned == plain:
            return text, 0
        pairs = enumerate(itertools.zip_longest(plain.splitlines(), cleaned.splitlines()), 1)
        return journal.clean(text), next((n for n, (a, b) in pairs if a != b), 1)

    def not_ours(self, task: dict, branch: str) -> str:
        """Why the agent may not touch this branch on GitHub. Empty when it is new, or belongs to the task."""
        pulls = self.pulls_of(branch)
        if any(p["state"] == "OPEN" and not p["ours"] for p in pulls):
            return f"the open pull request of branch {branch} belongs to someone else. Use a new branch from origin/main."
        pull = max((p for p in pulls if p["ours"]), key=lambda p: p["number"], default={})
        if pull.get("state") == "MERGED":
            return f"the pull request of branch {branch} is merged already. Use a new branch from origin/main."
        if pull.get("draft") and pull["state"] == "OPEN":
            return f"PR #{pull['number']} of branch {branch} is a draft, so the owner is still working on it."
        milestone = re.fullmatch(r"M(\d\d)", task["name"])
        if branch in (task["branch"], task.get("given")) or branch in self.state.get("branches", []) \
                or milestone and branch.startswith(f"feat/m{milestone.group(1)}-"):
            return ""
        if self.git("rev-parse", "-q", "--verify", f"origin/{branch}", check=False):
            return f"branch {branch} on GitHub is not yours. Use a new branch from origin/main."
        return ""

    def publish(self, task: dict, branch: str, sha: str, text: str, secret: int = 0) -> str:
        """Push the work and open its pull request. Otherwise why not, in words for the agent.

        A workflow runs as soon as its branch is pushed, with rights it chooses itself. So this comes before the push."""
        match = gate.BRANCH.match(branch)
        if not match or match.group("kind") == "harness":
            return f"the branch name '{branch}' is not allowed. Use feat/mNN-slug for a milestone, or fix/slug, docs/slug and so on."
        if secret:
            return (f"/work/task/pull-request.md, line {secret}, holds what looks like a secret. Describe it in other words, without the value and "
                    "without a form such as 'password: x'.")
        self.git("fetch", "-q", "--prune", "origin")
        foreign = self.not_ours(task, branch)
        if foreign:
            return foreign
        task["branch"] = branch
        skips = gate.skips_runs(text.strip().partition("\n")[0], self.git("log", "--format=%B", f"origin/main..{sha}"))
        if skips:
            return f"{skips[0]}. Make a new branch from origin/main with the same work and other words."
        if not self.git("merge-base", "origin/main", sha, check=False):
            return f"branch {branch} has nothing in common with main. Make a new branch from origin/main with the same work."
        # Every commit, and for a merge every file that differs from all its parents. Then the result as a whole.
        touched = self.git("log", "--format=", "--name-only", "--no-renames", "-z", "--diff-merges=combined", f"origin/main..{sha}")
        changed = self.git("diff", "--name-only", "--no-renames", "-z", f"origin/main...{sha}")
        guarded = sorted({p.strip("\n") for p in (touched + "\0" + changed).split("\0") if gate.is_protected(p.strip("\n"))})
        if guarded:
            return (f"its commits touch the gate ({', '.join(guarded[:5])}), which only the owner may change. Make a new branch from "
                    "origin/main with the same work, in which no commit touches these files.")
        there = self.git("rev-parse", "-q", "--verify", f"origin/{branch}", check=False)
        done = bool(there) and there != sha and self.is_ancestor(sha, there)  # an earlier try got this far
        if there and not done and not self.is_ancestor(there, sha):
            return f"branch {branch} on GitHub has commits that yours does not have. Merge origin/{branch} into it."
        title, _, body = text.strip().partition("\n")
        title, body = title.strip().lstrip("# ")[:250], body.strip()[:60_000]
        pull = self.newest_pull(task)
        if pull.get("state") != "OPEN" and not (title and body):
            return "/work/task/pull-request.md is missing. Write the title on the first line, an empty line, then the description."
        if pull.get("state") != "OPEN" and self.is_ancestor(sha, "origin/main"):
            return "the branch has no commit of yours."
        if there != sha and not done:
            if not there:
                self.save(branches=[*self.state.get("branches", [])[-50:], branch])
            self.git("push", "-q", "origin", f"{sha}:refs/heads/{branch}")
        with tempfile.TemporaryDirectory() as folder:
            description = Path(folder, "body.md")
            description.write_text(body, encoding="utf-8")
            if pull.get("state") != "OPEN":
                _, pull = self.api("pulls", "POST", "-f", "base=main", "-f", f"head={branch}", "-f", f"title={title}", "-F", f"body=@{description}")
                self.log(f"PR #{pull['number']}: opened for {branch}")
            elif title and body:
                self.api(f"pulls/{pull['number']}", "PATCH", "-f", f"title={title}", "-F", f"body=@{description}")
        if not done:
            self.fill_in_number(branch, sha, pull["number"])
        self.git("update-ref", "-d", f"refs/agent/{branch}")
        return ""

    def fill_in_number(self, branch: str, sha: str, number: int) -> None:
        """Replace 'PR #THIS' in plan.md with one more commit, made without checking anything out."""
        plan = run(["git", "--no-replace-objects", "cat-file", "blob", f"{sha}:plan.md"], self.control, check=False).stdout
        if THIS not in plan:
            return
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "plan.md").write_text(plan.replace(THIS, f"PR #{number}"), encoding="utf-8")
            tree = self.tree_with_plan(sha, self.git("hash-object", "-w", "--no-filters", Path(folder, "plan.md")), folder)
        kind = "feat" if branch.startswith("feat/") else branch.split("/")[0]
        new = self.git("commit-tree", tree, "-p", sha, "-m", f"{kind}: name the pull request in plan.md")
        self.git("push", "-q", "origin", f"{new}:refs/heads/{branch}")

    def tree_with_plan(self, sha: str, blob: str, folder: str) -> str:
        """The files of a commit, with another plan.md, or without one when `blob` is empty."""
        index = {"GIT_INDEX_FILE": str(Path(folder, "index"))}
        self.git("read-tree", sha, env=index)
        self.git("update-index", *(["--cacheinfo", f"100644,{blob},plan.md"] if blob else ["--force-remove", "plan.md"]), env=index)
        return self.git("write-tree", env=index)

    # ------------------------------------------------------------------ a run of Claude

    def agent(self, task: dict, prompt: str) -> tuple:
        """('done', answer), ('limit', when it ends or None) or ('error', reason)"""
        if not self.boxed:
            self.log(f"{task['name']}: WITHOUT ISOLATION (harness.yaml says isolation: none): the agent has all your rights")
            plugins, problems = agent_plugins.install(self.repo_dir)
            if problems:
                return "error", "plugin not installed: " + "; ".join(problems)
            if not plugins:
                self.log(f"{task['name']}: .claude/settings.json does not enable superpowers, so Claude works without it")
        session = ["--resume" if task["started"] else "--session-id", task["session"]]
        task.update(started=True, turn=task.get("turn", 0) + 1)
        self.save(task=task)
        argv = ["claude", "-p", prompt, *session, "--output-format", "stream-json", "--verbose",
                "--permission-mode", "auto", "--permission-prompts", "none"]
        env, folder, end = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}, self.repo_dir, None
        if self.boxed:
            argv, end = self.box.session([*argv, "--plugin-dir", "/opt/superpowers"], self.model_login, self.registries())
            env, folder = isolation.environment(), self.dir
        self.log(f"{task['name']}: Claude {'continues' if session[0] == '--resume' else 'starts'}, session {task['session']}")
        with self.measured("author", task["session"], task["turn"], milestone=task["name"]) as ended:
            outcome, detail = ended["outcome"], _ = self.follow(f"{task['name']}, session {task['session']}", argv, folder, env, end, MAX_RUN)
        if outcome == "error" and "No conversation found" in detail:  # start again; the branch and its commits are still there
            task.update(session=str(uuid.uuid4()), started=False)
        return outcome, detail

    @contextlib.contextmanager
    def measured(self, role: str, session: str, turn: int, **about):
        """One session, from its start to its end. Without an end it was cut off."""
        about = {"isolation": "container" if self.boxed else "none", "role": role, "session": session, "turn": turn, **about}
        self.metrics.record("session_started", f"{session}:{turn}", **about)
        begin, self.usage, ended = time.monotonic(), {}, {}
        yield ended
        self.metrics.record("session_ended", f"{session}:{turn}", **about, **ended, **self.usage, seconds=round(time.monotonic() - begin, 1))

    def follow(self, name: str, argv: list, folder: Path, env: dict, end, longest: int, plain: bool = False) -> tuple:
        """Run a program that reports events like Claude, and log them. `plain`: its exit code counts, not a last event."""
        argv = awake(argv)
        result, resets, limited, loose, long = None, None, False, "", False
        self.journal.write("agent.log", f"--- {name}")
        late = threading.Event()
        process = subprocess.Popen(argv, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        def stop() -> None:
            late.set()
            try:
                (end or (lambda: end_tree(process)))()
            except Exception:  # Python would print it as it is. What is left is ended before the next session
                process.kill()
        timer = threading.Timer(longest, stop)
        timer.start()
        try:
            for line in lines(process):
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):  # an error message, perhaps with half a secret in each line
                    if not long and len(line.encode()) < MAX_LINE:  # otherwise a piece of an event
                        loose = (loose + line)[-30_000:]
                    long = not line.endswith("\n")
                    self.journal.write("agent.log", f"prints {len(line)} characters")
                    continue
                if self.journal.limits["transcript"]:
                    self.journal.write("agent.log", line, journal.LONG)
                else:
                    self.journal.write("agent.log", journal.describe(event))
                if not isinstance(event, dict):
                    continue
                info = event.get("rate_limit_info")
                info = info if isinstance(info, dict) else {}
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
            process.stdout.close()
            if process.poll() is None:  # the log broke: the agent must not go on without one
                end_tree(process)
            if end:
                end()  # also ends everything the agent started
        self.usage = metrics.usage(result)
        answer = str((result or {}).get("result") or "")  # as it is: decisions are made on it
        tail = ([line for line in journal.ending(loose, 20_000).splitlines() if line.strip()] or [""])[-1].strip()
        if plain and late.is_set():
            return "error", f"no answer in {longest // 60} minutes"
        if result and not result.get("is_error") or plain and not result and not process.returncode:
            return "done", answer
        if limited or re.search(r"hit your .*limit", answer):
            return "limit", resets + 60 if journal.number(resets) and 0 < resets - time.time() < MAX_WAIT else None
        reason = answer or tail or f"exit code {process.returncode}"
        if "No conversation found" in tail and "No conversation found" not in reason:
            reason = tail
        return "error", journal.clean(reason)[:300]

    # ------------------------------------------------------------------ branches

    def clean(self) -> None:
        """Delete branches whose pull request was merged, but only when they hold nothing beyond what was merged."""
        remote = {}
        for line in self.git("ls-remote", "--heads", "origin").splitlines():
            sha, ref = line.split("\t")
            remote[ref.replace("refs/heads/", "", 1)] = sha
        folders = [f for f in ([] if self.boxed else [self.repo_dir]) + [Path(self.state["folder"])] if (f / ".git").exists()]
        known = self.state.get("cleaned", [])
        for page in range(1, github.MAX_PAGES + 1):  # the newest first, until no branch is left that could belong to one
            left = {*remote, *self.git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/agent").split()}
            for folder in folders:
                left |= set(self.git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads", cwd=folder).split())
            if not left - {"main", "master"} or page > 1 and hashes(left) <= set(known):
                return  # all pages were read for these before, and a new merge is on the first one
            headers, pulls = self.api(f"pulls?state=closed&base=main&sort=updated&direction=desc&per_page={github.PAGE}&page={page}")
            for pull in pulls:
                number, branch, sha = pull["number"], pull["head"]["ref"], pull["head"]["sha"]
                if not pull["merged_at"] or (pull["head"]["repo"] or {}).get("full_name") != self.repo or branch in ("main", "master"):
                    continue
                if remote.get(branch) == sha:
                    # the lease makes GitHub refuse if someone pushed in the meantime
                    self.git("push", "-q", f"--force-with-lease=refs/heads/{branch}:{sha}", "origin", f":refs/heads/{branch}")
                    del remote[branch]
                    self.log(f"deleted branch {branch} on GitHub (PR #{number} is merged)")
                for folder in folders:
                    self.clean_local(folder, branch, sha)
                kept = self.git("rev-parse", "-q", "--verify", f"refs/agent/{branch}", check=False)
                if kept and self.is_ancestor(kept, sha):
                    self.git("update-ref", "-d", f"refs/agent/{branch}")
            if 'rel="next"' not in headers.get("link", ""):
                break
        if sorted(hashes(left)) != known:
            self.save(cleaned=sorted(hashes(left)))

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
    missing = [t for t in ("git", "gh") if not shutil.which(t)]
    if missing:
        raise Stop(f"not installed: {', '.join(missing)}")
    key = register(folder)
    if Autopilot(key).state["isolation"] == "container":  # better now, while the owner is looking
        github_login(key)
        stored("claude-token", "sk-ant-oat", "the login for Claude")
        print("Checking the container. The first time this builds it, which takes a few minutes.", flush=True)
        isolation.ready()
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


def login(folder: Path) -> str:
    """Ask for the two logins and store them so that only the owner can read them. They are never shown."""
    repo, key = key_of(folder)
    (HOME / key).mkdir(mode=0o700, parents=True, exist_ok=True)
    print(f"1. GitHub: github.com/settings/personal-access-tokens/new\n   Only the repository {repo}. Permissions: Contents, Pull requests and "
          "Actions 'Read and write', Issues 'Read'. Nothing else.\n2. Claude: run 'claude setup-token' in another window.\n"
          "Press Enter to keep what is stored.")
    for name, prefix, what in ((f"{key}/github-token", "github_pat_", "GitHub token"), ("claude-token", "sk-ant-oat", "Claude token")):
        text = getpass.getpass(f"{what}: ").strip()
        if not text:
            continue
        if not text.startswith(prefix):
            raise Stop(f"a {what} for this starts with {prefix}. Nothing was stored for it.")
        path = HOME / name
        path.unlink(missing_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(text + "\n")
    return f"Stored. Next: autopilot.py start {folder}"


def register(folder: Path) -> str:
    """Create or refresh the state, keeping an unfinished task."""
    repo, key = key_of(folder)
    login = run(["gh", "api", "user", "--jq", ".login"]).stdout.strip()
    (HOME / key).mkdir(mode=0o700, parents=True, exist_ok=True)
    path = HOME / key / "state.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    text = run(["gh", "api", f"repos/{repo}/contents/harness.yaml?ref=main", "-H", "Accept: application/vnd.github.raw+json"], check=False).stdout
    try:
        isolated = gate.parse_config(text)["isolation"]
    except gate.ConfigError:
        isolated = "container"  # the first round says what is wrong with the file
    private(path, json.dumps({**old, "repo": repo, "login": login, "folder": str(folder), "isolation": isolated, "blocked": None, "network_errors": 0, "wait_until": 0}, indent=2) + "\n")
    metrics.Metrics(HOME / key, repo).record("owner_acted", uuid.uuid4().hex, what="start")
    return key


def status(pilot: Autopilot) -> str:
    state, task = pilot.state, pilot.state.get("task")
    if state.get("blocked"):
        now = f"BLOCKED: {journal.brief(state['blocked'])}\nFix that, then run: autopilot.py resume {state['folder']}"
    elif state.get("wait_until", 0) > time.time():
        now = f"waiting until {time.strftime('%a %d %b %H:%M', time.localtime(state['wait_until']))}, then continues"
    elif state.get("finished"):
        now = "every milestone is done; still watching main"
    else:
        now = "working or watching"
    lines = [f"{pilot.repo}: {now}", f"running: {'yes' if plist(pilot.key).exists() else 'no, use start'}"]
    if task:
        lines.append(f"task: {task['name']}, branch {task['branch'] or '-'}\nwhat it does: {pilot.dir / 'agent.log'}")
    return "\n".join([*lines, *pilot.journal.last(8)])


def limits(pilot: Autopilot, args: argparse.Namespace) -> str:
    """Show or change what the logs may take. Not during a round, which would write its older state over it."""
    given = {name: getattr(args, name) for name in journal.LIMITS if getattr(args, name) is not None}
    new = journal.checked({**(pilot.state.get("log") or {}), **given})
    if given:
        with pilot.lock() as lock:
            if not lock:
                raise Stop(BUSY)
            pilot.state = json.loads((pilot.dir / "state.json").read_text(encoding="utf-8"))
            pilot.save(log=new)
    return (f"Each log: at most {new['mb']} MB in a file, {new['files']} older files, {new['days']} days. "
            f"agent.log holds {'everything the agent does, with known kinds of secrets removed' if new['transcript'] else 'one short line for each event'}.")


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("login", "start", "status", "resume", "stop", "clean"):
        commands.add_parser(name).add_argument("folder", type=Path)
    commands.add_parser("tick").add_argument("key")
    log = commands.add_parser("log")
    log.add_argument("folder", type=Path)
    log.add_argument("--mb", type=float)
    log.add_argument("--files", type=int)
    log.add_argument("--days", type=int)
    log.add_argument("--transcript", action=argparse.BooleanOptionalAction)
    numbers = commands.add_parser("metrics")
    numbers.add_argument("folder", type=Path)
    numbers.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "tick":
            pilot = None
            try:
                try:
                    pilot = Autopilot(args.key)
                except (ValueError, KeyError, AttributeError, Stop) as exc:
                    if hourly():
                        notice(f"Autopilot: {args.key}", "it does nothing, because its state.json cannot be read. Delete the file and run start again")
                    raise Stop(f"{HOME / args.key / 'state.json'} cannot be read: {type(exc).__name__}") from exc
                pilot.tick()
            except OSError as exc:
                if hourly() and not (pilot and pilot.told):
                    notice(f"Autopilot: {args.key}", f"it cannot store anything or not use its folder: {exc.strerror}")
                raise
            return 0
        folder = args.folder.expanduser().resolve()
        if args.command in ("login", "start"):
            print(login(folder) if args.command == "login" else start(folder))
            return 0
        pilot = Autopilot(key_of(folder)[1])
        if args.command == "status":
            print(status(pilot))
        elif args.command == "log":
            print(limits(pilot, args))
        elif args.command == "metrics":
            try:
                data = metrics.report(pilot.metrics.read(), pilot.repo)
            except OSError as exc:
                raise Stop(f"cannot read {pilot.dir / metrics.NAME}: {exc.strerror}") from exc
            print(json.dumps(data, indent=2) if args.json else metrics.shown(data))
        elif args.command == "clean":
            with pilot.lock() as lock:
                if not lock:
                    raise Stop(BUSY)
                pilot.choose_login()
                pilot.state.pop("cleaned", None)  # look at everything
                pilot.clean()
        elif args.command == "resume":
            task = pilot.state.get("task")
            if task:
                task.update(attempts=0, errors=0)
            pilot.save(blocked=None, wait_until=0, network_errors=0, task=task, reviews={
                n: r if r.get("accepted") else {"earlier": acceptance.so_far(r)} for n, r in pilot.state.get("reviews", {}).items()})
            pilot.metrics.record("owner_acted", uuid.uuid4().hex, what="resume")
            print("It continues within two minutes.")
        else:
            run(["launchctl", "bootout", f"gui/{os.getuid()}/{plist(pilot.key).stem}"], check=False)
            plist(pilot.key).unlink(missing_ok=True)
            print("Stopped. Unfinished work is kept; 'start' continues it.")
    except (Stop, Blocked, isolation.Unavailable, journal.Unwritable, ValueError) as exc:
        print(journal.clean(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # Python would print it as it is
        print(journal.clean(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["tick"]:  # nobody types this one, so it can leave the group of a shell
        with contextlib.suppress(PermissionError):  # it leads one already, as under launchd
            os.setpgid(0, 0)
        OWN_GROUP = os.getpgrp() == os.getpid()
    sys.exit(main(sys.argv[1:]))
