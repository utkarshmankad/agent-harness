"""Rust with Cargo. A pinned rust-toolchain.toml, code in src/, tests in tests/ or in a #[cfg(test)] module."""
from __future__ import annotations

import os
import re
from pathlib import Path

from common import Run, check_dependencies, judge_coverage, judge_tests, owned_files, scanner

EXTENSIONS = (".rs",)
INLINE_TEST = r"^[+-].*(#\[([\w:]+::)?test\b|\bassert(_eq|_ne)?!)"
RESULT = re.compile(r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored;", re.M)


def layout(path: str, shown: str) -> list:
    if re.search(r"(^|/)(src|tests|benches|examples)/", path) or path.rsplit("/", 1)[-1] == "build.rs":
        return []
    return [f"{shown}: Rust code must be in src/, tests/, benches/ or examples/, otherwise Cargo ignores it"]


def is_test(path: str) -> bool:
    return "/tests/" in "/" + path


def test_lines(source: str) -> set:
    """Line numbers of '#[cfg(test)] mod' blocks. Test code is always 'covered' and would flatter the result."""
    found, lines = set(), source.splitlines()
    for start, text in enumerate(lines):
        if text.strip() != "#[cfg(test)]" or start + 1 >= len(lines) or not re.match(r"\s*(pub )?mod \w+ \{", lines[start + 1]):
            continue
        close = re.match(r"\s*", text).group(0) + "}"  # cargo fmt puts the closing brace at the same indent
        end = next((i for i in range(start + 1, len(lines)) if lines[i].rstrip() == close), len(lines) - 1)
        found.update(range(start + 1, end + 2))
    return found


def read_lcov(text: str) -> dict:
    """{file: {line: hits}}"""
    files: dict = {}
    current: dict = {}
    for row in text.splitlines():
        if row.startswith("SF:"):
            current = files.setdefault(Path(row[3:]).resolve(), {})
        elif row.startswith("DA:"):
            line, hits = row[3:].split(",")[:2]
            current[int(line)] = max(current.get(int(line), 0), int(hits))
    return files


def judge_lcov(folder: Path, files: list, text: str, floor: int) -> tuple:
    report, errors, hit, total = read_lcov(text), [], 0, 0
    for path in files:
        if not re.search(r"(^|/)src/", path) or is_test(path):
            continue
        source = (folder / path).read_text(encoding="utf-8")
        if re.search(r"\bcoverage\s*\(\s*off\s*\)", source):
            errors.append(f"{path}: coverage(off) is not allowed")
        lines = report.get((folder / path).resolve())
        if lines is None:
            if re.search(r"^\s*(pub(\([\w: ]+\))? )?(const |async |unsafe )*fn \w+", source, re.M):
                errors.append(f"{path}: not in the coverage report; is it declared with 'mod'?")
            continue
        ignored = test_lines(source)
        counted = [hits for number, hits in lines.items() if number not in ignored]
        total += len(counted)
        hit += sum(h > 0 for h in counted)
    below, note = judge_coverage({"line": (hit, total)}, floor)
    return errors + below, note


def check_settings(root: Path, folder: Path) -> list:
    """Cargo and rustup read these files by themselves, in the module and in every folder above it."""
    reasons = {".cargo/config.toml": "it can replace cargo fmt, clippy, llvm-cov and the test runner",
               ".cargo/config": "it can replace cargo fmt, clippy, llvm-cov and the test runner",
               "rust-toolchain": "it silently overrides the version pinned in rust-toolchain.toml"}
    places = [p for p in (folder, *folder.parents) if p == root or root in p.parents]
    return [f"{(place / name).relative_to(root).as_posix()}: not allowed, because {why}"
            for place in places for name, why in reasons.items() if os.path.lexists(place / name)]


def check(run: Run, name: str, folder: Path, cfg: dict) -> None:
    label = f"rust {name}"
    toolchain = folder / "rust-toolchain.toml"
    text = toolchain.read_text(encoding="utf-8") if toolchain.is_file() else ""
    errors = [f"{f} is missing" for f in ("Cargo.toml", "Cargo.lock") if not (folder / f).is_file()]
    if not re.search(r'^channel = "\d+\.\d+\.\d+"', text, re.M) or not all(c in text for c in ("clippy", "rustfmt", "llvm-tools")):
        errors.append('rust-toolchain.toml must pin an exact version, such as channel = "1.100.1", '
                      'and list components = ["clippy", "rustfmt", "llvm-tools"]')
    if not run.record(f"{label}: setup", errors + check_settings(run.root, folder)):
        return
    check_dependencies(run, label, ["fs", "--skip-dirs", "**/target", str(folder)], False)
    everything = ["--workspace", "--all-features", "--locked"]
    if cfg["tier"] != "light":
        run.record(f"{label}: format", run.command(f"{label} format", ["cargo", "fmt", "--all", "--check"], folder), "cargo fmt")
        run.record(f"{label}: lint", run.command(f"{label} lint", [
            "cargo", "clippy", *everything, "--all-targets", "--", "-D", "warnings"], folder), "Clippy")

    tool, missing, note = scanner("cargo-llvm-cov")
    lcov = run.fresh_dir(f"{label} reports") / "lcov.info"
    # --no-cfg-coverage: otherwise code marked cfg(not(coverage)) would vanish from the measurement.
    argv = ["cargo", "llvm-cov", *everything, "--no-cfg-coverage", "--lcov", "--output-path", str(lcov)] if tool else [
        "cargo", "test", *everything]
    errors = run.command(f"{label} tests", argv, folder)
    counts = [tuple(map(int, m)) for m in RESULT.findall(run.log_path(f"{label} tests").read_text(encoding="utf-8"))]
    passed, failed, ignored = (sum(c[i] for c in counts) for i in range(3))
    totals = {"run": passed + failed, "failed": failed, "skipped": ignored}
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + errors, f"{totals['run']} ran")
    if cfg["tier"] == "light":
        return
    if not tool:
        run.record(f"{label}: coverage", missing, note)
    elif not lcov.exists():
        run.record(f"{label}: coverage", ["no coverage report was produced"])
    else:
        run.record(f"{label}: coverage", *judge_lcov(
            folder, owned_files(run.root, name, cfg, EXTENSIONS), lcov.read_text(encoding="utf-8"), cfg["coverage"]))
