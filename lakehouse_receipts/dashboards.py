# SPDX-License-Identifier: Apache-2.0
"""Reads the dashboards of a bundle: which parts change, and whether every query and chart still works.

A query is tested with EXPLAIN, which runs nothing, and then asked for one row.
"""
import concurrent.futures
import json
import re
from collections import namedtuple

from lakehouse_receipts.workspace import QueryError, ReadError, identifier

ROWS = re.compile(r"[\s(]*(select|with|from|values|table)\b", re.I)
PIECE = re.compile(r"""(--[^\n]*|/\*)|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|`[^`]*`|[^-/'"`]+|.""", re.S)
MARK = re.compile(r"/\*|\*/")
ONLY_IN_THE_APP = "associative_filter_predicate_group"  # a column that only the dashboard itself knows


def parsed(text):
    """The definition as a dictionary; empty if there is none or it is not one."""
    try:
        found = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def query(dataset):
    return ("".join(dataset.get("queryLines") or []) or dataset.get("query") or "").strip()


def bare(text):
    """A query without comments and without semicolons at the end, so that it can stand in brackets."""
    kept, at = [], 0
    while at < len(text):
        piece = PIECE.match(text, at)
        at, comment = piece.end(), piece.group(1)
        kept.append(" " if comment else piece.group())
        depth = int(comment == "/*")
        while depth:  # comments can be nested
            mark = MARK.search(text, at)
            if not mark:
                return text
            at, depth = mark.end(), depth + (1 if mark.group() == "/*" else -1)
    return "".join(kept).strip().rstrip("; \t\r\n")


def names(expression):
    """The columns that a chart's expression names, with or without backquotes."""
    quoted = re.findall(r"`((?:[^`]|``)*)`", expression)
    rest = re.sub(r"""`(?:[^`]|``)*`|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*\"""", " ", expression, flags=re.S)
    return {name.replace("``", "`") for name in quoted} | set(re.findall(r"\b\w+\b(?!\s*\()", rest))


def widgets(board):
    return [(page, item) for page in board.get("pages") or [] for item in page.get("layout") or []
            if item.get("widget")]


def title(page, widget):
    frame = (widget.get("spec") or {}).get("frame") or {}
    return f"chart {json.dumps(frame.get('title') or widget.get('name'), ensure_ascii=False)} on page " \
           f"{json.dumps(page.get('displayName') or page.get('name'), ensure_ascii=False)}"


def dataset_title(dataset):
    return f"dataset {json.dumps(dataset.get('displayName') or dataset.get('name'), ensure_ascii=False)}"


def parts(board, state):
    """Each part by its id, with its name and its content. Databricks writes the default schema into each dataset."""
    found = {}
    for dataset in board.get("datasets") or []:
        rest = {k: v for k, v in dataset.items() if k not in ("queryLines", "query", "catalog", "schema")}
        place = [dataset.get(k) or state.get(f"dataset_{k}") for k in ("catalog", "schema")]
        found["dataset", dataset.get("name")] = dataset_title(dataset), [query(dataset), place, rest]
    for page, item in widgets(board):
        found["chart", page.get("name"), item["widget"].get("name")] = title(page, item["widget"]), item
    rest = {k: v for k, v in board.items() if k not in ("datasets", "pages")}
    pages = [{k: v for k, v in page.items() if k != "layout"} for page in board.get("pages") or []]
    found["rest"] = "pages or settings", [rest, pages]
    return found


def changed(there, here):
    """What a deployment does to the parts of a dashboard."""
    old, new = (parts(parsed(state.get("serialized_dashboard")), state) for state in (there, here))
    return [{"part": (new.get(key) or old[key])[0],
             "how": "added" if key not in old else "removed" if key not in new else "changed"}
            for key in {**old, **new} if key not in old or key not in new or old[key][1] != new[key][1]]


def whole(number):
    """The type for a whole number. LIMIT and date_add take only INT."""
    return "INT" if re.fullmatch(r"-?\d{1,9}", str(number or 0)) else "BIGINT"


def values(dataset):
    """The declared parameters with their default values, and whether each has one. None if they cannot be sent."""
    sent, complete = [], True
    for declared in dataset.get("parameters") or []:
        chosen = declared.get("defaultSelection") or {}
        if "range" in chosen or declared.get("complexType") in ("MULTI", "RANGE"):
            return None, False
        default = [v.get("value") for v in (chosen.get("values") or {}).get("values") or []]
        kind = declared.get("dataType") or "STRING"
        one = {"name": declared["keyword"], "type": {"INTEGER": whole(default[0] if default else 0),
                                                     "DATETIME": "TIMESTAMP"}.get(kind, kind)}
        # The app turns a value such as now-1d/d into a date; a query does not take it.
        if default and default[0] is not None and not str(default[0]).startswith("now"):
            one["value"] = str(default[0])
        else:
            complete = False
        sent.append(one)
    return sent, complete


def why_not(text, sent):
    """The reason why a query cannot be tested, if there is one."""
    return "it has no query" if not text else "it has a parameter with a range or several values" if sent is None \
        else None if ROWS.match(text) else "it is not a SELECT"


def unclear(words, wrapped=False, complete=True):
    """Whether a refusal by Databricks can come from the way a query was tested.

    A chart can call functions that only the app has. Without a default value a parameter is sent as NULL,
    which some clauses do not take."""
    return ("PERMISSION" in words or "INVALID_PARAMETER" in words
            or wrapped and ("PARSE_SYNTAX_ERROR" in words or "UNRESOLVED_ROUTINE" in words)
            or not complete and not any(x in words for x in ("UNRESOLVED_COLUMN", "TABLE_OR_VIEW_NOT_FOUND",
                                                             "PARSE_SYNTAX_ERROR")))


def chart_query(dataset, asked, text):
    """The SQL of one chart: None if it asks for no field, False if it uses a calculation kept in the dashboard."""
    own = {str(c[k]) for c in dataset.get("columns") or [] for k in ("name", "displayName") if c.get(k)}
    fields = [f for f in asked.get("fields") or [] if ONLY_IN_THE_APP not in f["expression"]]
    if any("measure(" in f["expression"].lower() or own & names(f["expression"])
           for f in fields + [x for x in asked.get("filters") or [] if x.get("expression")]):
        return False
    # The app writes a count of rows as COUNT(`*`), which SQL takes for a column with that name.
    listed = ", ".join(f"{f['expression'].replace('(`*`)', '(*)')} AS {identifier(f['name'])}" for f in fields)
    wanted = [f["expression"] for f in asked.get("filters") or [] if f.get("expression")]
    where = " WHERE " + " AND ".join(f"({w})" for w in wanted) if wanted else ""
    return f"SELECT {listed} FROM ({text}\n){where}{'' if asked.get('disaggregated') else ' GROUP BY ALL'}" if fields else None


def charts_of(board):
    """The name and the query of every chart, by the name of its dataset."""
    charts = {}
    for page, item in widgets(board):
        for one in item["widget"].get("queries") or []:
            asked = one.get("query") or {}
            charts.setdefault(asked.get("datasetName"), []).append((title(page, item["widget"]), asked))
    return charts


Statement = namedtuple("Statement", "what within test text catalog schema sent complete reason")


def statements(board):
    """Every dataset and chart as a query of its own. `within` names the dataset of a chart."""
    charts = charts_of(board)
    for dataset in board.get("datasets") or []:
        what, whole = dataset_title(dataset), query(dataset)
        text, (sent, complete) = bare(whole), values(dataset)
        rest = dataset.get("catalog"), dataset.get("schema"), sent or [], complete
        reason = why_not(text, sent)
        yield Statement(what, None, whole, text, *rest, reason)
        for name, asked in charts.get(dataset.get("name"), []) if not reason else ():
            made = chart_query(dataset, asked, text)
            if made is not None:
                yield Statement(name, what, made or whole, made or text, *rest,
                                "it uses a calculation kept in the dashboard" if made is False else None)


class Tester:
    """Tests one dashboard. Fills `broken` and `empty` with findings and `notes` with what was not tested."""

    def __init__(self, workspace, name, state):
        self.workspace, self.name, self.state = workspace, name, state
        self.board = parsed(state.get("serialized_dashboard"))
        self.broken, self.empty, self.notes = [], [], []

    def ask(self, text, dataset, sent):
        return self.workspace.ask(text, self.warehouse, sent, dataset.get("catalog") or self.state.get("dataset_catalog"),
                                  dataset.get("schema") or self.state.get("dataset_schema"))

    def fails(self, what, error, wrapped=False, complete=True):
        """A refusal by Databricks is a finding, unless it can come from the way it was tested."""
        words = str(error)
        if unclear(words, wrapped, complete):
            self.notes.append(f"{self.name}: {what} could not be tested: {words}")
        else:
            self.broken.append(f"{what} does not work: {words}")

    def dataset(self, dataset, charts):
        what, whole = dataset_title(dataset), query(dataset)
        text = bare(whole)
        sent, complete = values(dataset)
        why = why_not(text, sent)
        if why:
            self.notes.append(f"{self.name}: {what} and its {len(charts)} chart quer{'y' if len(charts) == 1 else 'ies'} "
                              f"were not tested: {why}")
            return
        try:
            self.ask("EXPLAIN " + whole, dataset, sent)
        except QueryError as error:
            self.fails(what, error, complete=complete)
            return  # every chart on it fails for the same reason
        for name, asked in charts:
            made = chart_query(dataset, asked, text)
            if made is False:
                self.notes.append(f"{self.name}: {name} was not tested: it uses a calculation kept in the dashboard")
                continue
            if made:
                try:
                    self.ask("EXPLAIN " + made, dataset, sent)
                except QueryError as error:
                    self.fails(name, error, True, complete)
        if not complete:
            self.notes.append(f"{self.name}: {what} was not asked for a row: a parameter has no fixed default value")
            return
        try:
            if not self.ask(f"SELECT 1 FROM ({text}\n) LIMIT 1", dataset, sent):
                self.empty.append(f"{what} returns no rows")
        except QueryError as error:
            self.fails(what, error, True)

    def run(self):
        if not self.board:
            self.notes.append(f"{self.name} was not tested: its definition could not be read")
            return self
        charts = charts_of(self.board)
        datasets = {d.get("name"): d for d in self.board.get("datasets") or []}
        for missing in charts.keys() - datasets.keys():
            self.broken += [f"{name} does not work: its dataset is not in the dashboard" for name, _ in charts[missing]]

        def one(name):
            try:
                self.dataset(datasets[name], charts.get(name, []))
            except ReadError as error:
                self.notes.append(f"{self.name}: {dataset_title(datasets[name])} was not tested completely: {error}")

        try:
            self.warehouse = self.workspace.ready(self.state.get("warehouse_id"))
        except ReadError as error:
            self.notes.append(f"{self.name}: no query was tested: {error}")
            return self
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            list(pool.map(one, datasets))
        for found in (self.broken, self.empty, self.notes):
            found.sort()
        return self
