# SPDX-License-Identifier: Apache-2.0
"""Finds what would stop working when columns of a table are dropped or renamed. It changes nothing.

Every query that names the table is explained three times: as it is, with a stand-in that has the same
columns, and with a stand-in that has the planned ones. Only a query that fails the third time and not
before is reported.
"""
import concurrent.futures
import itertools
import json
import re
from collections import namedtuple

from lakehouse_receipts.dashboards import bare, parsed, statements, unclear, whole, why_not
from lakehouse_receipts.inspect import plain
from lakehouse_receipts.workspace import QueryError, ReadError, identifier
from urllib.parse import quote

RULES = {"would-break": "high", "already-broken": "low"}
PART = r"(?:`(?:[^`]|``)+`|(?!\d+\b)\w+)"
NAME = re.compile(rf"""'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|(?P<name>(?<![\w.:]){PART}(?:\s*\.\s*{PART})*)|.""", re.S)
# `test` is a query that succeeds as long as the thing works; `text` is the query it is made of. `within` is
# the dataset of a chart, and `reason` says why something cannot be tested.
Item = namedtuple("Item", "key kind name owner test text catalog schema sent complete within reason", defaults=(None, None))


def split(name):
    return [p[1:-1].replace("``", "`").lower() if p[0] == "`" else p.lower() for p in re.findall(PART, name)]


def names(text):
    """Every name in a query, as lists of parts."""
    return [split(m["name"]) for m in NAME.finditer(text) if m["name"]]


def swap(text, change, where=lambda before, after: True):
    """The text with each name replaced by what `change` returns for its parts, or kept if that is None.

    `where` can leave names out by the text before and after them."""
    def one(match):
        if not match["name"]:
            return match.group()
        pieces = re.findall(PART, match["name"])
        new = change(split(match["name"])) if where(text[:match.start()], text[match.end():]) else None
        return match.group() if new is None else ".".join([new[0], *pieces[new[1]:]])
    return NAME.sub(one, text)


def reads(text, thing, place):
    """Whether a query names a table, view or function, from the catalog and schema it runs in.

    `place` is a function, because finding out where a view was made takes a request."""
    found, full = names(text), [*thing]
    if not any(full[-1] in name for name in found):
        return False
    place = place()
    ways = [full] + ([full[1:]] if place[0] == full[0] else []) + ([full[2:]] if list(place) == full[:2] else [])
    return any(name[:len(way)] == way for name in found for way in ways)


def in_a_string(text, table):
    """Whether a text value names the table, as in table_changes('main.shop.sales', 1) or in SQL kept as text."""
    held = [n for m in NAME.finditer(text) if m.group()[0] in "'\"" and len(m.group()) > 1 for n in names(m.group()[1:-1])]
    return any(n[:3] == [*table] or n[:2] == [*table[1:]] for n in held) or bool(
        any(n[0] == table[2] for n in held) and re.search(r"(?i)\b(table_changes|identifier)\s*\(|\bexecute\s+immediate\b", text))


def built(text):
    """Whether a query puts the name of what it reads together when it runs, as in identifier(:schema || '.sales')."""
    return bool(re.search(r"""(?i)\bidentifier\s*\((?!\s*('[^']*'|"[^"]*")\s*\))|\bexecute\s+immediate\s+(?!['"])""", text))


def several(text):
    """Whether a text without comments holds more than one statement."""
    return any(m.group() == ";" for m in NAME.finditer(text))


def stand_in(text, table, place, columns):
    """The query on a table that has these columns. They are (name now, name after) in order."""
    here = list(place) == list(table[:2])
    # From another schema, the short name can be another table, and the stand-in must not hide that one.
    alias = table[2] if here or [table[2]] not in names(text) else table[2] + "__planned"

    def change(parts):
        if parts[:3] == list(table):
            return identifier(alias), 3
        if place[0] == table[0] and parts[:2] == list(table[1:]):
            return identifier(alias), 2
        return None
    listed = ", ".join(f"{identifier(old)} AS {identifier(new)}" for old, new in columns)
    return f"WITH {identifier(alias)} AS (SELECT {listed} FROM {identifier(*table)}) SELECT * FROM ({swap(text, change)}\n)"


class Impact:
    def __init__(self, workspace):
        self.workspace, self.notes, self.checked, self.found = workspace, [], {}, []
        self.homes, self.working, self.unsure, self.guards = {}, {}, {}, None

    def views(self):
        rows = self.workspace.select(
            "SELECT v.table_catalog AS c, v.table_schema AS s, v.table_name AS n, v.view_definition AS text, "
            "t.table_owner AS owner FROM system.information_schema.views v JOIN system.information_schema.tables t "
            "USING (table_catalog, table_schema, table_name) "
            "WHERE v.table_catalog <> 'system' AND v.table_schema <> 'information_schema'")
        hidden = [r for r in rows if not r["text"]]
        if hidden:
            self.notes.append(f"{len(hidden)} view(s) whose definition you may not read")
        return [Item(("view", r["c"], r["s"], r["n"]), "view", (r["c"], r["s"], r["n"]), r["owner"], f"SELECT * FROM {identifier(r['c'], r['s'], r['n'])}",
                     bare(r["text"]), r["c"], r["s"], [], True) for r in rows if r["text"]]

    def functions(self):
        rows = self.workspace.select(
            "SELECT specific_catalog AS c, specific_schema AS s, specific_name AS id, routine_name AS n, "
            "routine_definition AS text, data_type AS kind, routine_owner AS owner, routine_body AS body "
            "FROM system.information_schema.routines WHERE specific_catalog <> 'system'")
        taken = {}
        for r in self.workspace.select(
                "SELECT specific_catalog AS c, specific_schema AS s, specific_name AS id, parameter_name AS n, "
                "full_data_type AS kind FROM system.information_schema.parameters WHERE specific_catalog <> 'system' "
                "ORDER BY ordinal_position"):
            taken.setdefault((r["c"], r["s"], r["id"]), []).append((r["n"].lower(), r["kind"]))
        rows, found = [r for r in rows if r["body"] == "SQL"], []  # code in Python cannot read a table
        hidden = [r for r in rows if not r["text"]]
        if hidden:
            self.notes.append(f"{len(hidden)} function(s) whose definition you may not read")
        for r in rows:
            if r["text"]:
                given = {n: f"CAST(NULL AS {kind})" for n, kind in taken.get((r["c"], r["s"], r["id"]), [])}
                call = f"{identifier(r['c'], r['s'], r['n'])}({', '.join(given.values())})"
                text = swap(bare(r["text"]), lambda p, given=given, n=r["n"].lower(): (given[p[-1]], len(p)) if p[-1] in given
                            and (len(p) == 1 or p[:-1] == [n]) else None)
                table = r["kind"] == "TABLE_TYPE"
                found.append(Item(("function", r["c"], r["s"], r["id"]), "function", (r["c"], r["s"], r["n"]), r["owner"],
                                  f"SELECT {'* FROM ' if table else ''}{call}", text if table else f"SELECT ({text})",
                                  r["c"], r["s"], [], True))
        return found

    def queries(self):
        found = []
        for q in self.workspace.pages("/api/2.0/sql/queries", "results"):
            sent, complete = [], True
            for p in q.get("parameters") or []:
                kinds = [k for k in p if k.endswith("_value")]
                value = p[kinds[0]].get("value") if kinds and isinstance(p[kinds[0]], dict) else None
                complete = complete and value is not None and kinds[0] in ("text_value", "numeric_value")
                kind = "STRING" if kinds != ["numeric_value"] else whole(value) if re.fullmatch(r"-?\d+", str(value)) \
                    else "DOUBLE"
                sent.append({"name": p.get("name"), "type": kind,
                             **({"value": str(value)} if value is not None else {})})
            text = q.get("query_text") or ""
            reason = "it has a parameter of the older kind" if "{{" in text else "it has several statements" \
                if several(bare(text)) else why_not(bare(text), sent)
            found.append(Item(("query", q.get("id")), "query", (q.get("display_name") or q.get("id"),), q.get("owner_user_name"), text, bare(text),
                              q.get("catalog"), q.get("schema"), sent, complete, None, reason))
        return found

    def dashboards(self):
        listed = [d for d in self.workspace.pages("/api/2.0/lakeview/dashboards", "dashboards")
                  if d.get("lifecycle_state") != "TRASHED"]

        def one(d):
            try:
                board = parsed(self.workspace.get(f"/api/2.0/lakeview/dashboards/{d['dashboard_id']}")
                                .get("serialized_dashboard"))
                if not board:
                    raise ReadError("it has no definition that can be read")
            except ReadError as error:
                return [], [f"dashboard {d.get('display_name')} could not be read: {error}"]
            name = f"{d.get('display_name')} ({d['dashboard_id']})"  # two can have the same name
            made, dataset = [], None
            for i, t in enumerate(statements(board)):
                key = ("dashboard", name, t.what, i)
                dataset = dataset if t.within else key  # the charts of a dataset follow it; two can have the same title
                made.append(Item(key, "dashboard", (name, t.what), None, t.test, t.text, t.catalog, t.schema, t.sent,
                                 t.complete, t.within and dataset, t.reason))
            return made, []
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            answers = list(pool.map(one, listed))
        self.notes += [n for _, notes in answers for n in notes]
        return [i for items, _ in answers for i in items]

    def others(self, table):
        """What cannot be checked: code in jobs, and whatever else lineage saw reading the table."""
        kinds, jobs = {}, 0
        for job in self.workspace.pages("/api/2.2/jobs/list", "jobs", expand_tasks="true", limit=100):
            tasks = (job.get("settings") or {}).get("tasks") or []
            used = {k for t in tasks for k in t if k.endswith("_task") and k not in ("run_job_task", "condition_task")
                    and not (k == "sql_task" and "file" not in t[k])}
            jobs += bool(used)
            for kind in used:
                kinds[kind] = kinds.get(kind, 0) + 1
        if jobs:
            listed = ", ".join(f"{n} with {k[:-5].replace('_', ' ')}" for k, n in sorted(kinds.items()))
            self.notes.append(f"the code of {jobs} job(s): {listed}")
        for kind, n in ((r["kind"], r["n"]) for r in self.workspace.select(
                "SELECT table_type AS kind, count(*) AS n FROM system.information_schema.tables WHERE table_type IN "
                "('MATERIALIZED_VIEW', 'STREAMING_TABLE', 'METRIC_VIEW') AND table_catalog <> 'system' GROUP BY 1")):
            self.notes.append(f"{n} {kind.lower().replace('_', ' ')}(s)")
        seen = self.workspace.select(
            "SELECT entity_type AS kind, count(DISTINCT entity_id) AS n, max(event_time) AS last FROM "
            "system.access.table_lineage WHERE source_table_full_name = :name AND event_date >= date_sub(current_date(), 90) "
            "AND entity_type IN ('NOTEBOOK', 'JOB', 'PIPELINE') GROUP BY 1", name=".".join(table))
        for r in seen:
            self.notes.append(f"{r['n']} {r['kind'].lower()}(s) that read the table in the last 90 days, the last one on "
                              f"{str(r['last'])[:10]}")

    def ask(self, text, item):
        self.workspace.ask("EXPLAIN " + text, self.warehouse, item.sent, *self.place_of(item))

    def about(self, item):
        """Where the short names in a view or function belong, and the columns that it promises.

        Databricks keeps the text as it was typed, and the catalog and schema of that moment beside it."""
        if item.key not in self.homes:
            kind = "tables" if item.kind == "view" else "functions"
            home, columns, kept = (item.catalog.lower(), item.schema.lower()), [], {}
            try:
                answer = self.workspace.get(f"/api/2.1/unity-catalog/{kind}/{quote('.'.join(item.name), safe='')}")
                kept = answer.get("properties") or {}
                kept = json.loads(kept) if isinstance(kept, str) else kept
                kept = {k[5:] if k.startswith("view.") else k: v for k, v in kept.items()}
                home = tuple(kept[f"catalogAndNamespace.part.{i}"].lower() for i in (0, 1))
                columns = [kept[f"query.out.col.{i}"] for i in range(int(kept.get("query.out.numCols", 0)))] or [
                    c["name"] for c in answer.get("columns") or [] if item.kind == "view"] or [
                    p["name"] for p in (answer.get("return_params") or {}).get("parameters") or []]
            except (ReadError, KeyError, ValueError) as error:
                self.notes.append(f"{self.title(item)}: the schema it was made in could not be read ({error}), so its "
                                  "short names may mean other tables")
            self.homes[item.key] = home, columns, kept.get("schemaMode") == "EVOLUTION"
        return self.homes[item.key]

    def place_of(self, item):
        if item.kind in ("view", "function"):
            return self.about(item)[0]
        return (item.catalog or self.place[0]).lower(), (item.schema or self.place[1]).lower()

    def title(self, item):
        if item.kind == "dashboard":
            return f"dashboard {item.name[0]}, {item.name[1]}"
        return f"{item.kind} {'.'.join(item.name)}"

    def works(self, item):
        """Whether the thing works today. If not, that is reported once and not blamed on the change."""
        if item.key not in self.working:
            self.working[item.key] = self.tested(item)
        return self.working[item.key]

    def tested(self, item):
        if item.reason:
            self.notes.append(f"{self.title(item)}: {item.reason}")
            self.unsure[item.key] = "could not be tested"
            return False
        try:
            self.ask(item.test, item)
            return True
        except QueryError as error:
            self.unsure[item.key] = "could not be tested"
            if unclear(str(error), bool(item.within), item.complete):
                self.notes.append(f"{self.title(item)}: {error}")
            else:
                self.unsure[item.key] = "does not work today"
                self.report("already-broken", item, f"{self.title(item)} does not work today: {error}")
        except ReadError as error:
            self.unsure[item.key] = "could not be tested"
            self.notes.append(f"{self.title(item)}: {error}")
        return False

    def needs(self, item, thing):
        """Whether a query really reads a view or table, or calls a function: with a name that does not exist in
        its place, Databricks says that this table or function is missing. A column or alias does not do that."""
        place, gone = self.place_of(item), "gone__" + re.sub(r"\W", "_", thing.name[-1])
        full, called = [p.lower() for p in thing.name], thing.kind == "function"

        def change(parts):
            for size in (3, 2, 1):
                if parts[:size] == full[3 - size:] and tuple(full[:3 - size]) == tuple(place[:3 - size]):
                    return gone, size
            return None

        def defined(before, after):  # `with name as (...)` has to get the new name together with its uses
            return not called and re.search(r"(?i)(\bwith(\s+recursive)?|,)\s*$", before) and re.match(
                r"(?i)\s*(\([^()]*\)\s*)?as\s*\(", after)

        def used(before, after):
            return bool(re.match(r"\s*\(", after)) == called or defined(before, after)

        def read(before, after):
            return defined(before, after) or used(before, after) and re.search(r"(?i)\b(from|join)[\s(]*$", before)

        def listed(before, after):
            return used(before, after) and not defined(before, after) and before.rstrip().endswith(",")
        for where in (used, read):  # a column with the same name can be missed first, and hide the table
            try:
                self.ask(swap(item.text, change, where), item)
                words = ""
            except QueryError as error:
                words = str(error)
                if gone in words and any(x in words for x in (("UNRESOLVED_ROUTINE", "UNRESOLVABLE_TABLE_VALUED_FUNCTION")
                                                              if called else ("TABLE_OR_VIEW_NOT_FOUND",))):
                    return True
            except ReadError as error:
                words = str(error)
                break
            if not (gone in words and "UNRESOLVED_COLUMN" in words):
                break
        if not words and (where is used or swap(item.text, change, listed) == item.text):
            return False
        self.notes.append(f"{self.title(item)} may read {self.title(thing)}, which "
                          f"{self.unsure.get(thing.key, 'would stop working')}{': ' * bool(words)}{words}")
        self.unsure[item.key] = "could not be tested"
        return False

    def report(self, rule, item, message):
        self.found.append((rule, item, {"rule": f"lakehouse-receipts.{rule}", "severity": RULES[rule], "message": plain(message),
                              "evidence": {"path": plain(".".join(map(str, item.name)))},
                              "record": {"kind": item.kind, "owner": plain(item.owner or "unknown")}}))

    def direct(self, item):
        """Tests one thing that names the table. Returns whether the change breaks it."""
        try:
            if not self.works(item):
                return False
            place = self.place_of(item)
            tries = [(stand_in(item.text, self.table, place, c)) for c in (self.now, self.then)]
            columns = self.about(item)[1] if item.kind in ("view", "function") else []
            if columns and item.kind == "view":  # it fails when one of the columns of its query is gone
                listed = ", ".join(map(identifier, columns))
                tries = [t.replace(" SELECT * FROM (", f" SELECT {listed} FROM (", 1) for t in tries]
            elif columns:  # a table function needs as many columns as it returns
                tries = [f"{t} UNION ALL SELECT {', '.join(['NULL'] * len(columns))}" for t in tries]
            try:
                self.ask(tries[0], item)
            except QueryError as error:
                self.notes.append(f"{self.title(item)} reads the table and could not be tested with a stand-in: {error}")
                self.unsure[item.key] = "could not be tested"
                return False
            try:
                self.ask(tries[1], item)
            except QueryError as error:
                if item.kind == "view" and self.about(item)[2]:  # WITH SCHEMA EVOLUTION: it takes the new columns
                    try:
                        self.ask(stand_in(item.text, self.table, place, self.then), item)
                        self.unsure[item.key] = "would have other columns"
                        self.notes.append(f"{self.title(item)} would have other columns, and keep working")
                        return False
                    except QueryError:
                        pass
                self.report("would-break", item, f"{self.title(item)} would stop working: {error}")
                return True
        except ReadError as error:
            self.notes.append(f"{self.title(item)}: {error}")
            self.unsure[item.key] = "could not be tested"
        return False

    def guarded(self):
        """The tables that a function guards, as a row filter or a column mask."""
        found = []
        for what, column, view in (("row filter", "filter_name", "row_filters"), ("column mask", "mask_name", "column_masks")):
            try:
                found += [(what, r["f"].replace("`", "").lower(), Item(("table", r["c"], r["s"], r["n"]), "table", (
                    r["c"], r["s"], r["n"]), r["owner"], "", "", r["c"], r["s"], [], True)) for r in self.workspace.select(
                    f"SELECT DISTINCT g.table_catalog AS c, g.table_schema AS s, g.table_name AS n, g.{column} AS f, "
                    f"t.table_owner AS owner FROM system.information_schema.{view} g JOIN system.information_schema.tables t "
                    "USING (table_catalog, table_schema, table_name) WHERE g.table_catalog <> 'system'")]
            except ReadError as error:
                self.notes.append(f"{what}s: {error}")
        return found

    def behind(self, things):
        """The guarded tables whose row filter or column mask is one of these functions."""
        functions = {".".join(t.name).lower(): t for t in things if t.kind == "function"}
        if functions and self.guards is None:
            self.guards = self.guarded()
        return [(what, table, functions[name]) for what, name, table in self.guards or [] if name in functions]

    def run(self, table, drop, rename):
        self.table, new = table, {**{c.lower(): None for c in drop}, **{o.lower(): n for o, n in rename}}
        have = [r["n"] for r in self.workspace.select(
            "SELECT column_name AS n FROM system.information_schema.columns WHERE table_catalog = :c AND table_schema = :s "
            "AND table_name = :t ORDER BY ordinal_position", c=table[0], s=table[1], t=table[2])]
        if not have:
            raise ReadError(f"the table {'.'.join(table)} was not found, or you may not see it")
        missing = sorted(new.keys() - {c.lower() for c in have})
        if missing:
            raise ReadError(f"{'.'.join(table)} has no column {', '.join(missing)}; it has {', '.join(have)}")
        self.now = [(c, c) for c in have]
        self.then = [(c, new.get(c.lower(), c)) for c in have if new.get(c.lower(), c) is not None]
        after = [n.lower() for _, n in self.then]
        if not after or len(set(after)) < len(after):
            raise ReadError("the change leaves no column, or two with the same name")
        self.warehouse = self.workspace.ready()
        here = self.workspace.select("SELECT current_catalog() AS c, current_schema() AS s")[0]
        self.place = (here["c"], here["s"])
        items = []
        for what, read in (("views", self.views), ("functions", self.functions), ("saved queries", self.queries),
                           ("dashboards", self.dashboards), ("jobs and lineage", lambda: self.others(table) or [])):
            try:
                items += read()
            except ReadError as error:
                self.notes.append(f"{what}: {error}")
        items = [i for i in items if i.kind != "view" or tuple(map(str.lower, i.name)) != table]
        for item in items:
            self.checked[item.kind] = self.checked.get(item.kind, 0) + 1

        def uses(item, thing):
            if item.kind == "dashboard" and not item.text:  # its data comes from somewhere that is not in the dashboard
                return thing == table
            if item.reason:  # nothing can be tested, so its name anywhere is enough to say so
                return any(thing[-1] in name for name in names(item.text))
            return reads(item.text, thing, lambda: self.place_of(item))
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            first = [i for i, used in zip(items, pool.map(lambda i: uses(i, table), items)) if used]
            step = [i for i, b in zip(first, pool.map(self.direct, first)) if b]
            left = [i for i in items if i not in step]
            for item in left:
                if in_a_string(item.text, table):
                    self.notes.append(f"{self.title(item)} has the table's name in a text value, which was not tested")
                elif built(item.text):
                    self.notes.append(f"{self.title(item)} puts a name together when it runs, and may read the table")

            def cause(item):
                """The first of these things that something reads."""
                for thing in things:
                    if item.key != thing.key and uses(item, tuple(map(str.lower, thing.name))):
                        if not self.works(item):
                            return None
                        if self.needs(item, thing):
                            return thing
                return None

            def readers():
                for item, thing in itertools.product(left, things):
                    if item.key != thing.key and in_a_string(item.text, tuple(map(str.lower, thing.name))):
                        self.notes.append(f"{self.title(item)} has the name of {self.title(thing)} in a text value, which was "
                                          "not tested")
                return [(i, c) for i, c in zip(left, pool.map(cause, left)) if c]
            broken, tables = {i.key for i in step}, []
            while step:  # what reads something that breaks, breaks too
                things = [i for i in step if i.kind not in ("query", "dashboard")]
                step = []
                for what, thing, guard in self.behind(things):
                    if thing.key not in broken:
                        self.report("would-break", thing, f"{self.title(thing)} could not be read any more: its {what} is "
                                    f"{self.title(guard)}")
                        step.append(thing)
                        broken.add(thing.key)
                for item, thing in readers():
                    self.report("would-break", item, f"{self.title(item)} would stop working: it reads {self.title(thing)}")
                    step.append(item)
                broken |= {i.key for i in step}
                left = [i for i in left if i.key not in broken]
            done = set(broken)
            while True:  # nothing certain can be said about what reads these
                things = [i for i in items + tables if i.key in self.unsure and i.key not in done
                          and i.kind not in ("query", "dashboard")]
                if not things:
                    break
                done |= {i.key for i in things}
                for what, thing, guard in self.behind(things):
                    if thing.key not in broken and thing.key not in self.unsure:
                        self.notes.append(f"{self.title(thing)} has a {what}, {self.title(guard)}, which "
                                          f"{self.unsure[guard.key]}")
                        self.unsure[thing.key] = f"has a {what} that could not be tested"
                        tables.append(thing)
                left = [i for i in left if i.key not in self.unsure]
                for item, thing in readers():
                    self.notes.append(f"{self.title(item)} reads {self.title(thing)}, which {self.unsure[thing.key]}")
                    self.unsure[item.key] = "reads something that could not be tested"
        whole = {(rule, i.key) for rule, i, _ in self.found}  # a dataset that fails stands for its charts
        findings = [f for rule, i, f in self.found if (rule, i.within) not in whole]
        rank = {"high": 0, "medium": 1, "low": 2}
        findings.sort(key=lambda f: (rank[f["severity"]], f["message"]))
        self.notes.sort()
        change = [f"drop {c}" for c in drop] + [f"rename {o} to {n}" for o, n in rename]
        return {"table": plain(".".join(table)), "change": [plain(c) for c in change], "checked": self.checked,
                "findings": findings}
