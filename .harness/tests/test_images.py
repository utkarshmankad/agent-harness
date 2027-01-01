"""Docker images that are deployed: built, scanned and started on a machine of their own."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".harness"))
sys.path.insert(0, str(ROOT / ".harness/tests"))
import common  # noqa: E402
import gate  # noqa: E402
import images  # noqa: E402
from test_gate import Project  # noqa: E402

REAL = "image" in os.environ.get("HARNESS_E2E", "").split(",")
PIN = "python:3.14-alpine@sha256:" + "a" * 64
# Real, for the end-to-end test only. Renew it when the scanner finds something in it.
BASE = "python:3.14-alpine@sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193"
GOOD = f"FROM {PIN}\nUSER 10001\nCMD [\"true\"]\n"
LISTED = "images:\n  api: services/api\n"


class Settings(unittest.TestCase):
    def read(self, images_text):
        return gate.parse_config("project: x\ntier: standard\ncoverage: 80\nmodules:\n  .: python\n" + images_text)

    def test_images_are_listed_by_name(self):
        self.assertEqual(self.read(LISTED + "  web: .\n")["images"], {"api": "services/api", "web": "."})
        self.assertEqual(self.read("")["images"], {})

    def test_an_image_may_be_named_like_a_folder(self):
        for order in (("images:\n  api: api\n", "modules:\n  api: python\n"), ("modules:\n  api: python\n", "images:\n  api: api\n")):
            cfg = gate.parse_config("project: x\ntier: standard\ncoverage: 80\n" + "".join(order))
            self.assertEqual((cfg["images"], cfg["modules"]), ({"api": "api"}, {"api": "python"}))

    def test_what_cannot_be_read_is_refused(self):
        for text in ("images: api\n", "images:\n  API: x\n", "images:\n  a/b: x\n", "images:\n  api: ../x\n", "images:\n  api: /x\n",
                     "images:\n  api: x\n  api: y\n", "images:\n  api: x\n  web: x/\n", "images:\n  api:\n", "images:\n  api: x\nimages:\n  b: y\n"):
            with self.subTest(text), self.assertRaises(gate.ConfigError):
                self.read(text)

    def test_each_image_gets_a_machine_of_its_own(self):
        cfg = self.read(LISTED)
        jobs = gate.ci_jobs(cfg, ["a.py", "services/api/Dockerfile"])
        self.assertEqual([(j["name"], j["folder"], j["profile"]) for j in jobs], [("python (.)", ".", "python"), ("image (api)", "image:api", "image")])
        for file in ("Dockerfile", "image-test.sh"):  # without code
            self.assertEqual([j["name"] for j in gate.ci_jobs(cfg, ["services/api/" + file])], ["image (api)"])
        self.assertEqual([j["name"] for j in gate.ci_jobs(cfg, ["api/Dockerfile"])], ["No code yet"])

    def test_dependabot_renews_the_base_image(self):
        self.assertIn(("docker", "/services/api"), gate.dependabot_needs({".": "python"}, {"api": "services/api"}))
        self.assertEqual(gate.judge_pr("chore: bump python", "", "dependabot/docker/x", "1", ["services/api/Dockerfile"], "", "", bot=True), [])
        self.assertTrue(gate.judge_pr("chore: bump python", "", "dependabot/docker/x", "1", ["services/api/image-test.sh"], "", "", bot=True))


class Dockerfiles(unittest.TestCase):
    def test_accepted(self):
        for text in (GOOD, f"# a comment with FROM evil\nARG V=1\nFROM --platform=linux/amd64 {PIN} AS build\nRUN a && \\\n  # note\n\n  b\nFROM build as last\n"
                     f"COPY --from=build --chown=1:1 /a /b\nCOPY --from=0 /a /b\nRUN --mount=type=cache,target=/x make\nFROM scratch\nCOPY --from={PIN} /x /x\n",
                     f"FROM {PIN}\r\nUSER 1\r\n", f"FROM {PIN}\nLABEL by=Zoë\n"):
            with self.subTest(text):
                self.assertEqual(images.unpinned(text.encode()), [])

    def test_everything_taken_from_elsewhere_has_a_digest(self):
        for text in ("FROM alpine", "from alpine:3.22", "FROM alpine@sha256:" + "a" * 64, f"FROM {PIN}0", "ARG B=x\nFROM $B", "FROM --platform=linux/amd64 alpine AS a",
                     f"FROM {PIN}\nFROM \\\n alpine", f"FROM {PIN}\nF\\\nROM alpine", "  FROM alpine", "\tfrom\talpine",
                     f"FROM {PIN}\n# a comment does not go on \\\nFROM alpine", f"FROM {PIN}\nRUN --mount=type=bind,fr\"om\"=alpine true", f"FROM {PIN}\nRUN --mount=type=bind,from=0,target=/x true", "FROM alpine AS b\nFROM b",
                     f"FROM {PIN}\nCOPY --from=alpine:3 /a /b", f"FROM {PIN}\nCOPY --chown=1 --from=later /a /b\nFROM {PIN} AS later",
                     f"FROM {PIN}\nRUN --mount=type=bind,from=alpine,target=/x true", f"FROM {PIN}\nRUN --mount=type=bind,\"from=alpine\" true",
                     f"FROM {PIN}\nCOPY --from=$X /a /b", ""):
            with self.subTest(text):
                self.assertTrue(images.unpinned(text.encode()))

    def test_what_changes_how_the_file_is_read_is_refused(self):
        for text in ("# syntax=evil/frontend\n" + GOOD, "#Syntax = evil\n" + GOOD, "// syntax=evil\n" + GOOD, '{"a": 1, "syntax": "evil"}', "# escape=`\n" + GOOD,
                     # Python and Docker do not agree on what is a space or the end of a line.
                     *(f"FROM {PIN}\nRUN echo \\\n{odd}\nFROM {PIN}\n" for odd in "\x1c\x1f\x0b\x0c\x85\xa0\u2028\u200b\x00"), f"FROM {PIN}\nCOPY\r--from=alpine /a /b",
                     f"FROM {PIN}\nCOPY --exclude=a\x1cb --from=alpine /a /b", "\ufeff" + GOOD,
                     f"FROM {PIN} AS a\nONBUILD COPY --from=alpine /a /b\nFROM a", f"FROM {PIN}\nNEWWORD --from=alpine",
                     f"FROM {PIN}\nRUN <<E\nFROM scratch AS alpine\nE\nFROM alpine", f"FROM {PIN}\nRUN <<ENV\nFROM scratch AS alpine\nENV\nFROM alpine", f"FROM {PIN}\nRUN echo \\\\\nFROM {PIN}"):
            with self.subTest(text):
                self.assertTrue(images.unpinned(text.encode()))
        self.assertTrue(images.unpinned(GOOD.encode() + b"# \xff\n"))


class Guard(Project):
    def setUp(self):
        super().setUp()
        self.configure("")
        self.write("harness.yaml", (self.dir / "harness.yaml").read_text() + "\n" + LISTED)
        cfg = gate.load_config(self.dir)
        self.write(".github/dependabot.yml", gate.dependabot_text(cfg["modules"], cfg["images"]))
        self.write("services/api/Dockerfile", GOOD)
        self.write("services/api/image-test.sh", "true\n")

    def says(self):
        return "\n".join(images.listed(self.dir, gate.load_config(self.dir)["images"], common.repo_files(self.dir), tuple(gate.SOURCE_EXT)))

    def test_a_good_one(self):
        self.assertEqual(self.says(), "")
        self.assertIn("PASS  Docker images  (1 listed)", self.sh("./verify", "--guards").stdout)

    def test_a_dockerfile_that_is_not_listed(self):
        for path in ("Dockerfile", "web/dockerfile", "web/Dockerfile.prod", "web/prod.Dockerfile", "web/Containerfile", "Dockerfile-dev", "Dockerfile_prod", "web/prod-dockerfile"):
            with self.subTest(path):
                self.write(path, GOOD)
                self.assertIn(f"{path}: ", self.says())
                (self.dir / path).unlink()
        for path in ("services/api/Dockerfile.dockerignore", "src/dockerfile.py", "src/Dockerfile.ts", "docs/dockerfile.md"):
            self.write(path, "x\n")
        self.write(".harness/x/Dockerfile", "FROM x\n")
        self.assertEqual(self.says(), "")

    def test_a_listed_image_needs_a_dockerfile_and_a_test(self):
        for name in ("Dockerfile", "image-test.sh"):
            text = (self.dir / "services/api" / name).read_text()
            (self.dir / "services/api" / name).unlink()
            self.assertIn(f"services/api/{name}", self.says())
            self.write(f"services/api/{name}", text)

    def test_links_are_not_followed(self):
        """Docker looks for the target inside the folder, and the gate would read another file."""
        for name in ("Dockerfile", "image-test.sh"):
            path = self.dir / "services/api" / name
            path.rename(self.dir / "real")
            path.symlink_to(self.dir / "real")
            self.assertIn(f"services/api/{name}: may not be a link", self.says())
            path.unlink()
            (self.dir / "real").rename(path)

    def test_links_that_lead_nowhere_are_not_overlooked(self):
        """Here there is nothing to read, but Docker finds the target inside the folder."""
        shutil.rmtree(self.dir / "services")
        (self.dir / "services/api").mkdir(parents=True)
        for path in ("services/api/Dockerfile", "services/api/image-test.sh", "web.dockerfile"):
            (self.dir / path).symlink_to("/nowhere")
            self.assertIn(f"{path}: may not be a link", self.says())
            (self.dir / path).unlink()
        for link, target in (("services/api", "real"), ("services", "../elsewhere")):
            shutil.rmtree(self.dir / "services")
            (self.dir / link).parent.mkdir(exist_ok=True)
            (self.dir / link).symlink_to(target)
            self.assertIn(f"{link}: may not be a link", self.says())
            (self.dir / link).unlink()
            (self.dir / "services").mkdir(exist_ok=True)

    def test_a_pull_request_cannot_switch_the_check_off(self):
        def commit():
            self.sh("git", "add", "-A")
            self.sh("git", "-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "-q", "--allow-empty", "-m", "x")
            return self.sh("git", "rev-parse", "HEAD").stdout.strip()
        base = commit()
        self.env.update({"BASE_SHA": base, "HEAD_REF": "chore/x", "PR_NUMBER": "1", "PR_TITLE": "chore: x", "PR_BODY": "## Verification\nVERIFIED: 9/9 checks passed at 1234567"})
        self.write("notes.md", "x\n")
        self.env["HEAD_SHA"] = commit()
        self.assertIn("PASS", self.sh(sys.executable, ".harness/gate.py", "pr").stdout)
        shutil.rmtree(self.dir / "services")
        self.env["HEAD_SHA"] = commit()
        self.assertIn("the image 'api' would no longer be checked", self.sh(sys.executable, ".harness/gate.py", "pr").stdout)
        (self.dir / "services/api").mkdir(parents=True)
        for name in ("Dockerfile", "image-test.sh"):  # Git has them, but there is nothing to read
            (self.dir / "services/api" / name).symlink_to("nowhere")
        self.env["HEAD_SHA"] = commit()
        self.assertIn("the image 'api' would no longer be checked", self.sh(sys.executable, ".harness/gate.py", "pr").stdout)
        shutil.rmtree(self.dir / "services")
        self.write("harness.yaml", (self.dir / "harness.yaml").read_text().replace("  api: services/api\n", ""))
        self.env.update({"HEAD_SHA": commit(), "HEAD_REF": "harness/x", "PR_TITLE": "harness: x"})
        self.assertIn("PASS", self.sh(sys.executable, ".harness/gate.py", "pr").stdout)  # the owner's way

    def test_an_image_that_is_only_planned(self):
        shutil.rmtree(self.dir / "services")
        self.assertIn("image 'api' has no Dockerfile yet", self.passes())
        self.assertIn("nothing was checked", self.sh("./verify", "--only", "image:api").stdout)

    def test_a_base_image_without_a_digest(self):
        self.write("services/api/Dockerfile", "FROM python:3.14-alpine\n")
        self.fails("services/api/Dockerfile:")

    def test_an_image_that_is_not_listed_cannot_be_asked_for(self):
        self.assertIn("harness.yaml has no image 'web'", self.sh("./verify", "--only", "image:web").stdout)


DOCKER = """#!/usr/bin/env python3
# Stands in for Docker. fake.json says how the image looks.
import json, os, pathlib, sys
here = pathlib.Path(__file__).parent
fake, argv = json.loads((here / "fake.json").read_text()), sys.argv[1:]
with open(here / "calls", "a") as log: log.write(" ".join(argv) + "\\n")
if argv[0] == "version": sys.exit(fake.get("down", 0))
if argv[0] == "build":
    empty = "FROM scratch" == (pathlib.Path(argv[-1]) / "Dockerfile").read_text().split("\\n")[0]
    pathlib.Path(argv[argv.index("--iidfile") + 1]).write_text("sha256:" + ("0" if empty else "1") * 64)
    sys.exit(0 if empty else fake.get("build", 0))
if argv[0] == "image": print(json.dumps([{"Os": "linux", "Architecture": "amd64", "Size": 5000000, "Config": {"User": fake.get("user", "10001")}}]))
if argv[0] == "save": pathlib.Path(argv[argv.index("-o") + 1]).write_text("tar")
if argv[0] == "ps" and (here / "tested").exists(): print(fake.get("left", ""))
"""
TRIVY = """#!/usr/bin/env python3
import pathlib, sys
here = pathlib.Path(__file__).parent
with open(here / "calls", "a") as log: log.write("trivy " + "|".join(sys.argv[1:]) + "\\n")
pathlib.Path(sys.argv[sys.argv.index("--output") + 1]).write_text((here / "report.json").read_text())
"""
REPORT = {"Metadata": {"OS": {"Family": "alpine", "Name": "3.22"}}, "Results": [{"Packages": [{"Name": "musl"}]}]}


class Image(unittest.TestCase):
    """The order and the verdict, without Docker."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.tools, self.app = self.dir / "tools", self.dir / "services/api"
        self.tools.mkdir()
        self.app.mkdir(parents=True)
        for name, text in (("docker", DOCKER), ("trivy", TRIVY)):
            (self.tools / name).write_text(text)
            (self.tools / name).chmod(0o755)
        (self.app / "Dockerfile").write_text(GOOD)
        self.script(f"[[ $1 == sha256:1* ]] && touch {self.tools}/tested\n")

    def script(self, text):
        (self.app / "image-test.sh").write_text(text)

    def check(self, report=REPORT, ci="true", **fake):
        for name in ("tested", "calls"):
            (self.tools / name).unlink(missing_ok=True)
        (self.tools / "fake.json").write_text(json.dumps(fake))
        (self.tools / "report.json").write_text(json.dumps(report))
        run = common.Run(self.dir)
        with mock.patch.dict(os.environ, {"PATH": f"{self.tools}:{os.environ['PATH']}", "CI": ci}), mock.patch("builtins.print"):
            images.check(run, "api", self.app)
        self.ran = (self.tools / "tested").exists()
        return all(c["ok"] for c in run.checks), json.dumps(run.checks)

    def refuses(self, reason, **how):
        ok, said = self.check(**how)
        self.assertFalse(ok, said)
        self.assertIn(reason, said)

    def test_a_good_image(self):
        ok, said = self.check()
        self.assertTrue(ok and self.ran, said)

    def test_its_test_starts_only_after_everything_else_passed(self):
        """The test may use Docker, so it could forge what comes after it. Nothing may."""
        secret = {**REPORT, "Results": [*REPORT["Results"], {"Target": "/app/key", "Secrets": [{"RuleID": "aws", "Title": "AWS key", "Severity": "CRITICAL", "Match": "hidden-value"}]}]}
        hole = {**REPORT, "Results": [{"Packages": [{}], "Vulnerabilities": [{"PkgName": "musl", "InstalledVersion": "1", "VulnerabilityID": "CVE-1", "Severity": "HIGH", "FixedVersion": "2"}]}]}
        for reason, how in {"exited 1": {"build": 1}, "administrator": {"user": ""}, "aws": {"report": secret}, "CVE-1": {"report": hole},
                            "no packages": {"report": {**REPORT, "Results": []}}, "which Linux": {"report": {"Results": REPORT["Results"]}},
                            "no longer": {"report": {**REPORT, "Metadata": {"OS": {"Family": "alpine", "Name": "3.9", "EOSL": True}}}}}.items():
            with self.subTest(reason):
                self.refuses(reason, **how)
                self.assertFalse(self.ran)
        self.assertNotIn("hidden-value", self.check(report=secret)[1])
        self.check()
        self.assertEqual([c.split()[0] for c in (self.tools / "calls").read_text().splitlines()][:6], ["version", "build", "image", "save", "trivy", "build"])

    def test_users_that_kubernetes_takes_for_an_administrator_or_cannot_judge(self):
        for user in ("", "0", "root", "0:1000", "app", "00", "+0", "1000:staff", "4294967296", "2147483648", "1000:4294967296", "\u0661"):
            with self.subTest(user):
                self.refuses("administrator", user=user)
        for user in ("1", "10001:10001", "10001:0"):
            self.assertTrue(self.check(user=user)[0], user)

    def test_the_scanner_takes_no_settings_from_the_project(self):
        for name in ("trivy.yaml", "trivy-secret.yaml", ".trivyignore"):
            (self.dir / name).write_text("x")
        self.check()
        call = next(c for c in (self.tools / "calls").read_text().splitlines() if c.startswith("trivy "))
        for part in (f"|--config|{common.HARNESS / 'trivy.yaml'}|", "|--ignorefile||", "|--secret-config||", "|--scanners|vuln,secret|", "|--image-config-scanners|secret|"):
            self.assertIn(part, call)
        (self.dir / ".trivyignore.yaml").write_text("x")
        self.check()
        self.assertIn(f"|--ignorefile|{self.dir / '.trivyignore.yaml'}|", (self.tools / "calls").read_text())

    def test_a_release_does_not_start_it_again(self):
        """It may use Docker, so it could reach what the other jobs of that run hand over. It ran for this commit on main."""
        self.script("touch ran\nfalse\n")
        with mock.patch.dict(os.environ, {"GITHUB_WORKFLOW_REF": "o/r/.github/workflows/release.yml@refs/tags/v1.2.3"}):
            ok, said = self.check()
        self.assertTrue(ok, said)
        self.assertFalse((self.app / "ran").exists())
        self.assertIn("gate of main", said)
        with mock.patch.dict(os.environ, {"GITHUB_WORKFLOW_REF": "o/r/.github/workflows/gate.yml@refs/heads/release.yml"}):
            self.refuses("image-test.sh failed")

    def test_a_test_that_proves_nothing(self):
        self.script("true\n")
        self.refuses("passes with an empty image")

    def test_a_test_that_fails(self):
        self.script("echo what-it-said; false\n")
        self.refuses("what-it-said")

    def test_a_failure_in_the_middle_counts(self):
        self.script("false\ntrue\n")
        self.refuses("image-test.sh")

    def test_a_test_that_never_ends(self):
        self.script("[[ $1 == sha256:1* ]] && sleep 60\n")
        with mock.patch.object(images, "LIMIT", 1):
            self.refuses("did not end")

    def test_a_container_that_is_left_running(self):
        self.refuses("still there: abc", left="abc")

    def test_without_docker(self):
        self.refuses("Docker", down=1)
        ok, said = self.check(ci="", down=1)
        self.assertTrue(ok)
        self.assertIn("CI checks it", said)


@unittest.skipUnless(REAL, "set HARNESS_E2E=image, needs Docker and trivy")
class RealImage(Project):
    real_scanners = True
    SERVER = ("import http.server\nclass H(http.server.BaseHTTPRequestHandler):\n    def do_GET(self):\n        self.send_response(200)\n"
              "        self.end_headers()\n        self.wfile.write(b'healthy')\nhttp.server.HTTPServer(('', 8080), H).serve_forever()\n")
    TEST = ('box=$(docker run -d --read-only --cap-drop ALL "$1")\ntrap \'docker rm -f "$box" >/dev/null\' EXIT\n'
            'for _ in $(seq 30); do docker exec "$box" wget -qO- http://127.0.0.1:8080 | grep healthy && exit 0; sleep 0.5; done\nexit 1\n')

    def setUp(self):
        super().setUp()
        self.env.update({"CI": "true", "GIT_CONFIG_COUNT": "0"})
        self.write("harness.yaml", (self.dir / "harness.yaml").read_text() + "\nimages:\n  api: .\n")
        self.write("Dockerfile", self.dockerfile())
        self.write("server.txt", self.SERVER)
        self.write("image-test.sh", self.TEST)

    def dockerfile(self, more="", user="USER 10001"):
        return f"FROM {BASE}\nRUN apk upgrade --no-cache && pip uninstall -y pip\nCOPY server.txt /server.py\n{more}\n{user}\nCMD [\"python\", \"/server.py\"]\n"

    def image(self):
        done = self.sh("./verify", "--only", "image:api")
        return done.returncode == 0, done.stdout + done.stderr

    def test_all_outcomes(self):
        ok, out = self.image()
        self.assertTrue(ok, out)
        self.assertRegex(out, r"vulnerabilities and secrets  \([1-9]\d* packages")
        key = "AKIA" + "QWERTYUIOPASDFGH"[:16]
        cases = {
            "administrator": {"Dockerfile": self.dockerfile(user="")},
            "AWS": {"Dockerfile": self.dockerfile(f"ENV AWS_ACCESS_KEY_ID={key}")},
            "/key.txt": {"Dockerfile": self.dockerfile("COPY key.txt /key.txt\nRUN rm /key.txt"), "key.txt": f"aws_access_key_id = {key}\n"},
            "image-test.sh failed": {"server.txt": "print('broken')\n"},
            "passes with an empty image": {"image-test.sh": "true\n"},
            "exited": {"Dockerfile": self.dockerfile("RUN false")}}

        def judge(case):
            number, files = case
            folder = self.dir.parent / f"{self.dir.name}-{number}"
            self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
            shutil.copytree(self.dir, folder, symlinks=True, ignore=shutil.ignore_patterns("results"))
            for path, text in files.items():
                (folder / path).write_text(text)
            done = subprocess.run(["./verify", "--only", "image:api"], cwd=folder, capture_output=True, text=True, env=self.env)
            return done.returncode, done.stdout + done.stderr
        with ThreadPoolExecutor(3) as pool:
            for reason, (code, out) in zip(cases, pool.map(judge, enumerate(cases.values()))):
                with self.subTest(reason):
                    self.assertNotEqual(code, 0, out)
                    self.assertIn(reason, out)
                    self.assertNotIn(key, out)


if __name__ == "__main__":
    unittest.main()
