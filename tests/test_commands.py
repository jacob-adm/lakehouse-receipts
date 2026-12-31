# SPDX-License-Identifier: Apache-2.0
"""Starts the real command. Only the Databricks CLI is replaced, by one that replays answers.

recorded.json holds a real run and the real histories of the tables it wrote: five tasks that
failed after an append, a retried append, a MERGE, an overwrite and no write.
"""
import copy
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lakehouse_receipts.workspace import program
from tests import standin

HERE = Path(__file__).resolve().parent
RECORDED = json.loads((HERE / "recorded.json").read_text())
DEMO = "workspace.receipts_demo."
RUN = str(RECORDED["run"]["run_id"])
JOB = str(RECORDED["run"]["job_id"])


def write(number, run, task, operation="WRITE", rows=100, at=1500, **parameters):
    if operation == "WRITE":
        parameters.setdefault("mode", "Append")
    return [number, operation, json.dumps(parameters), run, task, json.dumps({"numOutputRows": rows and str(rows)}), at]


def job_run(*tasks, **more):
    """A run with tasks given as (task_key, task_run_id, attempt, result)."""
    return {"run_id": 7, "job_id": 70, "run_name": "load", "start_time": 1000, "end_time": 2000, "creator_user_name": "ana",
            "run_page_url": "https://example.cloud.databricks.com/?o=12#job/70/run/7",
            "state": {"life_cycle_state": "TERMINATED"},
            "tasks": [{"task_key": k, "run_id": i, "attempt_number": a, "state": {"result_state": r}}
                      for k, i, a, r in tasks], **more}


class Command(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)
        self.requests = self.folder / "requests"

    def call(self, scenario, *arguments):
        for history in scenario.get("history", {}).values():
            if history and int(history[0][0]) == 1:  # a real history starts with the table's creation
                history.insert(0, write(0, None, None, "CREATE TABLE", at=1))
        (self.folder / "scenario").write_text(json.dumps(scenario))
        self.requests.write_text("")
        environment = {**os.environ, "PATH": f"{standin.folder(HERE / 'databricks')}{os.pathsep}{os.environ['PATH']}",
                       "SCENARIO": str(self.folder / "scenario"), "REQUESTS": str(self.requests)}
        environment.pop("DATABRICKS_WAREHOUSE_ID", None)
        done = subprocess.run([sys.executable, "-m", "lakehouse_receipts", *arguments], cwd=HERE.parent,
                              env=environment, capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", done.stderr)
        sent = [json.loads(line) for line in self.requests.read_text().splitlines()]
        for request in sent:  # every request of every test is a read
            if request["arguments"][:2] not in (["api", "get"], ["auth", "describe"]):
                self.assertEqual(request["arguments"][:3], ["api", "post", "/api/2.0/sql/statements"])
                self.assertTrue(request["body"]["statement"].startswith("SELECT "))
                self.assertNotIn("RESTORE", request["body"]["statement"])
        self.sent = sent
        return done

    def report(self, scenario, *arguments):
        done = self.call(scenario, *arguments, "--json")
        paper = json.loads(done.stdout)
        self.assertEqual(paper["exit"], done.returncode)
        return paper

    def one(self, history, *tasks, table="main.s.t", **scenario):
        """The report for run 7 when `table` has this history."""
        run = job_run(*(tasks or [("a", 71, 0, "FAILED")]))
        return self.report({"runs": [run], "history": {table: history}, "changed": [table], **scenario},
                           "repair", "7")["runs"][0]

    @staticmethod
    def rules(report):
        return [f["rule"].partition(".")[2] for f in report["findings"]]


class RecordedRun(Command):
    scenario = {"runs": [RECORDED["run"]], "history": RECORDED["history"], "changed": sorted(RECORDED["history"])}

    def test_every_failed_task_gets_its_verdict(self):
        paper = self.report(self.scenario, "repair", RUN)
        self.assertEqual(paper["exit"], 1)
        self.assertEqual(paper["runs"][0]["repair"], {
            "load_orders": "unsafe", "load_events": "unsafe", "upsert_customers": "review",
            "rebuild_totals": "repeatable", "call_api": "unknown"})

    def test_an_automatic_retry_that_appended_again_is_found(self):
        report = self.report(self.scenario, "repair", RUN)["runs"][0]
        twice = [f["record"] for f in report["findings"] if f["rule"].endswith("appended-twice")]
        self.assertEqual([(r["table"], r["rows"], r["versions"]) for r in twice], [(DEMO + "events", 200, [2, 3])])
        self.assertEqual(twice[0]["undo"],
                         "RESTORE TABLE `workspace`.`receipts_demo`.`events` TO VERSION AS OF 1")

    def test_lineage_alone_finds_the_same_tables(self):
        lineage = [[JOB, *name.split("."), None, "TABLE"] for name in RECORDED["history"]]
        by_time = self.report(self.scenario, "repair", RUN)["runs"]
        self.assertEqual(self.report({**self.scenario, "changed": [], "lineage": lineage}, "repair", RUN)["runs"], by_time)

    def test_the_text_names_task_table_and_command(self):
        done = self.call(self.scenario, "repair", RUN)
        self.assertIn("repair load_orders: UNSAFE", done.stdout)
        self.assertIn("100 rows to workspace.receipts_demo.orders", done.stdout)
        self.assertIn("RESTORE TABLE `workspace`.`receipts_demo`.`orders` TO VERSION AS OF 1", done.stdout)

    def test_audit_result(self):
        done = self.call(self.scenario, "repair", RUN, "--audit-json")
        result = json.loads(done.stdout)
        self.assertEqual(set(result), {"format", "tool", "target", "exit", "findings", "errors"})
        self.assertEqual((result["format"], result["exit"], done.returncode), ("audit-result/1", 1, 1))
        for finding in result["findings"]:
            self.assertEqual(set(finding), {"rule", "severity", "message", "evidence", "record"})
            self.assertTrue(finding["evidence"]["url"].startswith("https://"))


class Verdicts(Command):
    def test_undone_append(self):
        report = self.one([write(0, None, None, "CREATE TABLE"), write(1, "7", "71"),
                           write(2, None, None, "RESTORE", version="0")])
        self.assertEqual((self.rules(report), report["repair"]), (["write-undone"], {"a": "repeatable"}))

    def test_a_restore_that_brings_the_rows_back(self):
        report = self.one([write(0, None, None, "CREATE TABLE"), write(1, "7", "71"),
                           write(2, None, None, "RESTORE", version="0"), write(3, None, None, "RESTORE", version="1")])
        self.assertEqual(report["repair"], {"a": "unsafe"})

    def test_no_restore_command_when_another_run_wrote_later(self):
        report = self.one([write(0, None, None, "CREATE TABLE"), write(1, "7", "71"), write(2, "8", "81")])
        self.assertIsNone(report["findings"][0]["record"]["undo"])
        report = self.one([write(0, None, None, "CREATE TABLE"), write(1, "7", "71"), write(2, None, None, "OPTIMIZE")])
        self.assertIn("VERSION AS OF 0", report["findings"][0]["record"]["undo"])
        for operation in ("ADD COLUMNS", "Manual Update"):
            report = self.one([write(0, None, None, "CREATE TABLE"), write(1, "7", "71"), write(2, "8", "81", operation)])
            self.assertIsNone(report["findings"][0]["record"]["undo"])

    def test_no_restore_command_when_an_attempt_succeeded(self):
        report = self.one([write(0, None, None, "CREATE TABLE"), write(1, "7", "71"), write(2, "7", "72")],
                          ("a", 71, 0, "FAILED"), ("a", 72, 1, "SUCCESS"))
        self.assertEqual((self.rules(report), report["repair"]), (["appended-twice"], {}))
        self.assertIsNone(report["findings"][0]["record"]["undo"])

    def test_two_appends_by_one_attempt_are_not_a_repeat(self):
        report = self.one([write(1, "7", "71"), write(2, "7", "71")], ("a", 71, 0, "SUCCESS"))
        self.assertEqual(report["findings"], [])

    def test_an_append_of_no_rows_and_maintenance_are_not_writes(self):
        report = self.one([write(1, "7", "71", rows=0), write(2, "7", "71", "OPTIMIZE")])
        self.assertEqual((self.rules(report), report["repair"]), (["no-write-found"], {"a": "unknown"}))

    def test_an_operation_nobody_listed_needs_review(self):
        self.assertEqual(self.one([write(1, "7", "71", "SOMETHING NEW")])["repair"], {"a": "review"})

    def test_a_write_mode_nobody_listed_needs_review(self):
        self.assertEqual(self.one([write(1, "7", "71", mode="Other")])["repair"], {"a": "review"})
        self.assertEqual(self.one([write(1, "7", "71", "Manual Update")])["repair"], {"a": "review"})

    def test_a_table_that_was_only_created_holds_no_write(self):
        self.assertEqual(self.rules(self.one([write(0, "7", "71", "CREATE TABLE")])), ["no-write-found"])

    def test_only_a_replacement_without_a_query_removes_rows(self):
        for operation, verdict in (("TRUNCATE", "repeatable"), ("CREATE OR REPLACE TABLE", "repeatable"),
                                   ("CREATE OR REPLACE TABLE AS SELECT", "unsafe")):
            report = self.one([write(1, "7", "71"), write(2, None, None, operation, at=9000)])
            self.assertEqual(report["repair"], {"a": verdict}, operation)

    def test_a_restore_that_names_no_version_removes_nothing(self):
        report = self.one([write(0, None, None, "CREATE TABLE"), write(1, "7", "71"), write(2, None, None, "RESTORE")])
        self.assertEqual(report["repair"], {"a": "unsafe"})

    def test_a_restore_that_names_no_version_may_bring_rows_back(self):
        report = self.one([write(1, "7", "71"), write(2, None, None, "TRUNCATE"), write(3, None, None, "RESTORE")])
        self.assertEqual(report["repair"], {"a": "unsafe"})

    def test_an_overwrite_that_a_later_write_followed(self):
        mine = write(1, "7", "71", mode="Overwrite")
        report = self.one([mine, write(2, "8", "81")])
        self.assertEqual((self.rules(report), report["repair"]), (["repair-replaces-later-write"], {"a": "review"}))
        self.assertEqual(self.one([mine, write(2, "8", "81", "OPTIMIZE")])["repair"], {"a": "repeatable"})
        self.assertEqual(self.one([write(1, "8", "81"), write(2, "7", "71", mode="Overwrite")])["repair"],
                         {"a": "repeatable"})

    def test_a_table_named_in_capitals_is_one_table(self):
        scenario = {"runs": [job_run(("a", 71, 0, "FAILED"))], "history": {"main.s.t": [write(1, "7", "71")]},
                    "changed": ["main.s.t"]}
        report = self.report(scenario, "repair", "7", "--table", "Main.S.T")["runs"][0]
        self.assertEqual((report["tables_checked"], len(report["findings"])), (["main.s.t"], 1))

    def test_a_row_count_that_is_missing_is_not_zero(self):
        report = self.one([write(1, "7", "71", rows=None)])
        self.assertIsNone(report["findings"][0]["record"]["rows"])
        self.assertIn("an unrecorded number of rows", report["findings"][0]["message"])

    def test_a_task_that_ran_and_was_then_left_out_of_a_repair(self):
        for result in ("FAILED", "SUCCESS"):
            tasks = ("a", 71, 0, "FAILED"), ("b", 72, 0, result), ("a", 73, 1, "FAILED"), ("b", 74, 1, "UPSTREAM_FAILED")
            report = self.one([write(1, "7", "72")], *tasks)
            self.assertEqual(report["repair"], {"a": "unknown", "b": "unsafe"})
            self.assertIn("b was left without a new attempt after appending", report["findings"][0]["message"])

    def test_a_task_after_the_failed_one_that_succeeded_and_appended(self):
        run = job_run(("a", 71, 0, "FAILED"), ("b", 72, 0, "SUCCESS"), ("c", 73, 0, "SUCCESS"))
        run["tasks"][1]["depends_on"] = [{"task_key": "a"}]
        run["tasks"][2]["depends_on"] = [{"task_key": "b"}]
        scenario = {"runs": [run], "changed": ["main.s.t", "main.s.u"], "history": {
            "main.s.t": [write(1, "7", "71", mode="Overwrite")], "main.s.u": [write(1, "7", "73")]}}
        report = self.report(scenario, "repair", "7")["runs"][0]
        self.assertEqual((self.rules(report), report["findings"][0]["record"]["task"]),
                         (["dependent-appends-again", "repeatable"], "c"))

    def test_append_outranks_overwrite(self):
        history = [write(1, "7", "71", mode="Overwrite"), write(2, "7", "71")]
        self.assertEqual(self.one(history)["repair"], {"a": "unsafe"})

    def test_a_write_by_a_task_not_in_the_run_makes_the_failed_ones_unknown(self):
        report = self.one([write(1, "7", "999")])
        self.assertEqual((self.rules(report)[0], report["repair"]), ("write-not-attributed", {"a": "unknown"}))

    def test_a_task_that_never_started_is_not_judged(self):
        report = self.one([write(1, "7", "71")], ("a", 71, 0, "FAILED"), ("b", 72, 0, "UPSTREAM_FAILED"))
        self.assertEqual(report["repair"], {"a": "unsafe"})

    def test_a_table_lineage_names_and_nobody_may_read_makes_it_unknown(self):
        scenario = {"runs": [job_run(("a", 71, 0, "FAILED"))], "refuse": {"DESCRIBE HISTORY": "no permission"}}
        report = self.report({**scenario, "lineage": [["70", "main", "s", "t", None, "TABLE"]]}, "repair", "7")["runs"][0]
        self.assertEqual(report["repair"], {"a": "unknown"})
        self.assertIn("table-not-read", self.rules(report))
        report = self.report({**scenario, "changed": ["main.s.t"]}, "repair", "7")["runs"][0]
        self.assertIn("main.s.t changed since the run started: no permission", report["not_checked"])

    def test_hostile_names_are_quoted_and_printed_without_control_characters(self):
        table = "main.s.t`) \x1b[2J"
        page = {"run_page_url": "https://example.com/\x1b[2J"}
        scenario = {"runs": [job_run(("a", 71, 0, "FAILED"), **page)], "changed": [table],
                    "history": {table: [write(0, None, None, "CREATE TABLE"), write(1, "7", "71")]}}
        done = self.call(scenario, "repair", "7")
        self.assertIn("UNSAFE", done.stdout)
        self.assertNotIn("\x1b", done.stdout)
        self.assertNotIn("RESTORE", done.stdout)
        self.assertIn("is not shown", done.stdout)
        statements = [r["body"]["statement"] for r in self.sent if r["body"]]
        self.assertTrue(any("`t``) \x1b[2J`) ORDER" in s for s in statements))


class Gaps(Command):
    """The task replaced a table, which is repeatable. Anything left unchecked must make it unknown."""
    history = [write(0, None, None, "CREATE TABLE", at=1), write(1, "7", "71", mode="Overwrite")]

    def gap(self, note, history=(), *arguments, **scenario):
        scenario = {"runs": [job_run(("a", 71, 0, "FAILED"))], "changed": ["main.s.t"], **scenario,
                    "history": {"main.s.t": self.history, **dict(history)}}
        paper = self.report(scenario, "repair", "7", *arguments)
        report = paper["runs"][0]
        self.assertEqual((report["repair"], paper["exit"]), ({"a": "unknown"}, 1))
        self.assertTrue(any(note in n for n in report["not_checked"]) or note in self.rules(report), report)
        audit = json.loads(self.call(scenario, "repair", "7", *arguments, "--audit-json").stdout)
        self.assertEqual((audit["exit"], audit["findings"]), (1, report["findings"]))
        self.assertTrue(any(note in f["message"] or note in f["rule"] for f in audit["findings"]))

    def test_without_a_gap_it_is_repeatable(self):
        paper = self.report({"runs": [job_run(("a", 71, 0, "FAILED"))], "changed": ["main.s.t"],
                             "history": {"main.s.t": self.history}}, "repair", "7")
        self.assertEqual((paper["runs"][0]["repair"], paper["exit"]), ({"a": "repeatable"}, 0))

    def test_a_changed_table_that_cannot_be_read(self):
        self.gap("main.s.u changed since", changed=["main.s.t", "main.s.u"], refuse={"`u`": "no permission"})

    def test_a_table_of_the_job_that_cannot_be_read(self):
        self.gap("table-not-read", lineage=[["70", "main", "s", "u", None, "TABLE"]], refuse={"`u`": "no permission"})

    def test_the_list_of_changed_tables_is_refused(self):
        self.gap("tables changed since the run started: denied", changed=[], refuse={"information_schema": "denied"},
                 lineage=[["70", "main", "s", "t", None, "TABLE"]])

    def test_lineage_is_refused_and_a_table_is_named(self):
        self.gap("tables found by lineage: denied", (), "--table", "main.s.t", refuse={"table_lineage": "denied"})

    def test_too_many_changed_tables(self):
        self.gap("more than 200 tables", changed=["main.s.t"] * 201)

    def test_a_target_without_a_history(self):
        self.gap("s3://b/x", lineage=[["70", None, None, None, "s3://b/x", "PATH"]])

    def test_a_history_that_no_longer_covers_the_run(self):
        self.gap("its history starts at version 50", {"main.s.u": [write(50, "8", "81")]},
                 lineage=[["70", "main", "s", "u", None, "TABLE"]])

    def test_a_write_during_the_run_that_names_no_job(self):
        lineage = [["70", "main", "s", "u", None, "TABLE"]]
        self.gap("write-not-attributed", {"main.s.u": [write(1, None, None)]}, lineage=lineage)
        after = {"main.s.t": self.history, "main.s.u": [write(0, None, None, at=1), write(1, None, None, at=2001)]}
        paper = self.report({"runs": [job_run(("a", 71, 0, "FAILED"))], "changed": ["main.s.t"], "lineage": lineage,
                             "history": after}, "repair", "7")
        self.assertEqual(paper["exit"], 0)


class Requests(Command):
    """The stand-in does not run SQL, so what is asked is checked here."""
    scenario = {"runs": [job_run(("a", 71, 0, "FAILED"))], "history": {"main.s.t": [write(1, "7", "71")]},
                "lineage": [["70", "main", "s", "t", None, "TABLE"]]}

    def asked(self, part):
        body = next(r["body"] for r in self.sent if r["body"] and part in r["body"]["statement"])
        return body["statement"], {p["name"]: p["value"] for p in body["parameters"]}

    def test_repair(self):
        self.call(self.scenario, "repair", "7", "--profile", "other")
        self.assertTrue(all(r["arguments"][-4:-2] == ["--profile", "other"] or r["arguments"][-2:] == ["--profile", "other"]
                            for r in self.sent))
        statement, values = self.asked("table_lineage")
        self.assertIn("job_id IN ('70')", statement)
        self.assertIn("target_type IS NOT NULL", statement)
        self.assertEqual(values, {"days": "30"})
        statement, values = self.asked("information_schema")
        self.assertIn("last_altered >= timestamp_millis(CAST(:start AS BIGINT))", statement)
        self.assertTrue(statement.endswith("ORDER BY last_altered ASC LIMIT 201"))
        self.assertEqual(values, {"start": "1000"})
        self.assertTrue(self.asked("DESCRIBE HISTORY `main`.`s`.`t`")[0].endswith("ORDER BY version"))

    def test_sweep(self):
        self.call(self.scenario, "sweep", "--days", "40", "--limit", "5")
        self.assertEqual(self.asked("table_lineage")[1], {"days": "40"})
        self.assertIn("ORDER BY last_altered DESC", self.asked("information_schema")[0])
        statement, values = self.asked("job_task_run_timeline")
        self.assertIn("result_state NOT IN ('SUCCEEDED', 'SKIPPED')", statement)
        self.assertTrue(statement.endswith("ORDER BY ended DESC LIMIT 6"))
        self.assertEqual(values, {"workspace": "12", "days": "40"})
        self.call(self.scenario, "sweep")
        self.assertEqual(self.asked("table_lineage")[1], {"days": "30"})

    def test_a_query_that_takes_longer(self):
        self.assertEqual(self.report({**self.scenario, "slow": True}, "repair", "7")["runs"][0]["repair"], {"a": "unsafe"})

    def test_a_result_that_was_cut_off(self):
        self.assertIn("cut off", self.call({**self.scenario, "truncated": True}, "repair", "7").stderr)


class ForEach(Command):
    """The recorded loop had two iterations; one failed, was tried again by Databricks and failed again."""
    task = {**RECORDED["loop"]["task"], "loop": RECORDED["loop"]["iterations"]}
    loop = str(task["run_id"])
    good, first, second = (str(i["run_id"]) for i in task["loop"])

    def check(self, history, task=None):
        run = job_run()
        run["tasks"] = [task or self.task]
        return self.report({"runs": [run], "history": {"main.s.t": history}, "changed": ["main.s.t"]},
                           "repair", "7")["runs"][0]

    def test_the_iteration_that_was_tried_again_is_found(self):
        report = self.check([write(0, None, None, "CREATE TABLE"), write(1, self.loop, self.first),
                             write(2, self.loop, self.second)])
        self.assertEqual(self.rules(report), ["appended-twice", "repair-appends-again"])
        self.assertEqual((report["repair"], report["findings"][0]["record"]["rows"]), ({"loop": "unsafe"}, 200))

    def test_a_repaired_loop_keeps_its_first_run_id_in_the_history(self):
        # After a repair only the newest attempt of the loop lists iterations, those of the first included.
        older = {**self.task, "loop": []}
        newer = {**self.task, "run_id": 999, "attempt_number": 1,
                 "loop": self.task["loop"] + [{"run_id": 1000, "attempt_number": 2, "state": {"result_state": "FAILED"}}]}
        run = job_run()
        run["tasks"] = [older, newer]
        history = [write(0, None, None, "CREATE TABLE"), write(1, self.loop, self.first),
                   write(2, self.loop, self.second), write(3, self.loop, "1000")]
        report = self.report({"runs": [run], "history": {"main.s.t": history}, "changed": ["main.s.t"]},
                             "repair", "7")["runs"][0]
        self.assertEqual(report["findings"][0]["record"]["rows"], 300)
        self.assertEqual((self.rules(report), report["repair"]),
                         (["appended-twice", "repair-appends-again"], {"loop": "unsafe"}))

    def test_a_successful_iteration_raises_nothing_and_is_not_undone(self):
        self.assertEqual(self.rules(self.check([write(1, self.loop, self.good)])), ["no-write-found"])
        report = self.check([write(0, None, None, "CREATE TABLE"), write(1, self.loop, self.second),
                             write(2, self.loop, self.good)])
        self.assertEqual(self.rules(report), ["repair-appends-again"])
        self.assertIsNone(report["findings"][0]["record"]["undo"])

    def test_a_loop_that_succeeded_after_a_failed_attempt_appended(self):
        task = {**self.task, "state": {"result_state": "SUCCESS"},
                "for_each_task": {"stats": {"task_run_stats": {"failed_iterations": 0}}}}
        report = self.check([write(1, self.loop, self.first)], task)
        self.assertEqual((self.rules(report), report["repair"]), (["appended-twice"], {}))


    def test_a_loop_that_succeeded_after_the_failed_task(self):
        loop = {**self.task, "state": {"result_state": "SUCCESS"}, "depends_on": [{"task_key": "a"}],
                "for_each_task": {"stats": {"task_run_stats": {"failed_iterations": 0}}}}
        run = job_run(("a", 71, 0, "FAILED"))
        run["tasks"].append(loop)
        history = [write(1, "7", "71", mode="Overwrite")], [write(1, self.loop, self.good)]
        paper = self.report({"runs": [run], "history": dict(zip(("main.s.t", "main.s.u"), history)),
                             "changed": ["main.s.t", "main.s.u"]}, "repair", "7")
        self.assertEqual((self.rules(paper["runs"][0]), paper["exit"]), (["dependent-appends-again", "repeatable"], 1))


class Failures(Command):
    def test_a_running_run_is_not_judged(self):
        run = job_run(("a", 71, 0, "FAILED"), state={"life_cycle_state": "RUNNING"})
        done = self.call({"runs": [run]}, "repair", "7")
        self.assertEqual((done.returncode, done.stdout), (2, ""))
        self.assertIn("has not ended", done.stderr)

    def test_a_task_run_and_a_run_without_tasks_exit_2(self):
        done = self.call({"runs": [job_run(("a", 71, 0, "FAILED"), job_run_id=6)]}, "repair", "7")
        self.assertEqual((done.returncode, "one task of job run 6" in done.stderr), (2, True))
        done = self.call({"runs": [job_run()]}, "repair", "7")
        self.assertEqual((done.returncode, "lists no task" in done.stderr), (2, True))

    def test_an_answer_that_is_not_understood_exits_2(self):
        run = job_run(("a", 71, 0, "FAILED"))
        del run["start_time"]
        done = self.call({"runs": [run]}, "repair", "7")
        self.assertEqual((done.returncode, "was not understood" in done.stderr), (2, True))

    def test_a_databricks_that_cannot_be_started(self):
        (self.folder / ("databricks.exe" if standin.WINDOWS else "databricks")).write_text("not a program")
        done = subprocess.run([sys.executable, "-m", "lakehouse_receipts", "repair", "7"], cwd=HERE.parent,
                              env={**os.environ, "PATH": str(self.folder)}, capture_output=True, text=True)
        self.assertEqual((done.returncode, "could not be started" in done.stderr), (2, True))

    def test_an_unknown_run_and_no_lineage_exit_2(self):
        done = self.call({"runs": []}, "repair", "7")
        self.assertEqual(done.returncode, 2)
        self.assertIn("Run does not exist", done.stderr)
        refuse = {"runs": [job_run(("a", 71, 0, "FAILED"))], "refuse": {"table_lineage": "no permission"}}
        self.assertEqual(self.report(refuse, "repair", "7")["errors"], ["no permission"])

    def test_two_warehouses_ask_for_one(self):
        two = {"runs": [job_run(("a", 71, 0, "SUCCESS"))], "warehouses": [{"id": "w1"}, {"id": "w2"}]}
        self.assertIn("--warehouse", self.call(two, "repair", "7").stderr)
        self.assertEqual(self.call(two, "repair", "7", "--warehouse", "w2").returncode, 0)

    def test_access_names_the_missing_permission(self):
        self.assertEqual(self.call({"runs": [job_run()]}, "access").returncode, 0)
        done = self.call({"runs": []}, "access")
        self.assertEqual((done.returncode, "FAILED  job runs: no job run is visible" in done.stdout), (2, True))
        done = self.call({"runs": [job_run()], "refuse": {"table_lineage": "no permission"}}, "access")
        self.assertEqual(done.returncode, 2)
        self.assertIn("FAILED  system.access.table_lineage: no permission", done.stdout)

    def test_names_outside_the_encoding_of_the_system(self):
        scenario = {"runs": [job_run(("a", 71, 0, "FAILED"), run_name="Łódź ”x”")],
                    "history": {"main.s.t": [write(1, "7", "71")]}, "changed": ["main.s.t"]}
        with mock.patch.dict(os.environ, PYTHONIOENCODING="ascii"):
            self.assertIn("Łódź ”x”", json.dumps(self.report(scenario, "repair", "7"), ensure_ascii=False))
            done = self.call(scenario, "repair", "7")
        self.assertEqual((done.returncode, "\\u0141" in done.stdout), (1, True), done.stderr)

    @unittest.skipUnless(standin.WINDOWS, "only Windows looks for programs in the current folder")
    def test_a_program_in_the_current_folder_is_not_started(self):
        (self.folder / "databricks.exe").write_text("not the CLI")
        with mock.patch.dict(os.environ, PATH=os.pathsep.join((".", ""))), self.assertRaises(FileNotFoundError):
            here = os.getcwd()
            self.addCleanup(os.chdir, here)
            os.chdir(self.folder)
            try:
                program("databricks")
            finally:
                os.chdir(here)

    def test_no_databricks_cli(self):
        done = subprocess.run([sys.executable, "-m", "lakehouse_receipts", "repair", "7"], cwd=HERE.parent,
                              env={**os.environ, "PATH": "/nonexistent"}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn("not on PATH", done.stderr)


class Receipt(Command):
    scenario = {"runs": [job_run(("a", 71, 0, "FAILED"), git_source={"git_snapshot": {"used_commit": "c" * 40}})],
                "history": {"main.s.t": [write(1, "7", "71")]}, "changed": ["main.s.t"]}

    def test_the_file_says_what_was_checked(self):
        file = self.folder / "receipt.json"
        done = self.call(self.scenario, "repair", "7", "--receipt", str(file), "--json")
        paper = json.loads(file.read_text())
        self.assertEqual(paper, json.loads(done.stdout))
        self.assertEqual((paper["format"], paper["asked"]), ("lakehouse-receipt/1", {"command": "repair", "run_id": 7}))
        self.assertEqual((paper["runs"][0]["commit"], paper["runs"][0]["tables_checked"]), ("c" * 40, ["main.s.t"]))
        if not standin.WINDOWS:  # a file there has the rights of its folder
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)

    def test_a_commit_that_is_not_recorded_is_unknown(self):
        scenario = copy.deepcopy(self.scenario)
        del scenario["runs"][0]["git_source"]
        self.assertEqual(self.report(scenario, "repair", "7")["runs"][0]["commit"], "unknown")

    def test_an_existing_file_is_kept(self):
        file = self.folder / "receipt.json"
        file.write_text("mine")
        done = self.call(self.scenario, "repair", "7", "--receipt", str(file))
        self.assertEqual((done.returncode, file.read_text()), (2, "mine"))


class Sweep(Command):
    def scenario(self):
        good = job_run(("a", 71, 0, "FAILED"), ("a", 72, 1, "SUCCESS"))
        bad = {**job_run(("b", 81, 0, "FAILED")), "run_id": 8, "job_id": 80, "run_name": "other"}
        return {"runs": [good, bad],
                "lineage": [["70", "main", "s", "t", None, "TABLE"], ["80", "main", "s", "u", None, "TABLE"]],
                "history": {"main.s.t": [write(1, "7", "71"), write(2, "7", "72")], "main.s.u": [write(1, "8", "81")]}}

    def test_it_finds_repeats_and_unsafe_runs(self):
        paper = self.report(self.scenario(), "sweep")
        self.assertEqual([self.rules(r) for r in paper["runs"]], [["appended-twice"], ["repair-appends-again"]])
        self.assertEqual(paper["runs"][0]["findings"][0]["record"]["owner"], "ana")
        self.assertEqual(paper["runs"][0]["findings"][0]["record"]["rows"], 200)
        out = self.call(self.scenario(), "sweep").stdout
        self.assertIn("appended more than once: 1 table(s)", out)
        self.assertIn("1 unsafe", out)

    def test_it_asks_for_this_workspace_only(self):
        self.call(self.scenario(), "sweep", "--days", "3")
        timeline = next(r["body"] for r in self.sent if r["body"] and "timeline" in r["body"]["statement"])
        self.assertIn({"name": "workspace", "value": "12", "type": "STRING"}, timeline["parameters"])
        self.assertIn({"name": "days", "value": "3", "type": "INT"}, timeline["parameters"])

    def test_what_it_leaves_out_is_said(self):
        paper = self.report(self.scenario(), "sweep", "--limit", "1")
        self.assertEqual(len(paper["runs"]), 1)
        self.assertIn("only the newest 1 were checked", paper["not_checked"][0])

    def test_a_table_that_lineage_does_not_list_yet(self):
        scenario = {**self.scenario(), "lineage": [], "changed": ["main.s.t", "main.s.u"]}
        self.assertEqual([self.rules(r) for r in self.report(scenario, "sweep")["runs"]],
                         [["appended-twice"], ["repair-appends-again"]])

    def test_a_table_that_lineage_lists_for_another_job_only(self):
        scenario = {**self.scenario(), "changed": ["main.s.u"]}
        scenario["lineage"] = [["70", "main", "s", name, None, "TABLE"] for name in ("t", "u")]
        self.assertEqual(self.report(scenario, "sweep")["runs"][1]["repair"], {"b": "unsafe"})

    def test_nothing_failed(self):
        done = self.call({"runs": [], "others": [job_run()]}, "sweep")
        self.assertEqual(done.returncode, 0)
        self.assertIn("0 run(s)", done.stdout)

    def test_no_run_is_visible(self):
        done = self.call({"runs": []}, "sweep")
        self.assertEqual((done.returncode, "no job run is visible" in done.stderr), (2, True))

    def test_a_run_that_cannot_be_checked_is_never_a_clean_result(self):
        running = {**self.scenario(), "runs": [job_run(("a", 71, 0, "FAILED"), state={"life_cycle_state": "RUNNING"})]}
        for scenario, note in (({**self.scenario(), "hidden": [7, 8]}, "run 7: Error: no permission"),
                               (running, "run 7 has not ended")):
            paper = self.report(scenario, "sweep")
            self.assertEqual((paper["runs"], paper["exit"]), ([], 1))
            self.assertIn(note, paper["not_checked"][0])
            audit = json.loads(self.call(scenario, "sweep", "--audit-json").stdout)
            self.assertIn(note, audit["findings"][0]["message"])

    def test_a_table_that_cannot_be_read_makes_repeatable_runs_unknown(self):
        scenario = {"runs": [job_run(("a", 71, 0, "FAILED"))], "changed": ["main.s.t", "main.s.u"],
                    "history": {"main.s.t": [write(1, "7", "71", mode="Overwrite")]}, "refuse": {"`u`": "no permission"}}
        paper = self.report(scenario, "sweep")
        self.assertEqual((paper["runs"][0]["repair"], paper["exit"]), ({"a": "unknown"}, 1))
        self.assertIn("main.s.u", paper["not_checked"][0])

    def test_a_task_run_leads_to_its_job_run(self):
        scenario = self.scenario()
        part = {**job_run(("a", 71, 0, "FAILED")), "run_id": 9, "job_run_id": 7}
        paper = self.report({**scenario, "listed": [part, scenario["runs"][0]], "runs": [part, *scenario["runs"]]}, "sweep")
        self.assertEqual([r["run_id"] for r in paper["runs"]], [7])


if __name__ == "__main__":
    unittest.main()
