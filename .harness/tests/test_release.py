"""Tests for release.py and release.yml. HARNESS_E2E=rust also builds, installs and starts a real product; any stack."""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gate  # noqa: E402
from test_gate import E2E, ROOT  # noqa: E402

import release  # noqa: E402

WORKFLOW = ROOT / ".github/workflows/release.yml"
SHA = "a" * 40


def gate_run(**more):
    return {"head_sha": SHA, "head_branch": "main", "event": "push", "run_number": 5, "status": "completed", "conclusion": "success", **more}


def cargo(programs=("demo",)):
    """Stands in for Cargo, which not every machine has."""
    return mock.patch.object(release, "read_cargo", lambda folder: {"programs": list(programs)})


def jobs(text):
    """{job: its text}, without comments."""
    text = re.sub(r"(^|\s)#.*$", "", text[text.index("\njobs:\n") + 7:], flags=re.M)
    parts = re.split(r"^  ([\w-]+):$", text, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


class Tags(unittest.TestCase):
    def test_only_three_plain_numbers(self):
        self.assertEqual(release.version_in("v1.20.3"), "1.20.3")
        for tag in ("1.2.3", "v1.2", "v1.2.3.4", "v01.2.3", "v1.2.3-rc1", "v1.2.3\n", "v1.2.3 --draft=false", "", "v1.2.x", "v1.2.٣"):
            with self.assertRaises(release.Refuse, msg=tag):
                release.version_in(tag)

    def test_the_gate_must_have_passed_on_main(self):
        for runs, reason in (([], "never ran"), ([gate_run(head_sha="b" * 40)], "never ran"), ([gate_run(head_branch="feat/x")], "never ran"),
                             ([gate_run(event="pull_request")], "never ran"), ([gate_run(status="in_progress", conclusion=None)], "still running"),
                             ([gate_run(conclusion="cancelled")], "'cancelled'"), ([gate_run(), gate_run(run_number=6, conclusion="failure")], "'failure'")):
            self.assertIn(reason, "\n".join(release.judge_runs(runs, SHA)), runs)
        self.assertEqual(release.judge_runs([gate_run(conclusion="failure"), gate_run(run_number=6, event="schedule")], SHA), [])


class Check(test_gate.Project):
    def setUp(self):
        super().setUp()
        self.env.update({f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))})
        self.commit("one")
        self.sh("git", "update-ref", "refs/remotes/origin/main", "HEAD")

    def commit(self, text):
        self.write("a.txt", text)
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-qm", text)

    def refused(self, tagged=True):
        with self.assertRaises(release.Refuse) as caught:
            release.check_commit(self.dir, "v1.2.3", tagged)
        return str(caught.exception)

    def test_the_commit(self):
        self.assertIn("does not exist", self.refused())
        self.assertRegex(release.check_commit(self.dir, "v1.2.3", False), r"^[0-9a-f]{40}$")  # a dry run needs no tag
        self.sh("git", "tag", "-a", "v1.2.3", "-m", "x")
        release.check_commit(self.dir, "v1.2.3", True)
        self.commit("two")
        self.assertIn("names another commit", self.refused())
        self.assertIn("names another commit", self.refused(tagged=False))
        self.sh("git", "tag", "-f", "v1.2.3")
        self.assertIn("not on main", self.refused())

    def test_notes(self):
        with self.assertRaises(release.Refuse):
            release.release_notes(self.dir, "1.2.3")
        self.write("CHANGELOG.md", "# C\n\n## 1.2.30\n\nwrong\n\n## 1.2.3 - 2026-12-30\n\n- Right.\n\n### Fixed\n- More.\n\n## 1x2x3\n\nold\n")
        self.assertEqual(release.release_notes(self.dir, "1.2.3"), "- Right.\n\n### Fixed\n- More.\n")
        for text in ("## 1.2.3\n\n## 1.2.2\n\n- x\n", "## 1.2.3\n- a\n## 1.2.3\n- b\n"):
            self.write("CHANGELOG.md", text)
            with self.assertRaises(release.Refuse, msg=text):
                release.release_notes(self.dir, "1.2.3")

    def test_jobs(self):
        self.configure("  api: rust\n  web: javascript\n  later: java\n")
        self.write("api/src/main.rs", "fn main() {}\n")
        self.write("web/src/a.js", "\n")
        self.write("api/smoke-test.sh", "")
        with cargo(), self.assertRaisesRegex(release.Refuse, "web/smoke-test.sh is missing"):
            release.plan(self.dir)
        self.write("web/smoke-test.sh", "")
        with cargo():
            builds, tests = release.plan(self.dir)
        self.assertEqual([(b["folder"], b["runner"]) for b in builds], [("api", "ubuntu-latest"), ("api", "macos-latest"), ("web", "ubuntu-latest")])
        self.assertEqual([(t["artifact"], t["runner"]) for t in tests],
                         [("release-0-rust-linux-x86_64", "ubuntu-latest"), ("release-0-rust-macos-arm64", "macos-latest"),
                          ("release-1-javascript-linux-x86_64", "ubuntu-latest"), ("release-1-javascript-linux-x86_64", "macos-latest")])
        self.assertEqual(len({t["tested"] for t in tests}), 4)
        with cargo(programs=()):  # a library gives the same file everywhere, so it is built once
            builds, tests = release.plan(self.dir)
        self.assertEqual(([b["runner"] for b in builds[:-1]], [t["runner"] for t in tests[:2]]), (["ubuntu-latest"], ["ubuntu-latest", "macos-latest"]))

    def test_every_profile_can_be_built(self):
        self.assertEqual(set(release.BUILD), {*release.gate.PROFILES, "source"})


class Files(test_gate.Project):
    def setUp(self):
        super().setUp()
        self.configure("  .: rust\n")
        self.write("src/main.rs", "fn main() {}\n")
        self.write("smoke-test.sh", "")
        self.write("CHANGELOG.md", "## 1.2.3\n\n- Good.\n")
        patched = cargo()
        patched.start()
        self.addCleanup(patched.stop)
        for job in release.plan(self.dir)[1]:
            file = self.dir / f"built/{job['artifact']}/{job['artifact']}.tar.gz"
            self.write(str(file.relative_to(self.dir)), job["name"])
            self.write(f"built/{job['tested']}/{job['tested']}", json.dumps({file.name: release.digest(file)}))

    def assemble(self):
        shutil.rmtree(self.dir / "out", ignore_errors=True)
        release.cmd_assemble(self.dir, "v1.2.3", self.dir / "built", self.dir / "out")

    def test_ships_only_what_was_tested(self):
        name = "release-0-rust-macos-arm64"
        self.write(f"built/{name}/{name}.tar.gz", "changed after its test")
        with self.assertRaisesRegex(release.Refuse, "not the ones its smoke test started"):
            self.assemble()
        self.setUp()
        tested = release.tested_name(name, "macos-arm64")
        (self.dir / "built" / tested / tested).unlink()
        with self.assertRaisesRegex(release.Refuse, "not the ones its smoke test started"):
            self.assemble()
        (self.dir / "built" / tested).rmdir()
        with self.assertRaisesRegex(release.Refuse, "expected the builds"):
            self.assemble()

    def test_several_archives_do_not_overwrite_each_other(self):
        for name in ("a-1", "b-1"):
            (self.dir / name).write_text(name)
            release.pack(self.dir / f"{name}.crate", "top", [self.dir / name])
        for files, wanted in ((["a-1", "b-1"], {"a-1/a-1", "b-1/b-1"}), (["a-1"], {"a-1"})):
            app = self.dir / f"app{len(files)}"
            app.mkdir()
            release.install_files(None, self.dir, [self.dir / f"{n}.crate" for n in files], app, app)
            self.assertEqual({str(p.relative_to(app)) for p in app.rglob("*") if p.is_file()}, wanted)

    def test_a_server_left_running_does_not_block(self):
        self.write("s.sh", "sleep 77 &\necho started $!\n")
        start = time.time()
        ok, out = release.run_smoke(self.dir / "s.sh", self.dir, self.dir, self.dir)
        self.assertTrue(ok, out)
        self.assertLess(time.time() - start, 30)
        time.sleep(0.3)
        self.assertNotIn("sleep 77", subprocess.run(["ps", "-o", "command=", "-p", out.split()[-1]], capture_output=True, text=True).stdout)

    def test_checksums(self):
        self.assemble()
        rows = (self.dir / "out/files/SHA256SUMS").read_text().splitlines()
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row.split("  ")[0], release.digest(self.dir / "out/files" / row.split("  ")[1]))
        self.assertEqual((self.dir / "out/notes.md").read_text(), "- Good.\n")

    def test_refuses_what_it_did_not_expect(self):
        name = "release-0-rust-macos-arm64"
        for path in (f"built/{name}/-draft=false", "built/release-9-extra/x", f"built/{name}/SHA256SUMS", f"built/{name}/a b",
                     f"built/{name}/release-0-rust-linux-x86_64.tar.gz"):
            self.write(path, "")
            proof = self.dir / "built" / release.tested_name(name, "macos-arm64") / release.tested_name(name, "macos-arm64")
            good = proof.read_text()
            if "extra" not in path:  # tested, and still refused
                proof.write_text(json.dumps({**json.loads(good), Path(path).name: release.digest(self.dir / path)}))
            with self.assertRaises(release.Refuse, msg=path):
                self.assemble()
            (self.dir / path).unlink()
            proof.write_text(good)
            if "extra" in path:
                (self.dir / path).parent.rmdir()
        (self.dir / f"built/{name}/{name}.tar.gz").unlink()
        proof.write_text("{}")
        with self.assertRaisesRegex(release.Refuse, "made no file"):
            self.assemble()
        (self.dir / f"built/{name}").rmdir()
        with self.assertRaisesRegex(release.Refuse, "expected the builds"):
            self.assemble()

    def test_archives_cannot_write_elsewhere(self):
        for name, link in (("top/../../evil", ""), ("top/link", "/etc")):
            with tarfile.open(self.dir / "x.tar.gz", "w:gz") as tar:
                info = tarfile.TarInfo(name)
                if link:
                    info.type, info.linkname = tarfile.SYMTYPE, link
                tar.addfile(info, io.BytesIO())
            (self.dir / "app").mkdir(exist_ok=True)
            with self.assertRaises(release.Refuse):
                release.unpack(self.dir / "x.tar.gz", self.dir / "app")

    def test_the_smoke_test_sees_no_github_token(self):
        self.write("s.sh", "env\n")
        os.environ["GITHUB_X"] = os.environ["GH_TOKEN"] = "hidden-value"
        self.addCleanup(lambda: [os.environ.pop(k) for k in ("GITHUB_X", "GH_TOKEN")])
        ok, out = release.run_smoke(self.dir / "s.sh", self.dir, self.dir, self.dir)
        self.assertTrue(ok, out)
        self.assertNotIn("hidden-value", out)


class ReleaseWorkflow(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text()
        self.jobs = jobs(self.text)

    def test_only_the_draft_job_may_write_and_it_runs_nothing_of_the_project(self):
        self.assertEqual([name for name, text in self.jobs.items() if ": write" in text], ["draft"])
        self.assertNotIn(": write", self.text[:self.text.index("\njobs:\n")])
        draft = self.jobs["draft"]
        self.assertEqual(re.findall(r"uses: (\S+)@", draft), ["actions/download-artifact"])
        self.assertNotRegex(draft, r"checkout|\.harness|python|bash ")
        self.assertIn("github.event_name == 'push'", draft)
        self.assertRegex(draft, r"gh release create .*--draft .*--verify-tag|gh release create .*--draft --verify-tag")
        self.assertNotIn("environment:", self.text)

    def test_the_draft_needs_every_other_job(self):
        self.assertIn("needs: [check, gate, build, smoke]", self.jobs["assemble"])
        self.assertIn("needs: [check, assemble]", self.jobs["draft"])
        self.assertNotRegex(self.text, r"always\(\)|!cancelled|continue-on-error")

    def test_downloads_keep_artifacts_apart(self):
        """Merged, one could overwrite another. Builds alone may be a single match, which gets no folder."""
        self.assertNotIn("merge-multiple", self.text)
        steps = [s for s in re.split(r"\n {6}- ", self.text) if "download-artifact@" in s]
        self.assertEqual([s for s in steps if "pattern:" in s], [s for s in steps if 'pattern: "*release-*"\n' in s])
        self.assertEqual(len([s for s in steps if "pattern:" in s]), 1)

    def test_input_reaches_the_shell_only_as_a_variable(self):
        for script in re.findall(r"run: (?:\|\n((?: {10}.*\n|\n)+)|(.*))", self.text):
            self.assertNotIn("${{", "".join(script))

    def test_macos_only_for_releases(self):
        for path in WORKFLOW.parent.glob("*.yml"):
            if path != WORKFLOW:
                self.assertNotIn("macos", path.read_text(), path.name)

    def test_the_draft_script(self):
        script = re.sub(r"^ {10}", "", self.text[self.text.rindex("run: |\n") + 7:], flags=re.M)
        gh = ('#!/usr/bin/env python3\nimport os, sys\nopen(os.environ["CALLS"], "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
              'if sys.argv[1] == "api": print(os.environ["TAGGED"])\n'
              'if sys.argv[1:3] == ["release", "view"]: sys.exit(os.environ["VIEW"] or 0)\n')
        for case, more, spoil, created in (("good", {}, "", True), ("moved", {"TAGGED": "b" * 40}, "", False),
                                           ("exists", {"VIEW": ""}, "", False), ("no answer", {"VIEW": "HTTP 502"}, "", False), ("changed", {}, "x", False)):
            place = Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, place, ignore_errors=True)
            (place / "bundle/files").mkdir(parents=True)
            (place / "bundle/files/a.tgz").write_text("a")
            (place / "bundle/files/SHA256SUMS").write_text(f"{release.digest(place / 'bundle/files/a.tgz')}  a.tgz\n")
            (place / "bundle/files/a.tgz").write_text("a" + spoil)
            (place / "gh").write_text(gh)
            (place / "gh").chmod(0o755)
            if not shutil.which("sha256sum"):
                (place / "sha256sum").write_text('#!/bin/sh\nexec shasum -a 256 -c "$3"\n')
                (place / "sha256sum").chmod(0o755)
            env = {"PATH": f"{place}:{os.environ['PATH']}", "CALLS": str(place / "calls"), "TAG": "v1.2.3", "GH_REPO": "a/b",
                   "COMMIT": SHA, "TAGGED": SHA, "VIEW": "release not found", **more}
            done = subprocess.run(["bash", "-e", "-c", script], cwd=place, env=env, capture_output=True, text=True)
            calls = (place / "calls").read_text() if (place / "calls").exists() else ""
            self.assertEqual((done.returncode == 0, "release create v1.2.3 --draft" in calls), (created, created), case + done.stderr)


class RealRelease(test_gate.Project):
    """Builds, installs and starts a small product, then plants a wrong version, a broken product and a useless smoke test."""

    def release(self, tag="v1.2.3"):
        return self.sh(sys.executable, "-I", ".harness/release.py", "try", tag)

    def outcomes(self, stack, smoke, path):
        self.configure(f"  .: {stack}\n")
        self.write("CHANGELOG.md", "## 1.2.3\n\n- First.\n\n## 1.2.4\n\n- Next.\n")
        self.write("smoke-test.sh", "mkdir made-by-the-test\n" + smoke)  # fails the second time if the folder is not new
        done = self.release()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("tested  ", done.stdout)
        done = self.release("v1.2.4")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("but the tag says '1.2.4'", done.stderr)
        good = (self.dir / path).read_text()
        self.assertIn("42", good)
        self.write(path, good.replace("42", "41"))
        done = self.release()
        self.assertIn("smoke-test.sh failed", done.stderr, done.stdout)
        self.write(path, good)
        self.write("smoke-test.sh", "true\n")
        self.assertIn("proves nothing", self.release().stderr)

    def refuses(self, reason):
        done = self.release()
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(reason, done.stderr)

    @unittest.skipUnless("rust" in E2E, "set HARNESS_E2E=rust")
    def test_rust(self):
        self.write("Cargo.toml", '[package]\nname = "demo"\nversion = "1.2.3"\nedition = "2024"\n')
        self.write("rust-toolchain.toml", '[toolchain]\nchannel = "1.100.1"\n')
        self.write("src/main.rs", 'fn main() {\n    println!("hello 42");\n}\n')
        self.sh("cargo", "generate-lockfile")
        self.outcomes("rust", "./demo | grep 'hello 42'\n", "src/main.rs")
        package = '[package]\nname = "%s"\nversion = "0.0.9"\nedition = "2024"\npublish = %s\n'
        project = (self.dir / "Cargo.toml").read_text()
        self.write("Cargo.toml", project + '[workspace]\nmembers = ["xtask", "plug"]\n')
        self.write("xtask/Cargo.toml", package % ("xtask", "false"))
        self.write("xtask/src/main.rs", "fn main() {}\n")
        self.write("plug/Cargo.toml", package % ("plug", "false") + '[lib]\ncrate-type = ["cdylib"]\n')
        self.write("plug/src/lib.rs", "")
        self.write("smoke-test.sh", "test ! -e xtask\n./demo | grep 'hello 42'\n")
        self.sh("cargo", "generate-lockfile")
        done = self.release()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("not shipped on their own: ", done.stdout)
        self.write("plug/Cargo.toml", (self.dir / "plug/Cargo.toml").read_text().replace("publish = false\n", ""))
        self.refuses("cannot ship a cdylib")
        self.write("plug/Cargo.toml", package % ("plug", "false"))
        self.write("xtask/Cargo.toml", (package % ("xtask", "false")).replace("publish = false\n", ""))
        self.refuses("Cargo.toml of xtask says version '0.0.9'")
        self.write("Cargo.toml", project)
        self.sh("cargo", "generate-lockfile")
        self.write("src/lib.rs", "pub fn two() -> i32 {\n    2\n}\n")
        (self.dir / "src/main.rs").unlink()
        self.sh("git", "add", "-A")
        self.sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x")
        self.write("smoke-test.sh", "grep two src/lib.rs\n")
        self.sh("git", "add", "-A")
        self.sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "y")
        done = self.release()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("demo-1.2.3.crate", done.stdout)

    @unittest.skipUnless("python" in E2E, "set HARNESS_E2E=python")
    def test_python(self):
        self.write("pyproject.toml", '[build-system]\nrequires = ["setuptools>=68"]\nbuild-backend = "setuptools.build_meta"\n'
                   '[project]\nname = "demo"\nversion = "1.2.3"\n[project.scripts]\ndemo = "demo:main"\n'
                   '[project.optional-dependencies]\ndev = ["pytest", "pytest-cov", "ruff", "setuptools>=68"]\n')
        shutil.copy(ROOT / ".harness/tests/python-lock.txt", self.dir / "requirements-dev.txt")
        self.write("src/demo/__init__.py", 'def main():\n    print("hello 42")\n')
        self.outcomes("python", "demo | grep 'hello 42'\n", "src/demo/__init__.py")
        self.write("smoke-test.sh", "demo | grep 'hello 42'\n")
        self.write("src/demo/__init__.py", 'import pluggy\n\n\ndef main():\n    print("hello 42", pluggy.__version__)\n')
        self.refuses("smoke-test.sh failed")  # only the dev extra brings pluggy, so users would not have it
        project = (self.dir / "pyproject.toml").read_text()
        self.write("pyproject.toml", project.replace('version = "1.2.3"', 'version = "1.2.3"\ndependencies = ["pluggy"]'))
        done = self.release()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    @unittest.skipUnless("java" in E2E, "set HARNESS_E2E=java")
    def test_java(self):
        self.write("pom.xml", test_gate.POM.replace("<version>1</version>", "<version>1.2.3</version>", 1))
        self.write("src/main/java/demo/App.java", "package demo;\n\npublic class App {\n  public static void main(String[] args) {\n"
                   '    System.out.println("hello 42");\n  }\n}\n')
        self.outcomes("java", "java -cp demo-1.2.3.jar demo.App | grep 'hello 42'\n", "src/main/java/demo/App.java")
        parent = ('<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion><groupId>demo</groupId>'
                  '<artifactId>all</artifactId><version>1.2.3</version><packaging>pom</packaging><modules><module>app</module></modules></project>')
        self.write("app/pom.xml", (self.dir / "pom.xml").read_text())
        (self.dir / "src").rename(self.dir / "app/src")
        self.write("pom.xml", parent)
        self.write("smoke-test.sh", "java -cp demo-1.2.3.jar demo.App | grep 'hello 42'\n")
        done = self.release()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.write("app/pom.xml", (self.dir / "app/pom.xml").read_text().replace("<version>1.2.3</version>", "<version>9.9.9</version>", 1))
        self.refuses("pom.xml of demo says version '9.9.9'")

    @unittest.skipUnless("javascript" in E2E, "set HARNESS_E2E=javascript")
    def test_javascript(self):
        self.write("package.json", json.dumps({"name": "demo", "version": "1.2.3", "type": "module", "bin": {"demo": "src/demo.js"}, "files": ["src"]}))
        self.write("src/demo.js", '#!/usr/bin/env node\nconsole.log("hello 42");\n', executable=True)
        self.sh("npm", "install", "--package-lock-only")
        self.outcomes("javascript", "demo | grep 'hello 42'\n", "src/demo.js")
        self.write("package.json", json.dumps({**json.loads((self.dir / "package.json").read_text()), "workspaces": ["a"]}))
        self.refuses("npm workspaces")


if __name__ == "__main__":
    unittest.main()
