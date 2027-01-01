"""Docker images that are deployed. Standard library only, Python 3.9+.

Each one listed in harness.yaml gets a CI job, and so a machine, of its own, because its test needs Docker and Docker is as good
as administrator. That test runs last, and only when everything else has passed: it can lie about itself, but about nothing else."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path

from common import HARNESS, NOT_PRODUCT, Run, git, judge_vulnerabilities, redact, run_script, scanner

ECOSYSTEM = "docker"  # Dependabot's name
MANIFESTS = r"Dockerfile"  # what Dependabot may change
TEST = "image-test.sh"
NAME = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
LIMIT = 600  # seconds for one run of the test
DOCKERFILE = re.compile(r"(^|[/._-])(docker|container)file([._-][^/]*)?$", re.I)
WORDS = "ARG CMD COPY ADD ENTRYPOINT ENV EXPOSE FROM HEALTHCHECK LABEL MAINTAINER RUN SHELL STOPSIGNAL USER VOLUME WORKDIR".split()
PINNED = re.compile(r"[\w./:-]+:[\w.-]+@sha256:[0-9a-f]{64}")


def instructions(text: str) -> list:
    """The lines of a Dockerfile as Docker reads them: without comments, and with continued lines put together."""
    found, current = [], ""
    for line in text.split("\n"):
        if re.match(r"\s*#", line) or current and not line.strip():
            continue
        more = re.search(r"(?:^|(?<=[^\\]))\\[ \t]*$", line)
        current += line[:more.start()] if more else line
        if not more:
            found.append(current.strip())
            current = ""
    return [line for line in [*found, current.strip()] if line]


def unpinned(raw: bytes) -> list:
    """Every image that is taken from elsewhere needs a digest. What could make Docker read the file differently is refused."""
    try:
        text = raw.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        return ["it is not UTF-8"]
    odd = sorted({f"U+{ord(c):04X}" for c in text if c not in " \t\n" and (c.isspace() or unicodedata.category(c) in ("Cc", "Cf", "Zs", "Zl", "Zp"))})
    if odd:
        return [f"remove the invisible characters {', '.join(odd)}; Docker may read them in another way than the gate"]
    if re.search(r"^\W*(syntax|escape)\W*[=:]", text, re.I | re.M) or text.lstrip().startswith("{"):
        return ["remove the 'syntax' or 'escape' line; the gate reads only Docker's normal form"]
    if re.search(r"\\\\[ \t]*$", text, re.M):
        return ["a line may not end with two backslashes"]
    errors, stages, count = [], set(), 0
    for line in instructions(text):
        word, *rest = line.split()
        word = word.upper()
        if word == "FROM":
            rest = [r for r in rest if not r.startswith("--")]
            taken = rest[:1] or [""]
            count += 1
        elif word in ("COPY", "ADD", "RUN"):
            if "<<" in line:
                errors.append(f"'{line[:60]}': put the text after << into a file; the gate does not read it")
            flags = []
            for part in rest:
                if not part.startswith("--"):
                    break
                flags.append(part)
            taken = [t for flag in flags for t in re.findall(r"from=([^,]*)", flag, re.I)]
            if any(re.search(r"[\"'\\$]", flag) for flag in flags):
                errors.append(f"'{line[:60]}': write its options without quotes, backslashes and variables")
        elif word in WORDS:
            continue
        else:
            errors.append(f"'{word[:30]}': the gate does not know this instruction, or does not allow it")
            continue
        for image in taken:
            known = image.lower() in stages or (image == "scratch" if word == "FROM" else word == "COPY" and image.isdigit())
            if not known and not PINNED.fullmatch(image):
                errors.append(f"'{image}' needs its tag and digest, such as alpine:3.22@sha256:...; 'docker buildx imagetools inspect NAME:TAG' shows it")
        if word == "FROM" and len(rest) == 3 and rest[1].upper() == "AS":
            stages.add(rest[2].lower())
    return errors if count else ["it has no FROM"]


def begun(folder: str, files: list) -> list:
    """Which of its two files an image has. None: it is planned, like a module without code."""
    return [need for need in ("Dockerfile", TEST) if os.path.normpath(f"{folder}/{need}") in files]


def listed(root: Path, images: dict, files: list, code: tuple) -> list:
    """What can be seen without Docker. 'code' are the endings of source files: dockerfile.py is a program."""
    # Docker looks for the target inside the folder, so it may read another file than the gate, or one where the gate sees none.
    parts = {str(p) for folder in images.values() for need in ("Dockerfile", TEST) for p in [Path(folder, need), *Path(folder, need).parents]}
    names = [p for p in git(root, "ls-files", "-z", "-c", "-o", "--exclude-standard").split("\0") if DOCKERFILE.search(p)]
    errors = [f"{p}: may not be a link" for p in sorted({*parts, *names}) if (root / p).is_symlink()]
    for name, folder in images.items():
        place = "" if folder == "." else folder + "/"
        if not begun(folder, files):
            continue
        errors += [f"{place}{need}: missing, but harness.yaml lists the image '{name}'" for need in ("Dockerfile", TEST) if place + need not in files]
        if place + "Dockerfile" in files:
            errors += [f"{place}Dockerfile: {e}" for e in unpinned((root / place / "Dockerfile").read_bytes())]
    known = {os.path.normpath(f"{folder}/Dockerfile") for folder in images.values()}
    return errors + [f"{p}: not listed under 'images' in harness.yaml, so nothing would check it" for p in files
                     if DOCKERFILE.search(p) and not p.lower().endswith((".md", ".dockerignore", *code)) and p not in known and not p.startswith(NOT_PRODUCT)]


def build(run: Run, label: str, folder: Path, place: Path) -> tuple:
    """(id, errors). The id is a checksum, so everything after this is about exactly this image."""
    note = place / "id"
    note.unlink(missing_ok=True)
    errors = run.command(label, ["docker", "build", "--iidfile", str(note), str(folder)], folder, ours=True)
    return (note.read_text().strip() if not errors and note.is_file() else ""), errors


def settings(run: Run, label: str, image: str) -> tuple:
    """(errors, note)"""
    errors = run.command(f"{label} inspect", ["docker", "image", "inspect", image], run.root, ours=True)
    if errors:
        return errors, ""
    facts = json.loads(run.output)[0]
    user = (facts.get("Config") or {}).get("User") or ""
    # Kubernetes and older versions of containerd take a number that is too large for another one, such as 0.
    if not re.fullmatch(r"[1-9][0-9]*(:[0-9]+)?", user) or any(int(n) > 2**31 - 1 for n in user.split(":")):
        errors = [f"it runs as {user or 'root'!r}; end the Dockerfile with a number, such as USER 10001. Without one Kubernetes cannot tell that it is no administrator"]
    return errors, f"{facts.get('Os')}/{facts.get('Architecture')}, {facts.get('Size', 0) // 1_000_000} MB, user {user or 'root'}"


def scan(run: Run, label: str, image: str, place: Path) -> None:
    """Known vulnerabilities in the packages, and secrets in files, variables and build steps."""
    tool, errors, note = scanner("trivy")
    name = f"{label}: vulnerabilities and secrets"
    if not tool:
        run.record(name, errors, note)
        return
    archive, out, ignore = place / "image.tar", run.fresh_dir(f"{label} scan") / "trivy.json", run.root / ".trivyignore.yaml"
    errors = run.command(f"{label} save", ["docker", "save", "-o", str(archive), image], run.root, ours=True) or run.command(f"{label} trivy", [
        tool, "image", "--input", str(archive), "--config", str(HARNESS / "trivy.yaml"), "--ignorefile", str(ignore) if ignore.is_file() else "",
        "--secret-config", "", "--scanners", "vuln,secret", "--image-config-scanners", "secret", "--list-all-pkgs",
        "--format", "json", "--output", str(out)], run.root, ours=True)
    archive.unlink(missing_ok=True)
    if errors or not out.is_file():
        run.record(name, errors or ["the scanner wrote no report"])
        return
    report = json.loads(out.read_text(encoding="utf-8"))
    errors, warnings, packages = judge_vulnerabilities(report, True)
    system = (report.get("Metadata") or {}).get("OS") or {}
    if not system.get("Family"):
        errors.append("the scanner cannot tell which Linux this is, so it cannot know its vulnerabilities; build on a normal or a 'distroless' image, not on scratch")
    if system.get("EOSL"):
        errors.append(f"{system.get('Family')} {system.get('Name')} no longer gets security updates; use a newer base image")
    for result in [*(report.get("Results") or []), report.get("ImageConfig") or {}]:  # never print what was found
        errors += [f"{result.get('Target')}: {s.get('Title')} ({s.get('RuleID')}); a secret stays in an image also when a later step deletes it" for s in result.get("Secrets") or []]
    run.record(name, errors, f"{packages} packages, {system.get('Family')} {system.get('Name')}", warnings)


def test(run: Run, label: str, image: str, folder: Path, place: Path) -> list:
    """First with an empty image, which it must not accept."""
    (place / "empty").mkdir()
    (place / "empty" / "Dockerfile").write_text("FROM scratch\nLABEL empty=yes\n", encoding="utf-8")
    empty, errors = build(run, f"{label} empty", place / "empty", place)
    if errors:
        return errors
    script, env = folder / TEST, dict(os.environ)
    if run_script(script, [empty], folder, env, LIMIT)[0]:
        return [f"{TEST} passes with an empty image, so it proves nothing. Start the image it gets as $1, and check one real answer"]
    ours = ["docker", "ps", "-aq", "--filter", f"ancestor={image}"]
    before = subprocess.run(ours, capture_output=True, text=True).stdout.split()
    ok, output = run_script(script, [image], folder, env, LIMIT)
    run.log_path(f"{label} test").write_text(redact(output), encoding="utf-8")
    left = [c for c in subprocess.run(ours, capture_output=True, text=True).stdout.split() if c not in before]
    errors = [] if ok else [f"{TEST} failed", *[line for line in redact(output).splitlines() if line.strip()][-15:]]
    return errors + ([f"containers of {TEST} are still there: {' '.join(left)}. Remove them in it with: trap 'docker rm -f ...' EXIT"] if left else [])


def check(run: Run, name: str, folder: Path) -> None:
    label = f"image {name}"
    try:
        up = bool(shutil.which("docker")) and subprocess.run(["docker", "version"], capture_output=True, stdin=subprocess.DEVNULL, timeout=60).returncode == 0
    except subprocess.TimeoutExpired:
        up = False
    if not up:
        run.record(label, ["Docker does not answer in CI"] if os.environ.get("CI") else [], "Docker is not running here; CI checks it")
        return
    first = len(run.checks)
    with tempfile.TemporaryDirectory() as temporary:
        place = Path(temporary).resolve()
        image, errors = build(run, f"{label} build", folder, place)
        if not run.record(f"{label}: build", errors or ([] if image else ["Docker did not say which image it built"])):
            return
        run.record(f"{label}: settings", *settings(run, label, image))
        scan(run, label, image, place)
        if "/.github/workflows/release.yml@" in os.environ.get("GITHUB_WORKFLOW_REF", ""):
            # With Docker it could reach what the other jobs of this run hand over. release.py asks for a green gate of main.
            run.record(f"{label}: starts and answers", [], f"not again in a release; the gate of main ran {TEST} for this commit")
        elif all(c["ok"] for c in run.checks[first:]):
            run.record(f"{label}: starts and answers", test(run, label, image, folder, place), TEST)
        else:
            print(f"NOTE  {TEST} did not run, because something before it failed")
