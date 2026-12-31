#!/usr/bin/env python3
"""Builds and tests a release. Standard library only, Python 3.9+. docs/releasing.md explains how to cut one.

  release.py try TAG            on your machine: build and test what would ship for this system; changes nothing on GitHub
  release.py check TAG          may this commit be released? (CI; writes the jobs to GITHUB_OUTPUT)
  release.py build TAG FOLDER OUT       build one module for this system
  release.py smoke TAG FOLDER FILES TESTED   install the built files in an empty folder, run the module's smoke-test.sh
                                        and write the checksums of what was tested
  release.py assemble TAG FOUND OUT     collect everything that was tested, with checksums and notes
  release.py verify TAG FILES   for downloaded files: are they complete, unchanged, and made by release.yml from this tag?

Design rule: anything it does not understand stops the release. It never publishes anything.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate  # noqa: E402
from common import HARNESS, Run, git, repo_files  # noqa: E402

TAG = re.compile(r"v((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))", re.ASCII)
SMOKE = "smoke-test.sh"


class Refuse(Exception):
    pass


def must(errors: list) -> None:
    if errors:
        raise Refuse("\n".join(map(str, errors)))


def version_in(tag: str) -> str:
    match = TAG.fullmatch(tag)
    if not match:
        raise Refuse(f"{tag!r} is not a release tag; use v and three numbers, such as v1.2.3")
    return match.group(1)


def this_system() -> str:
    """Releases are built on Linux x86_64. 'try' also works on a Mac."""
    found = {("Linux", "x86_64"): "linux-x86_64", ("Darwin", "arm64"): "macos-arm64"}.get((platform.system(), platform.machine()))
    if not found:
        raise Refuse(f"this works on Linux x86_64 and on a Mac with Apple silicon, not on {platform.system()} {platform.machine()}")
    return found


def release_notes(root: Path, version: str) -> str:
    path = root / "CHANGELOG.md"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    parts = re.findall(rf"^## \[?v?{re.escape(version)}\]?(?:[ \t]+[^\n]*)?\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if len(parts) != 1 or not parts[0].strip():
        raise Refuse(f"CHANGELOG.md needs exactly one section '## {version}' that says what changed")
    return parts[0].strip() + "\n"


def modules(root: Path) -> dict:
    """{folder: profile} of what ships. The template lists no modules: it ships its own source."""
    cfg = gate.load_config(root)
    if not cfg["modules"]:
        return {".": "source"}
    ready = gate.modules_with_code(cfg, repo_files(root))
    if not ready:
        raise Refuse("no module has code yet, so there is nothing to release")
    return {name: cfg["modules"][name] for name in ready}


def stem(root: Path, folder: str) -> str:
    """The first part of a file name: the project, and the module when there are several."""
    project, several = gate.load_config(root)["project"], len(modules(root)) > 1
    name = project if not several or folder == "." else f"{project}-{folder}"
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name)


def plan(root: Path) -> list:
    """One job for each module. It is built once, and the same file is then tested on another machine."""
    jobs = []
    for number, (folder, profile) in enumerate(modules(root).items()):
        if profile not in BUILD:
            raise Refuse(f"release.py cannot build the profile {profile!r} yet")
        if not (root / folder / SMOKE).is_file():
            raise Refuse(f"{(Path(folder) / SMOKE).as_posix()} is missing: a small script that starts the product and checks one real result")
        artifact = f"release-{number}-{profile}"
        jobs.append({"folder": folder, "profile": profile, "name": f"{profile} ({folder})", "artifact": artifact, "tested": f"tested-{artifact}"})
    return jobs


# --------------------------------------------------------------------------- may it be released?

def judge_runs(runs: list, commit: str) -> list:
    """The newest gate run on main for this commit must have passed."""
    mine = [r for r in runs if r["head_sha"] == commit and r["head_branch"] == "main" and r["event"] in ("push", "schedule")]
    if not mine:
        return ["the gate never ran on main for this commit"]
    newest = max(mine, key=lambda r: r["run_number"])
    if newest["status"] != "completed":
        return ["the gate is still running on main for this commit; try again when it is done"]
    return [] if newest["conclusion"] == "success" else [f"the gate on main ended with {newest['conclusion']!r} for this commit"]


def check_commit(root: Path, tag: str, tagged: bool) -> str:
    head = git(root, "rev-parse", "HEAD").strip()
    found = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"], cwd=root, capture_output=True, text=True).stdout.strip()
    if tagged and not found:
        raise Refuse(f"the tag {tag} does not exist")
    if found and found != head:
        raise Refuse(f"the tag {tag} exists already and names another commit")
    if subprocess.run(["git", "merge-base", "--is-ancestor", head, "refs/remotes/origin/main"], cwd=root, capture_output=True).returncode:
        raise Refuse("this commit is not on main")
    return head


def cmd_check(root: Path, tag: str) -> None:
    version, tagged = version_in(tag), os.environ.get("GITHUB_EVENT_NAME") == "push"
    commit = check_commit(root, tag, tagged)
    asked = subprocess.run(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/gate.yml/runs?head_sha={commit}&per_page=100"],
                           capture_output=True, text=True)
    if asked.returncode:
        raise Refuse(f"cannot ask GitHub for the gate runs: {asked.stderr.strip()}")
    must(judge_runs(json.loads(asked.stdout)["workflow_runs"], commit))
    release_notes(root, version)
    jobs = plan(root)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"commit={commit}\njobs={json.dumps(jobs)}\n")
    print(f"{tag} may be released from {commit[:7]}: {len(jobs)} module(s)")


# --------------------------------------------------------------------------- build

def same_version(what: str, found: str, version: str) -> None:
    if found != version:
        raise Refuse(f"{what} says version {found!r}, but the tag says {version!r}")


def pack(target: Path, top: str, files: list) -> None:
    """A .tar.gz with one folder in it. The same input always gives the same bytes."""
    with open(target, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in files:
            info = tarfile.TarInfo(f"{top}/{path.name}")
            info.size, info.mode = path.stat().st_size, 0o755 if os.access(path, os.X_OK) else 0o644
            with open(path, "rb") as content:
                tar.addfile(info, content)


def build_source(run: Run, folder: Path, version: str, name: str, out: Path) -> None:
    same_version(".harness/VERSION", (HARNESS / "VERSION").read_text(encoding="utf-8").strip(), version)
    top = f"agent-harness-{version}"  # harness.yaml holds only a placeholder name here
    must(run.command("release source", ["git", "archive", "--format=tar.gz", f"--prefix={top}/", "-o", str(out / f"{top}.tar.gz"), "HEAD"], folder))


def read_cargo(folder: Path) -> dict:
    """What a Rust module ships, as Cargo itself describes the workspace. Anything that would be left out unnoticed is refused."""
    done = subprocess.run(["cargo", "metadata", "--no-deps", "--locked", "--format-version", "1"], cwd=folder, capture_output=True, text=True)
    if done.returncode:
        raise Refuse(f"cannot read the Rust project:\n{done.stderr.strip()}")
    data = json.loads(done.stdout)
    kinds = {p["id"]: {k for t in p["targets"] for k in t["kind"]} for p in data["packages"]}
    private = [p for p in data["packages"] if p["publish"] == []]
    public = [p for p in data["packages"] if p["publish"] != []]
    if any(kinds[p["id"]] & {"cdylib", "staticlib"} for p in public or private):
        raise Refuse("release.py cannot ship a cdylib or staticlib yet; if it is not a product of its own, set publish = false in its Cargo.toml")
    programs = [p for p in public if "bin" in kinds[p["id"]]] or ([] if public else [p for p in private if "bin" in kinds[p["id"]]])
    libraries = [] if programs else public
    if not programs and not libraries:
        raise Refuse("this Rust module has no program, and publish = false on every library, so there is nothing to release")
    ships = [p["id"] for p in programs or libraries]
    return {"programs": programs, "libraries": libraries, "target": Path(data["target_directory"]),
            "left out": [p["name"] for p in data["packages"] if p["id"] not in ships]}


def build_rust(run: Run, folder: Path, version: str, name: str, out: Path) -> None:
    cargo = read_cargo(folder)
    programs, ships = cargo["programs"], cargo["programs"] or cargo["libraries"]
    if cargo["left out"]:
        print(f"note    not shipped on their own: {', '.join(cargo['left out'])}")
    for package in ships:
        same_version(f"Cargo.toml of {package['name']}", package["version"], version)
    chosen = [word for p in ships for word in ("-p", p["name"])]
    if not programs:  # a library ships as the file crates.io takes
        must(run.command("release package", ["cargo", "package", "--locked", *chosen], folder))
        for package in ships:
            shutil.copy(cargo["target"] / "package" / f"{package['name']}-{version}.crate", out)
        return
    must(run.command("release build", ["cargo", "build", "--release", "--locked", "--bins", *chosen, "--message-format", "json-render-diagnostics"], folder))
    ours, made = {p["id"] for p in programs}, []
    for row in run.output.splitlines():
        part = json.loads(row) if row.startswith('{"reason":"compiler-artifact"') else {}
        if part.get("executable") and part["package_id"] in ours and "bin" in part["target"]["kind"]:
            made.append(Path(part["executable"]))
    wanted = {t["name"] for p in programs for t in p["targets"] if "bin" in t["kind"]}
    if {p.name for p in made} != wanted:
        raise Refuse(f"Cargo built {sorted(p.name for p in made)}, not {sorted(wanted)}; programs with required-features cannot be released yet")
    top = f"{name}-{version}-{this_system()}"
    pack(out / f"{top}.tar.gz", top, sorted(made) + texts(run.root))


def texts(root: Path) -> list:
    return [root / p for p in repo_files(root) if re.fullmatch(r"(LICEN[SC]E|NOTICE)([.-][\w.-]+)?|README\.md", p)]


def locked_python(run: Run, folder: Path) -> tuple:
    lock = run.fresh_dir("release lock") / "requirements.txt"
    python, _, errors = gate.PROFILES["python"].prepare(run, "release", folder, lock)
    must(errors)
    return python, lock


def build_python(run: Run, folder: Path, version: str, name: str, out: Path) -> None:
    python, _ = locked_python(run, folder)
    must(run.command("release wheel", [str(python), "-m", "pip", "wheel", "-q", "--no-deps", "--no-index", "--no-build-isolation", "-w", str(out), "."], folder))
    wheels = [p.name for p in out.iterdir()]
    parts = wheels[0][:-len(".whl")].split("-") if len(wheels) == 1 and wheels[0].endswith(".whl") else []
    if len(parts) != 5:
        raise Refuse(f"expected one wheel, got {wheels}")
    same_version("the wheel", parts[1], version)
    if parts[3:] != ["none", "any"]:
        raise Refuse(f"{wheels[0]} holds compiled code for one system; only pure Python can be released")


def build_java(run: Run, folder: Path, version: str, name: str, out: Path) -> None:
    maven = str(folder / "mvnw") if (folder / "mvnw").exists() else "mvn"
    pom = run.fresh_dir("release pom") / "pom.xml"
    must(run.command("release version", [maven, "-B", "-ntp", f"{gate.PROFILES['java'].HELP}:effective-pom", f"-Doutput={pom}"], folder))
    tree = ET.parse(pom).getroot()
    projects, wanted = [p for p in tree.iter() if p.tag.endswith("}project") or p.tag == "project"], []
    for project in projects:
        name, packaging = text_of(project, "artifactId"), text_of(project, "packaging") or "jar"
        same_version(f"pom.xml of {name}", text_of(project, "version"), version)
        if packaging == "jar":
            wanted.append(Path(text_of(project, "build", "directory")) / f"{text_of(project, 'build', 'finalName')}.jar")
        elif packaging != "pom":
            raise Refuse(f"pom.xml of {name}: release.py cannot ship the packaging {packaging!r} yet")
    must(run.command("release jar", [maven, "-B", "-ntp", "clean", "package", "-DskipTests"], folder))  # the gate job runs the tests
    missing = [str(p) for p in wanted if not p.is_file()]
    if missing or not wanted:
        raise Refuse(f"Maven did not build {missing or 'any .jar'}")
    jars = {p.resolve() for p in folder.glob("**/target/*.jar") if not re.search(r"^original-|-(sources|javadoc|tests|test-sources)\.jar$", p.name)}
    jars = sorted(jars | {p.resolve() for p in wanted})
    if len({p.name for p in jars}) != len(jars):
        raise Refuse(f"two .jar files have the same name: {[p.name for p in jars]}")
    for jar in jars:
        shutil.copy(jar, out)


def text_of(node: ET.Element, *path: str) -> str:
    """The text of a direct child, or of a child of that child, whatever its XML namespace."""
    for tag in path:
        node = next((c for c in node if c.tag.rsplit("}", 1)[-1] == tag), None)
        if node is None:
            return ""
    return (node.text or "").strip()


def build_javascript(run: Run, folder: Path, version: str, name: str, out: Path) -> None:
    package = json.loads((folder / "package.json").read_text(encoding="utf-8"))
    if "workspaces" in package:
        raise Refuse("release.py cannot ship npm workspaces yet; list each package as a module of its own in harness.yaml")
    same_version("package.json", package.get("version", ""), version)
    must(run.command("release install", ["npm", "ci", "--no-audit", "--no-fund"], folder))
    must(run.command("release build", ["npm", "run", "build", "--if-present"], folder))
    must(run.command("release pack", ["npm", "pack", "--pack-destination", str(out)], folder))


BUILD = {"source": build_source, "rust": build_rust, "python": build_python, "java": build_java, "javascript": build_javascript}


def cmd_build(root: Path, tag: str, folder: str, out: Path) -> None:
    version, profile = version_in(tag), modules(root)[folder]
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise Refuse(f"{out} is not empty")
    this_system()
    BUILD[profile](Run(root), root / folder, version, stem(root, folder), out)
    made = sorted(out.iterdir())
    if not made:
        raise Refuse("the build made no file")
    for path in made:
        print(f"built   {digest(path)}  {path.name}  ({path.stat().st_size} bytes)")


# --------------------------------------------------------------------------- smoke test

def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def unpack(path: Path, app: Path) -> None:
    """The content of the one folder in a .tar.gz."""
    with tarfile.open(path) as tar:
        for member in tar.getmembers():
            inside = Path(*Path(member.name).parts[1:])
            if member.issym() or member.islnk() or ".." in inside.parts or inside.is_absolute():
                raise Refuse(f"{path.name} holds a link or an odd path: {member.name}")
            if member.isfile():
                target = app / inside
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
                target.chmod(member.mode & 0o777)


def install_files(run: Run, folder: Path, files: list, app: Path, venv: Path) -> None:
    """The content of one archive goes straight into the folder. Several get a folder each, named after the file."""
    archives = [p for p in files if p.name.endswith((".tar.gz", ".crate"))]
    for path in files:
        if path not in archives:
            shutil.copy(path, app)
        else:
            unpack(path, app if len(archives) == 1 else app / re.sub(r"\.(tar\.gz|crate)$", "", path.name))


def before_python(run: Run, folder: Path, venv: Path) -> None:
    """Everything from the lock file, but not the product."""
    _, lock = locked_python(run, folder)
    must(run.command("release venv", [sys.executable, "-m", "venv", str(venv)], folder))
    must(run.command("release packages", [str(venv / "bin/python"), "-m", "pip", "install", "-q", "--require-hashes", "--only-binary", ":all:", "-r", str(lock)], venv))


# Prints the packages that nobody who installs the wheel would get, then those that are missing.
UNNEEDED = """
import importlib.metadata as m, json, re, sys
from pip._vendor.packaging.requirements import Requirement
plain = lambda name: re.sub(r"[-_.]+", "-", name).lower()
have = {plain(d.metadata["Name"]): d for d in m.distributions()}
todo, seen, missing = [(plain(sys.argv[1]), "")], set(), set()
while todo:
    name, extra = todo.pop()
    if (name, extra) in seen:
        continue
    seen.add((name, extra))
    if name not in have:
        missing.add(name)
        continue
    for text in have[name].requires or []:
        need = Requirement(text)
        if need.marker is None or need.marker.evaluate({"extra": extra}):
            todo += [(plain(need.name), e) for e in ("", *need.extras)]
print(json.dumps([sorted(set(have) - {name for name, _ in seen} - {"pip"}), sorted(missing)]))
"""


def install_python(run: Run, folder: Path, files: list, app: Path, venv: Path) -> None:
    """The wheel and only what it asks for, in the locked versions. A package from the 'dev' extra would hide a missing one."""
    python = str(venv / "bin/python")
    must(run.command("release install", [python, "-m", "pip", "install", "-q", "--no-index", "--no-deps", *map(str, files)], app))
    must(run.command("release needs", [python, "-c", UNNEEDED, files[0].name.split("-")[0]], app))
    unneeded, missing = json.loads(run.output.strip().splitlines()[-1])
    if missing:
        raise Refuse(f"the wheel needs {', '.join(missing)}, which the lock file does not install")
    if unneeded:
        must(run.command("release uninstall", [python, "-m", "pip", "uninstall", "-q", "-y", *unneeded], app))


def install_javascript(run: Run, folder: Path, files: list, app: Path, venv: Path) -> None:
    (app / "package.json").write_text('{"private": true}\n', encoding="utf-8")
    must(run.command("release install", ["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund", *map(str, files)], app))


INSTALL = {"python": install_python, "javascript": install_javascript}


def run_smoke(script: Path, root: Path, app: Path, venv: Path) -> tuple:
    path = os.pathsep.join([str(app), str(app / "node_modules/.bin"), str(venv / "bin"), os.environ["PATH"]])
    env = {k: v for k, v in os.environ.items() if not re.match(r"(GITHUB|GH|ACTIONS|RUNNER)_|(PYTHONPATH|NODE_PATH|CLASSPATH)$", k)}
    with tempfile.TemporaryFile() as log:  # not a pipe: a server left running would keep it open
        started = subprocess.Popen(["bash", "-eu", "-o", "pipefail", str(script), str(root)], cwd=app, env={**env, "PATH": path},
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            ok, late = started.wait(timeout=600) == 0, ""
        except subprocess.TimeoutExpired:
            ok, late = False, "\nit did not end within 10 minutes"
        try:
            os.killpg(started.pid, signal.SIGKILL)  # whatever the script left running
        except (ProcessLookupError, PermissionError):  # nothing is left; macOS says it the second way
            pass
        started.wait()
        log.seek(0)
        return ok, log.read().decode(errors="replace") + late


def cmd_smoke(root: Path, tag: str, folder: str, built: Path, tested: Path) -> None:
    version_in(tag)
    files, script, profile = sorted(p.resolve() for p in built.iterdir()), (root / folder / SMOKE).resolve(), modules(root)[folder]
    if not files or not script.is_file():
        raise Refuse(f"nothing to test, or {SMOKE} is missing")
    run, sums = Run(root), {p: digest(p) for p in files}
    with tempfile.TemporaryDirectory() as place:
        empty, app, venv = (Path(place).resolve() / name for name in ("empty", "app", "venv"))
        empty.mkdir()
        app.mkdir()
        if profile == "python":
            before_python(run, root / folder, venv)
        if run_smoke(script, root, empty, venv)[0]:
            raise Refuse(f"{SMOKE} passes without the product, so it proves nothing. Start the product from the current folder, as in ./my-program")
        INSTALL.get(profile, install_files)(run, root / folder, files, app, venv)
        ok, output = run_smoke(script, root, app, venv)
    print(output.rstrip())
    if not ok:
        raise Refuse(f"{SMOKE} failed on {this_system()}")
    for path in files:
        if digest(path) != sums[path]:
            raise Refuse(f"the smoke test changed {path.name}")
        print(f"tested  {sums[path]}  {path.name}  on {this_system()}")
    tested.parent.mkdir(parents=True, exist_ok=True)
    tested.write_text(json.dumps({p.name: sums[p] for p in files}), encoding="utf-8")


# --------------------------------------------------------------------------- collect

def cmd_assemble(root: Path, tag: str, built: Path, out: Path) -> None:
    version = version_in(tag)
    jobs = plan(root)
    wanted, found = {j["artifact"] for j in jobs}, {p.name for p in built.iterdir()}
    everything = wanted | {j["tested"] for j in jobs}
    if everything != found:
        raise Refuse(f"expected the builds and test records {sorted(everything)}, got {sorted(found)}")
    for test in jobs:  # what ships must be exactly what was started
        proof = built / test["tested"] / test["tested"]
        files = {p.name: digest(p) for p in (built / test["artifact"]).iterdir() if p.is_file()}
        if not proof.is_file() or json.loads(proof.read_text(encoding="utf-8")) != files:
            raise Refuse(f"the files of {test['name']} are not the ones its smoke test started")
    target, rows = out / "files", []
    target.mkdir(parents=True)
    for path in sorted(p for name in wanted for p in (built / name).iterdir()):
        if not path.is_file() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", path.name) or (target / path.name).exists() or path.name == "SHA256SUMS":
            raise Refuse(f"cannot ship {path.name!r}: not a plain file, an odd name, or a name that is used twice")
        shutil.copy(path, target)
        rows.append(f"{digest(path)}  {path.name}")
    if len({name for name in wanted if any((built / name).iterdir())}) != len(wanted):
        raise Refuse("a build made no file")
    (target / "SHA256SUMS").write_text("\n".join(rows) + "\n", encoding="utf-8")
    notes = release_notes(root, version)
    (out / "notes.md").write_text(notes, encoding="utf-8")
    text = f"## {tag}\n\n" + notes + "\n```text\n" + "\n".join(rows) + "\n```\n"
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as page:
            page.write(text)


def cmd_try(root: Path, tag: str) -> None:
    print(release_notes(root, version_in(tag)))
    plan(root)
    for folder in modules(root):
        with tempfile.TemporaryDirectory() as place:
            cmd_build(root, tag, folder, Path(place) / "built")
            cmd_smoke(root, tag, folder, Path(place) / "built", Path(place) / "tested")
    print(f"\n{tag} can be built and started on {this_system()}. Nothing was released.")


def cmd_verify(root: Path, tag: str, files: Path) -> None:
    version_in(tag)
    commit = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"], cwd=root, capture_output=True, text=True).stdout.strip()
    if not commit:
        raise Refuse(f"this clone does not know the tag {tag}; run git fetch --tags")
    sums = files / "SHA256SUMS"
    rows = [re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9][A-Za-z0-9_.+-]*)", row) for row in sums.read_text(encoding="utf-8").splitlines()] if sums.is_file() else []
    if not rows or None in rows:
        raise Refuse("SHA256SUMS is missing or not understood")
    wanted = {row[2]: row[1] for row in rows}
    have = {p.name for p in files.iterdir()} - {"SHA256SUMS"}
    if have != set(wanted):
        raise Refuse(f"SHA256SUMS names other files than are here: {sorted(have ^ set(wanted))}")
    must([f"{name} is not the file that SHA256SUMS names" for name in sorted(wanted) if digest(files / name) != wanted[name]])
    asked = subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], cwd=root, capture_output=True, text=True)
    if asked.returncode:
        raise Refuse(f"cannot ask GitHub for the repository: {asked.stderr.strip()}")
    repo = asked.stdout.strip()
    for name in ("SHA256SUMS", *sorted(wanted)):
        done = subprocess.run(["gh", "attestation", "verify", str(files / name), "--repo", repo, "--signer-workflow", f"{repo}/.github/workflows/release.yml",
                               "--source-ref", f"refs/tags/{tag}", "--source-digest", commit, "--deny-self-hosted-runners"], capture_output=True, text=True)
        if done.returncode:
            raise Refuse(f"nothing proves that release.yml made {name} from {tag}: {(done.stderr or done.stdout).strip()[-300:]}")
    print(f"{len(wanted)} file(s) were made by release.yml of {repo} from {tag}, commit {commit}")


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path("."))
    commands = parser.add_subparsers(dest="command", required=True)
    for name, more in (("try", ()), ("check", ()), ("build", ("folder", "out")), ("smoke", ("folder", "files", "tested")), ("assemble", ("found", "out")), ("verify", ("files",))):
        command = commands.add_parser(name)
        for word in ("tag", *more):
            command.add_argument(word, type=str if word in ("tag", "folder") else Path)
    args = vars(parser.parse_args(argv))
    root, command = args.pop("root").resolve(), args.pop("command")
    try:
        {"try": cmd_try, "check": cmd_check, "build": cmd_build, "smoke": cmd_smoke, "assemble": cmd_assemble, "verify": cmd_verify}[command](root, *args.values())
    except (Refuse, gate.ConfigError) as exc:
        print(f"REFUSED  {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
