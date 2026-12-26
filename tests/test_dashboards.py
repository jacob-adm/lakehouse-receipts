# SPDX-License-Identifier: Apache-2.0
"""Dashboards in `plan` and `deploy`, on the same small workspace as the other deployment tests."""
import json
import unittest

from tests.test_deploying import Shop


def board(query="select day, n from sales", field="`n`", title="Sales", disaggregated=True, **dataset):
    return {"datasets": [{"name": "a1", "displayName": "sales", "queryLines": [query], **dataset}],
            "pages": [{"name": "p1", "displayName": "Shop", "layout": [{"position": {"x": 0}, "widget": {
                "name": "w1", "spec": {"frame": {"title": title}}, "queries": [{"name": "main_query", "query": {
                    "datasetName": "a1", "fields": [{"name": "n", "expression": field}],
                    "disaggregated": disaggregated}}]}}]}]}


class Dashboards(Shop):
    def show(self, thing, **state):
        self.commit(**{"resources.json": json.dumps({"dashboards.sales": {
            "serialized_dashboard": json.dumps(thing), "warehouse_id": "w9", "dataset_schema": "shop", **state}})})

    def edit(self, change):
        """What an operator does in the workspace."""
        memory = json.loads((self.home / "state.json").read_text())
        there = memory["remote"]["dashboards.sales"]
        thing = json.loads(there["serialized_dashboard"])
        change(thing)
        there.update(serialized_dashboard=json.dumps(thing), etag=there["etag"] + "1", published=False)
        (self.home / "state.json").write_text(json.dumps(memory))

    def rename(self, text):
        self.edit(lambda b: b["pages"][0]["layout"][0]["widget"]["spec"]["frame"].update(title=text))

    def live(self):
        memory = json.loads((self.home / "state.json").read_text())["remote"]["dashboards.sales"]
        return json.loads(memory["serialized_dashboard"])["pages"][0]["layout"][0]["widget"]["spec"]["frame"]["title"]

    def statements(self):
        return [json.loads(x) for x in (self.home / "statements").read_text().splitlines()]

    def test_a_working_dashboard(self):
        self.show(board())
        run, status = self.plan()
        self.assertEqual((status, run["findings"], run["not_checked"]), (0, [], []))
        first, *asked = self.statements()
        self.assertEqual(first["statement"], "SELECT 1")
        self.assertEqual([s["statement"] for s in asked], [
            "EXPLAIN select day, n from sales", "EXPLAIN SELECT `n` AS `n` FROM (select day, n from sales\n)",
            "SELECT 1 FROM (select day, n from sales\n) LIMIT 1"])
        self.assertEqual({(s["warehouse_id"], s["schema"]) for s in asked}, {("w9", "shop")})
        self.plan("--warehouse", "mine")
        self.assertEqual(self.statements()[-1]["warehouse_id"], "mine")

    def test_a_broken_dataset_is_reported_once_and_a_broken_chart_by_name(self):
        reason = "does not work: [UNRESOLVED_COLUMN] A column with name `nope` cannot be resolved."
        for thing, what in ((board("select nope from sales"), 'dataset "sales"'),
                            (board(field="`nope`"), 'chart "Sales" on page "Shop"')):
            self.show(thing)
            run, status = self.plan()
            self.assertEqual((status, self.found(run)), (1, [("dashboard-broken", f"dashboards.sales: {what} {reason}")]))

    def test_a_dashboard_that_broke_without_a_change(self):
        self.show(board("select nope from sales"))
        self.deployed_with_findings()
        run, status = self.plan()
        self.assertEqual((run["resources"][0]["action"], status, len(run["findings"])), ("skip", 1, 1))

    def test_a_broken_query_is_found_without_a_row(self):
        self.show(board("select nope from sales where day = :p", parameters=[{"keyword": "p", "dataType": "DATE"}]))
        run, status = self.plan()
        self.assertEqual((status, len(run["findings"])), (1, 1))
        self.assertFalse(any(s["statement"].startswith("SELECT 1 FROM") for s in self.statements()))

    def deployed_with_findings(self):
        self.plan()
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["deployed"], run["findings"]), (0, True, []), done.stderr)

    def test_a_chart_whose_dataset_is_gone(self):
        thing = board()
        thing["datasets"][0]["name"] = "a2"
        self.show(thing)
        self.assertEqual(self.found(self.plan()[0]), [(
            "dashboard-broken", 'dashboards.sales: chart "Sales" on page "Shop" does not work: its dataset is not in the '
            "dashboard")])

    def test_no_rows(self):
        self.show(board("select day, n from empty"))
        run, status = self.plan()
        self.assertEqual((status, self.found(run)), (1, [("dashboard-empty",
                                                          'dashboards.sales: dataset "sales" returns no rows')]))

    def test_what_cannot_be_tested_is_not_clean_and_not_broken(self):
        def declared(**more):
            return {"parameters": [{"keyword": "p", "dataType": "DATE", **more}]}
        for thing, words in (
                (board("select n from slow"), "took more than 50 seconds"),
                (board("select n from secret"), "could not be tested: [INSUFFICIENT_PERMISSIONS]"),
                (board("show tables"), "it is not a SELECT"), (board(""), "it has no query"),
                (board(**declared()), "no fixed default value"),
                (board(**declared(defaultSelection={"values": {"values": [{"value": "now-1d/d"}]}})), "no fixed default"),
                (board(**declared(defaultSelection={"range": {}})), "a range or several values"),
                (board(**declared(complexType="MULTI")), "a range or several values"),
                (board(field="BIN_FLOOR(`n`, 5)", disaggregated=False), "could not be tested: [UNRESOLVED_ROUTINE]"),
                (board(field="MEASURE(`x`)"), "a calculation kept in the dashboard"),
                (board(field="SUM(x)", columns=[{"displayName": "x", "expression": "1"}]), "a calculation kept"),
                (board(field="`x`", columns=[{"displayName": "x", "expression": "1"}]), "a calculation kept")):
            self.show(thing)
            run, status = self.plan()
            self.assertEqual((status, run["findings"], len(run["not_checked"])), (1, [], 1), words)
            self.assertIn(words, run["not_checked"][0])
        self.show(board())
        run, status = self.plan(fault="no warehouse")
        self.assertEqual((status, run["not_checked"]), (
            1, ["dashboards.sales: no query was tested: Error: the warehouse was not found"]))

    def test_defaults_totals_and_filters(self):
        self.show(board("/* all */ select n from sales where day > :p;", "SUM(`n`)", disaggregated=False, parameters=[{
            "keyword": "p", "dataType": "DATETIME", "defaultSelection": {"values": {"values": [{"value": "2026-01-01"}]}}}]))
        self.assertEqual(self.plan()[1], 0)
        asked = self.statements()[2]
        self.assertTrue(asked["statement"].endswith("where day > :p\n) GROUP BY ALL"), asked)
        self.assertEqual(asked["parameters"], [{"name": "p", "type": "TIMESTAMP", "value": "2026-01-01"}])
        self.show(board(field="COUNT_IF(`associative_filter_predicate_group`)"))
        self.assertEqual(self.plan()[1], 0)

    def test_a_name_that_has_no_default_value(self):
        self.show(board("select n from identifier(:p)", parameters=[{"keyword": "p", "dataType": "STRING"}]))
        run, status = self.plan()
        self.assertEqual((status, run["findings"], len(run["not_checked"])), (1, [], 1))
        self.assertIn("NOT_A_CONSTANT_STRING", run["not_checked"][0])

    def test_only_a_chart_that_uses_a_calculation_is_left_out(self):
        for own, field, used in (("id", "`valid`", False), ("Revenue", "SUM(`Net Revenue`)", False), ("SUM", "SUM(`n`)", False),
                                 ("DAY", 'DATE_TRUNC("DAY", `n`)', False), ("Revenue", "SUM(Revenue)", True),
                                 ("a`b", "`a``b`", True),
                                 ("R", "CASE WHEN n = 'a\\'s' THEN R WHEN n = 'b' THEN 0 END", True), ("Net Revenue", "`Net Revenue`", True)):
            self.show(board(field=field, columns=[{"displayName": own, "expression": "1"}]))
            self.assertEqual((self.plan()[1], any(field in s["statement"] for s in self.statements()[-2:])),
                             (int(used), not used), own)

    def test_comments_around_a_query(self):
        many = "/* a */ " * 40
        for text, sent in (
                ("select n from t;\n-- done\n-- twice", "select n from t"), ("select n from t;; ;", "select n from t"),
                ("select n from t\n/* where n > 1;\n-- and don't */", "select n from t"),
                ("select '; -- no' as n, `a;--b`, \"/*\" from t", "select '; -- no' as n, `a;--b`, \"/*\" from t"),
                ("select 'it\\'s -- x' as n, 4/2-1", "select 'it\\'s -- x' as n, 4/2-1"),
                ("/* a /* b */ c */ select n from t", "select n from t"), (many + "-- b\n(select 1 as n)", "(select 1 as n)")):
            self.show(board(text))
            self.assertEqual(self.plan()[1], 0)
            self.assertEqual(self.statements()[-3]["statement"], "EXPLAIN " + text.strip())
            self.assertEqual(self.statements()[-1]["statement"], f"SELECT 1 FROM ({sent}\n) LIMIT 1")
        for text in (many + "describe x", "/* select 1"):
            self.show(board(text))
            self.assertIn("it is not a SELECT", self.plan()[0]["not_checked"][0])

    def test_a_whole_number_as_default(self):
        for value, kind in (("10", "INT"), ("10000000000", "BIGINT")):
            self.show(board("select n from sales limit :p", parameters=[{"keyword": "p", "dataType": "INTEGER", "defaultSelection": {
                "values": {"values": [{"value": value}]}}}]))
            self.plan()
            self.assertEqual(self.statements()[-1]["parameters"][0]["type"], kind)

    def test_a_count_of_rows(self):
        self.show(board(field="COUNT(`*`)", disaggregated=False))
        self.assertEqual(self.plan()[1], 0)

    def test_permissions_are_no_dashboard(self):
        self.show(board())
        both = json.loads((self.project / "resources.json").read_text())
        both["dashboards.sales.permissions"] = {"level": "CAN_READ"}
        self.commit(**{"resources.json": json.dumps(both)})
        run, status = self.plan()
        self.assertEqual((status, run["not_checked"], len(run["resources"])), (0, [], 2))
        self.deployed()

    def test_a_dataset_that_reads_from_another_schema(self):
        self.show(board())
        self.deployed()
        for thing, state in ((board(schema="other"), {}), (board(), {"dataset_schema": "other"})):
            self.show(thing, **state)
            run, status = self.plan()
            self.assertEqual((status, run["resources"][0]["parts"]), (0, [{"part": 'dataset "sales"', "how": "changed"}]))
        self.assertIn('dataset_schema: "shop" to "other"', self.call("plan").stdout)

    def test_the_changed_parts_are_named_and_nobody_is_blamed(self):
        self.show(board())
        self.deployed()
        thing = board("select day, n + 1 as n from sales")
        thing["pages"][0]["layout"].append({"widget": {"name": "w2"}})
        self.show(thing)
        run, status = self.plan()
        self.assertEqual((status, run["findings"]), (0, []))
        self.assertEqual(run["resources"][0]["parts"], [
            {"part": 'dataset "sales"', "how": "changed"}, {"part": 'chart "w2" on page "Shop"', "how": "added"}])
        shown = self.call("plan").stdout
        self.assertIn('~ dataset "sales": changed\n        + chart "w2" on page "Shop": added\n', shown)
        self.assertNotIn("sha256", shown)

    def test_an_edit_in_the_workspace_is_named_and_replaced_after_approval(self):
        self.show(board())
        self.deployed()
        self.rename("HOTFIX")
        run, status = self.plan()
        self.assertEqual((status, self.found(run)), (1, [("workspace-change-overwritten", (
            "dashboards.sales was edited in the workspace and will be overwritten. The deployment makes these changes to "
            'it: chart "Sales" on page "Shop" changed'))]))
        self.rename("ANOTHER")  # after the approval
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["deployed"], self.live()), (1, False, "ANOTHER"))
        self.plan()
        run, done = self.deploy()
        self.assertEqual((done.returncode, run["deployed"], self.live()), (0, True, "Sales"), done.stderr)

    def test_the_cli_is_forced_only_for_an_edited_dashboard(self):
        self.show(board())
        self.deployed()
        self.rename("HOTFIX")
        self.plan()
        self.deploy()
        asked = [json.loads(x) for x in (self.home / "requests").read_text().splitlines()]
        self.assertEqual(["--force" in a for a in asked if a[:2] == ["bundle", "deploy"]], [False, True])


if __name__ == "__main__":
    unittest.main()
