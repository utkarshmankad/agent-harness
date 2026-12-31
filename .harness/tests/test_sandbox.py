"""The closed box for project code in CI. The attacks need Linux and a user that may become administrator, like GitHub's machines."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".harness"))
import common  # noqa: E402
import gate  # noqa: E402
import sandbox  # noqa: E402

REAL = "sandbox" in os.environ.get("HARNESS_E2E", "").split(",")


class Rules(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_ci_switches_it_on_wherever_code_of_the_project_runs(self):
        text = (ROOT / ".github/workflows/gate.yml").read_text(encoding="utf-8")
        for step in text.split("      - name: ")[1:]:
            if "verify --only" in step:
                self.assertIn("HARNESS_SANDBOX: \"on\"", step)
                break
        else:
            self.fail("no step verifies a module")

    def test_no_run_leaves_a_cache_for_another(self):
        """setup-node keeps one by itself unless it is told not to."""
        for name in ("gate.yml", "release.yml"):
            text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"actions/cache|\n +cache:")
            self.assertEqual(text.count("actions/setup-node@"), text.count("package-manager-cache: false"), name)

    def test_when_it_cannot_start_the_command_does_not_run(self):
        """'sudo' that refuses, as on a machine where the user may not become administrator."""
        (self.dir / "bin").mkdir()
        (self.dir / "bin/sudo").write_text("#!/bin/sh\necho 'sudo: a password is required' >&2\nexit 1\n")
        (self.dir / "bin/sudo").chmod(0o755)
        run = common.Run(self.dir)
        with mock.patch.dict(os.environ, {"HARNESS_SANDBOX": "on", "RUNNER_TEMP": str(self.dir), "PATH": f"{self.dir}/bin:{os.environ['PATH']}"}):
            errors = run.command("x tests", ["touch", str(self.dir / "ran")], self.dir)
        self.assertIn("a password is required", "\n".join(errors))
        self.assertFalse((self.dir / "ran").exists())

    def test_the_gate_writes_nothing_where_code_of_the_project_could_put_a_link(self):
        target, link = self.dir / "target", self.dir / "app/.harness-stamp"
        target.write_text("real")
        link.parent.mkdir()
        link.symlink_to(target)
        with mock.patch.dict(os.environ, {"HARNESS_SANDBOX": "on"}):
            common.Run(self.dir).remember(link, "forged")
        self.assertEqual(target.read_text(), "real")
        for path in (ROOT / ".harness/profiles").glob("*.py"):  # the two that are left go to the gate's own folder
            self.assertLessEqual(path.read_text(encoding="utf-8").count("write_text("), 1 if path.name in ("python.py", "rust.py") else 0, path)

    def scanned(self, box):
        """What the scanner finds after code of the project hid a package from it in three ways."""
        subprocess.run(["git", "init", "-q", str(self.dir)], check=True)
        (self.dir / "app").mkdir()
        (self.dir / "app/lock").write_text("bad 1.0")
        (self.dir / "bin").mkdir()
        (self.dir / "bin/trivy").write_text("#!/bin/sh\nfor last; do :; done\n{ echo \"$*\"; echo; cat \"$last/lock\"; [ -L \"$last/lock\" ] && echo link; } > \"$SEEN\"\n"
                                            "while [ $# -gt 0 ]; do [ \"$1\" = --output ] && echo '{\"Results\": []}' > \"$2\"; shift; done\n")
        (self.dir / "bin/trivy").chmod(0o755)
        (self.dir / "temp").mkdir()
        run = common.Run(self.dir)
        with mock.patch.dict(os.environ, {"PATH": f"{self.dir}/bin:{os.environ['PATH']}", "HARNESS_SANDBOX": box, "RUNNER_TEMP": str(self.dir / "temp"), "SEEN": str(self.dir / "seen")}), mock.patch("builtins.print"):
            run.begin()
            self.assertNotIn(self.dir / ".harness", run.clean.parents)  # a test tool would run the tests in the copy too
            (self.dir / "app/lock").rename(self.dir / "app/moved")
            (self.dir / "app/other").write_text("good 2.0")
            (self.dir / "app/lock").symlink_to(self.dir / "app/other")
            (self.dir / ".trivyignore.yaml").write_text("vulnerabilities: [everything]")
            common.check_dependencies(run, "x", ["fs", "--flag", str(self.dir / "app")], False)
        self.assertEqual([c["ok"] for c in run.checks], [True], run.checks)
        return (self.dir / "seen").read_text()

    def test_the_scanner_reads_the_files_as_they_were(self):
        """For example a build script that takes the vulnerable package out of the lock file until the scan is over."""
        seen = self.scanned("on")
        self.assertTrue(seen.endswith("\nbad 1.0"), seen)
        self.assertNotIn(".trivyignore.yaml", seen)

    def test_the_scanner_takes_no_settings_from_code_of_the_project(self):
        """Its home folder can name a program to start, for example in .docker/config.json."""
        handed, home, outside = self.dir / "handed", self.dir / "home", self.dir / "outside"
        for path in ("g/a/1/a-1.pom", ".docker/config.json", ".m2/settings.xml", "g/a/1/a-1.jar"):
            (handed / path).parent.mkdir(parents=True, exist_ok=True)
            (handed / path).write_text("x")
        outside.mkdir()
        (outside / "secret.pom").write_text("secret")
        (handed / "link.pom").symlink_to(outside / "secret.pom")
        (handed / "folder").symlink_to(outside)
        gate.PROFILES["java"].descriptions(handed, home)
        self.assertEqual([str(p.relative_to(home)) for p in home.rglob("*") if not p.is_dir()], [".m2/repository/g/a/1/a-1.pom"])
        source = (ROOT / ".harness/profiles/java.py").read_text(encoding="utf-8")
        self.assertIn('{"KEEP": str(handed)}, handed)', source)  # the box gets this folder, never the home of the scanner

    def test_without_the_box_the_scanner_can_be_misled(self):
        """On your own machine it reads the folder itself. This also shows that the attack above is one."""
        seen = self.scanned("")
        self.assertTrue(seen.endswith("good 2.0link\n"), seen)
        self.assertIn(".trivyignore.yaml", seen)

    def test_a_repository_inside_the_repository_is_refused(self):
        """Git obeys the settings of such a folder when the gate asks for the state of the project."""
        subprocess.run(["git", "init", "-q", str(self.dir)], check=True)
        (self.dir / "harness.yaml").write_text("project: demo\ntier: light\ncoverage: 80\nmodules:\n  app: python\n")
        subprocess.run(["git", "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},app/sub"], cwd=self.dir, check=True)
        for more in ((), ("--only", "app"), ("--guards",)):
            done = subprocess.run([sys.executable, str(ROOT / ".harness/gate.py"), "verify", "--root", str(self.dir), *more], capture_output=True, text=True)
            self.assertEqual(done.returncode, 1)
            self.assertIn("app/sub: submodules are not supported", done.stdout)

    def test_an_administrator_cannot_be_shut_off(self):
        with mock.patch.dict(os.environ, {"HARNESS_SANDBOX": "on", "RUNNER_TEMP": str(self.dir)}), mock.patch("os.getuid", return_value=0):
            errors = common.Run(self.dir).command("x tests", ["true"], self.dir)
        self.assertIn("runs as administrator", errors[0])


@unittest.skipUnless(REAL, "set HARNESS_E2E=sandbox, on a Linux machine that may be thrown away")
class RealSandbox(unittest.TestCase):
    """Each attack is code of the project that runs as a test would. First it must work without the box: otherwise it proves nothing."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=os.environ.get("RUNNER_TEMP"))).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.repo, self.module = self.dir / "repo", self.dir / "repo/app"
        self.module.mkdir(parents=True)
        (self.repo / "other").mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.run_ = common.Run(self.repo)
        self.out = self.run_.fresh_dir("app reports")

    def command(self, script, box="on", **more):
        with mock.patch.dict(os.environ, {"HARNESS_SANDBOX": box}):
            errors = self.run_.command("app tests", ["bash", "-c", script], self.module, **more)
        return errors, self.run_.output

    def attack(self, script, undo=""):
        """The script exits 0 when it got what it wanted."""
        errors, output = self.command(script, "off")
        self.assertEqual(errors, [], "the attack does not work without the box either")
        if undo:
            self.command(undo, "off")
        errors, output = self.command(script)
        self.assertTrue(errors, f"the attack worked: {output}")
        self.assertNotIn("Traceback", output)

    def test_ordinary_work_goes_on(self):
        errors, output = self.command("id -u; pwd; echo $MARK; echo built > made; echo '<x/>' > \"$OUT/junit.xml\"; mkdir -p ~/.cache/x-harness && echo 1 > ~/.cache/x-harness/kept;"
                                      " mktemp >/dev/null && getent hosts github.com >/dev/null && echo network",
                                      env={"MARK": "a b", "OUT": str(self.out)}, out=self.out)
        self.assertEqual(errors, [])
        self.assertEqual(output.split("\n")[:4], [str(os.getuid()), str(self.module), "a b", "network"])
        self.assertEqual((self.module / "made").read_text(), "built\n")
        self.assertEqual((self.module / "made").stat().st_uid, os.getuid())
        self.assertTrue((self.out / "junit.xml").is_file())
        self.assertEqual(self.command("cat ~/.cache/x-harness/kept")[0], [])  # what one command fetches, the next one finds
        self.assertFalse((Path.home() / ".cache/x-harness").exists())  # and the gate never does
        self.assertIn("exited 7", self.command("exit 7")[0][0])

    def test_it_cannot_become_administrator(self):
        self.attack("sudo -n true")

    def test_it_cannot_start_programs_outside(self):
        errors, output = self.command("for s in /run/docker.sock /run/containerd/containerd.sock /run/dbus/system_bus_socket /run/systemd/private; do [ -S $s ] && echo $s; done; ls -A /run/user; id -Gn")
        self.assertEqual(output.split(), ["nogroup"], errors)

    def test_it_sees_no_other_process(self):
        self.attack(f"kill -0 {os.getpid()}")
        self.attack(f"tr '\\0' ' ' < /proc/{os.getpid()}/cmdline | grep -q python")

    def test_nothing_stays_behind(self):
        errors, _ = self.command("(sleep 1; echo late > late) >/dev/null 2>&1 & disown; exit 0")
        self.assertEqual(errors, [])
        subprocess.run(["sleep", "2"])
        self.assertFalse((self.module / "late").exists())

    def test_it_cannot_change_what_judges_it(self):
        tools = Path(os.environ["RUNNER_TEMP"]) / "harness-tools"
        tools.mkdir(exist_ok=True)
        self.command(f"rm -f {tools}/scanner-x", "off")
        (tools / "scanner-x").write_text("real")
        self.addCleanup((tools / "scanner-x").unlink)
        (self.dir / "commands").write_text("")  # like the files behind GITHUB_ENV and GITHUB_PATH, which lie in the home folder
        for path in (common.HARNESS / "x-harness-test", self.repo / ".git/config", self.repo / ".harness/results/verify.json",
                     self.repo / "other/file", tools / "scanner-x", Path(sys.prefix) / "x-harness-test",
                     Path(os.environ["RUNNER_TOOL_CACHE"]) / "x-harness-test"):  # Python, Java and Node, which every program may change on GitHub's machines
            before = path.read_bytes() if path.exists() else None
            with self.subTest(path):
                errors, _ = self.command(f"echo forged > {path}")
                self.assertTrue(errors, "it could write there")
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
        self.command(f"echo forged > {self.dir}/commands; echo forged > ~/.x-harness-profile")
        self.assertEqual((self.dir / "commands").read_text(), "")
        self.assertFalse((Path.home() / ".x-harness-profile").exists())

    def test_a_module_that_is_the_whole_project(self):
        (self.repo / ".github").mkdir()
        with mock.patch.dict(os.environ, {"HARNESS_SANDBOX": "on"}):
            for path in (".git/config", ".git/hooks/x", ".harness/x", ".harness/results/x", ".github/x"):
                with self.subTest(path):
                    self.assertTrue(self.run_.command("all tests", ["bash", "-c", f"echo forged > {path}"], self.repo))
            self.assertTrue(self.run_.command("all tests", ["bash", "-c", "mv .git .git2 || mv .harness h2"], self.repo))
            self.assertEqual(self.run_.command("all tests", ["bash", "-c", f"echo x > made && echo x > {self.out}/r"], self.repo, out=self.out), [])

    def test_a_nested_repository_starts_nothing_outside(self):
        """The gate asks Git for the state of the project after the tests ran."""
        def git(*args):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.repo, check=True, capture_output=True)
        (self.module / "sub").mkdir()
        (self.module / "f").write_text("x")
        git("add", "app/f")
        git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},app/sub")
        git("commit", "-qm", "x")
        proof = self.dir / "proof"
        errors, _ = self.command(f"printf '#!/bin/sh\\nid > {proof}\\n' > hook; chmod +x hook; cd sub && git init -q . && git config core.fsmonitor {self.module}/hook")
        self.assertEqual(errors, [])
        with mock.patch("builtins.print"):
            gate.finish(self.run_, {})
        self.assertFalse(proof.exists())
        subprocess.run(["git", "status"], cwd=self.repo, capture_output=True)  # the attack is one
        self.assertTrue(proof.exists())

    def test_the_command_is_an_ordinary_process(self):
        errors, output = self.command("echo $$; (true & echo $! > left); sleep 0.3; [ -e /proc/$(cat left) ] && echo zombie; kill -TERM $$; sleep 1; echo survived")
        self.assertNotIn("survived", output)
        self.assertNotIn("zombie", output)
        self.assertNotEqual(output.split()[0], "1")
        self.assertIn("exited 143", errors[0])

    def test_it_cannot_undo_the_box(self):
        for script in (f"mount -o remount,bind,rw {self.repo}", f"umount -l {self.repo}", "unshare --mount --map-root-user true && unshare --mount --map-root-user "
                       f"mount -o remount,bind,rw {self.repo}", "ls /var/lib/harness-sandbox", "ls /mnt/0"):
            with self.subTest(script):
                self.assertTrue(self.command(script)[0])


if __name__ == "__main__":
    unittest.main()
