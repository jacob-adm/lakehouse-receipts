# SPDX-License-Identifier: Apache-2.0
"""Starts the real `plan` and `deploy` commands on a small project in a real git repository.

Only the Databricks CLI is replaced, by a stand-in that keeps a small workspace in a folder.
"""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from lakehouse_receipts.cli import quoted
from lakehouse_receipts.deploying import essence, libraries, versions
from tests import standin

HERE = Path(__file__).resolve().parent
JOB = {"jobs.night": {"name": "night", "runs": 1}}


class Shop(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(standin.remove, self.folder)
        self.project, self.home, self.saved = (self.folder / x for x in ("project", "home", "saved.json"))
        self.project.mkdir()
        self.home.mkdir()
        self.git("init", "-q")
        self.commit(**{"main.py": "print(1)\n", "resources.json": json.dumps(JOB)})

    def git(self, *arguments):
        subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@example.com", "-c", "commit.gpgsign=false",
                        "-c", "core.hooksPath=" + os.devnull, "-c", "maintenance.auto=false", *arguments],
                       cwd=self.project, check=True, capture_output=True)

    def write(self, **files):
        for name, text in files.items():
            (self.project / name).parent.mkdir(parents=True, exist_ok=True)
            (self.project / name).write_text(text)

    def commit(self, **files):
        self.write(**files)
        for name in files:
            self.git("add", name)
        self.git("commit", "-qm", "x")

    def start(self, *arguments, fault=""):
        return subprocess.Popen(
            [sys.executable, "-m", "lakehouse_receipts", *arguments, "--project", str(self.project)], cwd=HERE.parent,
            env={**os.environ, "PATH": f"{standin.folder(HERE / 'bundle/databricks')}{os.pathsep}{os.environ['PATH']}",
                 "WORKSPACE_FOLDER": str(self.home), "FAULT": fault}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, **standin.on_console())

    def call(self, *arguments, fault=""):
        process = self.start(*arguments, fault=fault)
        out, err = process.communicate(timeout=60)
        self.assertNotIn("Traceback", err)
        return subprocess.CompletedProcess([], process.returncode, out, err)

    def plan(self, *more, fault=""):
        self.saved.unlink(missing_ok=True)
        done = self.call("plan", "--save", str(self.saved), "--json", *more, fault=fault)
        self.assertEqual(done.stderr, "")
        run = json.loads(done.stdout)["runs"][0]
        self.code = run["code"]
        return run, done.returncode

    def deploy(self, fault="", code=None):
        done = self.call("deploy", str(self.saved), "--approve", code or self.code, "--json", fault=fault)
        paper = json.loads(done.stdout)
        self.assertEqual(paper["exit"], done.returncode)
        return (paper["runs"] or [None])[0], done

    def deployed(self):
        self.plan()
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["deployed"], run["findings"]), (0, True, []), done.stderr)

    def uploaded(self, name="main.py"):
        return (self.home / "files" / name).read_text()

    def operator(self, **fields):
        state = json.loads((self.home / "state.json").read_text())
        state["remote"]["jobs.night"].update(fields)
        (self.home / "state.json").write_text(json.dumps(state))

    def deployments(self):
        return sum(json.loads(x)[:2] == ["bundle", "deploy"] for x in (self.home / "requests").read_text().splitlines())

    @staticmethod
    def found(run):
        return [(f["rule"].partition(".")[2], f["message"]) for f in run["findings"]]


class Plan(Shop):
    def test_a_first_deployment(self):
        run, status = self.plan()
        self.assertEqual((status, run["findings"], run["deployed"]), (0, [], False))
        self.assertEqual([(r["name"], r["action"]) for r in run["resources"]], [("jobs.night", "create")])
        self.assertEqual(run["files"], {"main.py": "new", "resources.json": "new"})
        if not standin.WINDOWS:  # a file there has the rights of its folder
            self.assertEqual(stat.S_IMODE(self.saved.stat().st_mode), 0o600)

    def test_a_version_from_git_with_windows_line_endings_is_no_edit(self):
        self.deployed()
        (self.home / "files/main.py").write_bytes(b"print(1)\r\n")
        self.commit(**{"main.py": "print(2)\n"})
        self.assertEqual(self.plan()[0]["findings"], [])
        (self.home / "files/main.py").write_bytes(b"print(3)\r\n")
        self.assertEqual([rule for rule, _ in self.found(self.plan()[0])], ["file-edited-in-workspace"])

    def test_the_command_to_type_on_windows(self):
        with mock.patch("os.name", "nt"):
            typed = [quoted(w) for w in ("C:\\RUNNER~1\\p", "C:\\a b\\p.json", "C:\\a & b\\")]
        self.assertEqual(typed, ["C:\\RUNNER~1\\p", '"C:\\a b\\p.json"', '"C:\\a & b\\\\"'])

    def test_a_wheel_on_a_windows_drive_is_a_local_file(self):
        self.assertEqual(libraries(["C:\\dist\\a.whl", "dbfs:/a.whl", "https://x/a.whl"]), {"C:\\dist\\a.whl"})

    def test_it_only_reads(self):
        self.plan()
        for line in (self.home / "requests").read_text().splitlines():
            words = json.loads(line)
            self.assertTrue(words[:2] in (["auth", "describe"], ["api", "get"], ["bundle", "plan"], ["bundle", "summary"])
                            or words[:3] == ["bundle", "sync", "--dry-run"], words)

    def test_code_that_changed_is_named(self):
        self.deployed()
        self.commit(**{"main.py": "print(2)\n"})
        run, status = self.plan()
        self.assertEqual((status, run["files"]["main.py"], run["resources"][0]["action"]), (0, "changed", "skip"))
        self.saved.unlink()
        text = self.call("plan", "--save", str(self.saved)).stdout
        self.assertIn("~   main.py: changed file", text)
        self.assertIn(f"--approve {self.code} --project {quoted(str(self.project))}", text)
        text = self.call("plan", "--save", str(self.folder / "a b"), "--profile", "p", "--var", "key=s3cret").stdout
        self.assertIn(("a b\" " if standin.WINDOWS else "a b' ") + "--approve", text)
        self.assertIn("--profile p --var key=...", text)
        self.assertNotIn("s3cret", text)

    def test_what_loses_something_stands_out(self):
        self.write(**{"resources.json": json.dumps({"a": {"runs": 1}, "b": {"engine": 1}, "c": {"name": "c"}})})
        self.git("commit", "-qam", "x")
        self.deployed()
        self.commit(**{"resources.json": json.dumps({"b": {"engine": 2}, "c": {"name": "d"}})})
        run, status = self.plan()
        self.assertEqual((status, self.found(run)), (1, [
            ("resource-deleted", "a will be deleted"),
            ("resource-recreated", "b will be deleted and created again: engine"),
            ("resource-renamed", "c will get another name or id: name")]))

    def test_an_operators_changes_are_named(self):
        self.deployed()
        self.operator(runs=5)
        (self.home / "files/main.py").write_text("print('hotfix')\n")
        run, status = self.plan()
        self.assertEqual((status, self.found(run)), (1, [
            ("workspace-change-overwritten",
             "jobs.night: runs was changed in the workspace to 5 and will be overwritten"),
            ("file-edited-in-workspace", "main.py in the workspace is not a version from git and will be overwritten")]))
        self.assertIn("runs: 5 to 1", self.call("plan").stdout)

    def test_what_an_operator_added_or_removed_is_named(self):
        self.deployed()
        state = json.loads((self.home / "state.json").read_text())
        state["remote"]["jobs.night"] = {"name": "night", "tags": {"team": "x"}}
        (self.home / "state.json").write_text(json.dumps(state))
        self.assertEqual(sorted(m for _, m in self.found(self.plan()[0])), [
            "jobs.night: runs was removed in the workspace and will be set again",
            'jobs.night: tags was changed in the workspace to {"team": "x"} and will be overwritten'])
        self.assertIn("runs: not set to 1", self.call("plan").stdout)

    def test_a_new_setting_is_no_operators_change(self):
        self.deployed()
        self.commit(**{"resources.json": json.dumps({"jobs.night": {**JOB["jobs.night"], "timeout": 5}})})
        self.assertEqual(self.plan()[0]["findings"], [])

    def test_a_version_made_by_a_merge_is_no_edit(self):
        text = [f"{n}\n" for n in range(20)]
        self.commit(**{"main.py": "".join(text)})
        self.git("branch", "-M", "trunk")
        for n in (1, 10, 18):
            self.git("checkout", "-q", "-b", f"b{n}", "trunk" if n == 1 else "b1~1")
            self.commit(**{"main.py": "".join(text[:n] + ["x\n"] + text[n + 1:])})
        self.git("checkout", "-q", "trunk")
        for n in (1, 10):
            self.git("merge", "-q", "--no-ff", "-m", "x", f"b{n}")
        self.deployed()
        self.git("merge", "-q", "--no-ff", "-m", "x", "b18")
        run, _ = self.plan()
        self.assertEqual((run["files"]["main.py"], run["findings"]), ("changed", []))

    def test_files_from_beside_the_bundle(self):
        self.write(**{"etl/main.py": "1", "etl/resources.json": "{}", "etl/sync.json": '["shared/common.py"]',
                      "shared/common.py": "1"})
        self.git("add", "etl/main.py", "etl/resources.json", "etl/sync.json", "shared/common.py")
        self.git("commit", "-qm", "x")
        self.project = self.project / "etl"
        self.deployed()
        (self.project.parent / "shared/common.py").write_text("2")
        run, _ = self.plan()
        self.assertEqual((run["files"]["shared/common.py"], self.found(run)[0][0]), ("changed", "file-not-committed"))
        self.assertEqual(self.deploy()[1].returncode, 0)

    def test_a_target_on_another_workspace_than_the_default(self):
        self.assertEqual(self.plan("--target", "prod", fault="two hosts")[1], 0)
        run, done = self.deploy(fault="two hosts")
        self.assertEqual((done.returncode, json.loads(done.stdout)["workspace"]),
                         (0, "https://example.cloud.databricks.com"), done.stderr)

    def test_an_operators_change_that_the_project_also_makes(self):
        self.deployed()
        self.operator(runs=2)
        self.commit(**{"resources.json": json.dumps({"jobs.night": {"name": "night", "runs": 2}})})
        self.assertEqual(self.plan()[0]["findings"], [])

    def test_an_older_version_in_the_workspace_is_no_edit(self):
        self.deployed()
        for n in (2, 3):
            self.commit(**{"main.py": f"print({n})\n"})
        self.assertEqual(self.plan()[0]["findings"], [])

    def test_files_that_are_not_committed(self):
        self.write(**{"main.py": "print(2)\n", "new.py": "x\n", "sub/a.py": "x\n", ".gitignore": "out.py\n", "out.py": ""})
        run, status = self.plan()
        self.assertEqual((status, sorted(f["evidence"]["path"] for f in run["findings"])),
                         (1, [".gitignore", "main.py", "new.py", "out.py", "sub/a.py"]))

    def test_a_project_in_a_part_of_a_repository(self):
        self.write(**{"part/main.py": "print(1)\n", "part/resources.json": "{}", "other.py": "x"})
        self.git("add", "part/main.py", "part/resources.json")
        self.git("commit", "-qm", "x")
        self.write(**{"part/main.py": "print(2)\n"})
        self.project = self.project / "part"
        self.assertEqual([f["evidence"]["path"] for f in self.plan()[0]["findings"]], ["main.py"])

    def test_without_git_and_with_part_of_the_history(self):
        standin.remove(self.project / ".git")
        done = self.call("plan")
        self.assertEqual((done.returncode, "not checked: no git commit" in done.stdout), (1, True))
        self.git("init", "-q")
        self.commit(**{"main.py": "1", "resources.json": "{}"})
        self.commit(**{"main.py": "2"})
        self.git("clone", "-q", "--depth", "1", self.project.as_uri(), str(self.folder / "clone"))
        self.project = self.folder / "clone"
        self.assertIn("only part of the git history", self.call("plan").stdout)

    def test_a_file_that_cannot_be_read_is_not_clean(self):
        self.deployed()
        done = self.call("plan", fault="unread")
        self.assertEqual((done.returncode, "not checked: main.py could not be read" in done.stdout), (1, True))

    def test_its_own_files_must_not_be_deployed(self):
        inside = self.project / "plan.json"
        for option in ("--save", "--receipt"):
            done = self.call("plan", option, str(inside))
            self.assertEqual((done.returncode, "would be uploaded with it" in done.stderr), (2, True), done.stderr)
            self.assertFalse(inside.exists())
        self.commit(**{".gitignore": "plan.json\n"})
        self.assertEqual(self.call("plan", "--save", str(inside)).returncode, 0)

    def test_another_workspace_and_a_file_that_exists(self):
        done = self.call("plan", fault="other host")
        self.assertEqual((done.returncode, "another workspace" in done.stderr), (2, True))
        self.saved.write_text("mine")
        done = self.call("plan", "--save", str(self.saved))
        self.assertEqual((done.returncode, "was not saved" in done.stderr, self.saved.read_text()), (2, True, "mine"))


class Deploy(Shop):
    def refused(self, *words):
        before = self.deployments()
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["deployed"], self.deployments()), (1, False, before))
        self.assertEqual(self.found(run), [("changed-since-plan", f"{w} since the plan was saved") for w in words])

    def test_what_was_approved_is_deployed(self):
        self.deployed()
        self.commit(**{"main.py": "print(2)\n", "resources.json": json.dumps({"jobs.night": {"name": "night", "runs": 2}})})
        self.plan()
        self.assertEqual(self.deploy()[1].returncode, 0)
        self.assertEqual(self.uploaded(), "print(2)\n")
        self.assertEqual(json.loads((self.home / "state.json").read_text())["remote"]["jobs.night"]["runs"], 2)

    def test_a_changed_new_or_missing_file(self):
        self.plan()
        self.write(**{"main.py": "print('never approved')"})
        self.refused("the file main.py was changed")
        self.git("checkout", "-q", "main.py")
        self.write(**{"new.py": ""})
        self.refused("the file new.py is new", "the file new.py in the workspace is new")
        (self.project / "new.py").unlink()
        self.assertEqual(self.deploy()[1].returncode, 0)

    def test_a_change_by_an_operator(self):
        self.deployed()
        self.commit(**{"main.py": "print(2)\n"})
        self.plan()
        self.operator(runs=5)
        self.refused("the plan for jobs.night is different: runs")
        self.operator(runs=1)
        (self.home / "files/main.py").write_text("print('hotfix')\n")
        self.refused("the file main.py in the workspace was changed")
        self.assertEqual(self.uploaded(), "print('hotfix')\n")

    def test_an_edit_in_the_workspace_is_replaced_also_from_a_folder_that_deployed_before(self):
        self.deployed()
        (self.home / "files/main.py").write_text("print('hotfix')\n")
        self.deployed()
        self.assertEqual(self.uploaded(), "print(1)\n")

    def test_an_edit_is_replaced_when_the_command_starts_in_a_folder_of_the_bundle(self):
        # The CLI prefers databricks.yml further up to a bundle.yml that is nearer.
        self.commit(**{"databricks.yml": "bundle: {}\n", "src/two.py": "print(2)\n", "src/bundle.yml": "a: 1\n"})
        root, self.project = self.project, self.project / "src"
        self.deployed()
        (self.home / "files/main.py").write_text("print('hotfix')\n")
        self.deployed()
        self.assertEqual(self.uploaded(), "print(1)\n")
        self.assertIn("is in the project", self.call("plan", "--save", str(root / "plan.json")).stderr)

    def test_an_edit_is_replaced_when_the_cli_keeps_its_cache_elsewhere(self):
        self.commit(**{"databricks.yml": "bundle: {}\n"})
        with mock.patch.dict(os.environ, DATABRICKS_BUNDLE_TMP="../cache"):
            self.deployed()
            (self.home / "files/main.py").write_text("print('hotfix')\n")
            self.deployed()
        self.assertTrue((self.folder / "cache").is_dir())
        self.assertEqual(self.uploaded(), "print(1)\n")

    def test_files_that_the_deployment_deletes(self):
        self.commit(**{"two.py": "print(2)\n", "three.py": "print(3)\n"})
        self.deployed()
        (self.home / "files/two.py").write_text("print('hotfix')\n")
        self.git("rm", "-q", "two.py", "three.py")
        self.git("commit", "-qm", "x")
        self.assertIn("-   three.py: deleted file", self.call("plan").stdout)
        run, status = self.plan()
        self.assertEqual((status, run["files"]["two.py"], self.found(run)), (1, "deleted", [
            ("file-edited-in-workspace", "two.py in the workspace is not a version from git and will be deleted")]))
        self.assertEqual(self.found(self.deploy(fault="nothing deleted")[0]), [
            ("not-as-approved", f"{n} is still in the workspace after the deployment") for n in ("three.py", "two.py")])

    def test_a_deleted_file_is_part_of_the_approval(self):
        self.commit(**{"two.py": "print(2)\n"})
        self.deployed()
        self.plan()
        (self.project / "two.py").unlink()
        self.refused("the file two.py is gone", "the file two.py would now be deleted")
        self.plan()
        self.assertEqual(self.deploy()[1].returncode, 0)
        self.assertFalse((self.home / "files/two.py").exists())

    def test_changed_settings_and_another_deployment(self):
        self.deployed()
        self.plan()
        self.write(**{"resources.json": json.dumps({"jobs.night": {"name": "night", "runs": 9}})})
        self.refused("the file resources.json was changed", "the plan for jobs.night is different: runs")
        self.git("checkout", "-q", "resources.json")
        state = json.loads((self.home / "state.json").read_text())
        (self.home / "state.json").write_text(json.dumps({**state, "serial": 8}))
        self.refused("another deployment was made")

    def test_a_wrong_code_and_a_changed_plan_file(self):
        self.plan()
        for change in (lambda: None, lambda: self.saved.write_text(self.saved.read_text().replace("night", "day")),
                       lambda: self.saved.write_text("{}"), self.saved.unlink):
            code = "0" * 16 if change() is None and self.saved.exists() and "night" in self.saved.read_text() else None
            run, done = self.deploy(code=code)
            self.assertEqual((run, done.returncode, "nothing was deployed" in done.stderr), (None, 2, True))
        self.assertEqual(self.deployments(), 0)

    def test_the_target_comes_from_the_plan(self):
        self.plan("--target", "prod")
        self.assertEqual(self.deploy()[0]["target"], "prod")
        last = [json.loads(x) for x in (self.home / "requests").read_text().splitlines() if '"deploy"' in x][-1]
        self.assertEqual(last[last.index("--target") + 1], "prod")

    def test_the_result_is_checked(self):
        for fault, words in (("another file", "main.py in the workspace is not the approved file"),
                             ("ignored resource", "jobs.night is not as approved after the deployment")):
            with self.subTest(fault):
                self.plan()
                run, done = self.deploy(fault=fault)
                self.assertEqual((done.returncode, run["deployed"], self.found(run)),
                                 (1, True, [("not-as-approved", words)]))
                shutil.rmtree(self.home)
                self.home.mkdir()

    def test_a_file_that_cannot_be_read_back_is_not_checked(self):
        self.plan()
        run, done = self.deploy(fault="unread")
        self.assertEqual((done.returncode, run["deployed"], run["findings"], len(run["not_checked"])), (1, True, [], 1))

    def test_a_deployment_that_ends_partly(self):
        self.plan()
        run, done = self.deploy(fault="partly")
        self.assertEqual((run, done.returncode), (None, 2))
        self.assertIn("may be incomplete: Error: quota exceeded. Not as approved now: 1 resource(s) and 0 file(s)",
                      done.stderr)

    def test_a_result_that_cannot_be_checked(self):
        for fault, words in (("no check", "the plan was deployed. The result could not be checked: Error: token"),
                             ("partly, no check", "may be incomplete: Error: quota exceeded. The result could not")):
            self.plan()
            _, done = self.deploy(fault=fault)
            self.assertEqual((done.returncode, words in done.stderr), (2, True), done.stderr)
            shutil.rmtree(self.home)
            self.home.mkdir()

    def test_an_interrupt_reaches_the_deployment(self):
        for name in (signal.SIGINT,) if standin.WINDOWS else (signal.SIGTERM, signal.SIGINT):
            self.plan()
            process = self.start("deploy", str(self.saved), "--approve", self.code, fault="slow")
            until = time.monotonic() + 20
            while not (self.home / "deploying").exists() and time.monotonic() < until:
                time.sleep(0.05)
            time.sleep(0.3)
            standin.interrupt(process, name)
            _, err = process.communicate(timeout=15)
            self.assertEqual((process.returncode, "the lock was released" in err), (2, True), err)
            (self.home / "deploying").unlink()


class Contents(Shop):
    def wheel(self, code, when):
        (self.project / "dist").mkdir(exist_ok=True)
        with zipfile.ZipFile(self.project / "dist/a.whl", "w") as archive:
            archive.writestr(zipfile.ZipInfo("a.py", (when, 1, 1, 0, 0, 0)), code)

    def test_a_committed_wheel_is_not_read_with_other_line_endings(self):
        self.wheel("print(1)\n", 2020)
        self.git("add", "dist/a.whl")
        self.git("commit", "-qm", "x")
        data = (self.project / "dist/a.whl").read_bytes()
        self.assertEqual(versions(self.project, "dist/a.whl"), [essence("dist/a.whl", data)])

    def test_a_rebuilt_wheel_is_the_same_until_its_content_changes(self):
        self.write(**{".gitignore": "dist/\n"})
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "x")
        self.wheel("1", 2020)
        self.plan()
        self.wheel("2", 2020)
        run, done = self.deploy()
        self.assertEqual(self.found(run), [("changed-since-plan", "the built file a.whl was changed since the plan was "
                                                                  "saved")])
        self.wheel("1", 2021)
        self.assertEqual(self.deploy()[1].returncode, 0)
        self.plan()
        self.assertEqual(self.found(self.deploy(fault="another wheel")[0]),
                         [("not-as-approved", "a.whl in the workspace is not the approved file")])

    def test_a_notebook_that_gets_another_file_type(self):
        self.commit(**{"etl.py": "# Databricks notebook source\nprint(1)\n", "old.yml": "a: 1\n",
                       "old.ipynb": json.dumps({"cells": []}), "last.py": "# Databricks notebook source\nprint(1)\n"})
        self.deployed()
        self.git("rm", "-q", "etl.py", "old.yml", "last.py")
        self.commit(**{"etl.ipynb": json.dumps({"cells": [{"cell_type": "code", "source": ["print(2)"]}]})})
        run, _ = self.plan()
        self.assertEqual(run["findings"], [])
        files = run["files"]
        self.assertEqual({n: h for n, h in files.items() if h != "same"},
                         {"etl.ipynb": "changed", "last.py": "deleted", "old.yml": "deleted"})
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["findings"], run["not_checked"]), (0, [], []))

    def test_a_notebook_that_becomes_a_source_file(self):
        self.commit(**{"etl.ipynb": json.dumps({"cells": [{"cell_type": "code", "source": ["print(1)"]}]})})
        self.deployed()
        self.git("rm", "-q", "etl.ipynb")
        self.commit(**{"etl.py": "# Databricks notebook source\nprint(2)\n"})
        self.assertEqual(self.plan()[0]["findings"], [])
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["findings"]), (0, []))

    def test_an_edited_notebook_that_gets_another_file_type(self):
        self.commit(**{"etl.ipynb": json.dumps({"cells": [{"cell_type": "code", "source": ["print(1)"]}]})})
        self.deployed()
        (self.home / "files/etl.ipynb").write_text(json.dumps({"cells": [{"cell_type": "code", "source": ["hotfix"]}]}))
        self.git("rm", "-q", "etl.ipynb")
        self.commit(**{"etl.py": "# Databricks notebook source\nprint(2)\n"})
        self.assertEqual(self.found(self.plan()[0]), [
            ("file-edited-in-workspace", "etl.py in the workspace is not a version from git and will be overwritten")])

    def test_a_file_that_is_no_notebook_beside_or_after_one(self):
        self.commit(**{"etl.ipynb": json.dumps({"cells": []}), "old.ipynb": json.dumps({"cells": []})})
        self.deployed()
        self.git("rm", "-q", "old.ipynb")
        self.commit(**{"etl.yml": "a: 1\n", "old.py": "print(1)\n"})
        run, status = self.plan()
        self.assertEqual((status, {n: h for n, h in run["files"].items() if h != "same"}),
                         (0, {"etl.yml": "new", "old.ipynb": "deleted", "old.py": "new"}))
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["findings"]), (0, []))

    def test_a_deleted_file_beside_a_notebook_made_in_the_workspace(self):
        self.commit(**{"old.yml": "a: 1\n"})
        self.deployed()
        (self.home / "files/old.ipynb").write_text(json.dumps({"cells": []}))
        self.git("rm", "-q", "old.yml")
        self.git("commit", "-qm", "x")
        self.plan()
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["findings"]), (0, []))

    def test_a_deleted_notebook_that_stays(self):
        self.commit(**{"etl.py": "# Databricks notebook source\nprint(1)\n", "etl.md": "x"})
        self.deployed()
        self.git("rm", "-q", "etl.py")
        self.git("commit", "-qm", "x")
        self.plan()
        self.assertEqual(self.found(self.deploy(fault="nothing deleted")[0]),
                         [("not-as-approved", "etl.py is still in the workspace after the deployment")])

    def test_a_wheel_that_only_a_job_names(self):
        # The job also names libraries on other machines, which are no missing files.
        self.commit(**{".gitignore": "dist/\n"})
        done = self.call("plan", fault="only a library")
        self.assertEqual((done.returncode, "not checked: ./dist/a.whl was not found" in done.stdout), (1, True))
        self.wheel("1", 2020)
        run, status = self.plan(fault="only a library")
        self.assertEqual((list(run["built"]), run["not_checked"], status), (["a.whl"], [], 0))
        self.wheel("2", 2020)
        run, done = self.deploy(fault="only a library")
        self.assertEqual((done.returncode, run["deployed"], len(run["findings"])), (1, False, 1))

    def test_a_wheel_in_a_volume_is_not_compared(self):
        self.commit(**{".gitignore": "dist/\n"})
        self.wheel("1", 2020)
        self.plan(fault="volume")
        run, done = self.deploy(fault="volume")
        self.assertEqual((done.returncode, run["deployed"], run["findings"], len(run["not_checked"])), (1, True, [], 1))

    def test_the_packages_of_a_notebook_are_part_of_it(self):
        def book(package):
            return json.dumps({"cells": [], "metadata": {"application/vnd.databricks.v1+notebook": {
                "language": "python", "environmentMetadata": {"dependencies": [package]}}}})
        self.commit(**{"a.ipynb": book("a==1")})
        self.deployed()
        self.assertEqual(self.plan()[0]["files"]["a.ipynb"], "same")
        self.write(**{"a.ipynb": book("other==2")})
        self.assertEqual([r for r, _ in self.found(self.deploy()[0])], ["changed-since-plan"])
        self.assertEqual(self.plan()[0]["files"]["a.ipynb"], "changed")

    def test_notebooks_compare_by_their_cells(self):
        def book(text):
            return json.dumps({"cells": [{"cell_type": "code", "metadata": {}, "source": [text, "2"]}]})
        self.commit(**{"a.ipynb": book("1\n"), "b.py": "# Databricks notebook source\nprint(1)\n"})
        self.deployed()
        run, status = self.plan()
        self.assertEqual((status, set(run["files"].values())), (0, {"same"}))
        self.commit(**{"a.ipynb": book("3\n")})
        self.assertEqual(self.plan()[0]["files"]["a.ipynb"], "changed")


if __name__ == "__main__":
    unittest.main()
