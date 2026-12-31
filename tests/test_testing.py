# SPDX-License-Identifier: Apache-2.0
"""Starts the real `test` command on a small project in a real git repository.

Only the Databricks CLI is replaced. Its stand-in runs the uploaded runner here, with real pytest.
"""
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from lakehouse_receipts.testing import source
from tests import standin

HERE = Path(__file__).resolve().parent
PYTEST = importlib.util.find_spec("pytest")
PASSING = "def test_one(): pass\ndef test_two(): pass\n"


@unittest.skipUnless(PYTEST, "pytest is not installed")
class Project(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(standin.remove, self.folder)
        self.project, self.home = self.folder / "project", self.folder / "home"
        self.home.mkdir()
        self.git("init", "-q", str(self.project), where=self.folder)
        self.environment = {"FORCE_COLOR": "1", **os.environ, "PATH": f"{standin.folder(HERE / 'bench/databricks')}{os.pathsep}{os.environ['PATH']}",
                            "WORKSPACE_FOLDER": str(self.home), "PYTHON": sys.executable}

    def git(self, *arguments, where=None):
        return subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@example.com", "-c",
                               "commit.gpgsign=false", "-c", "core.hooksPath=" + os.devnull, "-c",
                               "maintenance.auto=false", *arguments],
                              cwd=where or self.project, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, commit=True, **files):
        for name, content in files.items():
            file = self.project / name.replace("__", "/")
            file = file.with_name(file.name + ".py") if "." not in file.name else file
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)
            if commit:
                self.git("add", str(file))
        if commit:
            self.git("commit", "-qm", "x")

    def start(self, *arguments, fault=""):
        return subprocess.Popen([sys.executable, "-m", "lakehouse_receipts", "test", "--project", str(self.project),
                                 *arguments], cwd=HERE.parent, env={**self.environment, "FAULT": fault},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **standin.on_console())

    def call(self, *arguments, fault="", kept=False):
        process = self.start(*arguments, fault=fault)
        out, err = process.communicate(timeout=60)
        self.assertNotIn("Traceback", err)
        if not kept:
            self.assert_cleared()
        return subprocess.CompletedProcess([], process.returncode, out, err)

    def assert_cleared(self):
        files = self.home / "files"
        self.assertEqual([p for p in files.rglob("*") if p.is_file()] if files.exists() else [], [])

    def report(self, *arguments, fault="", kept=False):
        done = self.call(*arguments, "--json", fault=fault, kept=kept)
        paper = json.loads(done.stdout)
        self.assertEqual((paper["exit"], paper["errors"]), (done.returncode, []), done.stderr)
        return paper["runs"][0], done.returncode

    @staticmethod
    def found(report):
        return [(f["rule"].partition(".")[2], f["message"]) for f in report["findings"]]


class Results(Project):
    def test_all_pass(self):
        self.write(tests__test_a=PASSING)
        report, status = self.report()
        self.assertEqual((status, report["findings"], report["count"]["passed"]), (0, [], 2))

    def test_each_kind_of_result(self):
        self.write(conftest="import pytest\n@pytest.fixture\ndef bad(): raise RuntimeError('no table')\n",
                   tests__test_a="""import pytest
def test_good(): pass
def test_wrong():
    assert 1 + 1 == 3
def test_bad(bad): pass
@pytest.mark.skip(reason="later")
def test_later(): pass
@pytest.mark.xfail(reason="known")
def test_known(): assert 0
@pytest.mark.xfail(reason="known")
def test_fixed(): pass
""")
        report, status = self.report()
        self.assertEqual(status, 1)
        file = os.path.join("tests", "test_a.py")  # the stand-in runs pytest on this system
        self.assertEqual(self.found(report), [
            ("test-failed", f"{file}:4 test_wrong: assert (1 + 1) == 3"),
            ("test-error", f"{file}:5 test_bad: failed outside the test itself: RuntimeError: no table"),
            ("test-skipped", f"{file}:6 test_later was skipped: later")])
        self.assertEqual(report["count"], {"passed": 1, "failed": 1, "error": 1, "skipped": 1, "xfailed": 1,
                                           "xpassed": 1, "not_run": 0})
        self.assertEqual(report["findings"][0]["evidence"], {"path": file, "line": 4})

    def test_a_failure_while_clearing_up_after_a_passed_test(self):
        self.write(test_a="import pytest\n@pytest.fixture\ndef f():\n    yield\n    assert 0\ndef test_x(f): pass\n")
        self.assertEqual([r for r, _ in self.found(self.report()[0])], ["test-error"])

    def test_a_file_that_cannot_be_loaded(self):
        self.write(test_a="import nothing_here\ndef test_x(): pass\n", test_b=PASSING)
        report, status = self.report()
        self.assertEqual((status, [r for r, _ in self.found(report)]), (1, ["test-not-loaded", "tests-not-run"]))
        self.assertEqual(report["findings"][0]["message"],
                         "test_a.py could not be loaded: ModuleNotFoundError: No module named 'nothing_here'")
        self.assertIn("2 of 2 tests were not run", report["findings"][1]["message"])

    def test_tests_after_a_stop_are_not_run(self):
        self.write(conftest="def pytest_runtest_teardown(item):\n    item.session.shouldstop = 'enough'\n", test_a=PASSING)
        report, status = self.report()
        self.assertEqual((status, report["count"]["not_run"]), (1, 1))

    def test_a_plugin_that_decides_it_failed(self):
        self.write(conftest="def pytest_sessionfinish(session):\n    session.exitstatus = 1\n", test_a=PASSING)
        report, status = self.report()
        self.assertEqual((status, [r for r, _ in self.found(report)]), (1, ["pytest-failed"]))

    def test_skips_can_be_allowed(self):
        self.write(test_a=PASSING + "import pytest\n@pytest.mark.skip\ndef test_s(): pass\n",
                   test_b="import pytest\npytest.importorskip('nothing_here')\n")
        report, status = self.report()
        self.assertEqual((status, report["count"]["skipped"], report["count"]["not_run"]), (1, 2, 0))
        self.assertEqual(self.report("--allow-skipped")[1], 0)

    def test_all_skipped_is_not_a_pass(self):
        self.write(test_a="import pytest\n@pytest.mark.skip\ndef test_s(): pass\n")
        self.assertEqual(self.report()[1], 1)
        done = self.call("--allow-skipped")
        self.assertEqual((done.returncode, "every test was skipped" in done.stderr), (2, True))

    def test_the_worst_comes_first(self):
        self.write(test_a="import pytest\n@pytest.mark.skip\ndef test_s(): pass\ndef test_x(): assert 0\n")
        self.assertEqual([r for r, _ in self.found(self.report()[0])], ["test-failed", "test-skipped"])

    def test_a_failed_test_whose_fixture_also_fails(self):
        self.write(test_a="""import pytest
@pytest.fixture
def f():
    yield
    raise RuntimeError("after")
def test_x(f): assert 1 == 2, "real"
""")
        report = self.report()[0]
        self.assertEqual(self.found(report), [
            ("test-failed", "test_a.py:6 test_x: AssertionError: real"),
            ("test-error", "test_a.py:5 test_x teardown: failed outside the test itself: RuntimeError: after")])
        self.assertEqual(report["count"]["not_run"], 0)

    def test_an_unknown_fixture_is_named(self):
        self.write(test_a="def test_x(sparkk): pass\n")
        self.assertEqual(self.found(self.report()[0]), [
            ("test-error", "test_a.py:1 test_x: failed outside the test itself: fixture 'sparkk' not found")])

    @unittest.skipUnless(PYTEST and importlib.util.find_spec("_pytest.subtests"), "this pytest has no subtests")
    def test_subtests_are_reported_one_by_one(self):
        self.write(test_a="""import unittest
class T(unittest.TestCase):
    def test_fail(self):
        for n in range(3):
            with self.subTest(n=n):
                self.assertEqual(n, 1)
    def test_skip(self):
        with self.subTest(n=1):
            self.skipTest("nope")
        with self.subTest(n=2):
            pass
""")
        report, status = self.report()
        self.assertEqual((status, [r for r, _ in self.found(report)]),
                         (1, ["test-failed", "test-failed", "test-skipped"]))
        self.assertIn("0 != 1", report["findings"][0]["message"])
        self.assertIn("nope", report["findings"][2]["message"])
        self.assertEqual([report["count"][k] for k in ("passed", "failed", "skipped", "not_run")], [1, 2, 1, 0])

    def test_cache_options_in_the_settings_of_the_project(self):
        self.write(test_a=PASSING, **{"pytest.ini": "[pytest]\naddopts = --ff\n"})
        self.assertEqual(self.report()[1], 0)

    def test_a_choice_of_tests(self):
        self.write(tests__test_a=PASSING, tests__test_b="def test_three(): assert 0\n")
        report, status = self.report("tests/test_a.py", "-k", "one")
        self.assertEqual((status, [t["id"] for t in report["tests"]]), (0, ["tests/test_a.py::test_one"]))
        self.assertEqual(report["deselected"], 1)
        self.write(**{"pytest.ini": "[pytest]\nmarkers = slow\n"},
                   tests__test_c="import pytest\n@pytest.mark.slow\ndef test_four(): pass\n")
        done = self.call("-m", "slow and not test_four")
        self.assertEqual((done.returncode, "  3 left out by -k or -m" in done.stdout), (0, True), done.stdout)

    def test_the_text_and_the_audit_result(self):
        self.write(test_a="def test_x():\n    assert '\\x1b[2J' == ''\n" + PASSING)
        done = self.call()
        self.assertIn("2 passed, 1 failed;", done.stdout)
        self.assertIn("  high   test_a.py:2 test_x: ", done.stdout)
        self.assertNotIn("\x1b", done.stdout)
        audit = json.loads(self.call("--audit-json").stdout)
        self.assertEqual((audit["format"], audit["exit"], len(audit["findings"])), ("audit-result/1", 1, 1))


class Upload(Project):
    def test_only_tracked_files_as_they_are_now(self):
        self.write(src__shop="PRICE = 1\n", test_a="""import os
from shop import PRICE
def test_price(): assert PRICE == 2
def test_files(): assert sorted(p for p in os.listdir('.') if p not in ('__pycache__', '.pytest_cache')) == ['src', 'test_a.py']
""")
        self.write(commit=False, src__shop="PRICE = 2\n", secrets="KEY = 1\n")
        if standin.WINDOWS:  # git holds a link there as a text file with the address
            (self.project / "link").write_text("/etc/hosts")
            blob = self.git("hash-object", "-w", "link")
            self.git("-c", "core.symlinks=false", "update-index", "--add", "--cacheinfo", f"120000,{blob},link")
        else:
            (self.project / "link").symlink_to("/etc/hosts")
            self.git("add", "link")
        report, status = self.report()
        self.assertEqual((status, self.found(report)), (0, []))
        self.assertEqual((report["commit"], report["changed"], report["untracked"], report["left_out"]),
                         (self.git("rev-parse", "HEAD"), True, 1, ["link"]))
        out = self.call().stdout
        self.assertIn("with uncommitted changes", out)
        self.assertIn("1 file(s) not uploaded: not tracked by git", out)

    def test_no_commit_and_only_new_files(self):
        self.write(test_a=PASSING)
        self.write(commit=False, notes="x")
        self.assertEqual((self.report()[0]["changed"], self.report()[0]["untracked"]), (False, 1))
        standin.remove(self.project / ".git")
        self.git("init", "-q")
        self.git("add", "test_a.py")
        report = self.report()[0]
        self.assertEqual((report["commit"], report["changed"]), ("unknown", True))

    def test_the_same_files_have_the_same_hash(self):
        self.write(test_a=PASSING)
        first = self.report()[0]
        os.utime(self.project / "test_a.py", (1, 1))
        second = self.report()[0]
        self.assertEqual((first["sha256"], first["changed"]), (second["sha256"], False))
        self.write(test_a=PASSING + "\n")
        self.assertNotEqual(self.report()[0]["sha256"], first["sha256"])

    def test_a_script_stays_executable(self):
        self.write(**{"run.sh": "#!/bin/sh\n"})
        if standin.WINDOWS:
            self.git("update-index", "--chmod=+x", "run.sh")
        else:
            (self.project / "run.sh").chmod(0o755)
        self.write(test_a="import os\ndef test_x(): assert os.access('run.sh', os.X_OK)\n")
        self.assertEqual(self.report()[1], 0)
        with zipfile.ZipFile(io.BytesIO(source(self.project)[0])) as archive:
            modes = {i.filename: i.external_attr >> 16 & 0o777 for i in archive.infolist()}
        self.assertEqual(modes, {"run.sh": 0o755, "test_a.py": 0o644})

    def test_the_request(self):
        self.write(test_a=PASSING)
        self.call("--environment", "5", "--minutes", "3", "--profile", "other")
        body = json.loads((self.home / "body").read_text())
        self.assertEqual(body["environments"][0]["spec"], {"environment_version": "5"})
        self.assertEqual((body["timeout_seconds"], body["tasks"][0]["max_retries"],
                          body["tasks"][0]["disable_auto_optimization"]), (180, 0, True))
        for line in (self.home / "requests").read_text().splitlines():
            self.assertIn("other", json.loads(line)["arguments"])

    def test_a_folder_that_cannot_be_used(self):
        done = self.call()
        self.assertEqual((done.returncode, "git tracks no file" in done.stderr), (2, True))
        standin.remove(self.project / ".git")
        done = self.call()
        self.assertEqual((done.returncode, "not a readable git repository" in done.stderr), (2, True))
        self.git("init", "-q")
        big = self.project / "big.bin"
        big.write_bytes(os.urandom(7_600_000))
        self.git("add", "big.bin")
        done = self.call()
        self.assertEqual((done.returncode, "The largest files are big.bin" in done.stderr), (2, True))
        self.assertFalse((self.home / "body").exists())


class Install(Project):
    """pip is replaced: the real one needs a network."""

    def setUp(self):
        super().setUp()
        (self.folder / "fake" / "pip").mkdir(parents=True)
        (self.folder / "fake" / "pip" / "__init__.py").touch()  # or an installed pip would be used
        (self.folder / "fake" / "pip" / "__main__.py").write_text("""import os, sys
from pathlib import Path
Path(os.environ["WORKSPACE_FOLDER"], "pip").write_text("\\n".join(sys.argv[1:] + [os.listdir(".")[0]]))
here = Path(__file__).parent.parent
if "broken" in sys.argv: print("ERROR: No matching distribution"); sys.exit(1)
if "pyspark" in sys.argv:
    (here / "pyspark-9.dist-info").mkdir(exist_ok=True)
    (here / "pyspark-9.dist-info" / "METADATA").write_text("Name: pyspark\\nVersion: 9\\n")
(here / "extra.py").write_text("")
if "-e" in sys.argv:
    (here / "linked.pth").write_text(os.path.abspath(sys.argv[-1]) + "\\n")
""")
        self.environment["PYTHONPATH"] = str(self.folder / "fake")
        self.write(test_a="import extra\ndef test_x(): pass\n")

    def test_packages_are_installed_in_the_project_first(self):
        self.assertEqual(self.report("--install=-r 'my file.txt'")[1], 0)
        self.assertEqual((self.home / "pip").read_text().splitlines()[-3:], ["-r", "my file.txt", "test_a.py"])

    def test_an_editable_install_can_be_imported(self):
        self.write(libs__core__corelib="", test_b="import corelib\ndef test_x(): pass\n")
        self.assertEqual(self.report("--install=-e libs/core")[1], 0)

    def test_a_password_in_an_address_is_not_shown(self):
        address = "https://bob:s3cret@example.com/simple"
        for package, status in (("extra", 0), ("broken", 2)):
            done = self.call(f"--install=--index-url {address} {package}", "--json")
            self.assertEqual(done.returncode, status, done.stderr)
            self.assertNotIn("s3cret", done.stdout + done.stderr)
            self.assertIn("https://***@example.com/simple", done.stdout)

    def test_a_failed_install_and_a_changed_spark_stop_the_run(self):
        for package, words in (("broken", "failed: ERROR: No matching distribution"), ("pyspark", "changed pyspark")):
            done = self.call("--install", package)
            self.assertEqual((done.returncode, words in done.stderr), (2, True), done.stderr)


class NoResult(Project):
    """Whatever goes wrong, the status is 2 and nothing is left behind."""

    def setUp(self):
        super().setUp()
        self.write(test_a=PASSING)

    def test_faults(self):
        for fault, words in (("crash", "ended as FAILED without a result: out of memory"), ("upload", "no space"),
                             ("changed", "changed on the way"), ("other result", "not from this run")):
            with self.subTest(fault):
                done = self.call(fault=fault)
                self.assertEqual((done.returncode, done.stdout, words in done.stderr), (2, "", True), done.stderr)

    def test_no_test_and_a_wrong_name(self):
        done = self.call("-k", "nothing")
        self.assertEqual((done.returncode, "found no test to run" in done.stderr), (2, True))
        done = self.call("missing.py")
        self.assertEqual((done.returncode, "file or directory not found: missing.py" in done.stderr), (2, True))

    def test_a_process_that_ends_early(self):
        self.write(test_b="import os\ndef test_x(): os._exit(0)\n")
        done = self.call()
        self.assertEqual((done.returncode, "the run left no result" in done.stderr), (2, True))

    def test_a_refused_run_is_not_said_to_be_going(self):
        done = self.call(fault="refused")
        self.assertEqual((done.returncode, "may still be going" in done.stderr), (2, False), done.stderr)
        self.assertIn("may still be going", self.call(fault="refused unseen").stderr)

    def test_one_lost_answer_does_not_end_the_run(self):
        self.assertEqual(self.report(fault="one bad answer")[1], 0)
        self.assertFalse((self.home / "cancelled").exists())

    def test_a_submit_whose_answer_was_lost_is_cancelled(self):
        self.assertEqual(self.call(fault="lost answer").returncode, 2)
        self.assertEqual((self.home / "cancelled").read_text(), "5")

    def test_an_interrupt_cancels_and_clears_away(self):
        for name in (signal.SIGINT,) if standin.WINDOWS else (signal.SIGTERM, signal.SIGINT):
            process = self.start(fault="never ends")
            until = time.monotonic() + 20
            while not (self.home / "asked").exists() and time.monotonic() < until:
                time.sleep(0.05)
            standin.interrupt(process, name)
            _, err = process.communicate(timeout=30)
            self.assertEqual((process.returncode, "interrupted" in err), (2, True), err)
            self.assertEqual((self.home / "cancelled").read_text(), "5")
            self.assert_cleared()
            for file in ("asked", "cancelled"):
                (self.home / file).unlink()

    def test_a_second_interrupt_does_not_stop_the_clearing_away(self):
        process = self.start(fault="never ends, slow to cancel")
        for file in ("asked", "cancelling"):
            until = time.monotonic() + 20
            while not (self.home / file).exists() and time.monotonic() < until:
                time.sleep(0.05)
            standin.interrupt(process, signal.SIGINT)
        _, err = process.communicate(timeout=30)
        self.assertEqual((process.returncode, "may still be going" in err), (2, False), err)
        self.assertEqual((self.home / "cancelled").read_text(), "5")
        self.assert_cleared()

    def test_files_that_could_not_be_deleted_are_named(self):
        report, status = self.report(fault="delete", kept=True)
        self.assertEqual((status, [r for r, _ in self.found(report)]), (1, ["not-cleaned-up"]))
        self.assertIn("/Users/ana@example.com/.lakehouse-receipts-", report["findings"][0]["message"])


if __name__ == "__main__":
    unittest.main()
