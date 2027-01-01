"""The container the agent works in. Everything here fails closed: without a sound container there is no session.

The agent's container has no route to anywhere but the proxy, no file of this computer, no login and no rights.
Files go in and out as streams that this side checks, so nothing is shared and no planted link can be followed.
On macOS the containers run in a virtual machine of their own (Colima), which shares no folder with the Mac.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parents[1] / "install-tools.sh"
PROFILE = "agent-harness"
SHARED = {"virtiofs", "9p", "fuse.sshfs", "nfs", "nfs4", "cifs"}  # how a virtual machine sees the Mac's folders
MAX_ANSWER = 300 * 1024 * 1024
HANDOVER = 900  # seconds for handing files in or out
REGISTRIES = {
    "python": ("pypi.org", "files.pythonhosted.org"),
    "javascript": ("registry.npmjs.org",),
    "java": ("repo.maven.apache.org",),
    "rust": ("index.crates.io", "static.crates.io", "static.rust-lang.org"),
}


class Unavailable(Exception):
    """There is no sound container, so nothing may start."""


def environment() -> dict:
    """What the Docker client may see. No login of the owner is passed on, not even to the client."""
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "LANG", "DOCKER_HOST", "XDG_RUNTIME_DIR")}
    if sys.platform == "darwin":
        keep["DOCKER_HOST"] = f"unix://{Path.home()}/.colima/{PROFILE}/docker.sock"
    return keep


def run(argv: list, timeout: int = 120, **options) -> subprocess.CompletedProcess:
    options.setdefault("stdin", subprocess.DEVNULL) if "input" not in options else None
    try:
        return subprocess.run([str(a) for a in argv], env=environment(), capture_output=True, timeout=timeout, **options)
    except FileNotFoundError as exc:
        raise Unavailable(f"{argv[0]} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise Unavailable(f"'{' '.join(map(str, argv[:3]))}' gave no answer for {timeout} seconds") from exc


def docker(*args, check: bool = True, **options) -> str:
    done = run(["docker", *args], **options)
    if check and done.returncode:
        raise Unavailable(f"docker {args[0]} failed: {done.stderr.decode(errors='replace').strip()[-400:]}")
    return done.stdout.decode(errors="replace").strip()


def machine() -> None:
    """On macOS: the harness' own virtual machine, running, and without any folder of the Mac."""
    if sys.platform != "darwin":
        return
    if run(["colima", "status", "-p", PROFILE]).returncode:
        # '--mount none' every time: without it Colima shares the whole home folder, writable.
        done = run(["colima", "start", PROFILE, "--mount", "none", "--activate=false", "--ssh-config=false", "--template=false",
                    "--port-forwarder", "none", "--cpus", "4", "--memory", "6", "--disk", "40"], timeout=900)
        if done.returncode:
            raise Unavailable(f"colima cannot start: {done.stderr.decode(errors='replace').strip()[-400:]}")
    mounts = run(["colima", "ssh", "-p", PROFILE, "--", "cat", "/proc/mounts"])
    lines = [line.split() for line in mounts.stdout.decode(errors="replace").splitlines()]
    if mounts.returncode or not lines:
        raise Unavailable("cannot see what the virtual machine shares with this Mac")
    shared = [line[1] for line in lines if len(line) > 2 and line[2] in SHARED]
    if shared:
        raise Unavailable(f"the virtual machine '{PROFILE}' can reach folders of this Mac ({shared[0]}). "
                          f"Stop it with 'colima stop {PROFILE}'; the autopilot starts it again without them")


def image() -> str:
    """The name of the image, built when this version of it does not exist yet."""
    files = [*sorted((HERE / "container").glob("*.*")), HERE / "container/Dockerfile", TOOLS]
    files = [f for f in files if f.is_file()]
    content = hashlib.sha256(b"".join(f.name.encode() + b"\0" + f.read_bytes() for f in files)).hexdigest()[:16]
    name = f"agent-harness:{content}"
    if docker("image", "ls", "-q", name):
        return name
    with tempfile.TemporaryDirectory() as folder:
        for file in files:
            shutil.copy(file, folder)
        docker("build", "-q", "-t", name, folder, timeout=1800)
    for old in docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}", "agent-harness").split():
        if old != name:
            docker("image", "rm", old, check=False)  # Docker keeps it when a container still uses it
    return name


def ready() -> str:
    """Everything a session needs, or Unavailable. Returns the image."""
    machine()
    version = docker("version", "--format", "{{.Server.Version}}")
    if not re.match(r"\d+\.", version) or int(version.split(".")[0]) < 28:
        raise Unavailable(f"Docker 28 or newer is needed to cut a network off completely, not {version!r}")
    return image()


class Box:
    """The containers, network and storage of one task. The storage stays, so that a session can be continued."""

    def __init__(self, key: str, task: str, image: str):
        self.label = f"agent-harness.project={key}"
        self.name = "harness-" + re.sub(r"[^a-zA-Z0-9_.-]", "-", key) + "-" + task[:8]
        self.image, self.proxy = image, None

    def limits(self) -> list:
        return ["--label", self.label, "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
                "--tmpfs", "/tmp:exec,size=2g", "--pids-limit", "2048", "--memory", "5g", "--memory-swap", "5g", "--init", "--rm"]

    def exchange(self, command: str, order: dict, data: bytes = b"") -> bytes:
        """Hand something in, and read the answer. Bounded in size and time, because the agent may have changed everything there."""
        process = self.inside(command)
        late = threading.Event()

        def give_up():
            late.set()
            process.kill()
            docker("container", "rm", "-f", f"{self.name}-files", check=False)
        timer = threading.Timer(HANDOVER, give_up)
        timer.start()
        try:
            with process.stdout as output:
                try:
                    process.stdin.write(json.dumps(order).encode() + b"\n" + data)
                    process.stdin.close()
                except OSError:
                    pass  # it ended early; the exit code says so
                answer = output.read(MAX_ANSWER + 1)
            if len(answer) > MAX_ANSWER:
                give_up()
                raise Unavailable(f"the agent's work is larger than {MAX_ANSWER // 1024 // 1024} MB")
            code = process.wait()
        finally:
            timer.cancel()
        if late.is_set() or code:
            raise Unavailable(f"the container could not {command} the files" + (f" in {HANDOVER} seconds" if late.is_set() else ""))
        return answer

    def inside(self, command: str) -> subprocess.Popen:
        argv = ["docker", "run", "-i", *self.limits(), "--name", f"{self.name}-files", "--network", "none", "-v", f"{self.name}:/work", "-e", "HOME=/work/home",
                self.image, "python3", "-I", "/opt/harness/inside.py", command]
        return subprocess.Popen(argv, env=environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def prepare(self, order: dict, bundle: bytes) -> bool:
        """True when the task has no storage yet, so there is no session to continue either."""
        self.sweep()
        new = self.name not in docker("volume", "ls", "-q", "--filter", f"label={self.label}").split()
        docker("volume", "create", "--label", self.label, self.name)
        self.exchange("prepare", order, bundle)
        return new

    def session(self, command: list, login: str, names: list) -> tuple:
        """(what runs the command in the container, function that ends it with everything it started)"""
        docker("network", "create", "--internal", "--label", self.label, "-o",
               "com.docker.network.bridge.gateway_mode_ipv4=isolated", self.name)
        docker("network", "create", "--label", self.label, f"{self.name}-out")  # the proxy shares its way out with nobody
        secret = secrets.token_urlsafe(32)
        # The login goes through stdin: arguments and variables of a container can be read from outside it.
        self.proxy = subprocess.Popen(["docker", "run", "-i", *self.limits(), "--name", f"{self.name}-proxy", "--network", f"{self.name}-out", self.image, "python3", "-I",
                                       "/opt/harness/proxy.py", *names], env=environment(), stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.proxy.stdin.write(f"{login}\n{secret}\n".encode())
        self.proxy.stdin.flush()
        timer = threading.Timer(120, self.proxy.kill)
        timer.start()
        ready = self.proxy.stdout.readline(100)
        timer.cancel()
        if ready != b"ready\n":
            raise Unavailable("the proxy did not start")
        docker("network", "connect", "--alias", "proxy", self.name, f"{self.name}-proxy")
        settings = {
            "HOME": "/work/home", "CLAUDE_CONFIG_DIR": "/work/session", "ANTHROPIC_BASE_URL": "http://proxy:8080",
            "CLAUDE_CODE_OAUTH_TOKEN": secret, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "HTTPS_PROXY": "http://proxy:3128", "https_proxy": "http://proxy:3128", "NO_PROXY": "proxy,localhost,127.0.0.1",
            "no_proxy": "proxy,localhost,127.0.0.1", "RUSTUP_HOME": "/work/home/.rustup", "CARGO_HOME": "/work/home/.cargo",
        }
        variables = [part for item in settings.items() for part in ("-e", "=".join(item))]
        argv = ["docker", "run", *self.limits(), "--name", f"{self.name}-agent", "--network", self.name, "-v", f"{self.name}:/work",
                "-w", "/work/repo", *variables, self.image, *command]
        return argv, self.sweep

    def collect(self, order: dict) -> tuple:
        """(what the container says about itself, a bundle of commits). Nothing in it may be believed unchecked."""
        answer = self.exchange("collect", order)
        head, _, bundle = answer.partition(b"\n")
        try:
            said = json.loads(head)
            return {"branch": str(said["branch"]), "sha": str(said["sha"]), "new": said["new"] is True, "pull": str(said["pull"])}, bundle
        except (ValueError, KeyError, TypeError) as exc:
            raise Unavailable("the container's answer cannot be read") from exc

    def verdict(self) -> tuple:
        """(verdict, test) as the reviewer wrote them. Empty when it did not."""
        try:
            said = json.loads(self.exchange("verdict", {}))
            return str(said["verdict.json"]), str(said["acceptance.sh"])
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise Unavailable("the container's answer cannot be read") from exc

    def drop(self) -> None:
        """End everything and remove the storage of this one task."""
        self.sweep()
        docker("volume", "rm", self.name, check=False)

    def sweep(self) -> None:
        """End everything that runs for this project, also what an earlier, killed autopilot left. Keeps the storage."""
        if self.proxy:
            self.proxy.kill()
            self.proxy.wait()
            self.proxy.stdin.close()
            self.proxy.stdout.close()
            self.proxy = None
        for what, listing in (("container", ["container", "ls", "-aq"]), ("network", ["network", "ls", "-q"])):
            found = docker(*listing, "--filter", f"label={self.label}").split()
            if found:
                docker(what, "rm", *(["-f"] if what == "container" else []), *found, check=False)
        left = docker("container", "ls", "-q", "--filter", f"label={self.label}")
        if left:
            raise Unavailable("a container of an earlier session cannot be stopped")

    def forget_others(self) -> None:
        """Remove the storage of finished tasks. Their commits are in the control clone."""
        for name in docker("volume", "ls", "-q", "--filter", f"label={self.label}").split():
            if name != self.name:
                docker("volume", "rm", name, check=False)
