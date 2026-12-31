"""Rust with Cargo. A pinned rust-toolchain.toml, code in src/, tests in tests/ or in a #[cfg(test)] module."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path

from common import (Run, check_dependencies, closing, fingerprint, git, judge_coverage, judge_tests, line_at, never_ran, owned_files,
                    repo_files, rewritten, scanner)

EXTENSIONS = (".rs",)
ECOSYSTEM = "cargo"  # its name in .github/dependabot.yml
MANIFESTS = r"Cargo\.(toml|lock)|rust-toolchain\.toml"  # what Dependabot may change
INLINE_TEST = r"^[+].*(#\[([\w:]+::)?test\b|\bassert(_eq|_ne)?!)"
LIBRARY = {"lib", "rlib", "dylib", "cdylib", "staticlib", "proc-macro"}
TOKEN = re.compile(r"""//[^\n]*|/\*|\b[bc]?r(?P<hashes>\#*)"|\b[bc]?"(?:\\.|[^"\\])*"|"(?:\\.|[^"\\])*"
                       |'(?:\\(?:x[0-9a-fA-F]{2}|u\{[^}]*\}|.)|[^\\'\n])'""", re.S | re.X)
ATTRIBUTE = re.compile(r"#\s*(!?)\s*\[")
ITEM = re.compile(r"#\s*!?\s*\[|\bmacro_rules!\s*\w+\s*[({\[]|\bmod\s+(?:r#)?(?P<mod>\w+)\s*(?P<open>[{;])|\bfn\s+(?:r#)?(?P<fn>\w+)|[{};]")
TEST = re.compile(r"\s*(?:\w+\s*::\s*)*(?:test|gtest|rstest|test_case|quickcheck)\s*(?:\(|$)")
# These make several tests out of one function, named after it.
MANY = re.compile(r"\s*(?:\w+\s*::\s*)*(?:rstest|test_case|case|parameterized)\s*(?:\(|$)")
RESULT = re.compile(r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored;", re.M)


def layout(path: str, shown: str) -> list:
    if re.search(r"(^|/)(src|tests|benches|examples)/", path) or path.rsplit("/", 1)[-1] == "build.rs":
        return []
    return [f"{shown}: Rust code must be in src/, tests/, benches/ or examples/, otherwise Cargo ignores it"]


def is_test(path: str) -> bool:
    return "/tests/" in "/" + path


def never_ships(path: str) -> bool:
    """In the tests/ folder of a package. A folder with that name inside src/ can hold product code."""
    return "/tests/" in "/" + path and "/src/" not in "/" + path


def test_blocks(text: str) -> list:
    """(start, end) of each '#[cfg(test)] mod' block in text without comments and strings."""
    found = []
    for match in re.finditer(r"#\[cfg\(test\)\]\s*(?:pub )?mod \w+ \{", text):
        end = closing(text, match.end() - 1)
        if text[end - 1] == "}":
            found.append((match.start(), end))
    return found


def test_lines(source: str) -> set:
    """Lines that hold nothing but test code. It is always 'covered' and would flatter the result."""
    found, text = set(), plain(source)
    for start, end in test_blocks(text):
        first, last = line_at(text, start), line_at(text, end - 1)
        alone = [not text[text.rfind("\n", 0, start) + 1:start].strip(), not text[end:].split("\n", 1)[0].strip()]
        found.update(range(first + (not alone[0]), last + alone[1]))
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


def plain(source: str, strings: bool = False) -> str:
    """The source without comments, and without strings unless asked for, at the same positions."""
    out, position = [], 0
    while True:
        match = TOKEN.search(source, position)
        if not match:
            return "".join(out) + source[position:]
        end = match.end()
        if match.group(0) == "/*":  # may be nested
            depth = 1
            while depth and end < len(source):
                step = re.compile(r"/\*|\*/").search(source, end)
                end, depth = (step.end(), depth + (1 if step.group(0) == "/*" else -1)) if step else (len(source), 0)
        elif match.group("hashes") is not None:
            stop = source.find('"' + match.group("hashes"), end)
            end = len(source) if stop < 0 else stop + 1 + len(match.group("hashes"))
        if strings and match.group(0)[0] != "/":
            out.append(source[position:end])
            position = end
            continue
        out += [source[position:match.start()], re.sub(r"[^\n]", " ", source[match.start():end])]
        position = end


def marks_test(attribute: str) -> bool:
    """#[test], #[tokio::test(...)], #[rstest], or cfg_attr with one of them."""
    if not re.match(r"\s*cfg_attr\s*\(", attribute):
        return bool(TEST.match(attribute))
    parts, depth = [""], 0
    for char in attribute[attribute.index("(") + 1:attribute.rfind(")")]:
        depth += (char in "([{") - (char in ")]}")
        if char == "," and not depth:
            parts.append("")
        else:
            parts[-1] += char
    return any(marks_test(part) for part in parts[1:])


ONE_BUILD = re.compile(r"\s*cfg\s*\(\s*(not\s*\(\s*)?debug_assertions\b")


def read_source(source: str) -> dict:
    """What the file declares: tests as (line, name, several?, for one build only?), modules as (name, parents, paths), and whether macros hold tests."""
    text, source = plain(source), plain(source, strings=True)
    tests, modules, macros, stack, pending, position = [], [], False, [], [], 0
    while True:
        match = ITEM.search(text, position)
        if not match:
            return {"tests": tests, "modules": modules, "macros": macros}
        position, word = match.end(), match.group(0)
        if word.startswith("#"):
            position = closing(text, match.end() - 1)
            if "!" not in word:
                pending.append((text[match.end():position - 1], source[match.end():position - 1]))
            continue
        parents = [name for name in stack if name]
        if word.startswith("macro_rules!"):
            position = closing(text, match.end() - 1)
            exported = any("macro_export" in attribute for attribute, _ in pending)  # for other crates, so nothing runs here
            macros = macros or not exported and bool(re.search(r"#\s*\[\s*(\w+\s*::\s*)*test\b", text[match.start():position]))
        elif match.group("mod"):
            if match.group("open") == "{":
                stack.append(match.group("mod"))
            else:
                paths = [(m.group(1), "cfg_attr" in text) for text, raw in pending for m in [re.search(r'\bpath\s*=\s*"([^"]+)"', raw)] if m]
                # With #[cfg_attr(windows, path = ...)] it may also be the usual file.
                usual = [] if any(not sometimes for _, sometimes in paths) else [""]
                modules.append((match.group("mod"), parents, [p for p, _ in paths] + usual))
        elif match.group("fn"):
            if any(marks_test(attribute) for attribute, _ in pending):
                tests.append((line_at(text, match.start()), "::".join([*parents, match.group("fn")]), any(MANY.match(a) for a, _ in pending),
                              any(ONE_BUILD.match(a) for a, _ in pending)))
        elif word == "{":
            stack.append("")
        elif word == "}" and stack:
            stack.pop()
        pending = []


def walk(root: Path) -> dict:
    """{file: [module path, ...]} for every file that belongs to the target with this root file."""
    seen, todo = {}, [(root, [], True)]
    while todo:
        path, module, owns_folder = todo.pop()
        if not path.is_file() or module in seen.setdefault(path.resolve(), []):
            continue
        seen[path.resolve()].append(module)
        folder = path.parent if owns_folder else path.parent / path.stem
        source = path.read_text(encoding="utf-8")
        text, code = plain(source), plain(source, strings=True)
        for match in re.finditer(r"\binclude!\s*[({\[]", text):  # belongs to the module it is written in
            named = re.match(r'\s*"([^"]+)"', code[match.end():])
            if named:
                todo.append((path.parent / named.group(1), module, True))
        for name, parents, customs in read_source(source)["modules"]:
            inner = folder.joinpath(*parents)
            for custom in customs:
                if custom:
                    todo.append(((inner if parents else path.parent) / custom, [*module, *parents, name], True))
                    continue
                todo += [(inner / f"{name}.rs", [*module, *parents, name], False), (inner / name / "mod.rs", [*module, *parents, name], True)]
    return {path: modules for path, modules in seen.items() if modules}


def read_ran(output: str) -> Counter:
    """{(test file as Cargo shows it, test name): times} from what 'cargo test' printed."""
    ran, target = Counter(), ""
    for row in output.splitlines():
        heading = re.match(r"\s+(?:Running (?:unittests )?(.+?) \(.*\)|Doc-tests .*)$", row)
        result = re.match(r"test (.+?)(?: - should panic)? \.\.\. ", row)
        if heading:
            target = heading.group(1) or ""
        elif result:
            ran[target.replace("\\", "/"), result.group(1)] += 1
    return ran


def judge_ran(folder: Path, files: list, packages: list, ran: Counter, build: str = "") -> list:
    """Compare the tests in the source with the tests that ran."""
    errors, reached = [], set()
    sources = {(folder / path).resolve(): (path, read_source((folder / path).read_text(encoding="utf-8"))) for path in files}
    wanted: Counter = Counter()
    for package in packages:
        base = Path(package["manifest_path"]).parent
        for target in package["targets"]:
            root = Path(target["src_path"])
            shown = Path(os.path.relpath(root, base)).as_posix()
            hidden_macros = False
            for path, modules in walk(root).items():
                reached.add(path)
                shown_path, source = sources.get(path, ("", {"tests": [], "macros": False}))
                hidden_macros = hidden_macros or source["macros"]
                for line, name, several, one_build in source["tests"]:
                    for module in modules:
                        full = "::".join([*module, name])
                        wanted[shown, full] += 1
                        times = sum(n for (where, test), n in ran.items() if where == shown and (test == full or (several and test.startswith(full + "::"))))
                        if times < wanted[shown, full]:
                            errors += [] if build and one_build else [never_ran(shown_path, line, full).replace("never ran", "never ran" + build)]
            if hidden_macros and not any(where == shown for where, _ in ran) and root.resolve() in sources:
                errors.append(f"{sources[root.resolve()][0]}: no test in it ran")
    for path, (shown_path, source) in sources.items():
        if path not in reached:
            errors += [never_ran(shown_path, line, name) for line, name, *_ in source["tests"]]
            if re.match(r"(.*/)?(examples|benches)/[^/]+\.rs$", shown_path):
                errors.append(f"{shown_path}: Cargo never builds this file")
            if source["macros"]:
                errors.append(f"{shown_path}: no test in it ran")
    return list(dict.fromkeys(errors))


def has_doc_tests(source: str) -> bool:
    inside = False
    for row in source.splitlines():
        fence = re.match(r"\s*//[/!]\s*(?:```|~~~)(.*)$", row)
        if fence and not inside and re.fullmatch(r"(rust|should_panic|no_run|compile_fail|ignore\S*|edition\d+|E\d+|[,\s])*", fence.group(1).strip()):
            return True
        inside = inside != bool(fence)
    return False


def read_lints(text: str) -> tuple:
    """(rustc's own lints, every lint that is on by default and every group with one) from 'clippy-driver -W help'."""
    levels = dict(re.findall(r"^ +([a-z][\w:-]*) +(allow|warn|deny|forbid) ", text, re.M))
    on = {name for name, level in levels.items() if level in ("warn", "deny") and name != "warnings"}
    groups = {name for name, members in re.findall(r"^ +([a-z][\w:-]*)  +([a-z][\w:-]*(?:, [\w:-]+)*)$", text, re.M)
              if set(members.split(", ")) & on} | {"warnings", "clippy::all"}
    return sorted(n for n in on if "::" not in n), {n.replace("-", "_") for n in on}, {n.replace("-", "_") for n in groups}


# Only these names ever need r#. On any other name it is a second spelling of the same word.
KEYWORDS = ("abstract|as|async|await|become|box|break|const|continue|do|dyn|else|enum|extern|false|final|fn|for|gen|if|impl|in|let|loop|macro|match|"
            "mod|move|mut|override|priv|pub|ref|return|static|struct|trait|true|try|type|typeof|unsafe|unsized|use|virtual|where|while|yield")
RUST_FILE = r'"(?!(?:[^"]*/)?build\.rs")[^"\\]*\.rs"'
GENERATED = r'concat!\s*\(\s*env!\s*\(\s*"OUT_DIR"\s*\)\s*,\s*"/(?!\.\.)[^"\\/]*\.rs"\s*,?\s*\)'  # by a build script



def check_suppressions(folder: Path, files: list, lints: set, groups: set) -> list:
    """An attribute may accept one named lint on one item. A whole file or module, or a whole group, may not be silenced."""
    errors = []
    for path in files:
        source = (folder / path).read_text(encoding="utf-8")
        text = plain(source)
        errors += [f"{path}:{line_at(text, m.start())}: give #[test] no other name; the gate cannot follow it"
                   for m in re.finditer(r"\buse\b[^;]*\btest\s+as\s+\w+", text)]
        blocks, code = test_blocks(text), plain(source, strings=True)
        for match in re.finditer(r"\binclude!\s*[({\[]", text):
            named = code[match.end():closing(text, match.end() - 1) - 1]
            if not re.fullmatch(rf"\s*(?:{RUST_FILE}|{GENERATED})\s*,?\s*", named):
                errors.append(f"{path}:{line_at(text, match.start())}: include! needs the plain name of a .rs file")
        for match in ATTRIBUTE.finditer(text):
            end = closing(text, match.end() - 1)
            inside = text[match.end():end - 1]
            rest = end
            while True:  # the item it belongs to comes after the other attributes
                following = re.compile(r"\s*#\s*\[").match(text, rest)
                if not following:
                    break
                rest = closing(text, following.end() - 1)
            wide = bool(match.group(1)) or bool(re.compile(r"\s*(pub\s*(\([^)]*\)\s*)?)?mod\b").match(text, rest))
            where = f"{path}:{line_at(text, match.start())}"
            if wide and re.search(r"\brustfmt(_skip|\s*::\s*skip)\b", inside):
                errors.append(f"{where}: rustfmt may be switched off only for one item")
            if re.search(rf"\br#(?!(?:{KEYWORDS})\b)", inside):
                errors.append(f"{where}: write this attribute without r#")
            named = [m.end() for m in re.finditer(r"(?:^|,)\s*path\s*=", inside)]
            if any(not re.compile(rf"\s*{RUST_FILE}\s*[,)\]]").match(code, match.end() + at) for at in named):
                errors.append(f"{where}: #[path] needs the plain name of a .rs file")
            if named and match.group(1) or named and re.compile(r"\s*(pub\s*(\([^)]*\)\s*)?)?mod\s+(r#)?\w+\s*\{").match(text, rest):
                errors.append(f"{where}: #[path] on a module with a body moves the files inside it; put it on 'mod name;'")
            if not never_ships(path) and re.match(r"\s*cfg(_attr\b|\b.*\bnot\b)", inside, re.S) and "debug_assertions" in inside \
                    and not re.fullmatch(r"\s*cfg_attr\s*\(\s*not\s*\(\s*debug_assertions\s*\)\s*,\s*windows_subsystem\s*=[^,]*\)\s*", inside) and not any(a <= match.start() < b for a, b in blocks):
                errors.append(f"{where}: the release build gets other code here, which nothing checks; use if cfg!(debug_assertions) instead")
            if re.match(r"\s*cfg(_attr)?\b", inside) and re.search(r"\bclippy\b(?!\s*::)", inside):
                errors.append(f"{where}: cfg(clippy) shows Clippy other code than the compiler")
            for kind, names in re.findall(r"\b(allow|expect)\s*\(([^()]*)\)", inside):
                for name in (re.sub(r"\s", "", n) for n in names.split(",")):
                    if name in groups:
                        errors.append(f"{where}: {kind}({name}) silences a whole group; name the one lint and put it on one item")
                    elif wide and name in lints and not (name == "dead_code" and never_ships(path)):
                        errors.append(f"{where}: {kind}({name}) covers a whole file or module; put it on the one item that needs it")
    return errors


def judge_lcov(folder: Path, files: list, text: str, floor: int) -> tuple:
    report, errors, hit, total = read_lcov(text), [], 0, 0
    for path in files:
        if not re.search(r"(^|/)src/", path):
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
    listed = git(root, "ls-files", "-z", "-c", "-o", "--exclude-standard").split("\0")
    links = [p for p in listed if (root / p).is_symlink() and folder in (root / p).parents and (p.endswith(".rs") or ("/src/" in f"/{p}/" and (root / p).is_dir()))]
    return [f"{(place / name).relative_to(root).as_posix()}: not allowed, because {why}"
            for place in places for name, why in reasons.items() if os.path.lexists(place / name)] + [
                f"{p}: code behind a link is not allowed, because it hides where the code really is" for p in links]


def built_with(run: Run, label: str, argv: list, folder: Path, packages: list, wanted: dict) -> list:
    """Cargo itself says which settings it used for each part. Reading Cargo.toml here could miss a way to write one."""
    errors = run.command(label, [*argv, "--message-format", "json-render-diagnostics"], folder)
    if errors:
        return [e for e in errors if not e.startswith("{")]
    ours, compile_time, parts = {p["id"] for p in packages}, {"custom-build", "proc-macro"}, 0
    for row in run.output.splitlines():
        part = json.loads(row) if row.startswith('{"reason":"compiler-artifact"') else None
        if part and part["package_id"] in ours and not compile_time & set(part["target"]["kind"]):  # those run only while compiling
            parts += 1
            errors += [f"{part['target']['name']}: {hint}" for setting, hint in wanted.items() if part["profile"].get(setting) is not True]
    if not parts and any(not compile_time & set(t["kind"]) for p in packages for t in p["targets"]):
        errors.append("Cargo did not say how it built this module")
    return list(dict.fromkeys(errors))


def product_files(run: Run, label: str, folder: Path, everything: list, packages: list) -> tuple:
    """(files, errors). Cargo writes beside each finished library and program from which files it was made."""
    errors = run.command(f"{label} product", ["cargo", "build", "--release", "--lib", "--bins", *everything, "--message-format", "json-render-diagnostics"], folder)
    if errors and "no library targets found" in run.output:
        errors = run.command(f"{label} product", ["cargo", "build", "--release", "--bins", *everything, "--message-format", "json-render-diagnostics"], folder)
    if errors:
        return set(), [e for e in errors if not e.startswith("{")]
    ours, found = {p["id"] for p in packages}, set()
    for row in run.output.splitlines():
        part = json.loads(row) if row.startswith('{"reason":"compiler-artifact"') else None
        if not part or part["package_id"] not in ours or "custom-build" in part["target"]["kind"]:
            continue
        lists = {Path(re.sub(r"\.(rlib|rmeta|so|dylib|dll|a|lib|exe|wasm)$", "", name) + ".d") for name in part["filenames"]}
        # Of a proc-macro crate Cargo keeps only the compiler's own list: libmac-1a2b.so belongs to mac-1a2b.d.
        lists = [p for p in lists if p.is_file()] or [p for p in (q.with_name(re.sub("^lib", "", q.name)) for q in lists) if p.is_file()]
        if not lists:
            errors.append(f"Cargo did not say which files {part['target']['name']} is made of")
        for path in lists:
            text = path.read_text(encoding="utf-8").replace("\\ ", "\0")
            found |= {(folder / name.replace("\0", " ")).resolve() for row in text.splitlines() for name in row.partition(": ")[2].split()}
    return found, errors


def test_release(run: Run, label: str, folder: Path, everything: list, packages: list) -> list:
    """The release build is what ships, so it must pass the same tests."""
    argv = ["cargo", "test", "--release", *everything]
    hint = "note: debug_assert! is off in the release build; a test that needs it gets #[cfg(debug_assertions)]"
    errors = built_with(run, f"{label} release build", [*argv, "--no-run"], folder, packages, {
        "overflow_checks": "the release build would wrap around on overflow; put 'overflow-checks = true' under [profile.release] in Cargo.toml",
    })
    failed = run.command(f"{label} release tests", argv, folder)
    return errors + failed + ([hint] if failed and "did not panic" in run.output else [])


def read_metadata(output: str) -> list:
    """The packages. Cargo may print warnings on the lines before the JSON."""
    return json.loads(next((row for row in output.splitlines() if row.startswith("{")), '{"packages": []}'))["packages"]


def lint(run: Run, label: str, folder: Path, files: list, everything: list) -> list:
    """Project settings may add lints. Those that are on by default always count, whatever Cargo.toml or clippy.toml says."""
    errors = run.command(f"{label} lints", ["clippy-driver", "-W", "help"], folder)
    rustc, lints, groups = read_lints(run.output)
    if errors or len(rustc) < 50 or "clippy::all" not in groups or "clippy::style" not in groups:
        return errors or ["cannot read which lints are on by default from 'clippy-driver -W help'"]
    argv = ["cargo", "clippy", *everything, "--all-targets", "--", "-W", "clippy::all", *(x for n in rustc for x in ("-W", n)), "-D", "warnings"]
    errors = check_suppressions(folder, files, lints, groups) + run.command(f"{label} lint", argv, folder)
    if any(re.search(r"(^|/)\.?clippy\.toml$", path) for path in repo_files(run.root)):
        empty = run.fresh_dir(f"{label} no clippy settings")
        # Keep what is harmless. Lints outside the default set belong to the project and were judged with its own settings.
        kept = [row for path in (folder / "clippy.toml", folder / ".clippy.toml") if path.is_file()
                for row in path.read_text(encoding="utf-8").splitlines() if re.match(r"\s*(msrv|allow-[\w-]+-in-tests)\s*=", row)]
        (empty / "clippy.toml").write_text("\n".join(kept) + "\n", encoding="utf-8")
        split = argv.index("--") + 1
        others = [x for group in ("pedantic", "nursery", "restriction", "cargo") for x in ("-A", f"clippy::{group}")]
        errors += run.command(f"{label} lint without clippy.toml", [*argv[:split], *others, *argv[split:]], folder, {"CLIPPY_CONF_DIR": str(empty)})
    return errors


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
    files = owned_files(run.root, name, cfg, EXTENSIONS)
    if cfg["tier"] != "light":
        run.record(f"{label}: format", run.command(f"{label} format", [
            "cargo", "fmt", "--all", "--check", "--", "--config", "disable_all_formatting=false"], folder), "cargo fmt")
        run.record(f"{label}: lint", lint(run, label, folder, files, everything), "Clippy")

    tool, missing, note = scanner("cargo-llvm-cov")
    lcov = run.fresh_dir(f"{label} reports") / "lcov.info"
    # --no-cfg-coverage: otherwise code marked cfg(not(coverage)) would vanish from the measurement.
    argv = ["cargo", "llvm-cov", *everything, "--no-cfg-coverage", "--lcov", "--output-path", str(lcov)] if tool else [
        "cargo", "test", *everything]
    errors = run.command(f"{label} metadata", ["cargo", "metadata", "--no-deps", "--locked", "--format-version", "1"], folder)
    packages = [] if errors else read_metadata(run.output)
    errors = errors or built_with(run, f"{label} test settings", ["cargo", "check", "--profile", "test", "--all-targets", *everything], folder, packages, {
        "overflow_checks": "overflow-checks must stay on in [profile.dev] and [profile.test]",
        "debug_assertions": "debug-assertions must stay on in [profile.dev] and [profile.test]"})
    before = fingerprint(run.root)
    errors += run.command(f"{label} tests", argv, folder, out=lcov.parent)
    output = run.output
    errors += test_release(run, label, folder, everything, packages)
    shipped = run.output
    product, problems = product_files(run, label, folder, everything, packages)
    targets = [(Path(t["src_path"]).resolve(), "custom-build" in t["kind"]) for p in packages for t in p["targets"]]
    scripts = {path for path, script in targets if script and path.name == "build.rs"} - {path for path, script in targets if not script}
    errors += problems + [f"{path}: the product uses this file, so it belongs in src/" for path in files
                          if "/src/" not in "/" + path and (folder / path).resolve() in product - scripts]
    errors += judge_ran(folder, files, packages, read_ran(output) | read_ran(shipped))
    if not errors:  # and in each of the two builds, unless the test itself says #[cfg(debug_assertions)]
        errors += judge_ran(folder, files, packages, read_ran(output), " in the test build")
        errors += judge_ran(folder, files, packages, read_ran(shipped), " in the release build")
    libraries = [t for p in packages for t in p["targets"] if LIBRARY & set(t["kind"])]
    if tool and any(t["doctest"] for t in libraries):  # cargo llvm-cov leaves the examples in the documentation out
        errors += run.command(f"{label} doc tests", ["cargo", "test", "--doc", *everything], folder)
        output += run.output
    for path in {p for t in libraries if not t["doctest"] for p in walk(Path(t["src_path"]))}:
        if has_doc_tests(path.read_text(encoding="utf-8")):
            errors.append(f"{os.path.relpath(path, folder.resolve())}: doctest = false hides its examples from the tests")
    errors += rewritten(run.root, before)
    counts = [tuple(map(int, m)) for m in RESULT.findall(output)]
    passed, failed, ignored = (sum(c[i] for c in counts) for i in range(3))
    again = [tuple(map(int, m)) for m in RESULT.findall(shipped)]
    totals = {"run": passed + failed, "failed": failed, "skipped": max(ignored, sum(c[2] for c in again))}
    if any(c[1] for c in again):
        errors.insert(0, f"{sum(c[1] for c in again)} test(s) failed in the release build")
    run.record(f"{label}: tests", judge_tests(totals, cfg["tier"]) + errors, f"{totals['run']} ran, {sum(c[0] + c[1] for c in again)} in the release build")
    if cfg["tier"] == "light":
        return
    if not tool:
        run.record(f"{label}: coverage", missing, note)
    elif not lcov.exists():
        run.record(f"{label}: coverage", ["no coverage report was produced"])
    else:
        run.record(f"{label}: coverage", *judge_lcov(
            folder, files, lcov.read_text(encoding="utf-8"), cfg["coverage"]))
