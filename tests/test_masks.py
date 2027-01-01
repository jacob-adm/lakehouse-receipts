# SPDX-License-Identifier: Apache-2.0
"""Starts the real `masks` command. Only the Databricks CLI is replaced, by one that asks SQLite."""
import copy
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
COLUMNS = {"id": "int", "email": "string", "region": "string", "amount": "double"}
GUARDED = {"columns": COLUMNS, "masks": {"email": "main.safe.hide"}, "filter": "main.safe.north"}
START = {"tables": {"main.shop.people": GUARDED, "main.shop.plain": {"columns": {"id": "int"}}},
         "functions": {"main.safe.hide": "if(is_member('admins'), v, '***')", "main.safe.north": "r = 'north'"}}


class Masks(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.saved = self.home / "before.json"

    def call(self, held, *arguments, place="main.shop"):
        (self.home / "workspace.json").write_text(json.dumps(held))
        done = subprocess.run([sys.executable, "-m", "lakehouse_receipts", "masks", place, *map(str, arguments)],
                              cwd=HERE.parent, capture_output=True, text=True, timeout=60, env={
            **os.environ, "PATH": f"{standin.folder(HERE / 'masks/databricks')}{os.pathsep}{os.environ['PATH']}",
            "WORKSPACE_FOLDER": str(self.home)})
        self.assertNotIn("Traceback", done.stderr)
        self.assertTrue(all(x.startswith("SELECT ") for x in (self.home / "statements").read_text().splitlines())
                        if (self.home / "statements").exists() else True)
        return done

    def after(self, change, start=START, place="main.shop"):
        """The rules and tables that are named once `change` was made, what was not checked, and the exit status."""
        self.saved.unlink(missing_ok=True)
        self.assertIn(self.call(start, "--save", self.saved, place=place).returncode, (0, 1))
        held = copy.deepcopy(start)
        change(held["tables"], held)
        done = self.call(held, "--since", self.saved, "--json", place=place)
        paper = json.loads(done.stdout)
        self.assertEqual((paper["exit"], paper["errors"]), (done.returncode, []))
        return [(f["rule"].partition(".")[2], f["evidence"]["path"]) for f in paper["runs"][0]["findings"]], \
            paper["not_checked"], done.returncode

    def named(self, *expected, **more):
        def check(change):
            self.assertEqual(self.after(change, **more), (list(expected), [], int(any(
                rule != "protected-table-gone" for rule, _ in expected))))
        return check

    def test_lost_protection_is_named(self):
        people = "main.shop.people"

        def renamed(tables, _):
            tables[people] = {"columns": {"id": "int", "email_address": "string", "region": "string", "amount": "double"},
                              "filter": "main.safe.north"}
        self.named(("mask-lost", people))(renamed)
        self.named(("filter-lost", people), ("mask-lost", people))(lambda t, _: t.update({people: {"columns": COLUMNS}}))
        self.named(("copy-not-protected", "main.shop.copy"))(lambda t, _: t.update({"main.shop.copy": {"columns": COLUMNS}}))
        self.named(("new-column-not-masked", people))(lambda t, _: t[people].update(columns={**COLUMNS, "contact": "string"}))
        self.named(("guard-changed", people))(lambda _, h: h["functions"].update({"main.safe.hide": "v"}))
        self.named(("guard-changed", people))(lambda t, h: (t[people].update(masks={"email": "main.safe.other"}), h[
            "functions"].update({"main.safe.other": "v"})))
        self.named(("guard-changed", people))(lambda t, h: (t[people].update(filter="main.safe.other"), h[
            "functions"].update({"main.safe.other": "true"})))
        self.named(("similar-not-protected", "main.shop.list"))(lambda t, _: t.update({
            "main.shop.list": {"columns": {"email": "string"}}}))

    def test_a_copy_with_half_the_protection(self):
        held = {"columns": COLUMNS, "masks": {"email": "main.safe.hide"}}
        self.named(("copy-not-protected", "main.shop.copy"))(lambda t, _: t.update({"main.shop.copy": held}))
        text = self.call({**START, "tables": {**START["tables"], "main.shop.copy": held}}, "--since", self.saved).stdout
        self.assertIn("main.shop.copy is new, has all columns of main.shop.people, and lacks a row filter", text)

    def test_a_copy_into_something_that_was_there(self):
        plain = "main.shop.plain"
        self.named(("copy-not-protected", plain))(lambda t, _: t.update({plain: {"columns": COLUMNS}}))
        self.named(*[("similar-not-protected", plain)] * 2)(lambda t, _: t[plain].update(columns={"id": "int", "email": "string"}))
        seen = {**START, "tables": {**START["tables"], "main.shop.seen": {"columns": COLUMNS, "kind": "VIEW"}}}
        self.named(("copy-not-protected", "main.shop.seen"), start=seen)(
            lambda t, _: t["main.shop.seen"].update(kind="MANAGED"))
        opened = {**START, "tables": {**START["tables"], "main.shop.open": {"columns": COLUMNS}}}  # open before, so no news
        self.named(start=opened)(lambda t, _: t["main.shop.open"].update(columns={**COLUMNS, "day": "date"}))

    def test_a_copy_with_another_function(self):
        weak = {"main.safe.hide2": "v", "main.safe.all": "true"}
        for change in ({"masks": {"email": "main.safe.hide2"}}, {"filter": "main.safe.all"}):
            self.named(("guard-changed", "main.shop.copy"))(lambda t, h, c=change: (
                t.update({"main.shop.copy": {**GUARDED, **c}}), h["functions"].update(weak)))
        people, part = "main.shop.people", {"id": "int", "email": "string"}
        self.named(("guard-changed", "main.shop.copy"))(lambda t, h: (h["functions"].update(weak), t.update({
            "main.shop.copy": {"columns": part, "masks": {"email": "main.safe.hide2"}, "filter": "main.safe.north"}})))
        self.named(("guard-changed", "main.shop.copy"))(lambda t, _: t.update({"main.shop.copy": {**GUARDED, "on": "email"}}))
        small = {**START, "tables": {people: GUARDED, "main.shop.contacts": {
            "columns": {"id": "int", "region": "string"}, "filter": "main.safe.north"}}}
        self.named(("guard-changed", "main.shop.copy"), start=small)(lambda t, h: (h["functions"].update(weak), t.update({
            "main.shop.copy": {**GUARDED, "masks": {"email": "main.safe.hide2"}}})))
        weaker = {"main.shop.news": {"columns": {"email": "string", "topic": "string"}, "masks": {"email": "main.safe.hide2"}},
                  "main.shop.regions": {"columns": {"id": "int", "region": "string"}, "filter": "main.safe.all"}}
        beside = {"tables": {**START["tables"], **weaker}, "functions": {**START["functions"], **weak}}
        for change in ({"masks": {"email": "main.safe.hide2"}}, {"filter": "main.safe.all"}):
            self.named(("guard-changed", "main.shop.copy"), start=beside)(
                lambda t, _, c=change: t.update({"main.shop.copy": {**GUARDED, **c}}))
        for left_out, more in (("amount", {"masks": {"email": "main.safe.hide2"}, "filter": "main.safe.north"}),
                               ("email", {"filter": "main.safe.all"})):  # a small table with the weak function is no excuse
            some = {"columns": {c: k for c, k in COLUMNS.items() if c != left_out}, **more}
            near = {**beside, "tables": {**beside["tables"], "main.shop.news": {**weaker["main.shop.news"], "columns": {
                "id": "int", "email": "string"}}}}
            self.named(("guard-changed", "main.shop.copy"), start=near)(
                lambda t, _, some=some: t.update({"main.shop.copy": some}))
        stores = {"columns": {"id": "int", "region": "string", "day": "date"}, "filter": "main.safe.all"}
        beside["tables"]["main.shop.stores"] = stores  # it keeps its own filter
        self.named(start=beside)(lambda t, _: t["main.shop.stores"].update(columns={**stores["columns"], "amount": "double"}))
        two = {"tables": {**START["tables"], "main.shop.a": {**GUARDED, "masks": {"email": "main.safe.hide2"}}},
               "functions": {**START["functions"], **weak}}
        self.named(start=two)(lambda t, _: t.update({"main.shop.copy": GUARDED}))  # as well protected as one of the two

    def test_part_of_a_filtered_table(self):
        only = {**START, "tables": {"main.shop.people": {"columns": COLUMNS, "filter": "main.safe.north"}}}
        part = {"columns": {c: k for c, k in COLUMNS.items() if c != "email"}}
        self.named(("similar-not-protected", "main.shop.part"), ("protected-table-gone", "main.shop.people"), start=only)(
            lambda t, _: (t.pop("main.shop.people"), t.update({"main.shop.part": part})))
        for left_out, on in (("region", "region"), ("email", "")):  # a filter need not take a column
            held = {**only, "tables": {"main.shop.people": {**only["tables"]["main.shop.people"], "on": on}}}
            some = {"columns": {c: k for c, k in COLUMNS.items() if c != left_out}}
            self.named(("similar-not-protected", "main.shop.part"), start=held)(
                lambda t, _, some=some: t.update({"main.shop.part": some}))
        self.named(("guard-changed", "main.shop.part"), start=only)(lambda t, h: (
            h["functions"].update({"main.safe.all": "true"}), t.update({"main.shop.part": {**part, "filter": "main.safe.all"}})))
        opened = {**only, "tables": {**only["tables"], "main.shop.open": part}}
        self.named(start=opened)(lambda t, _: t["main.shop.open"].update(columns={**part["columns"], "day": "date"}))
        self.named(start=only)(lambda t, _: t.update({"main.shop.part": {"columns": {"region": "string", "total": "int"}}}))

    def test_harmless_changes_are_not_named(self):
        people = "main.shop.people"
        self.named()(lambda t, _: None)
        self.named()(lambda t, _: t.update({"main.shop.seen": {"columns": COLUMNS, "kind": "VIEW"}}))
        self.named()(lambda t, _: t.update({"main.shop.copy": GUARDED, "main.shop.other": {"columns": {"id": "int"}}}))
        self.named()(lambda t, _: t[people].update(columns={**COLUMNS, "seen": "date"}))
        self.named()(lambda t, _: t[people].update(columns={"id": "int", "region": "string"}, masks={}))  # dropped
        self.named()(lambda t, _: t.update({"main.old.copy": {"columns": COLUMNS}}))  # another schema was not asked for
        self.named(("protected-table-gone", people))(lambda t, _: t.update({"main.shop.persons": t.pop(people)}))

    def test_a_whole_catalog(self):
        self.named(("copy-not-protected", "main.old.copy"), place="main")(
            lambda t, _: t.update({"main.old.copy": {"columns": COLUMNS}, "other.shop.copy": {"columns": COLUMNS}}))

    def test_what_cannot_be_checked_is_said(self):
        found, notes, status = self.after(lambda t, h: h.update(functions={"main.safe.north": "r = 'north'"}))
        self.assertEqual((found, status), ([], 1))
        self.assertIn("text of function main.safe.hide", notes[0])
        for policy, count in ((["main", None], 1), (["main", "shop"], 1), (["main", "old"], 0), (["other", None], 0)):
            found, notes, status = self.after(lambda t, h, p=policy: h.update(policies=[p]))
            self.assertEqual((found, len(notes), status), ([], count, count), policy)
        found, notes, status = self.after(lambda t, h: h.update(policies=[]), start={**START, "policies": [["main", None]]})
        self.assertEqual((found, status), ([], 1))
        self.assertIn("1 when the state was saved, 0 now", notes[0])
        notes, status = self.after(lambda t, h: h.pop("refuse"), start={**START, "refuse": "abac_policy"})[1:]
        self.assertEqual((notes, status), (["policies: they could not be read when the state was saved"], 1))
        hidden = {**START, "functions": {"main.safe.north": "r = 'north'"}}
        found, notes, status = self.after(lambda t, h: h["functions"].update({"main.safe.hide": "v"}), start=hidden)
        self.assertEqual((found, len(notes), status), ([], 1, 1))
        self.assertIn("whether function main.safe.hide was changed", notes[0])
        _, notes, status = self.after(lambda t, h: h.update(refuse="abac_policy"))
        self.assertEqual((notes, status), (["policies: [INSUFFICIENT_PERMISSIONS] no SELECT"], 1))
        found, notes, status = self.after(lambda t, _: t["main.shop.people"].update(kind="VIEW", masks={}, filter=None))
        self.assertEqual((found, status), ([], 1))
        self.assertIn("is a view now", notes[0])
        none = {"tables": {"main.shop.plain": {"columns": {"id": "int"}}}, "functions": {}}
        self.assertEqual(self.after(lambda t, _: None, start=none)[2], 1)

    def test_nothing_is_reported_when_it_could_not_look(self):
        for view in ("column_masks", "row_filters", "routines", "information_schema.columns"):
            done = self.call({**START, "refuse": view}, "--save", self.saved)
            self.assertEqual((done.returncode, done.stdout, self.saved.exists()), (2, "", False), view)
        done = self.call(START, "--save", self.saved, place="main.nowhere")
        self.assertEqual((done.returncode, self.saved.exists()), (2, False))

    def test_the_saved_state(self):
        self.assertEqual(self.call(START, "--save", self.saved).returncode, 0)
        if not standin.WINDOWS:
            self.assertEqual(self.saved.stat().st_mode & 0o777, 0o600)
        kept = self.saved.read_text()
        self.assertEqual(self.call(START, "--save", self.saved).returncode, 2)  # never replaced
        self.assertEqual(self.saved.read_text(), kept)
        self.assertIn("another workspace", self.call({**START, "host": "https://b"}, "--since", self.saved).stderr)
        self.assertIn("holds the state of main.shop", self.call(START, "--since", self.saved, place="main").stderr)
        for text in ("", "[]", '{"format": "lakehouse-masks/1"}', json.dumps({**json.loads(kept), "masks": 5})):
            self.saved.write_text(text)
            self.assertEqual(self.call(START, "--since", self.saved).returncode, 2, text)
        self.assertEqual(self.call(START, "--since", self.home / "none").returncode, 2)

    def test_one_of_save_and_since_is_needed(self):
        self.assertEqual(self.call(START).returncode, 2)
        self.assertEqual(self.call(START, "--save", "a", "--since", "b").returncode, 2)
        self.assertEqual(self.call(START, "--save", self.saved, place="a.b.c").returncode, 2)


if __name__ == "__main__":
    unittest.main()
