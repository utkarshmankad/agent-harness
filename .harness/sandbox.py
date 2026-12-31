#!/usr/bin/env python3
"""Runs one command of the project on a CI machine so that it cannot reach the gate that judges it.

GitHub's machines let every process become administrator. Without this, a test could replace a scanner, change the
gate's own files or stop its process. In here the command keeps its user, but:
- it cannot become administrator, belongs to no group such as docker, and sees no process but its own
- it may write to the module, to one folder for its reports, and to a copy of the home and temporary folders.
  The copy is kept for the next command in here. The gate never sees it.
- everything else is read-only, also .git, the gate and its tools

What it reports about itself is still its own word: docs/harness/threat-model.md, decision 5.

The gate calls wrap(). The rest runs as administrator, from the gate's own copy of this file. It stops at the first problem."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

LAYERS = Path("/var/lib/harness-sandbox")  # outside the folders it copies; only the administrator may look inside
NOBODY = "65534"  # the group: on GitHub's machines the user's own group may be docker, which is as good as administrator
SOCKETS = ("docker.sock", "containerd/containerd.sock", "podman/podman.sock", "crio/crio.sock", "dbus/system_bus_socket", "systemd/private")


def wanted() -> bool:
    """gate.yml switches it on. There is no way back to running without it when it does not work."""
    return os.environ.get("HARNESS_SANDBOX") == "on"


def wrap(argv: list, cwd: Path, env: dict, root: Path, folder: Path, out: Path | None, harness: Path) -> tuple:
    """(argv, what to send as input) that runs the command in here."""
    order = {"argv": [str(a) for a in argv], "cwd": str(Path(cwd).resolve()), "env": env, "uid": os.getuid(), "root": str(root.resolve()),
             "folder": str(folder.resolve()), "out": str(out.resolve()) if out else "",
             "fixed": [str(p.resolve()) for p in (harness, Path(os.environ["RUNNER_TEMP"]) / "harness-tools") if p.is_dir()],
             "copied": sorted({str(Path(p).resolve()) for p in (os.environ["HOME"], "/tmp", "/var/tmp")})}
    if order["uid"] == 0:
        raise OSError(0, "the gate runs as administrator, so nothing could be kept from the project")
    return ["sudo", "-n", "unshare", "--mount", "--pid", "--ipc", "--fork", "--kill-child", "--mount-proc", "--propagation", "private",
            sys.executable, "-I", str(Path(__file__).resolve())], json.dumps(order)


def mount(*args: str) -> None:
    subprocess.run(["mount", *args], check=True, stdin=subprocess.DEVNULL)


def mounts() -> list:
    """[(place, options)], the way the kernel lists them."""
    rows = [line.split() for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()]
    return [(row[4].encode().decode("unicode_escape"), row[5].split(",")) for row in rows]


def inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def close(order: dict) -> None:
    """Build the view of the file system."""
    root, folder = order["root"], order["folder"]
    if not inside(folder, root) or (order["out"] and not inside(order["out"], root + "/.harness/results")):
        raise SystemExit("the module or its reports are outside the project")
    LAYERS.mkdir(mode=0o700, exist_ok=True)
    for place, options in mounts():
        if "rw" in options and not any(inside(place, p) for p in ("/proc", "/dev")):
            mount("-o", "remount,bind,ro", place)
    # A second way to the real folders, open only until the view is complete.
    mount("-t", "tmpfs", "-o", "mode=700", "tmpfs", "/mnt")
    stash = Path("/mnt")
    places = {p: stash / str(n) for n, p in enumerate(dict.fromkeys([root, str(LAYERS), *order["fixed"]]))}
    for place, held in places.items():
        held.mkdir()
        mount("--bind", place, str(held))
        mount("-o", "remount,bind,rw", str(held))
    for number, place in enumerate(order["copied"]):
        if not Path(place).is_dir() or any(place != other and inside(place, other) for other in order["copied"]):
            continue
        upper, work = (places[str(LAYERS)] / f"{kind}{number}" for kind in ("upper", "work"))
        state = os.stat(place)
        for path in (upper, work):
            if not path.is_dir():
                path.mkdir()
                os.chown(path, state.st_uid, state.st_gid)
                os.chmod(path, state.st_mode & 0o7777)
        mount("-t", "overlay", "-o", f"lowerdir={place},upperdir={upper},workdir={work}", "overlay", place)

    def show(place: str, source: Path, how: str) -> None:
        if not os.path.isdir(place):
            os.makedirs(place)
        mount("--bind", str(source), place)
        mount("-o", f"remount,bind,{how}", place)
    for place in order["fixed"]:
        show(place, places[place], "ro")
    within = lambda path: places[root] / os.path.relpath(path, root)  # noqa: E731
    show(root, places[root], "ro")
    show(folder, within(folder), "rw")
    for name in (".git", ".harness", ".github"):
        path = f"{root}/{name}"
        if folder == root and os.path.lexists(path):
            if os.path.islink(path):
                raise SystemExit(f"{name} is a link")
            mount("--bind", str(within(path)), path)
            mount("-o", "remount,bind,ro", path)
    if order["out"]:
        show(order["out"], within(order["out"]), "rw")
    for name in SOCKETS:  # whoever may talk to one of these can start a program outside
        path = os.path.realpath(f"/run/{name}")
        if os.path.exists(path):
            mount("--bind", "/dev/null", path)
    if os.path.isdir("/run/user"):
        mount("-t", "tmpfs", "-o", "ro,mode=755", "tmpfs", "/run/user")
    mount("-t", "tmpfs", "-o", "mode=1777,nosuid,nodev", "tmpfs", "/dev/shm")
    subprocess.run(["umount", "-R", "-l", "/mnt"], check=True)


def main() -> int:
    """Stays as process 1, so that the command is an ordinary process, and what it leaves behind is cleaned up. It all ends with this one."""
    order = json.load(sys.stdin)
    close(order)
    child = os.fork()
    if child:
        while True:
            ended, status = os.wait()
            if ended == child:
                return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)
    os.chdir(order["cwd"])
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.execv("/usr/bin/setpriv", ["setpriv", f"--reuid={order['uid']}", f"--regid={NOBODY}", "--clear-groups", "--no-new-privs", "--inh-caps=-all",
                                  "--bounding-set=-all", "/usr/bin/env", "-i", *(f"{k}={v}" for k, v in order["env"].items()), *order["argv"]])


if __name__ == "__main__":
    sys.exit(main())
