# SPDX-License-Identifier: Apache-2.0
"""Starts the real `impact` command. Only the Databricks CLI is replaced, by one that asks SQLite."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import standin

HERE = Path(__file__).resolve().parent
EMPTY = {"views": [], "functions": [], "queries": [], "dashboards": [], "jobs": []}


def view(name, text, **more):
    return {"n": name, "text": text, **more}


def query(text, **more):
    return {"display_name": "q", "query_text": text, "owner_user_name": "bo", "catalog": "main", "schema": "shop", **more}


def board(text, *fields, **more):
    return {"datasets": [{"name": "a", "displayName": "sales", "queryLines": [text], "catalog": "main", "schema": "shop", **more}],
            "pages": [{"name": "p", "displayName": "P", "layout": [{"widget": {"name": f, "queries": [{"query": {
                "datasetName": "a", "fields": [{"name": "x", "expression": f}], "disaggregated": True}}]}} for f in fields]}]}


class Impact(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)

    def call(self, *arguments, **held):
        (self.home / "workspace.json").write_text(json.dumps({**EMPTY, **held}))
        (self.home / "statements").unlink(missing_ok=True)
        done = subprocess.run(
            [sys.executable, "-m", "lakehouse_receipts", "impact", *(arguments or ("main.shop.sales", "--drop", "price"))],
            cwd=HERE.parent, capture_output=True, text=True, timeout=60, env={
                **os.environ, "PATH": f"{standin.folder(HERE / 'impact/databricks')}{os.pathsep}{os.environ['PATH']}",
                "WORKSPACE_FOLDER": str(self.home)})
        self.assertNotIn("Traceback", done.stderr)
        return done

    def look(self, *change, **held):
        done = self.call("main.shop.sales", *(change or ("--drop", "price")), "--json", **held)
        paper = json.loads(done.stdout)
        self.assertEqual(paper["exit"], done.returncode, done.stderr)
        self.assertEqual(paper["errors"], [])
        return {f["message"]: f["rule"].partition(".")[2] for f in paper["runs"][0]["findings"]}, paper["not_checked"], \
            done.returncode

    def breaks(self, texts, *change, **more):
        found, notes, _ = self.look(*change, queries=[query(t, display_name=str(i), **more) for i, t in enumerate(texts)])
        self.assertEqual((notes, set(found.values()) - {"would-break"}), ([], set()))
        return [texts[int(m.split()[1])] for m in sorted(found, key=lambda m: int(m.split()[1]))]

    def test_queries_that_use_the_column_and_queries_that_do_not(self):
        using = ["select price from sales", "select s.PRICE from shop.sales as s", "select `price` from `main`.`shop`.`sales`;",
                 "select main.shop.sales.price from main.shop.sales", "with x as (select * from sales) select price from x",
                 "select day from sales order by price", "select 1 where exists (select 1 from sales where price > 5)"]
        others = ["select day from sales", "select * from sales", "select count(*) from sales",
                  "select day, 'price' as t from sales -- price", "select 'sales', 1 as price",
                  "with s as (select day as price from main.shop.sales) select price from s", "select price from main.old.sales"]
        self.assertEqual(self.breaks(using + others), using)

    def test_the_short_name_means_the_table_of_its_own_schema(self):
        both = "select a.price, sales.price from main.shop.sales a, sales"
        self.assertEqual(self.breaks(["select price from sales", "select a.day, sales.price from main.shop.sales a, sales",
                                      both], schema="old"), [both])

    def test_a_rename(self):
        texts = ["select price from sales", "select day from sales",
                 "select day from sales union all select product from sales"]
        self.assertEqual(self.breaks(texts, "--rename", "price=amount"), texts[:1])

    def test_what_reads_a_broken_thing_breaks_too(self):
        views = [view("v1", "select price as p1 from main.shop.sales"), view("v2", "select p1 as p2 from main.shop.v1"),
                 view("v3", "select day from main.shop.sales"), view("v4", "select * from main.shop.sales"),
                 view("v5", "select day, price from main.shop.sales", names="(a, b)")]
        found, notes, status = self.look(views=views, functions=[
            view("f1", "(select sum(price) from main.shop.sales where day = p)"), view("f2", "p + 1")], queries=[
            query("select p2 from v2", display_name="deep"), query("select day from v3", display_name="safe"),
            query("select f1(1)", display_name="calls")])
        self.assertEqual((notes, status, set(found.values())), ([], 1, {"would-break"}))
        self.assertEqual(sorted(m.partition(" would")[0] for m in found), [
            "function main.shop.f1", "query calls", "query deep", "view main.shop.v1", "view main.shop.v2", "view main.shop.v4",
            "view main.shop.v5"])
        self.assertIn("query deep would stop working: it reads view main.shop.v2", found)

    def test_a_view_or_function_that_promises_columns(self):
        views = [view("v", "select * from main.shop.sales", names="(a, b, c)")]
        rows = [view("rows", "select * from main.shop.sales", kind="TABLE_TYPE", returns=["a", "b", "c"])]
        found, notes, _ = self.look(views=views, functions=rows)
        self.assertEqual((sorted(m.partition(" would")[0] for m in found), notes), (
            ["function main.shop.rows", "view main.shop.v"], []))
        found = self.look("--rename", "price=amount", views=views, functions=rows)[0]
        self.assertEqual([m.partition(" would")[0] for m in found], ["view main.shop.v"])

    def test_a_short_name_means_what_it_meant_when_the_view_was_made(self):
        views = [view("near", "select price from sales", s="reports", home="shop"),
                 view("far", "select price from sales", s="shop", home="old")]
        found, notes, _ = self.look(views=views, functions=[view("f", "(select max(price) from sales)", home="shop")])
        self.assertEqual((sorted(m.partition(" would")[0] for m in found), notes), (
            ["function main.shop.f", "view main.reports.near"], []))
        views[0]["no home"] = 1
        self.assertIn("the schema it was made in could not be read", self.look(views=views)[1][0])

    def test_a_name_that_only_looks_like_a_broken_view(self):
        found, notes, _ = self.look(views=[view("revenue", "select price as p1 from main.shop.sales"),
                                           view("ok", "select 5 as revenue")], queries=[
            query("with revenue as (select 1 as a) select a from revenue", display_name="cte"),
            query("select o.revenue from ok o", display_name="column"), query("select p1 from revenue", display_name="real")])
        self.assertEqual((sorted(m.partition(" would")[0] for m in found), notes), (["query real", "view main.shop.revenue"], []))

    def test_a_column_named_like_a_broken_view(self):
        held = {"views": [view("day", "select price as p1 from main.shop.sales")], "queries": [
            query("with a as (select day from sales) select p1 from a join day", display_name="cte"),
            query("select product from sales where day > (select max(p1) from day)", display_name="left"),
            query("select product from sales where day > 5", display_name="column")]}
        found, notes, _ = self.look(**held)
        self.assertEqual((sorted(m.partition(" would")[0] for m in found), notes), (
            ["query cte", "query left", "view main.shop.day"], []))
        held["queries"] = [query(t) for t in (
            "with day as (select day from sales) select * from day", "with day(a) as (select 1) select a from day",
            "with b as (select 1), day as (select day from sales) select * from day")]
        self.assertEqual((len(self.look(**held)[0]), self.look(**held)[1]), (1, []))
        held["queries"] = [query("with day as (select * from main.shop.day) select * from day")]
        self.assertEqual(len(self.look(**held)[0]), 2)
        held["queries"] = [query("with a as (select day from sales) select p1 from a, day")]
        self.assertEqual(self.look(**held)[1], ["query q may read view main.shop.day, which would stop working"])

    def test_a_function_named_like_the_table_or_a_broken_view(self):
        found, notes, _ = self.look(
            views=[view("v", "select price as p1 from main.shop.sales")],
            functions=[view("sales", "(select max(price) from main.shop.sales)"), view("v", "p + 1")],
            queries=[query("select sales(1)", display_name="calls"), query("select v(1)", display_name="safe"),
                     query("select p1 from v", display_name="reads")])
        self.assertEqual((sorted(m.partition(" would")[0] for m in found), notes), (
            ["function main.shop.sales", "query calls", "query reads", "view main.shop.v"], []))

    def test_a_place_in_capitals(self):
        found = self.look(queries=[query("select price from sales", schema="Shop", catalog="MAIN")],
                          dashboards=[{"name": "A", "board": board("select price from sales", schema="SHOP")}])[0]
        self.assertEqual(len(found), 2)

    def test_the_filter_of_a_chart(self):
        thing = board("select * from sales", "`day`")
        thing["pages"][0]["layout"][0]["widget"]["queries"][0]["query"]["filters"] = [{"expression": "`price` > 5"}]
        self.assertIn('chart "`day`"', next(iter(self.look(dashboards=[{"name": "A", "board": thing}])[0])))

    def test_a_whole_number_as_parameter(self):
        found, notes, _ = self.look(queries=[query("select price from sales limit :n", parameters=[
            {"name": "n", "numeric_value": {"value": 10}}])])
        self.assertEqual((list(found.values()), notes), (["would-break"], []))

    def test_a_view_that_takes_new_columns(self):
        found, notes, _ = self.look(views=[view("e", "select * from main.shop.sales", mode="EVOLUTION"),
                                           view("e2", "select price from main.shop.sales", mode="EVOLUTION")],
                                    queries=[query("select day from e", display_name="reader")])
        self.assertEqual([m.partition(" would")[0] for m in found], ["view main.shop.e2"])
        self.assertEqual(notes, ["query reader reads view main.shop.e, which would have other columns",
                                 "view main.shop.e would have other columns, and keep working"])

    def test_what_reads_something_that_cannot_be_tested(self):
        hidden = "select day, 'secret' as s from main.shop.sales"  # the owner may read more than the caller
        notes = self.look(views=[view("v1", hidden), view("v2", "select day from v1")], queries=[query("select day from v2")])[1]
        self.assertEqual([n.partition(",")[0].partition(" and")[0] for n in notes], [
            "query q reads view main.shop.v2", "view main.shop.v1 reads the table", "view main.shop.v2 reads view main.shop.v1"])

    def test_a_table_guarded_by_a_broken_function(self):
        found = self.look(functions=[view("f", "(select max(price) from main.shop.sales)")], queries=[
            query("select o from orders"), query("select 1 as orders", display_name="other")],
            filters=[{"n": "orders", "f": "main.shop.f"}], masks=[{"n": "people", "f": "`main`.`shop`.`f`"}])[0]
        self.assertEqual(sorted(m.partition(":")[0] for m in found), [
            "function main.shop.f would stop working", "query q would stop working",
            "table main.shop.orders could not be read any more", "table main.shop.people could not be read any more"])

    def test_a_table_guarded_by_a_function_that_breaks_through_a_view(self):
        found, notes, _ = self.look(
            views=[view("v", "select price as p1 from main.shop.sales")], functions=[view("f", "(select max(p1) from main.shop.v)")],
            queries=[query("select o from orders")], filters=[{"n": "orders", "f": "main.shop.f"}])
        self.assertEqual((sorted(m.partition(":")[0] for m in found), notes), ([
            "function main.shop.f would stop working", "query q would stop working",
            "table main.shop.orders could not be read any more", "view main.shop.v would stop working"], []))

    def test_a_table_guarded_by_a_function_that_cannot_be_tested(self):
        found, notes, _ = self.look(functions=[view("f", "(select 'secret' from main.shop.sales)")], queries=[
            query("select o from orders")], filters=[{"n": "orders", "f": "main.shop.f"}])
        self.assertEqual((found, [n.partition(",")[0].partition(" and")[0] for n in notes]), ({}, [
            "function main.shop.f reads the table", "query q reads table main.shop.orders", "table main.shop.orders has a row filter"]))

    def test_what_reads_a_view_that_does_not_work_today(self):
        found, notes, _ = self.look(views=[view("secret_v", "select day from main.shop.sales"),
                                           view("w", "select day from secret_v")], queries=[query("select day from w")])
        self.assertEqual((found, [n.partition(":")[0].partition(",")[0] for n in notes]), ({}, [
            "query q reads view main.shop.w", "view main.shop.secret_v", "view main.shop.w may read view main.shop.secret_v"]))

    def test_a_view_and_a_function_with_one_name(self):
        found = self.look(views=[view("x", "select price from sales", home="shop")],
                          functions=[view("x", "(select max(price) from sales)", home="old")])[0]
        self.assertEqual([m.partition(" would")[0] for m in found], ["view main.shop.x"])

    def test_two_datasets_with_one_title(self):
        one, two = board("select price from sales"), board("select * from sales", "`price`")
        two["datasets"][0]["name"] = two["pages"][0]["layout"][0]["widget"]["queries"][0]["query"]["datasetName"] = "b"
        found = self.look(dashboards=[{"name": "A", "board": {"datasets": one["datasets"] + two["datasets"], "pages": two["pages"]}}])[0]
        self.assertEqual(len(found), 2)

    def test_the_name_of_a_broken_view_in_a_text_value(self):
        notes = self.look(views=[view("v1", "select price from main.shop.sales")],
                          queries=[query("select * from identifier('main.shop.v1')")])[1]
        self.assertEqual(notes, ["query q has the name of view main.shop.v1 in a text value, which was not tested"])

    def test_a_table_whose_name_starts_with_a_digit(self):
        done = self.call("main.shop.2024_sales", "--drop", "price", "--json", queries=[
            query("select price from main.shop.2024_sales"), query("select price from 2024_sales where price > 1.5")])
        self.assertIn("would stop working", json.loads(done.stdout)["runs"][0]["findings"][0]["message"])

    def test_what_fails_today_is_not_blamed_on_the_change(self):
        found = self.look(views=[view("v1", "select price as p1 from main.shop.sales")],
                          queries=[query("select nope from sales, v1")])[0]
        self.assertEqual(sorted(found.values()), ["already-broken", "would-break"])
        self.assertEqual([m for m in found if m.startswith("query") and "would" in m], [])
        found, notes, status = self.look(queries=[query("select nope, price from sales")])
        self.assertEqual((list(found.values()), notes, status), (["already-broken"], [], 1))

    def test_a_dashboard_names_the_dataset_or_the_chart(self):
        found = self.look(dashboards=[{"name": "A", "board": board("select price from sales", "`price`")},
                                      {"name": "B", "board": board("select * from sales", "`price`", "`day`")},
                                      {"name": "C", "board": board("select price from sales"), "state": "TRASHED"}])[0]
        self.assertEqual(sorted(m.partition(" would")[0] for m in found), [
            'dashboard A (0), dataset "sales"', 'dashboard B (1), chart "`price`" on page "P"'])

    def test_what_is_not_checked_is_said(self):
        for held, words in (
                ({"views": [view("v", "select 1", hidden=1)]}, "1 view(s) whose definition you may not read"),
                ({"queries": [query("insert into sales select * from sales")]}, "it is not a SELECT"),
                ({"queries": [query("select day from sales where day = '{{ d }}'")]}, "a parameter of the older kind"),
                # SQLite, unlike Databricks, cannot test this one with a stand-in; it must not be called broken
                ({"queries": [query("with sales as (select price from main.shop.sales) select price from sales")]},
                 "could not be tested with a stand-in"),
                ({"dashboards": [{"name": "A", "board": None}]}, "it has no definition that can be read"),
                ({"queries": [query("select 1; select price from sales")]}, "it has several statements"),
                ({"queries": [query("use main.shop; select price from sales", schema="old")]}, "it has several statements"),
                ({"queries": [query("select * from table_changes('main.shop.sales', 1)")]}, "the table's name in a text value"),
                ({"queries": [query("select * from identifier('sales')")]}, "the table's name in a text value"),
                ({"queries": [query("select day from sales where 'main.shop.sales' <> ''")]}, "the table's name in a text value"),
                ({"queries": [query("execute immediate 'select price from main.shop.sales'")]}, "the table's name in a text value"),
                ({"queries": [query("execute immediate 'select price from sales'")]}, "the table's name in a text value"),
                ({"queries": [query("select * from identifier(:s || '.sales')")]}, "puts a name together"),
                ({"dashboards": [{"name": "A", "board": {"datasets": [{"name": "a", "displayName": "sales"}]}}]}, "it has no query"),
                ({"dashboards": [{"name": "A", "board": board("select * from sales", "BIN_FLOOR(`day`, 5)")}]},
                 "UNRESOLVED_ROUTINE"),
                ({"queries": [query("select price, secret from sales")]}, "INSUFFICIENT_PERMISSIONS"),
                ({"dashboards": [{"name": "A", "board": board("select * from sales", "MEASURE(`m`)")}]}, "a calculation kept"),
                ({"jobs": [{"settings": {"tasks": [{"notebook_task": {}}, {"sql_task": {"query": {}}}]}}, {"settings": {
                    "tasks": [{"sql_task": {"file": {}}}]}}]}, "the code of 2 job(s): 1 with notebook, 1 with sql"),
                ({"tables": [{"kind": "STREAMING_TABLE", "n": "3"}]}, "3 streaming table(s)"),
                ({"lineage": [{"kind": "NOTEBOOK", "n": "2", "last": "2026-12-24T10:00:00Z"}]},
                 "2 notebook(s) that read the table in the last 90 days, the last one on 2026-12-24"),
                ({"no lineage": 1}, "jobs and lineage: [INSUFFICIENT_PERMISSIONS]")):
            found, notes, status = self.look(**held)
            self.assertEqual((found, len(notes), status), ({}, 1, 1), (words, notes))
            self.assertIn(words, notes[0])

    def test_what_cannot_be_checked_is_left_out_when_it_does_not_name_the_table(self):
        found, notes, status = self.look(
            queries=[query("select '{{ d }}'"), query("select nope")], jobs=[{"settings": {"tasks": [{"sql_task": {"query": {}}}]}}])
        self.assertEqual((found, notes, status), ({}, [], 0))

    def test_wrong_arguments(self):
        for arguments, words in ((("main.shop.sales",), "needs a --drop or a --rename"),
                                 (("main.shop.sales", "--rename", "price"), "must be OLD=NEW"),
                                 (("main.shop.none", "--drop", "x"), "was not found"),
                                 (("main.shop.sales", "--drop", "x"), "has no column x; it has day, price, product"),
                                 (("main.shop.sales", "--rename", "price=DAY"), "two with the same name")):
            done = self.call(*arguments)
            self.assertEqual((done.returncode, words in done.stderr), (2, True), done.stderr)

    def test_it_only_reads(self):
        self.look(queries=[query("select price from sales")], views=[view("v", "select * from main.shop.sales")])
        for line in (self.home / "statements").read_text().splitlines():
            self.assertRegex(json.loads(line)["statement"], r"^(SELECT|EXPLAIN (SELECT|WITH|select)) ")

    def test_the_text(self):
        shown = self.call(queries=[query("select price from sales")]).stdout
        self.assertIn("main.shop.sales: drop price\n  looked at 1 saved query\n  high   query q would stop working: ", shown)
        self.assertIn("(owner bo)", shown)
        self.assertIn("nothing that was checked would stop working", self.call(queries=[query("select 1")]).stdout)


if __name__ == "__main__":
    unittest.main()
