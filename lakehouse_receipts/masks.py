# SPDX-License-Identifier: Apache-2.0
"""Compares the row filters and column masks of a schema or catalog with a saved state. It changes nothing.

An admin reads the same data with and without a mask, so a mask that is lost shows only here or to others.
No data is read, only what Databricks records about the tables.
"""
import json
import os

from lakehouse_receipts.inspect import plain
from lakehouse_receipts.workspace import ReadError

FORMAT = "lakehouse-masks/1"
RULES = {"mask-lost": "high", "filter-lost": "high", "copy-not-protected": "high", "guard-changed": "medium",
         "new-column-not-masked": "medium", "similar-not-protected": "medium", "protected-table-gone": "info"}
VIEWS = ("VIEW", "METRIC_VIEW")  # a view reads its tables as whoever asks, so their masks still work
OWN = ("format", "workspace", "place", "tables", "masks", "filters", "columns", "functions", "policies")


def bare(name):
    return name.replace("`", "").lower()


class Masks:
    def __init__(self, workspace, place):
        self.workspace, self.place, self.notes, self.found = workspace, place, [], []

    def rows(self, view, columns, prefix="table"):
        where, values = f"{prefix}_catalog = :c", {"c": self.place[0]}
        if len(self.place) > 1:
            where, values = where + f" AND {prefix}_schema = :s", {**values, "s": self.place[1]}
        return self.workspace.select(f"SELECT {columns} FROM system.information_schema.{view} WHERE {where} "
                                     f"AND {prefix}_schema <> 'information_schema'", **values)

    def look(self):
        """What protects the tables now. Names are schema.table, in lower case as Unity Catalog keeps them."""
        name = "concat(table_schema, '.', table_name) AS n"
        tables = {r["n"]: r["kind"] for r in self.rows("tables", f"{name}, table_type AS kind")}
        if not tables:
            raise ReadError(f"no table was found in {'.'.join(self.place)}, or you may not see it")
        masks, filters, columns = {}, {}, {}
        for r in self.rows("column_masks", f"{name}, column_name AS col, mask_name AS f, using_columns AS more"):
            masks.setdefault(r["n"], {})[r["col"].lower()] = [bare(r["f"]), r["more"] or ""]
        for r in self.rows("row_filters", f"{name}, filter_name AS f, target_columns AS more"):
            filters[r["n"]] = [bare(r["f"]), r["more"] or ""]
        for r in self.rows("columns", f"{name}, column_name AS col, full_data_type AS kind"):
            columns.setdefault(r["n"], {})[r["col"].lower()] = r["kind"]
        return {"format": FORMAT, "workspace": self.workspace.host(), "place": ".".join(self.place), "tables": tables,
                "masks": masks, "filters": filters, "columns": columns, "functions": self.functions(masks, filters),
                "policies": self.policies()}

    def functions(self, masks, filters):
        """The text of each function that is a mask or filter here. It can be in another catalog."""
        used = {m[0] for t in masks.values() for m in t.values()} | {f[0] for f in filters.values()}
        texts = {}
        for catalog, schema in sorted({tuple(f.split(".")[:2]) for f in used}):
            for r in self.workspace.select(
                    "SELECT routine_name AS n, routine_definition AS text FROM system.information_schema.routines "
                    "WHERE specific_catalog = :c AND specific_schema = :s", c=catalog, s=schema):
                texts[f"{catalog}.{schema}.{r['n']}".lower()] = r["text"]
        for name in sorted(used):
            if not texts.get(name):
                self.notes.append(f"the text of function {name}, which you may not read or which is gone")
        return {name: texts[name] for name in sorted(used) if texts.get(name)}

    def policies(self):
        """How many policies there are, or None if that cannot be read."""
        try:
            where, values = "catalog_name = :c", {"c": self.place[0]}
            if len(self.place) > 1:
                where, values = where + " AND (schema_name IS NULL OR schema_name = :s)", {**values, "s": self.place[1]}
            return int(self.workspace.select("SELECT count(*) AS n FROM system.information_schema.abac_policy_definitions "
                                               f"WHERE {where}", **values)[0]["n"])
        except ReadError as error:
            self.notes.append(f"policies: {error}")

    def report(self, rule, table, message, **record):
        name = f"{self.place[0]}.{table}"
        self.found.append({"rule": f"lakehouse-receipts.{rule}", "severity": RULES[rule], "message": plain(f"{name}{message}"),
                           "evidence": {"path": plain(name)}, "record": {k: plain(v) for k, v in record.items()}})

    def summary(self, now, before=None, **more):
        then = now["policies"] if before is None else before["policies"]
        if then is None and now["policies"] is not None:
            self.notes.append("policies: they could not be read when the state was saved")
        if then or now["policies"]:
            self.notes.append("policies, which can filter or mask (CREATE POLICY): "
                              + (f"{now['policies']} now" if before is None else f"{then} when the state was saved, "
                                 f"{now['policies']} now"))
        rank = {"high": 0, "medium": 1, "info": 2}
        self.found.sort(key=lambda f: (rank[f["severity"]], f["message"]))
        self.notes.sort()
        return {"place": plain(now["place"]), "checked": {
            "tables": sum(k not in VIEWS for k in now["tables"].values()), "masks": sum(map(len, now["masks"].values())),
            "filters": len(now["filters"])}, "findings": self.found, **more}

    def save(self, path):
        state = self.look()
        if not state["masks"] and not state["filters"]:
            self.notes.append("anything: there is no row filter or column mask here that you can see")
        try:
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
                json.dump(state, file, indent=1)
                file.write("\n")
        except OSError as error:
            raise ReadError(f"the state was not saved: {error}") from None
        return self.summary(state, saved=plain(path))

    def read(self, path):
        try:
            with open(path, encoding="utf-8") as file:
                old = json.load(file)
        except (OSError, ValueError) as error:
            raise ReadError(f"{path} could not be read: {error}") from None
        if not isinstance(old, dict) or old.get("format") != FORMAT or not all(k in old for k in OWN):
            raise ReadError(f"{path} was not written by masks --save")
        if old["place"] != ".".join(self.place):
            raise ReadError(f"{path} holds the state of {old['place']}, not of {'.'.join(self.place)}")
        return old

    def compare(self, path):
        old = self.read(path)
        now = self.look()
        if old["workspace"] != now["workspace"]:
            raise ReadError(f"{path} is from another workspace, {old['workspace']}")
        protected = sorted({*old["masks"], *old["filters"]})
        if not protected:
            self.notes.append("anything: the saved state has no row filter or column mask")
        for table in protected:
            self.table(table, old, now)
        named = {f["evidence"]["path"] for f in self.found}
        for table, kind in sorted(now["tables"].items()):
            if kind not in VIEWS and plain(f"{self.place[0]}.{table}") not in named:
                self.copy(table, old, now, [t for t in protected if t != table])
        for name in sorted({m[0] for t in old["masks"].values() for m in t.values()} | {f[0] for f in old["filters"].values()}):
            if name not in old["functions"]:
                self.notes.append(f"whether function {name} was changed: its text could not be read when the state was saved")
        for name, text in old["functions"].items():
            if name in now["functions"] and now["functions"][name] != text:
                users = sorted(t for t in now["tables"] if name in [
                    *(m[0] for m in now["masks"].get(t, {}).values()), now["filters"].get(t, [None])[0]])
                if users:
                    self.report("guard-changed", users[0], f"{f' and {len(users) - 1} more' if users[1:] else ''}: the function "
                                f"{name} was changed, so it may hide less", function=name)
        return self.summary(now, old, compared_with=plain(path))

    def table(self, table, old, now):
        """What a table that was protected has lost."""
        if table not in now["tables"]:
            self.report("protected-table-gone", table, " is gone, renamed, or no longer visible to you")
            return
        if now["tables"][table] in VIEWS:
            self.notes.append(f"{self.place[0]}.{table}, which had a row filter or column mask and is a view now")
            return
        was, held = old["masks"].get(table, {}), now["masks"].get(table, {})
        before, after = old["columns"].get(table, {}), now["columns"].get(table, {})
        new = [c for c in after if c not in before and c not in held]
        lost = [c for c in was if c not in held]
        for column in lost:
            if column in after:
                self.report("mask-lost", table, f": column {column} has no mask any more", column=column, mask=was[column][0])
        gone = [c for c in lost if c not in after]
        for column in new:
            # A replaced table keeps only the masks of columns that keep their name.
            same = [c for c in was if before.get(c) == after[column]]
            if [c for c in same if c in gone]:
                column_was = [c for c in same if c in gone][0]
                self.report("mask-lost", table, f": column {column_was} had a mask and is gone, and the new column {column} has "
                            "none", column=column, mask=was[column_was][0])
            elif same:
                self.report("new-column-not-masked", table, f": the new column {column} has no mask, and column {same[0]} has "
                            "one; look whether it holds the same data", column=column)
        for column in was.keys() & held.keys():
            if was[column] != held[column]:
                self.report("guard-changed", table, f": the mask of column {column} is {held[column][0]} now, or takes other "
                            f"columns; it was {was[column][0]}", column=column)
        was, held = old["filters"].get(table), now["filters"].get(table)
        if was and not held:
            self.report("filter-lost", table, " has no row filter any more", filter=was[0])
        elif was and was != held:
            self.report("guard-changed", table, f": the row filter is {held[0]} now, or takes other columns; it was {was[0]}")

    def copy(self, table, old, now, protected):
        """Whether columns that are new in a table came from a protected one without its protection.

        Each new column is judged by its name. A view had nothing of its own, so all columns of a table that was
        a view are new. What was open before the change is not reported."""
        have, held, filtered = now["columns"].get(table, {}), now["masks"].get(table, {}), now["filters"].get(table)
        was = old["columns"].get(table, {}) if old["tables"].get(table, "VIEW") not in VIEWS else {}
        fresh, about = have.keys() - was.keys(), "has new columns" if was else "is new"
        masked, near = [(t, c, m) for t in protected for c, m in old["masks"].get(t, {}).items() if c in fresh], []
        for source in protected:
            columns = old["columns"].get(source, {})
            shared = columns.keys() & have.keys()
            if source in old["filters"] and shared & fresh and 2 * len(shared) >= len(columns):
                near.append((source, len(shared), len(columns)))
        open_ones = {c for _, c, _ in masked if c not in held}
        for source in protected:
            columns = old["columns"].get(source, {})
            lost = sorted(c for t, c, _ in masked if t == source and c in open_ones)
            unfiltered = not filtered and source in [t for t, _, _ in near]
            if columns and columns.keys() <= have.keys() and (lost or unfiltered):
                lacks = [f"a mask on {', '.join(lost)}"] * bool(lost) + ["a row filter"] * unfiltered
                self.report("copy-not-protected", table, f" {about}, has all columns of {self.place[0]}.{source}, and lacks "
                            f"{' and '.join(lacks)}", source=source)
                return
        for column in sorted(open_ones):
            source = next(t for t, c, _ in masked if c == column)
            self.report("similar-not-protected", table, f" {about} and has no mask on {column}, which {self.place[0]}.{source} "
                        "masks", source=source)
        if near and not filtered:
            source, some, count = max(near, key=lambda n: n[1] / n[2])
            self.report("similar-not-protected", table, f" {about}, has {some} of the {count} columns of "
                        f"{self.place[0]}.{source}, and no row filter", source=source)
        def closest(sources):
            """The protected tables that this one resembles most. Another table's weaker mask is no excuse."""
            def rank(t):
                columns = old["columns"].get(t, {}).keys()
                return len(columns & have.keys()) / len(columns | have.keys())
            return [t for t in sources if rank(t) == max(map(rank, sources))]
        for column in sorted({c for _, c, _ in masked} - open_ones):
            sources = closest([t for t, c, _ in masked if c == column])
            if held[column] not in [old["masks"][t][column] for t in sources]:
                self.report("guard-changed", table, f" {about}, and its mask of {column} is {held[column][0]} or takes other "
                            f"columns; {self.place[0]}.{sources[0]} has {old['masks'][sources[0]][column][0]}", source=sources[0])
        if near and filtered and (not was or filtered != old["filters"].get(table)):
            sources = closest([t for t, _, _ in near])
            if filtered not in [old["filters"][t] for t in sources]:
                self.report("guard-changed", table, f" {about}, and its row filter is {filtered[0]} or takes other columns; "
                            f"{self.place[0]}.{sources[0]} has {old['filters'][sources[0]][0]}", source=sources[0])
