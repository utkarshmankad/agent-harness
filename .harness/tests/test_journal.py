"""Tests for the autopilot's log: what may not be in it, who may read it, and how large it gets. All secrets here are made up.
Not copied into new projects."""
import base64
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
PILOT = ROOT / ".harness/skills/autopilot"
if not PILOT.exists():
    raise unittest.SkipTest("the autopilot lives only in the template repository")
sys.path[:0] = [str(PILOT), str(ROOT / ".harness"), str(ROOT / ".harness/tests")]
import autopilot  # noqa: E402
import common  # noqa: E402
import isolation  # noqa: E402
import journal  # noqa: E402
import test_autopilot  # noqa: E402

# In parts, so that no scanner takes them for real ones. MARK is in every one, so a test can look for what is left.
MARK = "SYNTHETIC"
GH = "ghp_" + MARK * 4
PEM = "PRIVATE KEY" + "-" * 5
KNOWN = MARK + "/known+value=" + "z9Q"
SECRETS = {
    "bearer header": f"Authorization: Bearer {MARK}abc.def",
    "basic header": f"authorization: Basic {MARK}Zm9v",
    "header in JSON": json.dumps({"Authorization": f"Basic {MARK}Zm9v"}),
    "header in JSON in JSON": json.dumps(json.dumps({"Authorization": f"Basic {MARK}Zm9v"})),
    "header on two lines": f"Authorization:\n  Bearer {MARK}abc",
    "cookie": f"Set-Cookie: session={MARK}; Path=/",
    "api key header": f"x-api-key: {MARK}abc",
    "GitHub token": f"remote: {GH} rejected",
    "fine-grained GitHub token": "using github_pat_" + "11" + MARK * 5 + "_x",
    "Anthropic key": "key sk-ant-" + "api03-" + MARK * 4,
    "OpenAI key": "key sk-" + "proj-" + MARK * 4,
    "AWS key id": "AKIA" + "SYNTHETIC" + "ABCDEFG",
    "Slack token": "xoxb-" + "12345-" + MARK * 2,
    "npm token": "npm_" + MARK * 4,
    "PyPI token": "pypi-" + "AgEI" + MARK * 4,
    "Google key": "AIza" + MARK * 3 + "abcdefgh",
    "GitLab token": "glpat-" + MARK * 2 + "ab",
    "JSON web token": "eyJ" + MARK + ".eyJ" + MARK + "." + MARK,
    "password": f"password={MARK}",
    "password in JSON": json.dumps({"db_password": f"{MARK} with spaces {MARK}"}),
    "password in JSON in JSON": json.dumps(json.dumps({"db_password": f"{MARK} with spaces {MARK}"})),
    "quoted password": f"password: 'two words {MARK}'",
    "option": f"mysql --password {MARK}x --host db",
    "password with a quote in it": json.dumps({"password": f'{MARK}"{MARK}'}),
    "password with a quote in it, in JSON in JSON": json.dumps(json.dumps({"password": f'{MARK}"{MARK}'})),
    "two in indented JSON in JSON": json.dumps(json.dumps({"a": {"dsn": f"password={MARK}"}, "token": f"{MARK} {MARK}"}, indent=2)),
    "two in indented JSON": json.dumps({"a": {"dsn": f"password={MARK}"}, "token": f"{MARK} {MARK}"}, indent=2),
    "two in indented JSON, three deep": json.dumps(json.dumps(json.dumps({"a": {"dsn": f"password={MARK}"}, "token": f"{MARK} {MARK}"}, indent=2))),
    "Go": f'password := "{MARK} x"',
    "typed Python": f'password: str = "{MARK} x"',
    "typed Python with None": f'api_key: Optional[str] = "{MARK} x"',
    "typed TypeScript": f'const apiToken: string | null = "{MARK} x"',
    "comparison": f"assert token == '{MARK} x'",
    "arrow": f'"password" => "{MARK} x"',
    "YAML block": f"password: |\n  {MARK}\n  {MARK} x\nnext: stays",
    "folded YAML block": f"password: >-\n  {MARK} x\n",
    "comma in the value": f"password=ab,{MARK}",
    "semicolon in the value": f"password=ab;{MARK}",
    "ampersand in the value": f"password=ab&{MARK}",
    "at sign in the password of an address": "postgres://me:" + f"ab@{MARK}@" + "db/x",
    "header in a JSON list": json.dumps({"Authorization": [f"Basic {MARK}"]}),
    "password in a JSON list": json.dumps({"password": [f"{MARK} x"]}),
    "XML": f"<password>{MARK} x</password>",
    "variable in Python": f'os.environ["API_KEY"] = "{MARK} x"',
    "header in Python": f"headers['token'] = '{MARK} x'",
    "call with a name": f'setenv("API_KEY", "{MARK} x")',
    "Kubernetes": f"- name: DB_PASSWORD\n  value: {MARK}",
    "Kubernetes in JSON": json.dumps({"name": "DB_PASSWORD", "value": f"{MARK} x"}),
    "netrc": f"machine a.example login me password {MARK}",
    "docker login": json.dumps({"auths": {"a.example": {"auth": f"{MARK}Zm9v"}}}),
    "short name": f"DB_PASS={MARK}",
    "shorter name": f"MYSQL_PWD={MARK}",
    "Azure": f"AccountName=x;AccountKey={MARK}==",
    "Stripe webhook": "whsec_" + MARK * 3,
    "Google client": "GOCSPX-" + MARK * 3,
    "Docker token": "dckr_pat_" + MARK * 3,
    "GitLab runner": "glrt-" + MARK * 3,
    "Google access token": "ya29." + MARK * 3,
    "SendGrid": "SG." + MARK * 2 + "." + MARK * 3,
    "Slack address": "https://hooks.slack.com/services/T0/B0/" + MARK * 2,
    "long bytes": f"password=b'{'x y' * 1000}{MARK} x'",
    "second in a JSON list": json.dumps({"tokens": ["a1", f"{MARK} x"]}),
    "quote in the password of an address": "postgres://me:" + f"a'{MARK}@" + "db/x",
    "pwd": f"Server=x;pwd={MARK}",
    "signed address": f"https://a.example/x?sv=1&sig={MARK}",
    "coloured": f"\x1b[1mpassword\x1b[0m: \x1b[32m{MARK}",
    "header on two lines, the second time": f"Authorization: Basic abc\n  {MARK}",
    "bearer over lines in JSON": json.dumps(f"bearer\n{MARK}abc"),
    "AWS keys as a table": "AKIA" + "SYNTHETIC" + f"ABCDEFG,{MARK}",
    "list that goes on": f"password=[x]{MARK}",
    "list with a bracket in it": json.dumps({"password": [f"a]{MARK} x"]}),
    "erased line": f"password\x1b[K: {MARK}",
    "coloured in JSON": json.dumps({"log": f"\x1b[1mpassword\x1b[0m: \x1b[32m{MARK}"}),
    "known value with a colour in it": KNOWN[:9] + "\x1b[1m" + KNOWN[9:],
    "PWD of a database": f"Server=x;PWD=/{MARK}",
    "pwd of a database": f"Server=x;pwd=/{MARK}",
    "signed address in JSON": f'"https://a.example/x?sv=1\\u0026sig={MARK}"',
    "signed address of AWS": f"https://a.example/x?a=1&X-Amz-Signature={MARK}",
    "signed address in HTML": f"https://a.example/x?a=1&amp;X-Goog-Signature={MARK}",
    "signed address with an escape": f"https://a.example/x?sig=a\\u002B{MARK}",
    "code with an escape": f"https://a.example/x?code=4\\/{MARK}",
    "token after a colour": f"word\x1b[0m\x1b[1m{GH}",
    "token after a title": f"word\x1b]0;title\x07{GH}",
    "token after a title in JSON": json.dumps(f"word\x1b]0;title\x07{GH}"),
    "token after a colour in JSON": json.dumps(f"word\x1b[1m{GH}"),
    "PWD after a space": f"Server=x; PWD=/{MARK}",
    "indented JSON list": json.dumps({"tokens": ["a1", f"{MARK} x"]}, indent=2),
    "list with a bracket and a space": json.dumps({"password": [f"a], {MARK}", MARK]}),
    "list in JSON in JSON": json.dumps(json.dumps({"password": [f"a] {MARK}", MARK]})),
    "Java setter": f'ds.setPassword("{MARK} x");',
    "Java builder": f'.password("{MARK} x")',
    "Rust constant": f"const TOKEN: &'static str = \"{MARK} x\";",
    "Rust option": f'let token: Option<String> = Some("{MARK} x".into());',
    "Rust client": f'client.bearer_auth("{MARK} x")',
    "Python Final": f'PASSWORD: Final = "{MARK} x"',
    "Python Final text": f'API_KEY: Final[str] = "{MARK} x"',
    "Dockerfile": f"ENV DB_PASSWORD {MARK}",
    "Dockerfile with quotes": f'ENV DB_PASSWORD "{MARK} x={MARK}"',
    "Dockerfile with a sign": f"ENV DB_PASSWORD a={MARK} {MARK}",
    "fish shell": f"set -x TOKEN {MARK}",
    "command in a shell": f"TOKEN=$(echo {MARK})",
    "password as bytes": f"password=b'{MARK} {MARK}'",
    "password in a call": f"password=SecretStr('{MARK} {MARK}')",
    "bytes that begin with a line break": f"password=b'\\n{MARK} {MARK}'",
    "bytes with a line break inside": f"password=b'{MARK}\\n{MARK} {MARK}'",
    "call that begins with a tab": f"password=pydantic.SecretStr('\\t{MARK} {MARK}')",
    "bytes with a line break in JSON": json.dumps({"log": f"password=b'{MARK}\\n{MARK} {MARK}'"}),
    "three quotes": f"password='''{MARK} {MARK}'''",
    "three quotes over lines": f'password = """\\n{MARK}\\n{MARK} x\\n"""',
    "three quotes over lines, real ones": f'password = """\n{MARK}\n{MARK} x\n"""',
    "three quotes in JSON": json.dumps({"log": f'password="""{MARK}\\n{MARK} x"""'}),
    "three quotes as bytes": f"password=b'''{MARK} {MARK}'''",
    "three quotes in a call": f'password=SecretStr("""{MARK} {MARK}""")',
    "call over lines": f"password=Secret('a\\n{MARK}\\n{MARK} x')",
    "call over lines, real ones": f"password=Secret('a\n{MARK}\n{MARK} x')",
    "three quotes in a call over lines": f'password=Secret("""\\n{MARK}\\n{MARK} x""")',
    "three quotes in a call over lines, real ones": f'password=Secret("""\n{MARK}\n{MARK} x""")',
    "three quotes that never close": f'password="""{MARK}\\n{MARK} x',
    "three quotes that never close, real ones": f'password="""{MARK}\n{MARK} x',
    "three quotes around much text": f'password="""{"x y" * 2000}\\n{MARK} x"""',
    "three quotes around much text, real ones": f'password="""{"x y" * 2000}\n{MARK} x"""',
    "call that never closes": f"password=Secret('{MARK}\\n{MARK} x",
    "call that never closes, real ones": f"password=Secret('{MARK}\n{MARK} x",
    "joined in a call": f"password=Secret('a'+'{MARK}' + '{MARK}')",
    "joined bytes": f"password=b'a'b'{MARK}'",
    "joined text": f"password='a'+'{MARK}'",
    "joined in a shell": f"password='a'\"{MARK}\"",
    "password with a quote inside": f"password=abc'{MARK}",
    "header as bytes": f"{{'Authorization': b'Basic {MARK}Zm9v'}}",
    "long quoted password": f'password="{MARK * 200} {MARK}"',
    "digest header": f'Authorization: Digest username="x", response="{MARK}"',
    "token at the start of a line in JSON": json.dumps({"t": f"first\n{GH}"}),
    "address with login": f"postgres://admin:{MARK}@" + "db.example/x",
    "address with token only": f"https://{MARK}abcdefgh@" + "github.com/x",
    "address with parameter": f"https://a.example/x?access_token={MARK}&page=2",
    "private key": f"-----BEGIN OPENSSH {PEM}\n{MARK}\n{MARK}\n-----END OPENSSH {PEM}",
    "private key in JSON": json.dumps({"k": f"-----BEGIN {PEM}\n{MARK}\n{MARK}\n-----END {PEM}"}),
    "private key that is cut off": f"-----BEGIN RSA {PEM}\n{MARK}\n{MARK}",
    "GitHub token over two lines": GH[:14] + "\n" + GH[14:],
    "GitHub token over two lines in JSON": json.dumps({"t": GH[:14] + "\n" + GH[14:]}),
    "known value": f"it is {KNOWN}.",
    "known value over two lines": KNOWN[:12] + "\n" + KNOWN[12:],
    "known value in an address": "https://a.example/?q=" + urllib.parse.quote(KNOWN, safe=""),
    "known value in base64": base64.b64encode(KNOWN.encode()).decode(),
}


def left(text):
    """What of a secret can still be read."""
    text = re.sub(r"\s|\\+n", "", text)
    encoded = base64.b64encode(KNOWN.encode()).decode()[:10]
    return [part for part in (MARK, MARK[:5], MARK[4:], encoded, "z9Q", "Zm9v") if part in text]


class Redaction(unittest.TestCase):
    def test_a_key_in_a_log_whose_lines_begin_with_a_time(self):
        before = "stack\tRun tests\t2026-12-31T14:43:18.1577378Z "
        key = [f"-----BEGIN RSA {PEM}"] + [MARK * 7] * 5
        locked = [key[0], "Proc-Type: 4,ENCRYPTED", f"DEK-Info: AES-256-CBC,{MARK}", "", *key[1:], MARK + "=="]
        for lines in (key, key + [f"-----END RSA {PEM}"], locked, [key[0], "Version: x", "Comment: y", "", *key[1:], "=" + MARK[:4]]):
            clean = common.redact("\n".join(before + line for line in lines + ["1 failed"]))
            self.assertEqual(left(clean), [])
            self.assertIn("1 failed", clean)

    def test_a_value_alone_on_the_next_line(self):
        self.assertEqual(common.redact(f"Enter password:\n{MARK}\nWelcome back"), "Enter password:\n[REDACTED]\nWelcome back")

    def test_no_kind_of_secret_is_left(self):
        for name, text in SECRETS.items():
            for around in ("{}", "before {} after", "x\n{}\ny"):
                with self.subTest(name), mock.patch.dict(os.environ, {"MY_DEPLOY_TOKEN": KNOWN}):
                    clean = journal.Redactor().clean(around.format(text))
                    self.assertEqual(left(clean), [], clean)
                    self.assertIn("[REDACTED]", clean)

    def test_the_gates_own_logs_use_the_same_patterns(self):
        for name, text in SECRETS.items():
            if not name.startswith("known"):
                with self.subTest(name):
                    self.assertEqual(left(common.redact(text)), [], common.redact(text))

    def test_ordinary_text_stays_readable(self):
        for text in ("PR #12: gate green, merged (feat/m01-login)", "M01: the agent stopped with an error: 3 tests failed in tests/test_token.py",
                     "commit 3f786850e387550fdab836ed7e6dc881de23001b", "see https://github.com/me/demo/pull/3", "PWD=/Users/me/demo", "branch fix/password-reset",
                     "VERIFIED: 10/10 checks passed at 1234567", "npm run build", "session 6cd741da-4466-44db-b313-1097eccab8e6", "git" + "@example.com:src/a.py"):
            self.assertEqual(journal.Redactor().clean(text), text)

    def test_what_follows_a_secret_stays_readable(self):
        text = json.dumps({"a": f"password={MARK}", "b": "stays", "token": MARK, "c": "stays too"})
        self.assertEqual(journal.Redactor().clean(text), text.replace(MARK, "[REDACTED]").replace('"token": "[REDACTED]"', '"token": [REDACTED]'))

    def test_short_or_harmless_variables_are_not_taken_for_secrets(self):
        with mock.patch.dict(os.environ, {"MY_TOKEN": "on", "GIT_AUTHOR_NAME": "nano-editor", "GIT_CONFIG_KEY_0": "nano-editor", "EDITOR": "nano-editor", "API_KEY_FILE": "/etc/keys/file"}, clear=True):
            self.assertEqual(journal.Redactor().clean("turn it on in nano-editor"), "turn it on in nano-editor")

    def test_variables_of_this_computer_are_known_whatever_they_look_like(self):
        for name, value in (("DEPLOY_PASSWORD", "correct horse battery staple"), ("DB_PASS", "correct-horse"), ("STRIPE_API_KEY_LIVE", "correct-horse"), ("MYSQL_PWD", "correct-horse")):
            with mock.patch.dict(os.environ, {name: value}):
                for text in (value, value.replace(" ", "\n"), json.dumps({"x": value}), urllib.parse.quote(value), urllib.parse.quote_plus(value), base64.b64encode(value.encode()).decode()):
                    self.assertEqual(journal.Redactor().clean(f"it is {text} here").replace('{"x": "[REDACTED]"}', "[REDACTED]"), "it is [REDACTED] here", name)

    def test_the_text_around_a_secret_survives(self):
        """Agents repair from these logs, so one secret must not take the error with it."""
        for text in (f"input -----BEGIN RSA {PEM} rejected\nFAILED tests/test_total.py::test_sum - assert 3 == 4\n1 failed",
                     "- the refresh token:\n\n## Verification\nVERIFIED: 9/9 checks passed at 1234567",
                     "### Handling of the password:\nVERIFIED: 9/9 checks passed at 1234567", "Authorization:\n\n## Verification\n",
                     f"password=b'{'x y' * 3000}\n" + "line\n" * 100 + "VERIFIED: 9/9 checks passed at 1234567"):
            clean = common.redact(text)
            self.assertIn("next error", common.redact("unexpected token: [\nnext error"))
            for line in ("tests/test_total.py::test_sum - assert 3 == 4", "1 failed", "## Verification", "VERIFIED: 9/9 checks passed at 1234567"):
                self.assertEqual(line in clean, line in text, clean[-300:])

    def test_a_log_line_ends_where_a_secret_may_begin(self):
        """Coarser than redaction: one line for a person, which nothing is read from."""
        for text in (f"password [{MARK}", f"my_secret_thing, {MARK}", f"Authorization -> {MARK}", f"password('x', {MARK})"):
            self.assertEqual(left(journal.brief("it says " + text)), [], text)
        for text in ("PR #12: opened for feat/m01-password-reset", "deleted branch fix/token-expiry on GitHub (PR #3 is merged)",
                     "cannot write the log /home/u/me--password-manager/agent.log: No space left on device", "the fine-grained GitHub token for this repository is missing. Run: autopilot.py login FOLDER", "others may read /x/claude-token. Run: chmod 600 /x/claude-token"):
            self.assertEqual(journal.brief(text), text)

    def test_hostile_text_does_not_slow_it_down(self):
        for text in ("a" * 100_000, "password" * 12_000, "https://" * 12_000, ("-----BEGIN " + PEM) * 3_000, "ghp_" * 25_000,
                     "\\" * 100_000, "authorization " * 8_000, "\n" * 100_000, "eyJ" * 30_000, "password:" + " " * 100_000, "a-" * 50_000, ("-eyJ" * 250 + "." + "x" * 3000) * 25,
                     ("-----BEGIN " + PEM + "x") * 3_000, "://a:" * 20_000, "://" + ":" * 100_000, "<token" * 15_000, "password='''" * 9_000, "token: [" * 12_000,
                     "password=a," * 9_000, "password: |\n x\n" * 6_000):
            begin = time.monotonic()
            journal.Redactor([KNOWN]).clean(text)
            self.assertLess(time.monotonic() - begin, 3, text[:20])


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()) / "home/me--demo"
        self.addCleanup(shutil.rmtree, self.dir.parents[1], ignore_errors=True)
        self.dir.mkdir(parents=True)

    def journal(self, **limits):
        return journal.Journal(self.dir, limits)

    def test_only_the_owner_can_read_them(self):
        self.addCleanup(os.umask, os.umask(0))
        (self.dir / "autopilot.log").write_text("2026-01-01 00:00:00  old\n")
        (self.dir / "autopilot.log.1").write_text("older\n")
        for path in (self.dir, self.dir / "autopilot.log", self.dir / "autopilot.log.1"):
            path.chmod(0o777)
        log = self.journal()
        log.write("autopilot.log", "x")
        log.write("agent.log", "x")
        for path in self.dir.iterdir():
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600", path.name)
        self.assertEqual(oct(self.dir.stat().st_mode & 0o777), "0o700")

    def test_size_and_number_are_limited(self):
        log = self.journal(mb=0.01, files=2)
        for n in range(1500):
            log.write("agent.log", f"{n} " + "x" * 80)
        sizes = {p.name: p.stat().st_size for p in self.dir.iterdir()}
        self.assertEqual(set(sizes), {"agent.log", "agent.log.1", "agent.log.2"})
        self.assertLessEqual(max(sizes.values()), 10_000)
        self.assertIn("1499 ", (self.dir / "agent.log").read_text())

    def test_a_huge_old_file_is_dropped_not_kept(self):
        with (self.dir / "agent.log").open("w") as file:
            file.truncate(10**10)  # takes no space: the file has a hole
        self.journal(mb=1, files=3).write("agent.log", "x")
        self.assertLess(sum(p.stat().st_size for p in self.dir.iterdir()), 1000)

    def test_a_transcript_of_an_older_version_is_not_kept(self):
        (self.dir / "agent.log").write_text(json.dumps({"type": "user", "content": GH}) + "\n")
        self.journal().write("agent.log", "x")
        self.assertEqual(left("".join(p.read_text() for p in self.dir.iterdir())), [])

    def test_nothing_is_older_than_the_limit(self):
        log, day, now = self.journal(days=10), 86400, time.time()
        for age in range(40, -1, -1):
            with mock.patch.object(journal.time, "time", return_value=now - age * day):
                log.write("agent.log", f"day {age}.")
            os.utime(self.dir / "agent.log", (now - age * day,) * 2)
        ages = sorted(int(a) for p in self.dir.iterdir() for a in re.findall(r"day (\d+)\.", p.read_text()))
        self.assertLessEqual(ages[-1], 10)
        self.assertGreaterEqual(ages[-1], 4)

    def test_one_event_is_one_short_line_without_control_characters(self):
        self.journal().write("autopilot.log", "a\nb\r\x1b[31mred\x07\u202e\u2028 " + "x" * 5000)
        text = (self.dir / "autopilot.log").read_text()
        self.assertEqual(len(text.splitlines()), 1)
        self.assertNotRegex(text, "[\x00-\x09\x0b-\x1f\x7f\u202e\u2028]")
        self.assertLess(len(text), 700)

    def test_a_link_is_not_followed(self):
        target = self.dir.parent / "victim"
        target.write_text("mine")
        (self.dir / "agent.log").symlink_to(target)
        with self.assertRaises(journal.Unwritable):
            self.journal().write("agent.log", "x")
        self.assertEqual(target.read_text(), "mine")

    def test_a_secret_is_not_cut_in_two_before_it_is_found(self):
        for size in range(470, 502, 3):
            self.assertEqual(left(self.journal().write("agent.log", "x" * (size - 1) + " " + GH)), [], size)
        for size in range(2 * journal.LONG - 19, 2 * journal.LONG, 3):  # where a very long text is cut before it is cleaned
            line = self.journal().write("agent.log", " " * size + GH, journal.LONG)
            self.assertEqual(left(line), [], size)

    def test_a_pipe_or_folder_is_no_log(self):
        os.mkfifo(self.dir / "agent.log")
        begin = time.monotonic()
        with self.assertRaises(journal.Unwritable):
            self.journal().write("agent.log", "x")
        self.assertLess(time.monotonic() - begin, 2)
        reader = os.open(self.dir / "agent.log", os.O_RDONLY | os.O_NONBLOCK)  # now somebody would get every line
        self.addCleanup(os.close, reader)
        with self.assertRaises(journal.Unwritable):
            self.journal().write("agent.log", "x")
        with self.assertRaises(BlockingIOError):
            os.read(reader, 1) or exec("raise BlockingIOError")

    def test_old_files_that_are_too_large_or_from_the_future_go(self):
        for n, (size, age) in enumerate(((2_000_000, 0), (10, -400), (10, 0)), 1):
            path = self.dir / f"agent.log.{n}"
            path.write_text("x" * size)
            os.utime(path, (time.time() - age * 86400,) * 2)
        self.journal(mb=1).write("agent.log", "x")
        self.assertEqual({p.name for p in self.dir.iterdir()}, {"agent.log", "agent.log.3"})

    def test_a_clock_that_was_wrong_starts_a_new_file(self):
        (self.dir / "agent.log").write_text("2090-01-01 00:00:00  from the future\n")
        self.journal().write("agent.log", "x")
        self.assertNotIn("future", (self.dir / "agent.log").read_text())

    def test_senseless_limits_are_refused(self):
        for limits in ({"mb": 0}, {"mb": -1}, {"files": -1}, {"days": 0}, {"mb": "x"}, {"other": 1}, {"mb": float("nan")}, {"files": 1.5},
                       {"mb": 10**6}, {"transcript": "yes"}, {"mb": True}):
            with self.assertRaises(ValueError, msg=limits):
                self.journal(**limits)


class Events(unittest.TestCase):
    def test_an_event_is_described_without_its_content(self):
        said = {"type": "assistant", "message": {"content": [{"type": "text", "text": f"the word is {MARK}"},
                                                             {"type": "tool_use", "name": "Bash", "input": {"command": f"echo {MARK}"}}]}}
        got = {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True, "content": MARK * 10}]}}
        end = {"type": "result", "subtype": "success", "num_turns": 12, "duration_ms": 65000, "total_cost_usd": 0.5, "result": MARK}
        self.assertEqual([journal.describe(e) for e in (said, got, end)],
                         ["writes 21 characters; uses Bash", "gets an error, 90 characters", "ends: success, 12 turns, 65 s, $0.50"])

    def deep(self, levels):
        found = [{"type": "text", "text": MARK}]
        for _ in range(levels):
            found = [{"type": "text", "text": found}]
        return found

    def test_anything_can_arrive(self):
        for event in (None, 1, "x", [], {}, {"type": None}, {"type": "assistant", "message": None}, {"type": "assistant", "message": {"content": [None, 1, {"type": 5}]}},
                      {"type": "user", "message": {"content": MARK}}, {"type": "user", "message": {"content": [{"type": "tool_result", "content": [{"type": "text", "text": MARK}]}]}},
                      {"type": "result", "num_turns": MARK, "duration_ms": MARK, "total_cost_usd": MARK, "subtype": [MARK]}, {"type": MARK + " x"},
                      {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": MARK + "!"}]}},
                      {"type": "result", "duration_ms": float("inf"), "num_turns": float("nan")}, {"type": "result", "num_turns": 10**400, "duration_ms": -10**400},
                      {"type": "user", "message": {"content": [{"type": "tool_result", "content": self.deep(900)}]}}):
            self.assertEqual(left(journal.describe(event)), [], event)


class WholeAutopilot(test_autopilot.Pilot):
    """Everything the agent says is hostile, and everything the autopilot leaves behind is searched."""

    def assertNoSecret(self, *outputs):
        found = {str(p.relative_to(self.home)): p.read_text(errors="replace") for p in self.home.rglob("*")
                 if p.is_file() and not {"repo", "control"} & set(p.parts)}
        notes = self.dir / "notified"
        found["notifications"] = notes.read_text() if notes.exists() else ""
        for name, text in {**found, **{f"output {n}": t for n, t in enumerate(outputs)}}.items():
            self.assertEqual(left(text), [], f"{name}: {text[-600:]}")

    def again(self, **changes):
        (self.home / "state.json").write_text(json.dumps({**self.state, "wait_until": 0, **changes}))

    def pilot(self):
        patch = mock.patch.object(autopilot, "HOME", self.dir / "home")
        patch.start()
        self.addCleanup(patch.stop)
        return autopilot.Autopilot("me--demo")

    def test_no_secret_in_any_file_output_or_notification(self):
        self.leaves_nothing(list(SECRETS)[::4])

    def test_nor_any_of_the_second_quarter(self):
        self.leaves_nothing(list(SECRETS)[1::4])

    def test_nor_any_of_the_third_quarter(self):
        self.leaves_nothing(list(SECRETS)[2::4])

    def test_nor_any_of_the_fourth_quarter(self):
        self.leaves_nothing(list(SECRETS)[3::4])

    def leaves_nothing(self, names):
        for name, secret in ((name, SECRETS[name]) for name in names):
            with self.subTest(name):
                self.script({"prints": [json.dumps({"type": "user", "message": {"content": secret}}), secret], "error": f"it broke: {secret}"},
                            {"says": f"I looked.\nBLOCKED: {secret}"})
                first = self.round(MY_DEPLOY_TOKEN=KNOWN)
                self.again()
                second = self.round(MY_DEPLOY_TOKEN=KNOWN)
                self.assertIn("FOR YOU: stopped", second.stdout)
                self.assertTrue((self.dir / "notified").read_text())
                self.assertNoSecret(first.stdout, first.stderr, second.stdout, second.stderr)
                self.again(blocked=None, task=None)

    def test_nor_when_git_or_the_autopilot_itself_fails(self):
        done = self.round(OFFLINE=f"push to https://x:{GH}@" + "github.com failed")
        self.assertIn("will retry", (self.home / "autopilot.log").read_text())
        self.assertNoSecret(done.stdout, done.stderr)
        (self.dir / "github.json").write_text(json.dumps({"pulls": [{"state": "OPEN", "headRefName": "x"}], "runs": {}, "main": "success"}))
        done = self.round(code=1)
        self.assertIn("the autopilot itself failed", self.state["blocked"])
        self.assertIn("in step", (self.home / "autopilot.log").read_text())  # enough to find the mistake
        self.assertNoSecret(done.stdout, done.stderr)

    def test_a_crash_with_a_secret_in_it(self):
        pilot = self.pilot()
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(autopilot.Autopilot, "step", side_effect=KeyError(GH)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(autopilot.main(["tick", pilot.key]), 1)
        self.assertNoSecret(out.getvalue())
        self.assertIn("KeyError", self.state["blocked"])

    def test_a_secret_is_not_cut_in_two_before_it_is_found(self):
        self.pilot()
        for size in (450, 480, 495):
            with self.assertRaises(autopilot.Stop) as caught:
                autopilot.run([sys.executable, "-c", f"import sys; sys.exit({GH!r} + ' ' + 'x' * {size})"])
            self.assertEqual(left(str(caught.exception)), [], size)

    def test_an_error_that_is_split_over_lines(self):
        """Claude's own error output arrives line by line, and only the last line is shown."""
        for name in ("GitHub token over two lines", "private key that is cut off", "header on two lines", "known value over two lines"):
            with self.subTest(name):
                self.script({"dies": SECRETS[name]})
                done = self.round(MY_DEPLOY_TOKEN=KNOWN)
                self.assertRegex(done.stdout, r"stopped with an error: .*\[REDACTED\]")
                self.assertNoSecret(done.stdout, done.stderr)
                self.again(task=None)

    def test_each_way_out_cleans_for_itself(self):
        pilot = self.pilot()
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(out):
            pilot.notify(f"see {GH}\x1b]0;owned\x07")
            pilot.notify(f"my token (the {MARK} one)")
            pilot.stopped(f"see {GH}")
        self.assertIn("see [REDACTED]", self.state["blocked"])
        self.assertNotIn("\x1b", (self.dir / "notified").read_text())
        self.assertNoSecret(out.getvalue())

    def test_the_request_is_kept_without_secrets(self):
        self.script({"says": "BLOCKED: x"})
        pilot = self.pilot()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(autopilot.Blocked):
            pilot.choose_login()
            pilot.boxed = False
            autopilot.run(["gh", "repo", "clone", "me/demo", pilot.control])
            pilot.work(pilot.task_for("M01"), f"The title is wrong: {GH}")
        self.assertIn("The title is wrong", self.state["task"]["request"])
        self.assertNoSecret()

    def test_its_own_logins_are_known_in_every_form(self):
        self.pilot()
        login = "sk-ant-oat" + MARK + "abcdefgh"
        path = self.dir / "home/claude-token"
        path.write_text(login + "\n")
        path.chmod(0o600)
        self.addCleanup(journal.KNOWN.clear)
        autopilot.stored("claude-token", "sk-ant-oat", "the login for Claude")
        for before in ("", "x", "xy"):
            encoded = base64.b64encode((before + login).encode()).decode()
            self.assertNotIn(encoded[8:30], journal.clean(f"got {encoded}"))

    def test_the_agent_does_not_go_on_without_a_log(self):
        self.goes_on({"prints": ["x"], "python": "import time; time.sleep(20)"})

    def test_nor_when_it_ignores_the_request_to_end(self):
        """Neither the agent nor a program it started."""
        mark = self.dir / "went-on"
        self.goes_on({"stubborn": True, "prints": ["x"], "python": f"import signal, time, pathlib; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(9); pathlib.Path({str(mark)!r}).touch()"})
        time.sleep(9)
        self.assertFalse(mark.exists())

    def test_nor_does_a_program_it_left_in_the_background(self):
        mark = self.dir / "went-on"
        self.script({"python": f"import subprocess, pathlib; subprocess.run(['sh', '-c', '(sleep 6; touch {mark}) &']); "
                               "log = pathlib.Path.cwd().parent / 'agent.log'; log.unlink(missing_ok=True); log.mkdir()", "prints": ["x"], "says": "ok"})
        self.round()
        self.assertIn("cannot write the log", self.state["blocked"])
        time.sleep(7)
        self.assertFalse(mark.exists())

    def test_a_container_that_cannot_be_ended_is_no_secret_on_the_screen(self):
        """After six hours a second thread ends the session. Python would print what goes wrong there as it is."""
        self.script({"python": "import time; time.sleep(3)", "says": "BLOCKED: x"})
        pilot, out = self.pilot(), io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(autopilot, "MAX_RUN", 1), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(autopilot, "end_tree", side_effect=isolation.Unavailable(f"cannot stop {GH}")):
            pilot.tick()
        self.assertNoSecret(out.getvalue())
        self.assertIn("stopped with an error", out.getvalue())

    def goes_on(self, step):
        self.script(step)
        pilot, begin, real = self.pilot(), time.monotonic(), journal.Journal.write

        def breaks(log, name, text, *args):
            if text.startswith("prints"):
                raise journal.Unwritable("cannot write the log: disk full")
            return real(log, name, text, *args)
        started = []
        popen = autopilot.subprocess.Popen
        with mock.patch.dict(os.environ, self.env), mock.patch.object(journal.Journal, "write", breaks), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(autopilot.subprocess, "Popen", side_effect=lambda *a, **k: started.append(popen(*a, **k)) or started[-1]):
            pilot.tick()
        agent = next(p for p in started if "claude" in p.args)
        self.assertNotEqual(agent.wait(10), 0)
        self.assertLess(time.monotonic() - begin, 15)
        self.assertIn("disk full", self.state["blocked"])

    def test_redaction_cannot_hide_that_the_agent_stopped(self):
        """What is decided is decided on the answer itself. Otherwise 'token:' in the line before would swallow the word."""
        for before in ("token:\n\n", "password:\n", f"-----BEGIN {PEM}\n", 'secret: "\n', "Cookie:\n"):
            with self.subTest(before):
                self.script({"branch": "feat/m01-x", "files": {"b.txt": "1"}, "says": f"I need the owner.\n{before}BLOCKED: may I?"})
                self.tick()
                self.assertIn("M01: ", self.state["blocked"] or "")
                self.again(blocked=None, task=None)

    def test_redaction_cannot_hide_a_usage_limit(self):
        self.script({"error": "password:\nhit your session limit"})
        self.assertIn("usage limit reached", self.tick())

    def test_the_cut_off_beginning_of_a_long_error_is_not_shown(self):
        key = "\n".join([MARK * 7] * 50)
        for size in (19_990, 20_010, 20_040, 21_000):  # the text is cut before, in and after the line that says what it is
            text = f"-----BEGIN {PEM}\n{key}\n"
            text += " \n" * ((size - len(text)) // 2)
            self.script({"dies": text})
            done = self.round()
            self.assertIn("stopped with an error", done.stdout)
            self.assertNoSecret(done.stdout, done.stderr)
            self.again(task=None)

    def test_an_event_too_long_to_read_is_not_taken_for_an_error(self):
        pilot = self.pilot()
        self.script({"dies": json.dumps({"type": "user", "message": {"content": "my plan " * 50}})})
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(autopilot, "MAX_LINE", 100), contextlib.redirect_stdout(out):
            pilot.tick()
        self.assertIn("stopped with an error: exit code 3", out.getvalue())
        self.assertNotIn("my plan", out.getvalue())

    def test_an_endless_crash_log_is_dropped(self):
        with (self.home / "crash.log").open("w") as file:
            file.truncate(10**9)
        self.script({"says": "BLOCKED: x"})
        self.tick()
        self.assertFalse((self.home / "crash.log").exists())

    def test_the_owner_hears_of_a_full_disk(self):
        """Then nothing can be stored either, not even that it stopped. So it says so once an hour, not in every round."""
        self.pull("fix/x", {"b.txt": "1"})
        self.full_disk({})

    def test_also_when_git_fails_first(self):
        self.full_disk({"OFFLINE": "No space left on device"})

    def test_also_when_not_even_the_lock_can_be_made(self):
        with mock.patch.object(autopilot.Autopilot, "lock", side_effect=OSError(28, "No space left on device")):
            self.full_disk({})

    def full_disk(self, env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, **env}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            pilot = self.pilot()
            hour = 1_800_000_000
            with mock.patch.object(autopilot, "private", side_effect=OSError(28, "No space left on device")), \
                    mock.patch.object(journal.Journal, "write", side_effect=journal.Unwritable("cannot write the log: No space left on device")):
                for second in range(0, 7200, 120):
                    with mock.patch.object(autopilot.time, "time", return_value=hour + second + 7):
                        autopilot.main(["tick", pilot.key])
        self.assertEqual((self.merged(), self.claude), ([], []))
        self.assertEqual((self.dir / "notified").read_text().count("it cannot store anything"), 2)

    def test_the_owner_hears_at_once_when_only_the_last_word_cannot_be_stored(self):
        pilot, real, calls = self.pilot(), autopilot.private, []

        def second_fails(path, text):
            calls.append(path)
            if len(calls) > 1:
                raise OSError(28, "No space left on device")
            real(path, text)
        with mock.patch.dict(os.environ, self.env), mock.patch.object(autopilot, "private", second_fails), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(journal.Journal, "write", side_effect=journal.Unwritable("cannot write the log")):
            pilot.stopped("a question")
        self.assertIn("a question", (self.dir / "notified").read_text())

    def test_no_message_every_round_when_nothing_can_be_stored(self):
        pilot = self.pilot()
        for tell in (lambda: pilot.leave_to_owner(1, "b", "0" * 40, "x"), pilot.all_done):
            with mock.patch.dict(os.environ, self.env), mock.patch.object(autopilot, "private", side_effect=OSError(28, "full")), self.assertRaises(OSError):
                tell()
        self.assertFalse((self.dir / "notified").exists())

    def test_the_last_message_comes_again_when_it_could_not_be_written(self):
        pilot = self.pilot()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(journal.Journal, "write", side_effect=journal.Unwritable("cannot write the log")), self.assertRaises(journal.Unwritable):
                pilot.all_done()
            pilot.all_done()
            pilot.all_done()
        self.assertEqual((self.home / "autopilot.log").read_text().count("every milestone"), 1)

    def test_the_owner_hears_of_a_folder_that_cannot_be_used(self):
        self.pilot()
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(autopilot.Path, "chmod", side_effect=PermissionError(1, "Operation not permitted")), \
                mock.patch.object(autopilot.time, "time", return_value=1_800_000_000):
            self.assertEqual(autopilot.main(["tick", "me--demo"]), 1)
        self.assertIn("Operation not permitted", (self.dir / "notified").read_text())

    def test_a_message_that_could_not_be_written_comes_again(self):
        self.github(main="success")
        self.pull("harness/x", {"b.txt": "1"})
        pilot, real = self.pilot(), journal.Journal.write
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(journal.Journal, "write", lambda log, name, text, *a: real(log, name, text, *a) if "waits" not in text else exec("raise journal.Unwritable('cannot write the log')", {"journal": journal})):
                pilot.tick()
            self.assertIn("cannot write the log", self.state["blocked"])
            self.again(blocked=None)
            self.script({"says": "BLOCKED: x"})
            pilot.tick()
        self.assertIn("waits for you", (self.home / "autopilot.log").read_text())

    def test_old_logs_go_also_while_it_is_stopped(self):
        for name in ("autopilot.log.1", "agent.log.1"):
            (self.home / name).write_text("2020-01-01 00:00:00  old\n")
            os.utime(self.home / name, (1_577_836_800,) * 2)
        self.again(blocked="something")
        self.tick()
        self.assertEqual(list(self.home.glob("*.log.1")), [])
        self.assertEqual(self.state["blocked"], "something")

    def test_cleaning_waits_for_the_round(self):
        pilot, errors = self.pilot(), io.StringIO()
        with mock.patch.dict(os.environ, self.env), pilot.lock(), contextlib.redirect_stderr(errors):
            self.assertEqual(autopilot.main(["clean", str(self.mine)]), 1)
        self.assertIn("working right now", errors.getvalue())

    def test_strange_events_do_not_stop_the_autopilot(self):
        big = '{"type": "result", "is_error": true, "num_turns": 1' + "0" * 400 + "}"
        self.script({"prints": [big, json.dumps({"type": "rate_limit_event", "rate_limit_info": "x"}), '{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1' + "0" * 400 + "}}"],
                     "error": "it broke"})
        self.assertIn("usage limit reached", self.tick())

    def test_a_secret_as_the_name_of_a_branch_is_refused(self):
        self.script({"branch": f"fix/{GH}", "files": {"b.txt": "1"}}, {"says": "BLOCKED: stop here"})
        done = self.round()
        self.assertIn("name that looks like a secret", self.claude[1]["prompt"])  # the agent can do something about it
        self.assertIn("stop here", self.state["blocked"])
        self.assertNoSecret(done.stdout, done.stderr)

    def test_messages_are_cleaned_before_they_are_cut(self):
        pilot, out = self.pilot(), io.StringIO()
        for size in (185, 192, 285, 292):
            self.script({"error": "x" * size + " " + GH})
            with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                pilot.tick()
                with mock.patch.object(autopilot.Autopilot, "step", side_effect=ValueError("x" * size + " " + GH)):
                    self.again()
                    autopilot.main(["tick", pilot.key])
            self.again(blocked=None, task=None)
        self.assertNoSecret(out.getvalue())

    def test_the_log_of_a_failed_run_is_cleaned_before_it_is_cut(self):
        pilot = self.pilot()
        pilot.boxed = True
        for size in (199_970, 199_985, 199_995):
            with mock.patch.object(autopilot, "run", return_value=mock.Mock(stdout=GH + " " + "x " * (size // 2))):
                pilot.log_of(1)
            self.assertEqual(left(pilot.files["failed.log"]), [], size)

    def test_an_older_version_may_have_left_a_text_that_nobody_looked_at(self):
        pilot = self.pilot()
        with contextlib.redirect_stdout(io.StringIO()):
            pilot.publish_saved({"name": "M01", "branch": "", "publish": ["feat/m01-x", "0" * 40, f"feat(m01): x\n\n{GH}"]})
        self.assertIn("line 3, holds what looks like a secret", self.state["task"]["refused"])

    def test_ordinary_words_are_no_secret_in_a_description(self):
        for text in ("feat(m01): reject an expired token: return 401", "takes `password: string`", "api_key = None", "GITHUB_TOKEN=${{ secrets.X }}", "Secrets: none",
                     "Password: hashed with argon2", "PASSWORD=$PASSWORD", "- [x] Token: <your token>", "branch feat/m01-sk-learn-pipeline-support"):
            self.assertEqual(autopilot.Autopilot.presentable(text)[1], 0, text)
        for name, text in SECRETS.items():
            if not name.startswith("known") and "own line" not in name:
                self.assertNotEqual(autopilot.Autopilot.presentable(text)[1], 0, name)

    def test_a_secret_that_looks_ordinary_is_still_one_in_a_description(self):
        aws = "AKIA" + "SYNTHETIC" + "ABCDEFG"
        for text in (f"token: ${aws}", f"token=${{{aws}}}", f"token: ${{{{ secrets.{GH} }}}}", f"token: ${{{{ {aws.lower()[:4]}.{aws} }}}}", f"token: ${GH}", f"token: <{GH}>", f"token: ${{{{ {GH} }}}}", "password: hunter", "password: hunter\n\nnext words", "the password: correcthorse works"):
            with mock.patch.dict(os.environ, {"DB_PASSWORD": "correcthorse"}):
                self.assertNotEqual(autopilot.Autopilot.presentable(text)[1], 0, text)

    def test_a_refusal_is_kept_without_secrets(self):
        pilot = self.pilot()
        with mock.patch.object(pilot, "publish", return_value=f"no: {GH}"), contextlib.redirect_stdout(io.StringIO()):
            pilot.publish_saved({"name": "M01", "publish": ["b", "0" * 40, "t"]})
        self.assertIn("no: [REDACTED]", self.state["task"]["refused"])

    def test_files_that_were_open_to_others_are_closed(self):
        (self.home / "lock").touch()
        for name in ("lock", "state.json"):
            (self.home / name).chmod(0o666)
        self.pilot()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(autopilot, "key_of", return_value=("me/demo", "me--demo")):
            autopilot.register(self.mine)
        self.again_mode = oct((self.home / "state.json").stat().st_mode & 0o777)
        with autopilot.Autopilot("me--demo").lock():
            self.assertEqual((self.again_mode, oct((self.home / "lock").stat().st_mode & 0o777)), ("0o600", "0o600"))

    def test_setting_limits_keeps_what_a_round_has_stored_since(self):
        pilot = self.pilot()
        self.again(network_errors=7)
        autopilot.limits(pilot, autopilot.argparse.Namespace(mb=2.0, files=None, days=None, transcript=None))
        self.assertEqual((self.state["network_errors"], self.state["log"]["mb"]), (7, 2))

    def test_limits_are_not_changed_during_a_round(self):
        pilot = self.pilot()
        errors = io.StringIO()
        with mock.patch.dict(os.environ, self.env), pilot.lock(), contextlib.redirect_stderr(errors):
            self.assertEqual(autopilot.main(["log", str(self.mine), "--mb", "2"]), 1)
        self.assertIn("working right now", errors.getvalue())

    def test_status_shows_no_secret(self):
        self.again(blocked=f"see \x1b]0;owned\x07 {GH}")
        (self.home / "autopilot.log").write_text(f"2026-01-01 00:00:00  from an older version: {GH}\n")
        out = io.StringIO()
        self.pilot()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(out):
            self.assertEqual(autopilot.main(["status", str(self.mine)]), 0)
        self.assertIn("BLOCKED: see", out.getvalue())
        self.assertNotIn("\x1b", out.getvalue())
        self.assertEqual(left(out.getvalue()), [])

    def test_status_of_a_project_whose_name_sounds_secret(self):
        self.again(blocked="M01: which colour?", repo="me/token-service")
        self.assertIn("me/token-service: BLOCKED: M01: which colour?", autopilot.status(self.pilot()))

    def test_the_log_is_not_the_transcript(self):
        self.script({"prints": [json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "my plan is long " * 50}, {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}})], "says": "BLOCKED: x"})
        self.tick()
        text = (self.home / "agent.log").read_text()
        self.assertIn("uses Bash", text)
        self.assertNotIn("my plan", text)
        self.assertLess(max(map(len, text.splitlines())), 700)

    def test_a_transcript_only_when_asked_and_still_redacted(self):
        self.again(log={"transcript": True})
        self.script({"prints": [json.dumps({"type": "user", "message": {"content": f"my plan, password={MARK}"}})], "says": "BLOCKED: x"})
        self.tick()
        self.assertIn("my plan", (self.home / "agent.log").read_text())
        self.assertNoSecret()

    def test_files_are_private(self):
        self.script({"says": "BLOCKED: x"})
        self.tick()
        for path in (self.home, self.home.parent):
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o700", path)
        for name in ("autopilot.log", "agent.log", "state.json", "lock"):
            self.assertEqual(oct((self.home / name).stat().st_mode & 0o777), "0o600", name)

    def test_without_a_log_nothing_is_merged_or_started(self):
        self.pull("fix/x", {"b.txt": "1"})
        self.script({"says": f"BLOCKED: {GH}"})
        (self.home / "autopilot.log").mkdir()  # cannot be written
        done = self.round()
        self.assertEqual((self.merged(), self.claude), ([], []))
        self.assertIn("cannot write the log", self.state["blocked"])
        self.assertNoSecret(done.stdout, done.stderr)
        self.round()
        self.assertEqual((self.dir / "notified").read_text().count("cannot write the log"), 1)

    def test_a_log_that_breaks_during_a_run_stops_it(self):
        self.script({"python": "import pathlib\nlog = pathlib.Path.cwd().parent / 'agent.log'\nlog.unlink(missing_ok=True); log.mkdir()",
                     "prints": [json.dumps({"type": "user", "message": {"content": GH}})] * 3, "branch": "feat/m01-x", "done": "M01", "push": True})
        done = self.round()
        self.assertEqual(self.merged(), [])
        self.assertIn("cannot write the log", self.state["blocked"])
        self.assertNoSecret(done.stdout, done.stderr)

    def test_a_merge_is_written_down_before_it_happens(self):
        self.pull("fix/x", {"b.txt": "1"})
        pilot, real = self.pilot(), journal.Journal.write

        def full_disk(log, name, text, *args):
            if "merg" in text:
                raise journal.Unwritable("cannot write the log: disk full")
            return real(log, name, text, *args)
        with mock.patch.dict(os.environ, self.env), mock.patch.object(journal.Journal, "write", full_disk), contextlib.redirect_stdout(io.StringIO()):
            pilot.tick()
        self.assertEqual(self.merged(), [])
        self.assertIn("disk full", self.state["blocked"])

    def test_limits_can_be_set_and_wrong_ones_are_refused(self):
        self.pilot()
        errors = io.StringIO()
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            self.assertEqual(autopilot.main(["log", str(self.mine), "--mb", "2", "--files", "1", "--days", "3"]), 0)
            self.assertEqual(self.state["log"], {"mb": 2, "files": 1, "days": 3, "transcript": False})
            self.assertEqual(autopilot.main(["log", str(self.mine), "--mb", "0"]), 1)
        self.assertIn("mb", errors.getvalue())
        self.assertEqual(self.state["log"]["mb"], 2)


if __name__ == "__main__":
    unittest.main()
