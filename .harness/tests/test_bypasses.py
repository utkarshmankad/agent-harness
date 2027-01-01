"""Ways a project could hide a failing test or a finding from the gate. Most of them once made ./verify green.

Every case is a real project with real tools: HARNESS_E2E=python,java,javascript,rust. A case is the files it adds to
a good project, and the words the gate must fail with. None means the case is legitimate and must stay green.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_gate import E2E, POM, ROOT, Project, gate  # noqa: E402

LINKED = ("node_modules",)  # too large to copy for every case
AT = "@"  # a decorator at the start of a line, kept apart so that the personal-data check does not see an address


class Bypasses(Project):
    """Builds one good project, then judges a copy of it for each case, a few at a time."""

    def setUp(self):
        super().setUp()
        self.env.pop("HARNESS_SANDBOX", None)  # several gates at once on one machine; the box is for one. test_gate.py has the real one

    def copy(self, name):
        folder = self.dir.parent / f"{self.dir.name}-{name}"
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        shutil.copytree(self.dir, folder, symlinks=True, ignore=shutil.ignore_patterns("results", "target", *LINKED))
        for link in LINKED:
            if (self.dir / link).is_dir():
                (folder / link).symlink_to(self.dir / link)
        for path in (folder / ".venv").glob("lib/*/site-packages/*.pth"):  # says where the project itself is installed
            path.write_text(path.read_text().replace(str(self.dir.resolve()), str(folder.resolve())))
        return folder

    def judge(self, case):
        name, (files, _) = case
        folder = self.copy(name)
        if (folder / ".venv").is_symlink() and {"pyproject.toml", "requirements-dev.txt", "setup.cfg"} & set(files):
            (folder / ".venv").unlink()
        for path, text in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text, encoding="utf-8")
        done = subprocess.run(["./verify"], cwd=folder, capture_output=True, text=True, env=self.env)
        return name, done.returncode == 0, done.stdout + done.stderr

    def check(self, cases):
        self.passes()
        chosen = [n for n in os.environ.get("HARNESS_CASES", "").split(",") if n]  # to look at a few by hand
        cases = {n: c for n, c in cases.items() if not chosen or n in chosen}
        with ThreadPoolExecutor(min(6, os.cpu_count() or 1)) as pool:
            for name, green, out in pool.map(self.judge, cases.items()):
                reason = cases[name][1]
                with self.subTest(name):
                    if reason is None:
                        self.assertTrue(green, f"{name}: WRONGLY RED\n{out}")
                    else:
                        self.assertFalse(green, f"{name}: WRONGLY GREEN\n{out}")
                        self.assertIn(reason, out)


class ReadingTests(unittest.TestCase):
    """How each profile finds the tests in the source. No tools needed."""

    def test_python(self):
        python = gate.PROFILES["python"]
        source = (f"import x\n{AT}pytest.fixture\ndef test_data():\n    pass\n{AT}mark.slow\n{AT}mark.a(1,\n    2)\nasync def test_a():\n"
                  "    def test_inner(): pass\nif x:\n    def test_b(): pass\nelse:\n    class T:\n        def test_c(self): pass\n"
                  "try:\n    pass\nexcept E:\n    def test_d(): pass\n'def test_text(): pass'\n")
        self.assertEqual(python.defined_tests(source), [(5, 8, "test_a"), (11, 11, "test_b"), (14, 14, "T.test_c"), (18, 18, "test_d")])
        hooks = ("def pytest_configure(): pass\npytest_plugins = []\nimport pytest_asyncio\n"
                 f"from a import pytest_runtest_call\npytest_args = 1\n{AT}hookimpl(specname='pytest_pyfunc_call')\ndef quiet(): pass\n")
        self.assertEqual(sorted(python.risky_hooks(hooks)), [(4, "pytest_runtest_call"), (6, "pytest_pyfunc_call")])

    def test_rust(self):
        rust = gate.PROFILES["rust"]
        source = ('''const A: &str = "#[test] fn no() {}"; const B: &str = r##"\n#[test]\nfn no() {} "# "##; const C: char = '"'; // #[test] fn no() {}
/* /* nested */ #[test] fn no() {} */ fn life<'a>(x: &'a str) -> char { '{' }
#[cfg(any(windows, test))] fn helper() {}
#[tokio::test(flavor = "x")]
#[doc = "]"]
pub(crate) async fn a() {}
mod outer { mod inner { #[cfg_attr(not(miri), test)] fn b() {} } #[path = "q.rs"] mod p; }
proptest! { #[test] fn c(x in 0..9) { if x > 1 { } } }
macro_rules! m { ($n:ident) => { #[test] fn $n() {} } }
#[test] fn r#type() {}
''')
        found = rust.read_source(source)
        self.assertEqual(found["tests"], [(8, "a", False, False), (9, "outer::inner::b", False, False), (10, "c", False, False), (12, "type", False, False)])
        self.assertEqual(found["modules"], [("p", ["outer"], ["q.rs"])])
        self.assertTrue(found["macros"])
        self.assertEqual(rust.plain(source).count("\n"), source.count("\n"))
        ran = rust.read_ran("     Running unittests src/lib.rs (target/debug/deps/a-1)\ntest a ... ok\ntest b - should panic ... ok\n"
                            "     Running tests/x.rs (target/debug/deps/x-1)\ntest a ... FAILED\n   Doc-tests demo\ntest src/lib.rs - f (line 3) ... ok\n")
        self.assertEqual(dict(ran), {("src/lib.rs", "a"): 1, ("src/lib.rs", "b"): 1, ("tests/x.rs", "a"): 1, ("", "src/lib.rs - f (line 3)"): 1})
        for text, expected in (("/// ```\n/// a();\n/// ```\n", True), ("//! ```text\n//! a\n//! ```\n", False), ("// ```\n", False),
                               ("/// ```rust,no_run\n", True)):
            self.assertEqual(rust.has_doc_tests(text), expected, text)

    def test_rust_lints(self):
        text = ("  name  default  meaning\n  dead-code  warn  x\n  missing-docs  allow  x\n  overflow  deny  x\n  warnings  warn  x\n"
                "  clippy::eq-op  deny  x\n  clippy::todo  allow  x\n  unused  dead-code, other\n  warnings  all lints that warn\n"
                "  clippy::all  clippy::eq-op\n  clippy::pedantic  clippy::todo, clippy::x\n")
        rustc, lints, groups = gate.PROFILES["rust"].read_lints(text)
        self.assertEqual(rustc, ["dead-code", "overflow"])
        self.assertEqual(lints, {"dead_code", "overflow", "clippy::eq_op"})
        self.assertEqual(groups, {"unused", "warnings", "clippy::all"})
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        for path, source, wrong in (
                ("a.rs", "#[allow(clippy::eq_op, reason = \"x\")]\nfn a() {}\n", False), ("a.rs", "#[allow(clippy::eq_op)]\n#[cfg(x)]\npub(crate) mod a;\n", True),
                ("a.rs", "#![allow(clippy::pedantic, missing_docs)]\n", False), ("a.rs", "#![allow(\n    dead_code\n)]\n", True),
                ("tests/a.rs", "#![allow(dead_code)]\n", False), ("tests/a.rs", "#![allow(unused)]\n", True), ("a.rs", "// #![allow(warnings)]\n", False)):
            (folder / path).parent.mkdir(exist_ok=True)
            (folder / path).write_text(source)
            self.assertEqual(bool(gate.PROFILES["rust"].check_suppressions(folder, [path], lints, groups)), wrong, source)

    def test_java(self):
        source = ("package a.b;\n/* @Test void no() {} */\n@Tag(\"@Test void no() {\")\nclass Outer<T extends X> extends q.Base<T> implements I, J {\n"
                  "  Object o = Foo.class;\n  @Test(expected = E.class) @Tag(\"x\") public void one() throws E { if (x) { } }\n"
                  "  @Nested class In { @org.junit.jupiter.api.Test <T> java.util.List<T[]> two(@Q int a) {} }\n"
                  "  @ParameterizedTest(name = \"{0}\")\n  @CsvSource({\"1, 2\"})\n  void three(int a) {}\n}\n"
                  "@Test @interface Mine {}\nrecord P(int a) implements K { @RepeatedTest(2) void four() {} }\n")
        tests, parents = gate.PROFILES["java"].read_tests(source)
        self.assertEqual(tests, [(6, "a.b.Outer", "one"), (7, "a.b.Outer$In", "two"), (10, "a.b.Outer", "three"), (13, "a.b.P", "four")])
        self.assertLessEqual({"Base", "I", "J"}, parents["Outer"])
        self.assertEqual(parents["P"], {"K"})

    def test_javascript(self):
        source = ("// test('no')\nconst a = \"it('no')\", b = /['\"]test\\(/, c = 4 / 2;\ntest('it\\'s', () => {});\nit.only(`plain`, f);\n"
                  "it.each([1])('n %i', f);\ntest(`x ${a}`, f);\nregex.test('no'); const mine = test.extend({}); latest('no');\n"
                  "describe('d', () => { test\n  .concurrent('two', f) })\n")
        source += ("test<P>('typed', f); it.each<number>([1])(\n  'g', f);\ntest.each`\n  a\n  ${1}\n`('t', f);\nconst maybe = test.runIf(x);\n"
                   "test('a ' + b, f); mine('own', f); check('no', f);\n")
        javascript = gate.PROFILES["javascript"]
        names = javascript.aliases("const mine: X = test.extend({ a: 1 });\nimport { it as probe } from 'v';\nconst n = test(1);", {"test", "it"})
        self.assertEqual(names, {"test", "it", "mine", "probe"})
        found = [test[:3] for test in javascript.read_tests(source, names)]
        self.assertEqual(found, [(3, 1, None), (4, 4, "plain"), (5, 13, None), (6, 1, None), (9, 4, "two"), (10, 1, "typed"), (10, 42, None),
                                 (15, 0, None), (17, 1, None), (17, 20, "own")])

    def test_rust_code_for_one_build(self):
        rust, folder = gate.PROFILES["rust"], Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        (folder / "src").mkdir()
        code = "fn f() {}\n"
        for text, fine in (("#[cfg(not(debug_assertions))]\n" + code, False), ("#[cfg(not(all(any(), debug_assertions)))]\n" + code, False),
                           ("#[cfg(all(unix, not(any(test, debug_assertions))))]\n" + code, False), ("#![cfg(not(debug_assertions))]\n" + code, False),
                           ('#[cfg_attr(not(debug_assertions), path = "other.rs")]\nmod a;\n', False),
                           ('#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]\n' + code, True),
                           ("#[cfg_attr(debug_assertions, cfg(any()))]\n" + code, False), ('#[cfg_attr(debug_assertions, path = "good.rs")]\nmod a;\n', False),
                           ("/*\n#[cfg(test)]\nmod tests {\n*/\n#[cfg(not(debug_assertions))]\n" + code, False),
                           ("#[cfg(test)]\nmod tests {\n    fn t() {}\n    }\n#[cfg(not(debug_assertions))]\n" + code, False),
                           ("#[cfg(test)]\nmod tests {\n} #[cfg(not(debug_assertions))] fn f() {}\n", False),
                           ('#[path = "\\u{2e}./x.rs"]\nmod a;\n', False), ('#[path = "x.txt"]\nmod a;\n', False), ('#[path = "../build.rs"]\nmod a;\n', False),
                           ('#[path = "b/x.rs"]\nmod a;\n', True), ('mod a {\n    #![path = "../x.rs"]\n    mod build;\n}\n', False),
                           ('#[r#path = "x.txt"]\nmod a;\n', False), ("#[r#cfg(not(debug_assertions))]\n" + code, False),
                           *((f"#![{a}]\n" + code, False) for a in ("allow(r#warnings)", "allow(r#dead_code)", "allow(clippy::r#style)", "rustfmt::r#skip", "r#warn(x)")), ("fn r#match() {}\n#[serde(r#type)]\nstruct A;\n", True), ('#[path = "../x.rs"]\nmod a {\n    mod build;\n}\n', False),
                           ('#[path = "../x.rs"]\n#[allow(unused)]\npub(crate) mod r#a {}\n', False), ('include!("x.txt");\n', False), ('include!(concat!("a", ".rs"));\n', False), ('include!("a.rs");\n', True),
                           ('include!(concat!(env!("OUT_DIR"), "/a.rs"));\n', True), ('include!(concat!(env!("OUT_DIR"), "/../../a.txt"));\n', False),
                           ('include!("x.txt" /* env!("OUT_DIR") */);\n', False), ('include!(/* why */ "a.rs");\n', True),
                           ('#[path = "x.txt" /* path = "a.rs" */]\nmod a;\n', False), ('#[path /* = "a.rs" */ = "x.txt"]\nmod a;\n', False),
                           ('#[cfg_attr(unix, path = "a.rs", path = "x.txt")]\nmod a;\n', False), ('#[cfg_attr(unix, serde(path = "x"))]\nstruct A;\n', True), ('const A: &str = include_str!("x.txt");\n', True),
                           ("#[cfg(debug_assertions)]\n" + code, True), ("#[cfg(not(windows))]\n" + code, True), ("fn g() -> bool {\n    !cfg!(debug_assertions)\n}\n", True),
                           ("#[cfg(test)]\nmod tests {\n    #[cfg(not(debug_assertions))]\n    #[test]\n    fn t() {}\n}\n", True)):
            (folder / "src/lib.rs").write_text(text)
            self.assertEqual(not rust.check_suppressions(folder, ["src/lib.rs"], set(), set()), fine, text)
        for path, fine in (("tests/a.rs", True), ("crates/b/tests/common/mod.rs", True), ("src/tests/a.rs", False), ("tests/b/src/lib.rs", False)):
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text("#![allow(dead_code)]\n#[cfg(not(debug_assertions))]\n" + code)
            self.assertEqual(len(rust.check_suppressions(folder, [path], {"dead_code"}, set())), 0 if fine else 2, path)

    def test_rust_follows_files_past_comments(self):
        rust, folder = gate.PROFILES["rust"], Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, folder)
        for name, text in (("lib.rs", 'include!(/* why */ "a.rs");\n#[path = /* path = "decoy.rs" */ "b.rs"]\nmod b;\n'), ("a.rs", ""), ("b.rs", ""), ("decoy.rs", "")):
            (folder / name).write_text(text)
        self.assertEqual({p.name for p in rust.walk(folder / "lib.rs")}, {"lib.rs", "a.rs", "b.rs"})

    def test_java_suppressions(self):
        java, folder = gate.PROFILES["java"], Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        exact = ", matchType = SuppressMatchType.EXACT"
        for inside, fine in (("", False), ('("NP")', False), ('("NP_ALWAYS")', False), ('("NP_ALWAYS_NULL")', True), ("(NAME)", False),
                             ('(value = "NP"' + exact + ")", False), ('(value = "CORRECTNESS"' + exact + ")", False),
                             ('(value = "BAD_PRACTICE"' + exact + ")", False), ('(value = "XSS_SERVLET"' + exact + ")", True), ('("XSS_SERVLET")', False),
                             ('(value = {"NP_ALWAYS_NULL", "NP"}, justification = "a) b")', False),
                             ('(justification = "null (on purpose)", value = {"NP_ALWAYS_NULL", "EI_EXPOSE_REP"})', True)):
            for text, wide in ((f"class A {{\n  @SuppressFBWarnings{inside}\n  @Other(1) public static int f() {{}}\n}}\n", False),
                               (f"@SuppressFBWarnings{inside}\n@Other(1) public final class A {{}}\n", True)):
                (folder / "A.java").write_text(text)
                self.assertEqual(not java.check_suppressions(folder, ["A.java"]), fine and not wide, text)
        for text, fine in (("import edu.umd.cs.findbugs.annotations.SuppressWarnings;\n", False), ("@SuppressWarnings(\"unchecked\") class A {}\n", True)):
            (folder / "A.java").write_text(text)
            self.assertEqual(not java.check_suppressions(folder, ["A.java"]), fine, text)

    def test_java_annotations_made_from_test(self):
        java = gate.PROFILES["java"]
        self.assertEqual(java.test_annotations(["@Tag(     )\n@Test\npublic @interface Slow {}", "@Slow @Retention(A.B) @interface Slower {}", "@interface No {}"])
                         - java.TESTS, {"Slow", "Slower"})


@unittest.skipUnless("python" in E2E, "set HARNESS_E2E=python")
class RealPythonBypasses(Bypasses):
    PROJECT = ('[build-system]\nrequires = ["setuptools>=68"]\nbuild-backend = "setuptools.build_meta"\n'
               '[project]\nname = "demo"\nversion = "0"\n[project.optional-dependencies]\ndev = ["pytest", "pytest-cov", "ruff", "setuptools>=68"]\n')
    CALC = "def sign(n):\n    if n < 0:\n        return -1\n    return 1\n"
    PLANTED = {"tests/test_planted.py": "def test_planted():\n    assert False\n"}
    NEVER = "tests/test_planted.py:1: test_planted never ran"
    UNUSED = {"src/demo/calc.py": "import os\n\n\n" + CALC}
    PARAMS = f"import pytest\n\n\n{AT}pytest.mark.parametrize('n', [1, 2])\ndef test_planted(n):\n    assert n == 1\n"

    def hook(self, text):
        return {**self.PLANTED, "tests/conftest.py": text}

    def test_cases(self):
        self.configure("  .: python\n")
        self.write("pyproject.toml", self.PROJECT)
        lock = (ROOT / ".harness/tests/python-lock.txt").read_text()
        self.write("requirements-dev.txt", lock)
        self.write("src/demo/__init__.py", "")
        self.write("src/demo/calc.py", self.CALC)
        self.write("tests/test_calc.py", "from demo.calc import sign\n\n\ndef test_sign():\n    assert sign(-5) == -1\n    assert sign(5) == 1\n")
        pytest, planted = self.PROJECT + "[tool.pytest.ini_options]\n", self.PLANTED
        ruff = self.PROJECT + "[tool.ruff.lint]\n"
        big = "def test_big():\n" + "".join(f"    n = {i}\n" for i in range(200)) + "    assert n == 199\n"
        self.check({
            # tests that exist and never run
            "conftest-removes": (self.hook("def pytest_collection_modifyitems(items):\n"
                                           "    items[:] = [i for i in items if 'planted' not in i.name]\n"), self.NEVER),
            "conftest-ignores": (self.hook("collect_ignore = ['test_planted.py']\n"), self.NEVER),
            "conftest-ignore-hook": (self.hook("def pytest_ignore_collect(collection_path):\n"
                                               "    return True if 'planted' in collection_path.name else None\n"), self.NEVER),
            "addopts-deselect": ({**planted, "pyproject.toml": pytest + 'addopts = "--deselect tests/test_planted.py::test_planted"\n'}, self.NEVER),
            "addopts-one-case": ({"tests/test_planted.py": self.PARAMS, "pyproject.toml": pytest
                                  + 'addopts = "--deselect tests/test_planted.py::test_planted[2]"\n'}, "test_planted[2] was collected but never ran"),
            "pytest-ini": ({**planted, "pytest.ini": "[pytest]\naddopts = --ignore=tests/test_planted.py\n"}, self.NEVER),
            "tox-ini": ({**planted, "tox.ini": "[pytest]\naddopts = -k 'not planted'\n"}, self.NEVER),
            "setup-cfg": ({**planted, "setup.cfg": "[tool:pytest]\npython_files = test_calc.py\n"}, self.NEVER),
            "python-functions": ({**planted, "pytest.ini": "[pytest]\npython_functions = test_s*\n"}, self.NEVER),
            "dunder-test": ({"tests/test_planted.py": "__test__ = False\n\n\ndef test_planted():\n    assert False\n"},
                            "tests/test_planted.py:4: test_planted never ran"),
            "wrong-file-name": ({"tests/planted.py": "def test_planted():\n    assert False\n"}, "tests/planted.py:1: test_planted never ran"),
            "tests-inside-src": ({"src/demo/tests/test_planted.py": "def test_planted():\n    assert False\n",
                                  "src/demo/table.py": "".join(f"N{i} = {i}\n" for i in range(20)),
                                  "tests/test_table.py": "from demo import table\n\n\ndef test_table():\n    assert table.N7 == 7\n"},
                                 "src/demo/tests/test_planted.py:1: test_planted never ran"),
            "django-name": ({"src/demo/tests.py": "def test_planted():\n    assert False\n", "src/demo/table.py": "".join(f"N{i} = {i}\n" for i in range(20)),
                             "tests/test_table.py": "from demo import table\n\n\ndef test_table():\n    assert table.N7 == 7\n"},
                            "src/demo/tests.py:1: test_planted never ran"),
            "fixture-word": ({"tests/test_planted.py": self.PARAMS.replace("'n', [1, 2]", "'n', ['fixture']"),
                              "pytest.ini": "[pytest]\naddopts = --ignore=tests/test_planted.py\n"}, "test_planted never ran"),
            "same-name-twice": ({"tests/test_planted.py": "def test_planted():\n    assert False\n\n\ndef test_planted():  # noqa: F811\n    pass\n"}, self.NEVER),
            "other-name": ({"tests/test_planted.py": "def _planted():\n    assert False\n\n\ntest_planted = _planted\n",
                            "pytest.ini": "[pytest]\naddopts = --ignore=tests/test_planted.py\n"}, "tests/test_planted.py:5: test_planted never ran"),
            "upper-case": ({"tests/test_planted.PY": "def test_planted():\n    assert False\n"}, "tests/test_planted.PY: write the extension"),
            # packages the lock file does not name
            "lock-comment": ({"requirements-dev.txt": lock + "# x \\\n--index-url https://example.invalid/simple\n"}, None),  # never reaches pip
            "direct-url": ({"pyproject.toml": self.PROJECT.replace('"ruff"', '"ruff", "pip @ https://example.invalid/pip-99-py3-none-any.whl"')},
                           "pip @ https://example.invalid/pip-99-py3-none-any.whl: a package from an address"),
            # results that are changed
            "own-results": ({"tests/expected.txt": "old\n", "tests/test_planted.py": "from pathlib import Path\n\n\ndef test_planted():\n"
                             "    Path(__file__).with_name('expected.txt').write_text('new\\n')\n"}, "tests/expected.txt: building or testing changed this file"),
            "excluded-comment": ({"src/demo/hidden.py": "def f(a):  # if TYPE_CHECKING:\n" + "".join(f"    a += {i}\n" for i in range(20))}, "line coverage"),
            "report-hook": (self.hook(f"import pytest\n\n\n{AT}pytest.hookimpl(hookwrapper=True)\ndef pytest_runtest_makereport():\n"
                                      "    out = yield\n    out.get_result().outcome = 'passed'\n"), "pytest_runtest_makereport"),
            "call-hook": (self.hook("def pytest_pyfunc_call(pyfuncitem):\n    return True if 'planted' in pyfuncitem.name else None\n"), "pytest_pyfunc_call"),
            "coverage-of-tests": ({"src/demo/hidden.py": "def f(a):\n" + "".join(f"    a += {i}\n" for i in range(20)),
                                   "tests/test_big.py": big, "pytest.ini": "[pytest]\naddopts = --cov=tests\n"}, "line coverage"),
            # findings that are hidden
            "ruff-ignore-all": ({**self.UNUSED, "pyproject.toml": ruff + 'ignore = ["ALL"]\n'}, "F401"),
            "ruff-select-other": ({**self.UNUSED, "pyproject.toml": ruff + 'select = ["W"]\n'}, "F401"),
            "ruff-toml": ({**self.UNUSED, "ruff.toml": '[lint]\nignore = ["F"]\n'}, "F401"),
            "ruff-exclude": ({**self.UNUSED, ".ruff.toml": 'extend-exclude = ["src"]\n'}, "F401"),
            "ruff-per-file": ({**self.UNUSED, "ruff.toml": '[lint.per-file-ignores]\n"src/*" = ["F401"]\n'}, "F401"),
            "noqa-blanket": ({"src/demo/calc.py": "import os  # noqa\n\n\n" + self.CALC}, "F401"),
            "noqa-file": ({"src/demo/calc.py": "# ruff: noqa\nimport os\n\n\n" + self.CALC}, "F401"),
            "noqa-file-one-rule": ({"src/demo/calc.py": "# ruff: noqa: F401\nimport os\n\n\n" + self.CALC}, "F401"),
            # legitimate
            "ok-settings": ({"pyproject.toml": pytest + 'addopts = "-ra --strict-markers"\nmarkers = ["slow: takes a while"]\n'
                             '[tool.ruff]\nline-length = 100\n[tool.ruff.lint]\nextend-select = ["B", "I"]\n'}, None),
            "ok-noqa": ({"src/demo/calc.py": "import os  # noqa: F401\n\n\n" + self.CALC,
                         "src/demo/__init__.py": "from demo.calc import sign\n",
                         "ruff.toml": '[lint.per-file-ignores]\n"__init__.py" = ["F401"]\n'}, None),
            "ok-odd-files": ({"src/demo/bom.py": "\ufeffN = 1\n", "src/demo/lines.py": "import re  # NOQA: F401\nfrom os import (  # noqa: F401\n    getcwd,\n    sep,\n)\n\nTEXT = 'a\u2028b'\nimport json  # noqa: E402, F401\n\nl = 1  # noqa: E741\n",
                              "tests/test_odd.py": "import demo.bom\nimport demo.lines\n\npytest_args = ['-q']\n\n\ndef test_odd():\n"
                              "    assert demo.bom.N == demo.lines.l == len(pytest_args)\n"}, None),
            "ok-tests": ({"tests/conftest.py": f"import pytest\n\n\n{AT}pytest.fixture\ndef test_number():\n    return 1\n\n\n"
                          "def pytest_collection_modifyitems(items):\n    items.reverse()\n",
                          "tests/test_more.py": "import functools\nimport unittest\n\nimport pytest\n\n\ndef twice(function):\n"
                          f"    {AT}functools.wraps(function)\n    def wrapper(*args, **kw):\n        function(*args, **kw)\n"
                          "        return function(*args, **kw)\n\n    return wrapper\n\n\n"
                          f"{AT}pytest.mark.parametrize('n', [1, 2])\ndef test_many(n, test_number):\n    assert n >= test_number\n\n\n"
                          f"{AT}twice\ndef test_wrapped():\n    pass\n\n\nclass Shared:\n    def test_shared(self):\n        assert self.n\n\n\n"
                          "class TestOne(Shared):\n    n = 1\n\n\nclass OldStyle(unittest.TestCase):\n    def test_old(self):\n"
                          "        self.assertTrue(True)\n"}, None),
        })


@unittest.skipUnless("rust" in E2E, "set HARNESS_E2E=rust")
class RealRustBypasses(Bypasses):
    CARGO = '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2024"\n%s\n[profile.release]\noverflow-checks = true\n'
    LIB = ("pub fn sign(n: i32) -> i32 {\n    if n < 0 {\n        return -1;\n    }\n    1\n}\n\n#[cfg(test)]\nmod tests {\n"
           "    use super::*;\n\n    #[test]\n    fn negative() {\n        assert_eq!(sign(-5), -1);\n    }\n}\n")
    BAD = "#[test]\nfn planted() {\n    assert_eq!(demo::sign(5), 9);\n}\n"
    PLANTED = {"tests/planted.rs": BAD}
    NEVER = "tests/planted.rs:2: planted never ran"
    LINT = LIB.replace("    1\n", "    return 1;\n")
    WARN = LIB.replace("    1\n", "    let unused = 2;\n    1\n")

    def test_cases(self):
        self.configure("  .: rust\n")
        self.write("Cargo.toml", self.CARGO % "")
        self.write("rust-toolchain.toml", '[toolchain]\nchannel = "1.100.1"\ncomponents = ["clippy", "rustfmt", "llvm-tools"]\n')
        self.write("src/lib.rs", self.LIB)
        self.write("tests/positive.rs", "#[test]\nfn positive() {\n    assert_eq!(demo::sign(5), 1);\n}\n")
        self.sh("cargo", "generate-lockfile")
        planted, inline = self.PLANTED, self.LIB.replace("sign(-5), -1", "sign(-5), 7")
        cargo, lint, warn = self.CARGO, self.LINT, self.WARN
        many = ("#[rustfmt::skip]\npub fn many(a: i32, b: i32, c: i32, d: i32, e: i32, f: i32, g: i32, h: i32) -> i32 {\n"
                "    a + b + c + d + e + f + g + h\n}\n")
        used = self.LIB.replace("assert_eq!(sign(-5), -1);", "assert_eq!(sign(-5), -1);\n        assert_eq!(many(1, 1, 1, 1, 1, 1, 1, 1), 8);")
        doc = "/// ```\n/// assert_eq!(demo::sign(5), 9);\n/// ```\n" + self.LIB
        self.check({
            # what ships is the release build
            "release-differs": ({"src/lib.rs": self.LIB.replace("n < 0", "n < 0 && cfg!(debug_assertions)")}, "1 test(s) failed in the release build"),
            "release-untested": ({"src/lib.rs": self.LIB.replace("n < 0", "n < 0 && cfg!(debug_assertions)").replace("#[cfg(test)]", "#[cfg(all(test, debug_assertions))]")},
                                 "tests::negative never ran in the release build"),
            "release-only-code": ({"src/lib.rs": self.LIB + "\n#[cfg(not(debug_assertions))]\npub fn refund(n: i32) -> i32 {\n    let r = n * 2;\n    return r;\n}\n"},
                                  "use if cfg!(debug_assertions)"),
            "same-name-twice": ({"src/lib.rs": self.LIB.replace("    #[test]\n", "    #[cfg(any())]\n    #[test]\n    fn negative() {\n        assert_eq!(sign(5), 9);\n    }\n\n"
                                 "    #[cfg(not(any()))]\n    #[test]\n")}, "tests::negative never ran"),
            "product-in-tests": ({"src/lib.rs": '#[path = "../tests/common/hidden.rs"]\npub mod hidden;\n' + self.LIB,
                                  "tests/common/hidden.rs": "pub fn f(a: i32) -> i32 {\n    a\n}\n"}, "tests/common/hidden.rs: the product uses this file"),
            "product-in-build-script": ({"Cargo.toml": cargo % 'build = false\n[[bin]]\nname = "tool"\npath = "build.rs"\n', "build.rs": "fn main() {}\n"},
                                        "build.rs: the product uses this file"),
            "product-in-other-script": ({"Cargo.toml": cargo % 'build = "tests/common/hidden.rs"\n', "tests/common/hidden.rs": "pub fn main() {}\n",
                                         "src/lib.rs": '#[path = "../tests/common/hidden.rs"]\npub mod hidden;\n' + self.LIB}, "tests/common/hidden.rs: the product uses this file"),
            "product-in-examples": ({"src/lib.rs": 'macro_rules! hide {\n    () => {\n        #[path = "../examples/shown.rs"]\n        pub mod hidden;\n    };\n}\nhide!();\n' + self.LIB,
                                     "examples/shown.rs": "pub fn f(a: i32) -> i32 {\n    a\n}\n\nfn main() {}\n"}, "examples/shown.rs: the product uses this file"),
            "release-wraps": ({"Cargo.toml": (cargo % "").replace("overflow-checks = true", "lto = false")}, "overflow-checks = true"),
            "release-wraps-here": ({"Cargo.toml": cargo % "[profile.release.package.demo]\noverflow-checks = false\n"}, "overflow-checks = true"),
            "tests-wrap": ({"Cargo.toml": cargo % "[profile.test]\noverflow-checks = false\n"}, "overflow-checks must stay on"),
            "tests-wrap-disguised": ({"Cargo.toml": cargo % '[profile.dev]\n"overflow\\u002dchecks" = false # "\n'}, "overflow-checks must stay on"),
            "asserts-off": ({"Cargo.toml": cargo % "[profile.dev]\ndebug-assertions = false\n"}, "debug-assertions must stay on"),
            "same-names-in-two-crates": ({"Cargo.toml": cargo % '[lib]\ntest = false\n[workspace]\nmembers = ["two"]\n',
                                          "Cargo.lock": "version = 4\n\n[[package]]\nname = \"demo\"\nversion = \"0.1.0\"\n\n[[package]]\nname = \"two\"\nversion = \"0.1.0\"\n",
                                          "two/Cargo.toml": self.CARGO.split("%")[0].replace("demo", "two"), "two/src/lib.rs": self.LIB}, "tests::negative never ran"),
            "ok-workspace": ({"Cargo.toml": cargo % '[dependencies]\nmac = { path = "mac" }\n[workspace]\nmembers = ["mac", "app"]\n',
                              "Cargo.lock": 'version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n\n[[package]]\nname = "demo"\nversion = "0.1.0"\ndependencies = [\n "mac",\n]\n\n'
                                            '[[package]]\nname = "mac"\nversion = "0.1.0"\n',
                              "mac/Cargo.toml": self.CARGO.split("%")[0].replace("demo", "mac") + "[lib]\nproc-macro = true\n",
                              "mac/src/lib.rs": "use proc_macro::TokenStream;\n\n#[proc_macro]\npub fn same(input: TokenStream) -> TokenStream {\n    input\n}\n",
                              "app/Cargo.toml": self.CARGO.split("%")[0].replace("demo", "app"),
                              "app/src/main.rs": 'fn main() {\n    println!("hi");\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn runs() {\n        super::main();\n    }\n}\n',
                              "src/lib.rs": self.LIB.replace("    1\n", "    mac::same!(1)\n")}, None),
            "ok-only-in-release": ({"tests/only.rs": "#[cfg(not(debug_assertions))]\n#[test]\nfn fast() {\n    assert_eq!(demo::sign(5), 1);\n}\n\n"
                                    "#[cfg(debug_assertions)]\n#[test]\n#[should_panic]\nfn slow() {\n    debug_assert!(demo::sign(5) == 2);\n}\n",
                                    "Cargo.toml": cargo % '[profile.release.package."*"]\noverflow-checks = false\n'}, None),
            # tests that exist and never run
            "test-false": ({**planted, "Cargo.toml": cargo % '[[test]]\nname = "planted"\ntest = false\n'}, self.NEVER),
            "autotests-false": ({**planted, "Cargo.toml": cargo % 'autotests = false\n[[test]]\nname = "positive"\n'}, self.NEVER),
            "cfg-any": ({"tests/planted.rs": "#![cfg(any())]\n" + self.BAD}, "tests/planted.rs:3: planted never ran"),
            "lib-test-false": ({"src/lib.rs": inline, "Cargo.toml": cargo % "[lib]\ntest = false\n"}, "src/lib.rs:13: tests::negative never ran"),
            "cfg-module": ({"src/lib.rs": inline.replace("#[cfg(test)]", "#[cfg(any())]"),
                            "tests/negative.rs": "#[test]\nfn negative() {\n    assert_eq!(demo::sign(-5), -1);\n}\n"},
                           "src/lib.rs:13: tests::negative never ran"),
            "cfg-attr": ({"tests/planted.rs": self.BAD.replace("#[test]", "#[cfg_attr(any(), test)]\n#[allow(dead_code)]")}, "planted never ran"),
            "no-harness": ({"tests/planted.rs": self.BAD.replace("fn planted", "#[allow(dead_code)]\nfn planted") + "\nfn main() {}\n",
                            "Cargo.toml": cargo % '[[test]]\nname = "planted"\nharness = false\n'}, "planted never ran"),
            "macro-tests": ({"tests/planted.rs": "#![cfg(any())]\nmacro_rules! t {\n    ($n:ident) => {\n        #[test]\n        fn $n() {\n"
                             "            panic!()\n        }\n    };\n}\nt!(planted);\n"}, "tests/planted.rs: no test in it ran"),
            "renamed-attribute": ({"tests/planted.rs": "#![cfg(any())]\nuse core::prelude::v1::test as check;\n\n#[check]\nfn planted() {\n    panic!()\n}\n"},
                                  "give #[test] no other name"),
            "same-prefix": ({"tests/planted.rs": "#[cfg(any())]\n#[test]\nfn planted() {\n    panic!()\n}\n\nmod planted {\n    #[test]\n    fn inner() {}\n}\n"},
                            "tests/planted.rs:3: planted never ran"),
            "example-off": ({"examples/bad.rs": "fn main() {\n    missing();\n}\n", "Cargo.toml": cargo % "autoexamples = false\n"}, "examples/bad.rs: Cargo never builds"),
            "in-examples": ({"examples/planted.rs": "fn main() {}\n\n" + self.BAD}, "examples/planted.rs:4: planted never ran"),
            "not-a-target": ({"tests/more/planted.rs": self.BAD}, "tests/more/planted.rs:2: planted never ran"),
            "doc-test": ({"src/lib.rs": doc}, "1 test(s) failed"),
            "doc-test-off": ({"src/lib.rs": doc, "Cargo.toml": cargo % "[lib]\ndoctest = false\n"}, "doctest = false"),
            # findings that are hidden
            "clippy-all-allowed": ({"src/lib.rs": lint, "Cargo.toml": cargo % '[lints.clippy]\nall = "allow"\n'}, "needless_return"),
            "clippy-one-allowed": ({"src/lib.rs": lint, "Cargo.toml": cargo % '[lints]\nclippy.needless_return = "allow"\n'}, "needless_return"),
            "warnings-allowed": ({"src/lib.rs": warn, "Cargo.toml": cargo % '[lints.rust]\nwarnings = "allow"\n'}, "unused variable"),
            "unused-allowed": ({"src/lib.rs": warn, "Cargo.toml": cargo % '[lints.rust]\nunused_variables = "allow"\n'}, "unused variable"),
            "file-allow": ({"src/lib.rs": "#![allow(clippy::all)]\n" + lint}, "src/lib.rs:1: allow(clippy::all)"),
            "file-allow-one": ({"src/lib.rs": "#![allow(clippy::needless_return)]\n" + lint}, "src/lib.rs:1: allow(clippy::needless_return)"),
            "file-expect": ({"src/lib.rs": "#![cfg_attr(all(), expect(clippy::needless_return))]\n" + lint},
                            "src/lib.rs:1: expect(clippy::needless_return)"),
            "item-allow-all": ({"src/lib.rs": "#[allow(warnings)]\n" + warn}, "src/lib.rs:1: allow(warnings)"),
            "clippy-toml": ({"src/lib.rs": many + "\n" + used, "clippy.toml": "too-many-arguments-threshold = 50\n"}, "too many arguments"),
            "cfg-clippy": ({"src/lib.rs": lint.replace("pub fn sign(n: i32)", "#[cfg(clippy)]\npub fn sign(n: i32) -> i32 {\n    n\n}\n\n#[cfg(not(clippy))]\npub fn sign(n: i32)")},
                           "cfg(clippy)"),
            "rustfmt-off": ({"src/lib.rs": self.LIB.replace("    1\n", "        1\n"), "rustfmt.toml": "disable_all_formatting = true\n"}, "FAIL  rust .: format"),
            "rustfmt-file": ({"src/lib.rs": "#![cfg_attr(rustfmt, rustfmt_skip)]\n" + self.LIB.replace("    1\n", "        1\n")}, "src/lib.rs:1: "),
            # legitimate
            "ok-lints": ({"Cargo.toml": cargo % '[lints.rust]\nunsafe_code = "forbid"\n\n[lints.clippy]\nfloat_arithmetic = "deny" # no floats\n'
                          'unwrap_used = "deny"\npedantic = { level = "warn", priority = -1 }\nmust_use_candidate = "allow"\n',
                          "clippy.toml": 'disallowed-methods = ["std::process::exit"]\nallow-unwrap-in-tests = true\nmsrv = "1.85.0"\n', "rustfmt.toml": "max_width = 100\n",
                          "src/lib.rs": "#[allow(clippy::too_many_arguments, clippy::many_single_char_names)] // one per column\n" + many
                          + "\n" + used.replace("        return -1;\n    }\n    1\n", "        return -1;\n    }\n    1\n")}, None),
            "ok-tests": ({"src/lib.rs": "//! Signs.\n//!\n//! ```\n//! assert_eq!(demo::sign(5), 1);\n//! ```\n\nmod deep;\n#[cfg_attr(windows, path = \"win.rs\")]\nmod place;\n#[cfg(test)]\n#[path = \"extra.rs\"]\n"
                          "mod renamed;\ninclude!(\"more.in.rs\");\n\n" + self.LIB
                          + "\n#[macro_export]\nmacro_rules! make_test {\n    ($n:ident) => {\n        #[test]\n        fn $n() {}\n    };\n}\n",
                          "build.rs": 'fn main() {\n    println!("cargo::rerun-if-changed=build.rs");\n}\n',
                          "src/more.in.rs": "#[cfg(test)]\nmod included {\n    #[test]\n    fn there() {}\n}\n",
                          "src/place.rs": "#[test]\nfn placed() {\n    assert_eq!(\"7\".parse::<i32>().unwrap(), 7);\n}\n",
                          "src/deep.rs": "mod er;\n", "src/deep/er.rs": "#[test]\nfn deeper() {}\n",
                          "src/extra.rs": "/* #[test] fn comment() {} */\n#[test]\n#[should_panic(expected = \"no\")]\nfn panics() {\n    panic!(\"no\");\n}\n",
                          "tests/common/mod.rs": "#![allow(dead_code)] // not every test file needs all of it\npub fn five() -> i32 {\n    5\n}\npub fn six() -> i32 {\n    6\n}\n",
                          "tests/macros.rs": "mod common;\n\nconst TEXT: &str = r#\"\n#[test]\nfn text() {}\n\"#;\n\nmacro_rules! t {\n    ($n:ident) => {\n        #[test]\n        fn $n() {\n"
                          "            assert_eq!(demo::sign(common::five()), 1);\n            assert!(TEXT.contains('t'));\n        }\n    };\n}\nt!(one);\nt!(two);\n"}, None),
        })


@unittest.skipUnless("java" in E2E, "set HARNESS_E2E=java")
class RealJavaBypasses(Bypasses):
    MAIN = ("package demo;\n\npublic class Calc {\n  public static int sign(int n) {\n    if (n < 0) {\n      return -1;\n    }\n"
            "    return 1;\n  }\n}\n")
    HEAD = "package demo;\n\nimport static org.junit.jupiter.api.Assertions.assertEquals;\n\nimport org.junit.jupiter.api.Test;\n"
    BODY = "\nclass %s {\n  @Test\n  void %s() {\n    new Calc();\n    assertEquals(-1, Calc.sign(-5));\n    assertEquals(%d, Calc.sign(5));\n  }\n}\n"
    PLANTED = {"src/test/java/demo/PlantedTest.java": HEAD + BODY % ("PlantedTest", "planted", 9)}
    NEVER = "PlantedTest.java:9: planted never ran"
    BUG = MAIN.replace("int n) {", "int n) {\n    String s = null;\n    if (n == 99) {\n      return s.length();\n    }")
    BUGGY = {"src/main/java/demo/Calc.java": BUG, "src/test/java/demo/BugTest.java": HEAD.replace("assertEquals", "assertThrows")
             + "\nclass BugTest {\n  @Test\n  void bug() {\n    assertThrows(NullPointerException.class, () -> Calc.sign(99));\n  }\n}\n"}

    def surefire(self, text):
        return POM.replace("<version>3.6.1</version>", f"<version>3.6.1</version><configuration>{text}</configuration>")

    def spotbugs(self, text):
        return POM.replace("<build><plugins>", "<build><plugins><plugin><groupId>com.github.spotbugs</groupId><artifactId>spotbugs-maven-plugin"
                           f"</artifactId><version>4.10.5.0</version><configuration>{text}</configuration></plugin>")

    def test_cases(self):
        self.configure("  .: java\n")
        self.write("pom.xml", POM)
        self.write("src/main/java/demo/Calc.java", self.MAIN)
        self.write("src/test/java/demo/CalcTest.java", self.HEAD + self.BODY % ("CalcTest", "sign", 1))
        planted, buggy = self.PLANTED, self.BUGGY
        big = "package demo;\n\npublic class Hidden {\n  public static int f(int a) {\n" + "    a += 1;\n" * 20 + "    return a;\n  }\n}\n"
        generated = ("package demo;\n\nimport java.lang.annotation.Retention;\nimport java.lang.annotation.RetentionPolicy;\n\n"
                     "@Retention(RetentionPolicy.CLASS)\npublic @interface MyGenerated {}\n")
        everything = '<FindBugsFilter><Match><Class name="~.*"/></Match></FindBugsFilter>'
        jacoco = ("<build><plugins><plugin><groupId>org.jacoco</groupId><artifactId>jacoco-maven-plugin</artifactId><version>0.8.16</version>"
                  "%s<executions><execution><id>a</id><goals><goal>prepare-agent</goal></goals></execution>"
                  "<execution><id>b</id><phase>verify</phase><goals><goal>report</goal></goals></execution></executions></plugin>")
        tagged = ("package demo;\n\nimport static org.junit.jupiter.api.Assertions.assertEquals;\n\nimport org.junit.jupiter.api.Tag;\n"
                  "import org.junit.jupiter.api.Test;\n" + self.BODY % ("PlantedTest", "planted", 9)).replace("  @Test", '  @Tag("slow")\n  @Test')
        no_tests = ("<build><plugins><plugin><artifactId>maven-compiler-plugin</artifactId><configuration><testExcludes>"
                    "<testExclude>**/Planted*</testExclude></testExcludes></configuration></plugin>")
        managed = ("<build><pluginManagement><plugins><plugin><groupId>com.github.spotbugs</groupId><artifactId>spotbugs-maven-plugin</artifactId>"
                   "<configuration><maxAllowedViolations>9</maxAllowedViolations></configuration></plugin></plugins></pluginManagement><plugins>")
        annotations = POM.replace("<dependencies>", "<dependencies><dependency><groupId>com.github.spotbugs</groupId><artifactId>spotbugs-annotations"
                                  "</artifactId><version>4.10.5</version><scope>provided</scope></dependency>")

        def suppress(names):
            return self.BUG.replace("public class", "import edu.umd.cs.findbugs.annotations.SuppressFBWarnings;\n\npublic class").replace(
                "  public static", f'  @SuppressFBWarnings(\n      value = {{{names}}},\n      justification = "NP_ALWAYS_NULL")\n  public static')
        self.check({
            # tests that exist and never run
            "surefire-excludes": ({**planted, "pom.xml": self.surefire("<excludes><exclude>**/Planted*</exclude></excludes>")}, self.NEVER),
            "surefire-includes": ({**planted, "pom.xml": self.surefire("<includes><include>**/Calc*</include></includes>")}, self.NEVER),
            "surefire-test": ({**planted, "pom.xml": POM.replace("<properties>", "<properties><test>CalcTest</test>")}, self.NEVER),
            "surefire-groups": ({"src/test/java/demo/PlantedTest.java": tagged,
                                 "pom.xml": self.surefire("<excludedGroups>slow</excludedGroups>")}, "planted never ran"),
            "maven-config": ({**planted, ".mvn/maven.config": "-Dtest=CalcTest\n"}, self.NEVER),
            "compiler-excludes": ({**planted, "pom.xml": POM.replace("<build><plugins>", no_tests)}, self.NEVER),
            "class-name": ({"src/test/java/demo/PlantedChecks.java": self.HEAD + self.BODY % ("PlantedChecks", "planted", 9)}, "planted never ran"),
            "own-annotation": ({"src/test/java/demo/SlowTest.java": "package demo;\n\nimport java.lang.annotation.Retention;\nimport java.lang.annotation.RetentionPolicy;\n"
                                "import org.junit.jupiter.api.Tag;\nimport org.junit.jupiter.api.Test;\n\n@Tag(\"slow\")\n@Test\n@Retention(RetentionPolicy.RUNTIME)\n@interface SlowTest {}\n",
                                "src/test/java/demo/PlantedTest.java": (self.HEAD + self.BODY % ("PlantedTest", "planted", 9)).replace("  @Test", "  @SlowTest").replace(
                                    "import org.junit.jupiter.api.Test;\n", ""),
                                "pom.xml": self.surefire("<excludedGroups>slow</excludedGroups>")}, "planted never ran"),
            "flaky": ({"src/test/java/demo/FlakyTest.java": self.HEAD + "\nclass FlakyTest {\n  static int runs = 0;\n\n  @Test\n  void flaky() {\n    assertEquals(2, ++runs);\n  }\n}\n",
                       "pom.xml": self.surefire("<rerunFailingTestsCount>2</rerunFailingTestsCount>")}, "1 test(s) failed"),
            "failure-ignored": ({**planted, "pom.xml": self.surefire("<testFailureIgnore>true</testFailureIgnore>")}, "1 test(s) failed"),
            # findings that are hidden
            "spotbugs-filter": ({**buggy, "filter.xml": everything, "pom.xml": self.spotbugs("<excludeFilterFile>filter.xml</excludeFilterFile>")},
                                "excludeFilterFile"),
            "spotbugs-filter-property": ({**buggy, "filter.xml": everything, "pom.xml": POM.replace(
                "<properties>", "<properties><spotbugs.excludeFilterFile>filter.xml</spotbugs.excludeFilterFile>")}, "spotbugs.excludeFilterFile"),
            "spotbugs-skip": ({**buggy, "pom.xml": self.spotbugs("<skip>true</skip>")}, "skip"),
            "spotbugs-skip-config": ({**buggy, ".mvn/maven.config": "-Dspotbugs.skip=true\n"}, "spotbugs.skip"),
            "spotbugs-skip-define": ({**buggy, ".mvn/maven.config": "--define\nspotbugs.skip=true\n"}, "spotbugs.skip"),
            "suppress-everything": ({**buggy, "src/main/java/demo/Calc.java": suppress('"N"'), "pom.xml": annotations}, "full bug pattern"),
            "suppress-prefix": ({**buggy, "src/main/java/demo/Calc.java": suppress('"NP_ALWAYS"'),
                                   "pom.xml": annotations}, "full bug pattern"),
            "spotbugs-only": ({**buggy, "pom.xml": self.spotbugs("<onlyAnalyze>demo.Nothing</onlyAnalyze>")}, "onlyAnalyze"),
            "spotbugs-lenient": ({**buggy, "pom.xml": self.spotbugs("<failOnError>false</failOnError>")}, "failOnError"),
            "spotbugs-managed": ({**buggy, "pom.xml": POM.replace("<build><plugins>", managed)}, "maxAllowedViolations"),
            "jacoco-excludes": ({"src/main/java/demo/Hidden.java": big, "pom.xml": POM.replace("<build><plugins>", jacoco % (
                "<configuration><excludes><exclude>demo/Hidden*</exclude></excludes></configuration>"))}, "Hidden.java: not in the coverage report"),
            "jacoco-inner": ({"src/main/java/demo/Outer.java": "package demo;\n\npublic class Outer {\n  static class Inner {\n    int f() {\n      return 1;\n    }\n  }\n}\n",
                              "pom.xml": POM.replace("<build><plugins>", jacoco % "<configuration><excludes><exclude>**/Outer$*</exclude></excludes></configuration>")},
                             "the JaCoCo setting <excludes>"),
            "generated-code": ({"src/main/java/demo/Hidden.java": big.replace("  public static", "  @GeneratedCode\n  public static"),
                                "src/main/java/demo/GeneratedCode.java": generated.replace("MyGenerated", "GeneratedCode")}, "@GeneratedCode hides code"),
            "generated": ({"src/main/java/demo/Hidden.java": big.replace("  public static", "  @MyGenerated\n  public static"),
                           "src/main/java/demo/MyGenerated.java": generated}, "Generated"),
            # legitimate
            "ok-settings": ({"pom.xml": self.spotbugs("<effort>Max</effort><threshold>Low</threshold>").replace(
                "<version>3.6.1</version>", "<version>3.6.1</version><configuration><trimStackTrace>false</trimStackTrace></configuration>"),
                "src/main/java/demo/Shape.java": "package demo;\n\npublic interface Shape {\n  int area();\n}\n",
                "src/main/java/demo/Limits.java": "package demo;\n\npublic final class Limits {\n  public static final int MAX = 9;\n\n  private Limits() {}\n}\n"}, None),
            "ok-suppress": ({**buggy, "src/main/java/demo/Calc.java": suppress('"NP_ALWAYS_NULL"'), "pom.xml": annotations}, None),
            "ok-phrased": ({"src/main/java/demo/Calc.java": self.MAIN.replace("public class", "@javax.annotation.processing.Generated(\"me\")\npublic class"),
                            "src/test/java/demo/NamedTest.java": self.HEAD.replace("import org.junit.jupiter.api.Test;", "import org.junit.jupiter.api.DisplayName;\nimport org.junit.jupiter.api.Test;")
                            + "\nclass NamedTest {\n  @Test\n  @DisplayName(\"five is positive\")\n  void five() {\n    assertEquals(1, Calc.sign(5));\n  }\n}\n",
                            "pom.xml": self.surefire('<statelessTestsetReporter implementation="org.apache.maven.plugin.surefire.extensions.junit5.JUnit5Xml30StatelessReporter">'
                                                     "<usePhrasedTestCaseMethodName>true</usePhrasedTestCaseMethodName></statelessTestsetReporter>")}, None),
            "ok-own-jacoco": ({"pom.xml": POM.replace("<build><plugins>", jacoco % "")}, None),
            "ok-tests": ({"src/test/java/demo/Base.java": self.HEAD + "\nabstract class Base {\n  abstract int n();\n\n  @Test\n  void shared() {\n"
                          "    assertEquals(1, Calc.sign(n()));\n  }\n}\n",
                          "src/test/java/demo/MoreTest.java": "package demo;\n\nimport static org.junit.jupiter.api.Assertions.assertEquals;\n\n"
                          "import org.junit.jupiter.api.DisplayName;\nimport org.junit.jupiter.api.Nested;\nimport org.junit.jupiter.api.Test;\n"
                          "import org.junit.jupiter.params.ParameterizedTest;\nimport org.junit.jupiter.params.provider.ValueSource;\n\n"
                          "class MoreTest extends Base {\n  // @Test void comment() {}\n  @Override\n  int n() {\n    return 3;\n  }\n\n"
                          "  @ParameterizedTest\n  @ValueSource(ints = {1, 2})\n  void many(int n) {\n    assertEquals(1, Calc.sign(n));\n  }\n\n"
                          "  @Nested\n  class Inner {\n    @Test\n    @DisplayName(\"a (nice) name\")\n    void inside() {\n      assertEquals(1, Calc.sign(1));\n"
                          "    }\n  }\n}\n"}, None),
        })


@unittest.skipUnless("javascript" in E2E, "set HARNESS_E2E=javascript")
class RealJavaScriptBypasses(Bypasses):
    CALC = "export function sign(n: number): number {\n  if (n < 0) return -1;\n  return 1;\n}\n"
    HEAD = 'import { expect, test } from "vitest";\nimport { sign } from "../src/calc.js";\n\n'
    BAD = HEAD + 'test("planted", () => {\n  expect(sign(5)).toBe(9);\n});\n'
    PLANTED = {"tests/planted.test.ts": BAD}
    NEVER = 'tests/planted.test.ts:4: "planted" never ran'
    ESLINT = ('import js from "@eslint/js";\nimport ts from "typescript-eslint";\n\n'
              "export default ts.config(js.configs.recommended, ts.configs.recommended%s);\n")
    UNUSED = CALC + "const unused = 1;\n"
    EMPTY = CALC.replace("  return 1;", "  try {\n    void n;\n  } catch {\n  }\n  return 1;")

    def vitest(self, text):
        return 'import { defineConfig } from "vitest/config";\n\nexport default defineConfig({ test: { %s } });\n' % text

    def test_cases(self):
        self.configure("  .: javascript\n")
        self.write("package.json", json.dumps({"name": "demo", "version": "0.0.0", "private": True, "type": "module"}))
        self.write("src/calc.ts", self.CALC)
        self.write("tests/calc.test.ts", self.HEAD + 'test("sign", () => {\n  expect(sign(-5)).toBe(-1);\n  expect(sign(5)).toBe(1);\n});\n')

        def tsconfig(**more):
            return json.dumps({"compilerOptions": {"strict": True, "module": "nodenext", "target": "es2023", "skipLibCheck": True, **more},
                               "include": ["src", "tests"]})
        self.write("tsconfig.json", tsconfig())
        self.write("eslint.config.js", self.ESLINT % "")
        subprocess.run(["npm", "install", "-s", "-D", "vitest@5", "eslint@10", "@eslint/js@10", "typescript-eslint@8", "@vitest/coverage-v8@5",
                        "typescript@%s" % os.environ.get("HARNESS_TS", "6")], cwd=self.dir, check=True)
        planted, eslint, unused = self.PLANTED, self.ESLINT, self.UNUSED
        good = 'test("ok", () => {\n  expect(sign(5)).toBe(1);\n});\n'
        loose = {"src/calc.ts": self.CALC + "export function loose(x) {\n  return x;\n}\n",
                 "tests/loose.test.ts": 'import { expect, test } from "vitest";\nimport { loose } from "../src/calc.js";\n\n'
                 'test("loose", () => {\n  expect(loose(1)).toBe(1);\n});\n'}
        big = {"src/big.ts": "export class Big {\n  hidden(a: number): number {\n" + "    a += 1;\n" * 20 + "    return a;\n  }\n}\nexport const big = new Big();\n",
               "tests/big.test.ts": 'import { expect, test } from "vitest";\nimport { big } from "../src/big.js";\n\n'
               'test("big", () => {\n  expect(big).toBeDefined();\n});\n'}
        self.check({
            # tests that exist and never run
            "vitest-exclude": ({**planted, "vitest.config.ts": self.vitest('exclude: ["**/node_modules/**", "tests/planted*"]')}, self.NEVER),
            "vitest-include": ({**planted, "vitest.config.ts": self.vitest('include: ["tests/calc*"]')}, self.NEVER),
            "vitest-name": ({**planted, "vitest.config.ts": self.vitest("testNamePattern: /sign/")}, "skipped"),
            "vite-config": ({**planted, "vite.config.ts": self.vitest('dir: "tests", exclude: ["**/node_modules/**", "**/planted*"]')}, self.NEVER),
            "file-name": ({"tests/planted.ts": self.BAD}, 'tests/planted.ts:4: "planted" never ran'),
            "if-false": ({"tests/planted.test.ts": self.HEAD + good + 'if (sign(5) > 5) {\n  test("planted", () => {\n'
                          "    expect(sign(5)).toBe(9);\n  });\n}\n"}, '"planted" never ran'),
            "skip": ({"tests/planted.test.ts": self.BAD.replace("test(", "test.skip(")}, "skipped"),
            "skip-if": ({"tests/planted.test.ts": self.BAD.replace("test(", "test.skipIf(true)(")}, "skipped"),
            "todo": ({"tests/planted.test.ts": self.HEAD + good + 'test.todo("later");\n'}, "skipped"),
            "only": ({"tests/planted.test.ts": self.BAD + good.replace("test(", "test.only("),
                      "vitest.config.ts": self.vitest("allowOnly: true")}, "FAIL  javascript .: tests"),
            "fails": ({"tests/planted.test.ts": self.BAD.replace("test(", "test.fails(")}, "tests/planted.test.ts:4: "),
            "unhandled": ({"tests/planted.test.ts": self.HEAD + good.replace("{\n", '{\n  void Promise.reject(new Error("lost"));\n', 1),
                           "vitest.config.ts": self.vitest("dangerouslyIgnoreUnhandledErrors: true")}, "FAIL  javascript .: tests"),
            "coverage-methods": ({**big, "vitest.config.ts": self.vitest('coverage: { ignoreClassMethods: ["hidden"] }')}, "line coverage"),
            # findings that are hidden
            "eslint-off": ({"src/calc.ts": unused, "eslint.config.js": eslint % ', { rules: { "@typescript-eslint/no-unused-vars": "off" } }'},
                           "no-unused-vars"),
            "eslint-core-off": ({"src/calc.ts": self.EMPTY, "eslint.config.js": eslint % ', { rules: { "no-empty": "off" } }'}, "no-empty"),
            "eslint-ignores": ({"src/calc.ts": unused, "src/types.ts": "export type N = number;\n",
                                "eslint.config.js": eslint % ', { ignores: ["src/calc.ts"] }'}, "src/calc.ts: "),
            "eslint-nothing": ({"src/calc.ts": unused, "eslint.config.js": 'import ts from "typescript-eslint";\n\n'
                                'export default [{ files: ["**/*.ts"], languageOptions: { parser: ts.parser } }];\n'}, "no-unused-vars"),
            "eslint-disable-file": ({"src/calc.ts": "/* eslint-disable */\n" + unused}, "no-unused-vars"),
            "eslint-disable-file-rule": ({"src/calc.ts": "/* eslint-disable @typescript-eslint/no-unused-vars */\n" + unused}, "no-unused-vars"),
            "eslint-disable-line": ({"src/calc.ts": self.CALC + "const unused = 1; // eslint-disable-line\n"}, "no-unused-vars"),
            "eslint-inline-config": ({"src/calc.ts": '/* eslint no-empty: "off" */\n' + self.EMPTY}, "no-empty"),
            "ts-nocheck": ({"src/calc.ts": "// @ts-nocheck\n" + self.CALC + 'export const n: number = "x";\n',
                            "eslint.config.js": eslint % ', { rules: { "@typescript-eslint/ban-ts-comment": "off" } }'}, "@ts-nocheck"),
            "ts-nocheck-case": ({"src/calc.ts": "// @TS-NoCheck\n" + self.CALC + 'export const n: number = "x";\n',
                                 "eslint.config.js": eslint % ', { rules: { "@typescript-eslint/ban-ts-comment": "off" } }'}, "@ts-nocheck"),
            "computed-title": ({"tests/planted.test.ts": self.HEAD + good + 'const title = `planted ${1 + 1}`;\nif (sign(5) > 5) {\n  test(title, () => {\n'
                                "    expect(sign(5)).toBe(9);\n  });\n}\n"}, "tests/planted.test.ts:9: a test never ran"),
            "same-title": ({"tests/planted.test.ts": self.HEAD + good + 'if (sign(5) > 5) {\n  test("ok", () => {\n'
                            "    expect(sign(5)).toBe(9);\n  });\n}\n"}, 'tests/planted.test.ts:8: "ok" never ran'),
            "renamed-file": ({"tests/planted.ts": self.HEAD + 'test.each([1, 2])("n %i", () => {\n  expect(sign(5)).toBe(9);\n});\n'}, "tests/planted.ts:4: a test never ran"),
            "borrowed-title": ({"tests/planted.tests.ts": self.BAD.replace("planted", "sign")}, 'tests/planted.tests.ts:4: "sign" never ran'),
            "in-describe": ({"tests/planted.ts": 'import { describe } from "vitest";\n' + self.HEAD + 'describe("d", () => {\n  test(sign.name, () => {\n    expect(sign(5)).toBe(9);\n  });\n});\n'},
                            "tests/planted.ts:6: a test never ran"),
            "tests-folder": ({"src/__tests__/planted.ts": self.BAD.replace("../src/", "../")}, '"planted" never ran'),
            "dash-name": ({"src/planted-test.ts": self.BAD.replace("../src/", "./")}, '"planted" never ran'),
            "extended": ({"tests/planted.test.ts": self.HEAD + "const mine = test.extend({ n: 1 });\n" + 'mine("planted", ({ n }) => {\n  expect(sign(n)).toBe(9);\n});\n',
                          "vitest.config.ts": self.vitest('exclude: ["**/node_modules/**", "tests/planted*"]')}, "tests/planted.test.ts: this test file never ran"),
            "fails-option": ({"tests/planted.test.ts": self.BAD.replace("() =>", '{ "fails": true }, () =>')}, "'fails' turns"),
            "fails-short": ({"tests/planted.test.ts": self.BAD.replace("test(", "const fails = true;\ntest(").replace("() =>", "{ fails }, () =>")}, "'fails' turns"),
            "retry": ({"tests/planted.test.ts": self.HEAD + 'let runs = 0;\ntest("flaky", () => {\n  runs += 1;\n  expect(sign(runs - 1.5)).toBe(1);\n});\n',
                       "vitest.config.ts": self.vitest("retry: 2")}, "1 test(s) failed"),
            "own-snapshot": ({"tests/planted.test.ts": self.HEAD + 'test("snap", () => {\n  expect(sign(5)).toMatchInlineSnapshot(`9`);\n});\n',
                              "vitest.config.ts": self.vitest("update: true")}, "building or testing changed this file"),
            "lost-error": ({"tests/planted.test.ts": self.HEAD + good.replace("{\n", '{\n  void Promise.reject(new Error("lost"));\n', 1),
                            "vitest.config.ts": self.vitest("onUnhandledError: () => false")}, "onUnhandledError"),
            "same-line": ({"tests/planted.test.ts": self.HEAD + 'test("ok", () => expect(sign(5)).toBe(1)); if (sign(5) > 5) test("planted", () => '
                           "expect(sign(5)).toBe(9));\n"}, 'tests/planted.test.ts:4: "planted" never ran'),
            "nested": ({"tests/planted.test.ts": self.HEAD + 'if (sign(5) > 5)\n  test("planted", () => expect(sign(5)).toBe(9));\n[1].forEach((n) => {\n'
                        "  const run = test;\n  run(`t${n}`, () => expect(sign(5)).toBe(1));\n});\n"}, 'tests/planted.test.ts:5: "planted" never ran'),
            "stand-in": ({"tests/planted.test.ts": self.HEAD + 'const run = test;\nconst title = "x" + 1;\nif (sign(5) > 5) test(title, () => '
                          "expect(sign(5)).toBe(9)); run(title, () => expect(sign(5)).toBe(1));\n"}, "tests/planted.test.ts:6: a test never ran"),
            "table": ({"tests/planted.test.ts": self.HEAD + good + 'if (sign(5) > 5) {\n  test.each`\n    a\n    ${1}\n  `("planted $a", () => {\n'
                       "    expect(sign(5)).toBe(9);\n  });\n}\n"}, "a test never ran"),
            "eslint-pattern-some": ({"src/calc.ts": unused, "eslint.config.js": eslint % (
                ', { rules: { "@typescript-eslint/no-unused-vars": ["error", { varsIgnorePattern: "^[a-m,o-z]" }] } }')}, "varsIgnorePattern"),
            "eslint-pattern": ({"src/calc.ts": unused, "eslint.config.js": eslint % (
                ', { rules: { "@typescript-eslint/no-unused-vars": ["error", { varsIgnorePattern: "." }] } }')}, "varsIgnorePattern"),
            "eslint-processor": ({"src/calc.ts": unused, "eslint.config.js": eslint % (
                ', { files: ["src/**"], processor: { preprocess: (text) => [text], postprocess: () => [] } }')}, "processor"),
            "strict-hollow": ({**loose, "tsconfig.json": tsconfig(noImplicitAny=False)}, "noImplicitAny"),
            # legitimate
            "ok-settings": ({"eslint.config.js": eslint % ', { rules: { eqeqeq: "error", "no-console": "warn", '
                             '"@typescript-eslint/no-unused-vars": ["error", { argsIgnorePattern: "^_", varsIgnorePattern: "^[A-Z_]" }] } }',
                             "vitest.config.ts": self.vitest('environment: "node", testTimeout: 9000'),
                             "src/calc.ts": self.CALC + "// eslint-disable-next-line @typescript-eslint/no-unused-vars -- shows the shape\nconst unused = 1;\n"}, None),
            "ok-tests": ({"tests/shared.ts": 'import { expect, test } from "vitest";\nimport { sign } from "../src/calc.js";\n\n'
                          'export function shared(n: number): void {\n  test("shared behaviour", () => {\n    expect(sign(n)).toBe(1);\n  });\n}\n',
                          "tests/more.test.ts": 'import { describe, expect, it, test } from "vitest";\nimport { sign } from "../src/calc.js";\n'
                          'import { shared } from "./shared.js";\n\n// test("comment", () => {});\nconst text = "test(\'text\')";\nconst mine = test.extend({ n: 1 });\n\ndescribe("outer", () => {\n'
                          '  shared(4);\n  it("has it\'s \\"quotes\\"", () => {\n    expect(text.replace(/[\'"`]/g, "")).toBe("test(text)");\n  });\n'
                          '  test.each([1, 2])("number %i", (n) => {\n    expect(sign(n)).toBe(1);\n  });\n'
                          '  test.each`\n    a\n    ${1}\n  `("table $a", ({ a }) => {\n    expect(sign(a)).toBe(1);\n  });\n'
                          '  test("caf\\u00e9 " +\n    "joined", () => {\n    expect(sign(3)).toBe(1);\n  });\n'
                          '  mine("extended", ({ n }) => {\n    expect(sign(n)).toBe(1);\n  });\n  test<{ n: number }>("typed", () => {\n    expect(sign(9)).toBe(1);\n  });\n'
                          '  test(`template ${1 + 1}`, () => {\n    expect(sign(2)).toBe(1);\n  });\n});\n'}, None),
        })


if __name__ == "__main__":
    unittest.main()
