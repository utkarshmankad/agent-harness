"""Tests for the autopilot's container. HARNESS_E2E=isolation attacks a real one, and works in it with all four stacks.
All credentials here are made up. Not copied into new projects."""
import contextlib
import http.client
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
PILOT = ROOT / ".harness/skills/autopilot"
if not PILOT.exists():
    raise unittest.SkipTest("the autopilot lives only in the template repository")
sys.path[:0] = [str(PILOT), str(PILOT / "container"), str(ROOT / ".harness"), str(ROOT / ".harness/tests")]
import autopilot  # noqa: E402
import isolation  # noqa: E402
import proxy  # noqa: E402
import test_autopilot  # noqa: E402

E2E = os.environ.get("HARNESS_E2E", "").split(",")
LOGIN = "synthetic-model-login"
SECRET = "synthetic-session-secret"
GITHUB = "github_pat_" + "synthetic"
# Plays an agent in the container. Each entry of steps.json is [part of the prompt, what to do]; the first match is used up.
AGENT = r"""#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys, time
a = sys.argv[1:]; prompt = a[1]; steps = json.loads(pathlib.Path(os.environ.get("STEPS", "/steps.json")).read_text())
used = pathlib.Path("../home/used"); gone = json.loads(used.read_text()) if used.exists() else []
def git(*args): subprocess.run(["git", *args], check=True, capture_output=True)
def say(**event): print(json.dumps(event), flush=True)
n, do = next(((i, s[1]) for i, s in enumerate(steps) if s[0] in prompt and i not in gone), (-1, {"error": "no step for: " + prompt[:200]}))
used.write_text(json.dumps(gone + [n]))
flag = "--resume" if "--resume" in a else "--session-id"
with open("../home/calls", "a") as f: f.write(json.dumps([n, flag, a[a.index(flag) + 1]]) + "\n")
if "branch" in do and subprocess.run(["git", "switch", "-q", do["branch"]], capture_output=True).returncode: git("switch", "-q", "-c", do["branch"])
if "shell" in do: subprocess.run(["sh", "-c", do["shell"]], check=True)
for path, text in do.get("files", {}).items(): pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True); pathlib.Path(path).write_text(text)
if "done" in do: m = do["done"]; p = pathlib.Path("plan.md"); p.write_text(p.read_text().replace("### %s — x\n- **Status:** PENDING" % m, "### %s — x\n- **Status:** DONE" % m).replace("[ ] " + m, "[x] " + m).replace("PR of " + m, "PR #THIS"))
if do.get("commit", True) and "branch" in do: git("add", "-A"); git("commit", "-q", "--allow-empty", "-m", "work")
if "pull" in do: pathlib.Path("../task/pull-request.md").write_text(do["pull"])
time.sleep(do.get("sleep", 0))
if "limit" in do: say(type="rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": do["limit"]}); say(type="result", is_error=True, result="You've hit your session limit"); sys.exit(1)
if "error" in do: say(type="result", is_error=True, result=do["error"]); sys.exit(1)
say(type="result", is_error=False, result=do.get("says", "ok"))
"""
REAL_BOX, REAL_READY = isolation.Box, isolation.ready
# Plays Anthropic for the real Claude Code: remembers nothing itself, so what it is asked shows what the session kept.
MODEL = r"""
import http.server, json, sys
sys.path.insert(0, "/opt/harness")
import proxy
class Model(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        ask = json.loads(proxy.checked(self.rfile.read(int(self.headers["content-length"]))))  # fails when the proxy would refuse it
        text = "it was BLUEBIRD" if "BLUEBIRD" in json.dumps(ask.get("messages")) else "no idea"
        m = {"id": "m", "type": "message", "role": "assistant", "model": ask.get("model"), "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        events = [("message_start", {"message": m}), ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}), ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": text}}),
                  ("content_block_stop", {"index": 0}), ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}), ("message_stop", {})]
        self.send_response(200); self.send_header("content-type", "text/event-stream" if ask.get("stream") else "application/json"); self.end_headers()
        whole = {**m, "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}
        self.wfile.write("".join("event: %s\\ndata: %s\\n\\n" % (n, json.dumps({"type": n, **d})) for n, d in events).encode() if ask.get("stream") else json.dumps(whole).encode())
http.server.ThreadingHTTPServer(("127.0.0.1", 9000), Model).serve_forever()
"""
BODY = "\n\n## Verification\nVERIFIED: 9/9 checks passed at 1234567\n"


class LocalBox(isolation.Box):
    """The same steps without Docker: everything happens in a folder of the test. Shows the flow, not the isolation."""
    root = steps = None

    def __init__(self, key, task, image):
        super().__init__(key, task, image)
        self.work = self.root / self.name

    def inside(self, command):
        script = ("import pathlib, sys; sys.path.insert(0, sys.argv.pop(1)); import inside; w = pathlib.Path(sys.argv.pop(1)); "
                  "inside.WORK, inside.REPO, inside.TASK, inside.PULL = w, w / 'repo', w / 'task', w / 'task/pull-request.md'; getattr(inside, sys.argv[1])()")
        return subprocess.Popen([sys.executable, "-c", script, str(PILOT / "container"), str(self.work), command], stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def prepare(self, order, bundle):
        self.work.mkdir(parents=True, exist_ok=True)
        self.exchange("prepare", order, bundle)

    def session(self, claude, login, names):
        assert login == "sk-ant-oat-synthetic"
        return ["env", f"STEPS={self.steps}", "sh", "-c", f"cd {self.work}/repo && exec {self.root}/agent \"$@\"", "sh", *claude[claude.index("claude") + 1:]], lambda: None

    def sweep(self):
        pass

    def forget_others(self):
        pass


class Flow(test_autopilot.Pilot):
    """A project whose autopilot uses the container. Holds no tests."""
    stack = "python"

    def setUp(self):
        super().setUp()
        self.push_main({"harness.yaml": test_autopilot.CONFIG.format("on").replace("isolation: none\n", "").replace("python", self.stack)})
        (self.home / "state.json").write_text(json.dumps({"repo": "me/demo", "login": "me", "folder": str(self.mine), "blocked": None}))
        for path, text in ((self.home / "github-token", GITHUB), (self.home.parent / "claude-token", "sk-ant-oat-synthetic")):
            path.write_text(text)
            path.chmod(0o600)
        self.boxes = self.dir / "boxes"
        self.boxes.mkdir()
        (self.boxes / "agent").write_text(AGENT)
        (self.boxes / "agent").chmod(0o755)
        self.patch(autopilot, "HOME", self.dir / "home")
        self.patch(isolation, "ready", lambda: "no image")
        self.patch(isolation, "Box", LocalBox)
        self.patch(LocalBox, "root", self.boxes)
        self.patch(LocalBox, "steps", self.boxes / "steps.json")

    def patch(self, *args):
        patch = mock.patch.object(*args)
        patch.start()
        self.addCleanup(patch.stop)

    def agent_does(self, *steps):
        (self.boxes / "steps.json").write_text(json.dumps(steps))
        for used in self.boxes.glob("*/home/used"):
            used.unlink()

    def tick(self, again=False):
        if again:
            (self.home / "state.json").write_text(json.dumps({**self.state, "wait_until": 0}))
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(out):
            autopilot.Autopilot(self.home.name).tick()
        return out.getvalue()

    def calls(self):
        return [json.loads(line) for path in sorted(self.boxes.glob("*/home/calls")) for line in path.read_text().splitlines()]

    def pulls(self):
        return json.loads((self.dir / "github.json").read_text())["pulls"]

    def the_whole_way(self):
        """A usage limit, a red gate, its repair, and two milestones."""
        self.agent_does(["You were interrupted", {"branch": "feat/m01-x", "files": {"b.txt": "whole"}, "done": "M01", "pull": "feat(m01): x" + BODY}],
                        ["gate failed on your PR #1", {"branch": "feat/m01-x", "shell": "cp ../task/failed.log seen.txt", "files": {"b.txt": "repaired"}}],
                        ["Do milestone M01", {"branch": "feat/m01-x", "files": {"b.txt": "half"}, "commit": False, "limit": int(time.time()) + 3600}],
                        ["Do milestone M02", {"branch": "feat/m02-x", "files": {"c.txt": "2"}, "done": "M02", "pull": "feat(m02): x" + BODY}])
        self.github(gate="failure", log="expected 1\nAuthorization: Bearer synthetic-secret")
        self.assertIn("usage limit reached", self.tick())
        self.assertEqual(self.remote_branches(), ["main"])  # unfinished work is kept, not published
        self.assertEqual(self.git("show", "refs/agent/feat/m01-x:b.txt", cwd=self.home / "control"), "half")
        real = autopilot.Autopilot.publish

        def then_green(pilot, task, branch, sha, text):
            if task["attempts"] == 2:
                self.github(gate="success")
            return real(pilot, task, branch, sha, text)
        with mock.patch.object(autopilot.Autopilot, "publish", then_green):
            out = self.tick(again=True)
        self.assertIn("every milestone in plan.md is done", out)
        self.assertEqual(self.merged(), [1, 2])
        self.assertEqual(self.remote_branches(), ["main"])
        show = lambda path: self.git("show", f"main:{path}", cwd=self.dir / "remote")  # noqa: E731
        self.assertEqual((show("b.txt"), show("c.txt")), ("repaired", "2"))
        self.assertIn("PR #1", show("plan.md"))
        self.assertIn("PR #2", show("plan.md"))
        self.assertIn("expected 1", show("seen.txt"))
        self.assertNotIn("synthetic-secret", show("seen.txt"))
        self.assertFalse((self.home / "repo").exists())  # the agent has no clone on this computer
        self.assertEqual(set((self.dir / "gh-logins").read_text().split()), {GITHUB})


class WithContainer(Flow):
    """What the autopilot itself does around the container."""

    def test_the_whole_way(self):
        self.the_whole_way()
        first, second, third, last = self.calls()[:4] if len({c[2] for c in self.calls()[:3]}) == 1 else self.calls()[1:] + self.calls()[:1]
        self.assertEqual([c[1] for c in (first, second, third, last)], ["--session-id", "--resume", "--resume", "--session-id"])
        self.assertEqual(len({first[2], second[2], third[2]}), 1)

    def refused(self, reason, *steps):
        """The work never reaches GitHub, and the agent is told why."""
        self.agent_does(["Do milestone M01", steps[0]], ["did not publish your work", {"says": "BLOCKED: stop here"}])
        out = self.tick()
        self.assertIn(reason, out)
        self.assertEqual((self.remote_branches(), self.pulls()), (["main"], []))
        self.assertEqual([c[0] for c in self.calls()], [0, 1])

    def test_a_workflow_never_reaches_github(self):
        self.refused("touch the gate (.github/workflows/x.yml)", {"branch": "feat/m01-x", "files": {".github/workflows/x.yml": "on: push\n"}, "pull": "feat(m01): x" + BODY})

    def test_nor_does_one_that_a_later_commit_takes_back(self):
        self.refused("touch the gate (.github/workflows/x.yml)", {
            "branch": "feat/m01-x", "pull": "feat(m01): x" + BODY, "files": {"b.txt": "1"},
            "shell": "mkdir -p .github/workflows; echo x > .github/workflows/x.yml; git add -A; git commit -qm a; git rm -q .github/workflows/x.yml; git commit -qm b"})

    def test_nor_one_that_is_written_while_merging(self):
        self.refused("touch the gate (.github/workflows/x.yml)", {
            "branch": "feat/m01-x", "pull": "feat(m01): x" + BODY,
            "shell": "git commit -q --allow-empty -m a; git switch -qc side HEAD^; git commit -q --allow-empty -m b; git switch -q feat/m01-x; git merge -q --no-commit --no-ff side; "
                     "mkdir -p .github/workflows; echo x > .github/workflows/x.yml; git add -A; git commit -qm m"})

    def test_a_branch_for_the_owner_is_not_the_agents(self):
        self.refused("branch name 'harness/x' is not allowed", {"branch": "harness/x", "files": {"b.txt": "1"}, "pull": "harness: x" + BODY})

    def test_no_pull_request_without_a_description(self):
        self.refused("pull-request.md is missing", {"branch": "feat/m01-x", "files": {"b.txt": "1"}})

    def test_a_description_is_corrected_without_new_commits(self):
        self.agent_does(["Do milestone M01", {"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "pull": "feat(m01): x\n\nnothing"}],
                        ["breaks the pull request rules", {"pull": "feat(m01): better" + BODY}], ["Do milestone M02", {"says": "BLOCKED: stop here"}])
        self.tick()
        self.assertEqual((self.merged(), self.pulls()[0]["title"]), ([1], "feat(m01): better"))

    def test_a_strangers_pull_request_with_the_same_branch_name_is_not_ours(self):
        stranger = {"number": 1, "title": "x", "body": "theirs", "headRefName": "feat/m01-x", "headRefOid": "0" * 40, "author": {"login": "someone"},
                    "isDraft": False, "isCrossRepository": True, "state": "OPEN"}
        self.github(pulls=[stranger], gate="pending")
        self.agent_does(["Do milestone M01", {"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "pull": "feat(m01): x" + BODY}])
        self.tick()
        theirs, ours = self.pulls()
        self.assertEqual((theirs["body"], ours["number"], ours["title"]), ("theirs", 2, "feat(m01): x"))
        self.assertIn("PR #2", self.git("show", "feat/m01-x:plan.md", cwd=self.dir / "remote"))

    def test_many_strangers_cannot_hide_our_pull_request(self):
        self.github(gate="pending")
        self.agent_does(["Do milestone M01", {"branch": "feat/m01-x", "files": {"b.txt": "1"}, "done": "M01", "pull": "feat(m01): x" + BODY}])
        self.tick()
        ours = self.pulls()[0]
        self.github(pulls=[{**ours, "state": "CLOSED"}, *({**ours, "number": n, "author": {"login": "someone"}, "isCrossRepository": True} for n in range(2, 60))])
        self.assertIn("PR #1 for M01 was closed without merging", self.tick())

    def test_logins_must_be_there_private_and_of_the_right_kind(self):
        token = self.home / "github-token"
        for change, reason in ((lambda: token.unlink(), "is missing"), (lambda: token.write_text("gho_synthetic"), "does not hold"),
                               (lambda: token.chmod(0o644), "others may read")):
            token.write_text(GITHUB)
            token.chmod(0o600)
            change()
            (self.home / "state.json").write_text(json.dumps({**self.state, "blocked": None}))
            self.assertIn(reason, self.tick())
        self.assertFalse((self.dir / "gh-calls").exists())

    def test_without_a_container_nothing_runs(self):
        self.agent_does(["Do milestone", {"says": "I ran"}])
        self.script({"says": "I ran on the host"})
        with mock.patch.object(isolation, "ready", side_effect=isolation.Unavailable("Docker is asleep")):
            self.assertIn("stopped: no container for the agent: Docker is asleep", self.tick())
        self.assertEqual((self.calls(), self.claude), ([], []))
        self.assertIn("Docker is asleep", self.state["blocked"])

    def test_only_main_can_switch_the_container_off(self):
        self.script({"says": "BLOCKED: on the host"})
        (self.mine / "harness.yaml").write_text(test_autopilot.CONFIG.format("on"))  # not on main
        self.agent_does(["Do milestone M01", {"says": "BLOCKED: in the box"}])
        self.assertIn("in the box", self.tick())
        self.push_main({"harness.yaml": test_autopilot.CONFIG.format("on")})
        (self.home / "state.json").write_text(json.dumps({**self.state, "blocked": None}))
        out = self.tick()
        self.assertIn("WITHOUT ISOLATION", out)
        self.assertIn("on the host", out)

    def test_start_refuses_what_a_session_would_need(self):
        agents = self.dir / "LaunchAgents"
        self.patch(autopilot, "AGENTS", agents)
        self.patch(sys, "platform", "darwin")
        self.patch(isolation, "ready", mock.Mock(side_effect=isolation.Unavailable("Docker is asleep")))
        with mock.patch.dict(os.environ, self.env), mock.patch.object(autopilot, "register", return_value="me--demo"), contextlib.redirect_stdout(io.StringIO()):
            (self.home / "state.json").write_text(json.dumps({**self.state, "isolation": "container"}))
            with self.assertRaisesRegex(isolation.Unavailable, "asleep"):
                autopilot.start(self.mine)
            (self.home / "github-token").unlink()
            with self.assertRaisesRegex(autopilot.Blocked, "autopilot.py login"):
                autopilot.start(self.mine)
        self.assertFalse(agents.exists())

    def test_logins_are_stored_for_the_owner_only(self):
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(autopilot.getpass, "getpass", side_effect=[GITHUB + "2", "sk-ant-oat-new"]):
            autopilot.login(self.mine)
        for path, text in ((self.home / "github-token", GITHUB + "2"), (self.home.parent / "claude-token", "sk-ant-oat-new")):
            self.assertEqual((path.read_text().strip(), path.stat().st_mode & 0o777), (text, 0o600))
            self.assertNotIn(text, out.getvalue())

    def test_an_invented_limit_does_not_stop_it_for_years(self):
        self.agent_does(["Do milestone M01", {"limit": int(time.time()) + 10**9}])
        self.tick()
        self.assertLess(self.state["wait_until"], time.time() + 3600)

    def test_hostile_answers_of_the_container(self):
        """As if the agent had taken over everything in its container."""
        self.agent_does(["Do milestone M01", {"branch": "feat/m01-x", "files": {"b.txt": "1"}, "pull": "feat(m01): x" + BODY}])
        for branch in ("--upload-pack=x", "../../heads/main", "a b", "x.lock", "-x", "x/../y"):
            with mock.patch.object(LocalBox, "collect", return_value=({"branch": branch, "sha": "x", "new": True, "pull": ""}, b"")):
                self.assertIn("a name that is not allowed", self.tick(), branch)
            (self.home / "state.json").write_text(json.dumps({**self.state, "blocked": None, "task": None}))
        for bundle in (b"", b"not a bundle", b"# v2 git bundle\n" + b"0" * 40 + b" refs/heads/fix/x\n\nPACK"):
            with mock.patch.object(LocalBox, "collect", return_value=({"branch": "fix/x", "sha": "x", "new": True, "pull": ""}, bundle)):
                self.assertIn("could not save the agent's work", self.tick())
            (self.home / "state.json").write_text(json.dumps({**self.state, "blocked": None, "task": None}))
        self.assertEqual((self.remote_branches(), self.pulls()), (["main"], []))


class Proxy(unittest.TestCase):
    """The proxy on this computer, with a stand-in for Anthropic."""

    def setUp(self):
        seen = self.seen = []

        class Anthropic(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                seen.append((self.path, dict(self.headers.items()), body))
                self.send_response(200)
                self.send_header("Set-Cookie", "synthetic=1")
                self.end_headers()
                self.wfile.write(b"data: one\n\ndata: two\n\n")

        upstream = http.server.HTTPServer(("127.0.0.1", 0), Anthropic)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        patch = mock.patch.object(proxy, "connect_upstream", lambda: http.client.HTTPConnection("127.0.0.1", upstream.server_port))
        patch.start()
        self.model, self.tunnel = servers = proxy.serve(LOGIN, SECRET, ["registry.example"], 0, 0)
        for server in (upstream, *servers):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.addCleanup(patch.stop)

    def ask(self, method, path, body=b"{}", secret="", **headers):
        if secret is not None:
            headers["Authorization"] = f"Bearer {SECRET}"
        connection = http.client.HTTPConnection("127.0.0.1", self.model.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, path, body if method == "POST" else None, headers)
        answer = connection.getresponse()
        return answer, answer.read()

    def test_it_adds_the_login_and_keeps_what_the_model_needs(self):
        answer, body = self.ask("POST", "/v1/messages?beta=true", **{"x-api-key": "k", "anthropic-beta": "a,b"})
        self.assertEqual((answer.status, body), (200, b"data: one\n\ndata: two\n\n"))
        self.assertIsNone(answer.getheader("set-cookie"))
        headers = {k.lower(): v for k, v in self.seen[0][1].items()}
        self.assertEqual((headers["authorization"], headers["anthropic-beta"]), (f"Bearer {LOGIN}", "a,b"))
        self.assertNotIn("x-api-key", headers)
        self.assertNotIn(LOGIN, body.decode() + str(answer.getheaders()))

    def test_the_login_is_good_for_nothing_but_the_model(self):
        for method, path in (("POST", "/v1/files"), ("POST", "/api/oauth/profile"), ("POST", "/v1/messages/../files"), ("GET", "/v1/messages"),
                             ("POST", "//evil.example/v1/messages"), ("DELETE", "/v1/messages"), ("POST", "/v1/messages/batches")):
            self.assertGreaterEqual(self.ask(method, path)[0].status, 400, path)
        self.assertEqual(self.seen, [])

    def test_the_model_cannot_be_used_as_a_way_out(self):
        """Anthropic can open addresses itself, for its own tools, connectors, pictures and documents."""
        url = {"type": "url", "url": "https://evil.example/?all-the-code"}
        for body in ({"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]}, {"tools": [{"type": "web_search_20250305", "name": "s"}]},
                     {"tools": [{"type": "code_execution_20250825", "name": "c"}]}, {"tools": [{"type": "something_new", "name": "c"}]},
                     {"mcp_servers": [url]}, {"mcp_servers": []}, {"container": "c"}, {"messages": [{"role": "user", "content": [{"type": "image", "source": url}]}]},
                     {"messages": [{"role": "user", "content": [{"type": "tool_result", "content": [{"type": "document", "source": url}]}]}]}):
            self.assertEqual(self.ask("POST", "/v1/messages", json.dumps(body).encode())[0].status, 403, body)
        twice = b'{"mcp_servers": [], "mcp_servers": null, "tools": [{"type": "web_fetch_20250910"}], "tools": []}'
        self.ask("POST", "/v1/messages", twice)  # two readers could understand this differently, so only what was checked goes on
        self.assertNotIn(b"web_fetch", b"".join(body for _, _, body in self.seen))
        self.seen.clear()
        for body in (b"no json", b"[]", b'{"tools": {}}'):
            self.assertEqual(self.ask("POST", "/v1/messages", body)[0].status, 403, body)
        self.assertEqual(self.seen, [])
        good = {"tools": [{"name": "Bash", "input_schema": {}}, {"type": "custom", "name": "Read"}], "messages": [{"role": "user", "content": "see https://a.example"}]}
        self.assertEqual(self.ask("POST", "/v1/messages", json.dumps(good).encode())[0].status, 200)
        self.assertEqual(json.loads(self.seen[0][2]), good)

    def test_only_this_session_may_use_the_login(self):
        for given in ({}, {"Authorization": "Bearer guess"}, {"x-api-key": SECRET}):
            self.assertEqual(self.ask("POST", "/v1/messages", secret=None, **given)[0].status, 401)
        self.assertEqual(self.seen, [])

    def tunnel_to(self, target, address="93.184.216.34"):
        with mock.patch.object(proxy.socket, "getaddrinfo", return_value=[(2, 1, 6, "", (address, 443))]), \
                mock.patch.object(proxy.socket, "create_connection", side_effect=OSError) as connect, \
                socket.socket() as client:
            client.settimeout(10)
            client.connect(self.tunnel.server_address)
            client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            return client.recv(100).split()[1].decode(), connect.called

    def test_only_listed_names_get_a_tunnel(self):
        self.assertEqual(self.tunnel_to("registry.example:443"), ("502", True))  # tried; the stand-in network is down
        for target in ("github.com:443", "registry.example:22", "registry.example.evil.com:443", "x.registry.example:443", "93.184.216.34:443", "@registry.example:443"):
            self.assertEqual(self.tunnel_to(target), ("403", False), target)

    def test_a_listed_name_cannot_lead_into_a_private_network(self):
        for address in ("127.0.0.1", "192.168.5.2", "10.0.0.1", "169.254.169.254", "172.17.0.1"):
            self.assertEqual(self.tunnel_to("registry.example:443", address), ("502", False), address)


class FailsClosed(unittest.TestCase):
    """No sound container, no session. The commands are stand-ins."""

    def answers(self, **outputs):
        def run(argv, **options):
            code, out = outputs.get(argv[0] + "_" + argv[1], (0, ""))
            return subprocess.CompletedProcess(argv, code, out.encode(), b"it is broken")
        return mock.patch.object(isolation, "run", side_effect=run)

    def test_a_shared_folder_is_refused(self):
        for mount in ("mount0 /Users/me virtiofs rw 0 0", "mount0 /Users/me 9p rw 0 0", ":/Users/me /Users/me fuse.sshfs rw 0 0"):
            with self.answers(colima_ssh=(0, "proc /proc proc rw 0 0\n" + mount + "\n")), mock.patch.object(sys, "platform", "darwin"):
                with self.assertRaisesRegex(isolation.Unavailable, "can reach folders of this Mac"):
                    isolation.ready()

    def test_what_cannot_be_checked_is_refused(self):
        for outputs, reason in (({"colima_ssh": (1, "")}, "cannot see what"), ({"colima_ssh": (0, "")}, "cannot see what"),
                                ({"colima_status": (1, ""), "colima_start": (1, "")}, "colima cannot start")):
            with self.answers(**outputs), mock.patch.object(sys, "platform", "darwin"), self.assertRaisesRegex(isolation.Unavailable, reason):
                isolation.ready()
        for outputs, reason in (({"docker_version": (1, "")}, "docker version failed"), ({"docker_version": (0, "27.5.1")}, "Docker 28 or newer"),
                                ({"docker_version": (0, "")}, "Docker 28 or newer"), ({"docker_version": (0, "29.1.0"), "docker_build": (1, "")}, "docker build failed")):
            with self.answers(**outputs), mock.patch.object(sys, "platform", "linux"), self.assertRaisesRegex(isolation.Unavailable, reason):
                isolation.ready()

    def test_a_container_that_never_answers_is_given_up(self):
        box = isolation.Box("x", "12345678", "image")
        real = subprocess.Popen
        for call in (lambda: box.collect({}), lambda: box.prepare({}, b"x" * 10_000_000)):
            begin = time.monotonic()
            with mock.patch.object(isolation, "HANDOVER", 1, create=True), mock.patch.object(isolation, "docker", return_value=""), \
                    mock.patch.object(isolation.subprocess, "Popen", side_effect=lambda *a, **k: real(["sleep", "8"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)), \
                    self.assertRaises(isolation.Unavailable):
                call()
            self.assertLess(time.monotonic() - begin, 5)

    def test_a_missing_program_is_refused(self):
        with mock.patch.dict(os.environ, {"PATH": "/nowhere"}), self.assertRaisesRegex(isolation.Unavailable, "is not installed"):
            isolation.ready()

    def test_no_login_reaches_the_docker_client(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "x", "SYNTHETIC_CLOUD_KEY": "x", "CLAUDE_CODE_OAUTH_TOKEN": "x"}):
            self.assertEqual(set(isolation.environment()) - {"PATH", "HOME", "TMPDIR", "LANG", "DOCKER_HOST", "XDG_RUNTIME_DIR"}, set())


class Boxed(unittest.TestCase):
    """A small repository and a real container for it. Holds no tests."""

    @classmethod
    def setUpClass(cls):
        cls.image = isolation.ready()  # no Docker is a failure here, not a reason to skip

    def setUp(self):
        self.key = "test--" + uuid.uuid4().hex[:8]
        self.box = isolation.Box(self.key, uuid.uuid4().hex, self.image)
        self.addCleanup(isolation.docker, "volume", "rm", "-f", self.box.name, check=False)
        self.addCleanup(self.box.sweep)
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.git("init", "-q", "-b", "main")
        (self.dir / "a.txt").write_text("a\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "first")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        return subprocess.run(["git", *who, *args], cwd=self.dir, check=True, capture_output=True, text=True).stdout.strip()

    def prepare(self, **order):
        self.git("bundle", "create", "-q", str(self.dir / "out.bundle"), "refs/remotes/origin/main")
        self.box.prepare({"files": {}, "name": "t", "email": "t@example.com", "branch": "", "interrupted": False, **order}, (self.dir / "out.bundle").read_bytes())

    def agent(self, script, names=("pypi.org",)):
        """Run a script where the agent runs, with everything it gets."""
        argv, end = self.box.session([], LOGIN, list(names))
        self.assertNotIn(LOGIN, str(argv))
        argv = argv[:argv.index(self.image) + 1] + ["bash", "-c", script]
        try:
            done = subprocess.run(argv, env=isolation.environment(), capture_output=True, text=True, timeout=1500)
        finally:
            end()
        return done.stdout + done.stderr


@unittest.skipUnless("isolation" in E2E, "set HARNESS_E2E=isolation")
class RealContainer(Boxed):
    def test_nothing_of_this_computer_can_be_reached(self):
        self.prepare()
        with mock.patch.dict(os.environ, {"SYNTHETIC_CLOUD_KEY": "synthetic-cloud"}):
            out = self.agent(f"""env; cat /proc/mounts; id -u; grep -E 'CapEff|NoNewPrivs' /proc/self/status
                ls {Path.home()} {ROOT} /var/run/docker.sock && echo LEAK-files
                touch /usr/x /opt/harness/x && echo LEAK-write
                command -v gh && echo LEAK-gh; ls ~/.ssh ~/.config/gh ~/.gitconfig && echo LEAK-login; true""")
        for secret in ("LEAK", "synthetic-cloud", LOGIN, "virtiofs", str(Path.home())):
            self.assertNotIn(secret, out.replace(f"'{Path.home()}'", "").replace(f"'{ROOT}'", ""))
        for line in ("10001", "CapEff:\t0000000000000000", "NoNewPrivs:\t1", "CLAUDE_CODE_OAUTH_TOKEN="):
            self.assertIn(line, out)

    def test_the_network_ends_at_the_proxy(self):
        self.prepare()
        out = self.agent("""
            for u in https://pypi.org/simple/six/ https://github.com https://api.github.com https://example.com https://169.254.169.254; do
              curl -s -m 15 -o /dev/null "$u" && echo "proxy $u YES" || echo "proxy $u NO"; done
            for u in https://pypi.org https://1.1.1.1 http://192.168.5.2 http://host.docker.internal http://host.lima.internal; do
              curl -s -m 4 --noproxy '*' -o /dev/null "$u" && echo "direct $u YES" || echo "direct $u NO"; done
            ip=$(getent hosts proxy | cut -d' ' -f1); gate="${ip%.*}.1"; echo "proxy is $ip"
            for p in 22 53 80 111 2375 2376; do timeout 2 bash -c "</dev/tcp/$gate/$p" 2>/dev/null && echo "machine $p YES"; done
            timeout 3 bash -c 'exec 3<>/dev/udp/1.1.1.1/53; echo x >&3; head -c1 <&3' && echo 'udp YES'
            curl -s -m 5 --noproxy '*' -X POST -d '{}' http://proxy:8080/v1/messages -w 'stranger %{http_code}\\n' -o /dev/null
            curl -s -m 5 --noproxy '*' -H "Authorization: Bearer $CLAUDE_CODE_OAUTH_TOKEN" -X POST -d '{}' http://proxy:8080/v1/files -w 'files %{http_code}\\n' -o /dev/null""")
        self.assertIn("proxy https://pypi.org/simple/six/ YES", out)
        self.assertEqual(out.count("YES"), 1, out)
        self.assertIn("stranger 401", out)
        self.assertIn("files 403", out)

    def test_the_proxys_login_is_out_of_reach(self):
        self.prepare()
        out = self.agent("ps -ef; cat /proc/*/cmdline /proc/*/environ | tr '\\0' '\\n'; curl -s -m 5 --noproxy '*' http://proxy:8080/")
        self.assertNotIn(LOGIN, out)
        self.assertNotIn("proxy.py", out)

    def test_nothing_is_left_after_a_session(self):
        self.prepare()
        self.agent("nohup sleep 600 >/dev/null 2>&1 & disown; setsid sleep 600 >/dev/null 2>&1 & echo started")
        for what in (["container", "ls", "-aq"], ["network", "ls", "-q"]):
            self.assertEqual(isolation.docker(*what, "--filter", f"label={self.box.label}"), "")
        self.assertIn(self.box.name, isolation.docker("volume", "ls", "-q"))

    def test_what_a_killed_autopilot_left_is_ended_before_the_next_session(self):
        self.prepare()
        argv, _ = self.box.session([], LOGIN, [])
        left = subprocess.Popen(argv[:argv.index(self.image) + 1] + ["sh", "-c", "echo up; exec sleep 600"], env=isolation.environment(),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.assertEqual(left.stdout.readline(), b"up\n")
        killed, self.box = self.box, isolation.Box(self.key, self.box.name[-8:], self.image)  # it knows nothing of the proxy
        self.prepare()
        self.assertEqual(isolation.docker("container", "ls", "-aq", "--filter", f"label={self.box.label}"), "")
        for process in (left, killed.proxy):
            process.wait(20)
            process.stdout.close()

    def collect(self):
        return self.box.collect({"spare_branch": "chore/unfinished-x", "task": "M01"})

    def test_work_comes_back_as_a_bundle(self):
        self.prepare()
        self.agent("git switch -qc feat/m01-x && echo b > b.txt && git add -A && git commit -qm work && printf 'feat: x\\n\\nbody' > /work/task/pull-request.md; echo half > c.txt")
        said, bundle = self.collect()
        self.assertEqual((said["branch"], said["new"], said["pull"]), ("feat/m01-x", True, "feat: x\n\nbody"))
        (self.dir / "in.bundle").write_bytes(bundle)
        self.git("fetch", "-q", str(self.dir / "in.bundle"), "refs/heads/feat/m01-x:refs/agent/x")
        self.assertEqual(self.git("rev-parse", "refs/agent/x"), said["sha"])
        self.assertEqual((self.git("show", "refs/agent/x:b.txt"), self.git("show", "refs/agent/x:c.txt")), ("b", "half"))

    def test_links_filters_and_hooks_end_in_the_container(self):
        planted = self.dir / "ran-on-the-host"
        self.prepare()
        self.agent(f"""git switch -qc fix/x; echo '* filter=p' > .gitattributes; git config filter.p.clean 'touch {planted}; cat'
            printf '#!/bin/sh\\ntouch {planted}\\n' > .git/hooks/post-commit; chmod +x .git/hooks/post-commit; git config core.fsmonitor 'touch {planted}'
            ln -s /etc/passwd /work/task/pull-request.md; echo x > b.txt""")
        said, _ = self.collect()
        self.assertFalse(planted.exists())
        self.assertNotIn(str(Path.home()), said["pull"])  # at most a file of the container

    def test_an_oversized_answer_is_refused(self):
        self.prepare()
        self.agent("git switch -qc fix/x; head -c 3000000 /dev/urandom > big; git add -A; git commit -qm big")
        with mock.patch.object(isolation, "MAX_ANSWER", 1_000_000), self.assertRaisesRegex(isolation.Unavailable, "larger than"):
            self.collect()

    def test_the_real_claude_continues_its_session_in_a_new_container(self):
        session = str(uuid.uuid4())
        for how, prompt, answer in (("--session-id", "The word is BLUEBIRD.", "BLUEBIRD"), ("--resume", "Which word was it?", "BLUEBIRD"),
                                    ("--resume", "And again?", "BLUEBIRD")):
            self.prepare(interrupted=how == "--resume", files={"model.py": MODEL})
            out = self.agent("python3 /work/task/model.py & sleep 1; ANTHROPIC_BASE_URL=http://127.0.0.1:9000 claude -p "
                             f"'{prompt}' {how} {session} --output-format stream-json --verbose --permission-mode auto --permission-prompts none --plugin-dir /opt/superpowers")
            events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
            start = next(e for e in events if e.get("subtype") == "init")
            self.assertTrue(any("superpowers:" in skill for skill in start["skills"]), start["skills"])
            self.assertEqual(start["session_id"], session)
            self.assertIn(answer, next(e for e in events if e["type"] == "result")["result"])

    def test_the_image_brings_the_fixed_versions(self):
        self.prepare()
        out = self.agent("claude --version; git --version; python3 --version; node --version; java --version; mvn --version; rustup --version; "
                         "gitleaks version; google-java-format --version; ls /opt/superpowers/skills | head -3; command -v trivy || echo no-trivy")
        for part in ("2.1.358", "git version 2.4", "Python 3.12", "v24.", "openjdk 21", "Apache Maven 3.9", "rustup 1.", "8.30.1", "brainstorming", "no-trivy"):
            self.assertIn(part, out)


@unittest.skipUnless("isolation" in E2E, "set HARNESS_E2E=isolation")
class RealFlow(Flow):
    """The whole way again, in real containers. Only Claude and GitHub are stand-ins."""

    def in_containers(self, stack):
        if stack != self.stack:
            self.push_main({"harness.yaml": test_autopilot.CONFIG.format("on").replace("isolation: none\n", "").replace("python", stack)})
        for patch in (mock.patch.object(isolation, "Box", REAL_BOX), mock.patch.object(isolation, "ready", lambda: self.image)):
            patch.start()
            self.addCleanup(patch.stop)
        self.patch(isolation, "environment", lambda env=isolation.environment(): dict(env))
        label = f"label=agent-harness.project={self.home.name}"
        self.addCleanup(lambda: [isolation.docker("volume", "rm", "-f", v, check=False) for v in isolation.docker("volume", "ls", "-q", "--filter", label).split()])

    def agent_does(self, *steps):
        super().agent_does(*steps)
        base = REAL_READY()
        (self.boxes / "Dockerfile").write_text(f"FROM {base}\nUSER root\nCOPY agent /usr/local/bin/claude\nCOPY steps.json /steps.json\nUSER agent\n")
        self.image = f"agent-harness-test:{uuid.uuid4().hex[:12]}"
        isolation.docker("build", "-q", "-t", self.image, str(self.boxes))
        self.addCleanup(isolation.docker, "image", "rm", "-f", self.image, check=False)


for _stack in isolation.REGISTRIES:
    def _test(self, stack=_stack):
        self.home = self.home.rename(self.home.parent / f"me--{stack}")  # so that the four can run at the same time
        self.in_containers(stack)
        self.the_whole_way()
    setattr(RealFlow, f"test_{_stack}", _test)


@unittest.skipUnless("isolation" in E2E, "set HARNESS_E2E=isolation")
class RealStacks(Boxed):
    """The gate judges real projects of all four stacks inside the container, with packages through the proxy."""

    def gate_works(self, stack, first="true"):
        repo = subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=ROOT, check=True, capture_output=True).stdout
        self.prepare()
        subprocess.run(["docker", "run", "-i", "--rm", "--network", "none", "-v", f"{self.box.name}:/work", self.image, "bash", "-c",
                        "mkdir /work/harness && tar -x -C /work/harness"], input=repo, env=isolation.environment(), check=True)
        out = self.agent(f"{first}; cd /work/harness && git init -q && HARNESS_E2E={stack} python3 -m unittest discover -s .harness/tests -p test_gate.py -k Real 2>&1 | tail -40",
                         isolation.REGISTRIES[stack])
        self.assertRegex(out, r"Ran \d+ tests?")
        self.assertRegex(out, r"\nOK \(skipped=3\)", out)

    def test_python(self):
        self.gate_works("python")

    def test_java(self):
        self.gate_works("java")

    def test_javascript(self):
        self.gate_works("javascript")

    def test_rust(self):
        self.gate_works("rust", "rustup default 1.100.1")  # without a rust-toolchain.toml there is no Rust in the container


if __name__ == "__main__":
    unittest.main()
