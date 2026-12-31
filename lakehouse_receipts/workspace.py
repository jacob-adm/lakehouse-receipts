# SPDX-License-Identifier: Apache-2.0
"""Reads from a Databricks workspace through the Databricks CLI, which holds the sign-in.

Only two kinds of request leave this module: GET, and a SQL statement that starts with SELECT or
EXPLAIN.
"""
import base64
import json
import os
import subprocess
import time
from urllib.parse import quote, urlencode


class ReadError(Exception):
    """Something could not be read. It is reported and never counts as a clean result."""


class QueryError(ReadError):
    """Databricks refused a SQL statement, and says why."""


def program(name):
    """What to start for a program on PATH. Windows itself would first look in the current folder, which can be
    a project from someone else."""
    if os.name != "nt":
        return name
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        file = os.path.join(folder.strip('"'), name + ".exe")
        if os.path.isabs(file) and os.path.isfile(file):
            return file
    raise FileNotFoundError(name)


def identifier(*parts):
    """A quoted SQL name. Table names come from the workspace, so they are never trusted."""
    return ".".join("`" + part.replace("`", "``") + "`" for part in parts)


def content(answer):
    """The bytes of an exported file."""
    return base64.b64decode(answer.get("content") or "")


class Workspace:
    def __init__(self, profile=None, warehouse=None, timeout=300):
        self.profile = profile
        self.timeout = timeout
        self.ready_ones = set()
        self.apart = 0  # how Windows starts the CLI: in a process group of its own, Ctrl-C does not reach it
        self._warehouse = warehouse or os.environ.get("DATABRICKS_WAREHOUSE_ID")

    def _cli(self, *arguments, body=None, cwd=None, lines=False):
        command = [*arguments, "--output", "json"]
        if self.profile:
            command += ["--profile", self.profile]
        if body is not None:
            command += ["--json", "@-"]
        try:
            done = subprocess.run([program("databricks"), *command], input="" if body is None else json.dumps(body),
                                  capture_output=True, encoding="utf-8", errors="replace", timeout=self.timeout,
                                  cwd=cwd, creationflags=self.apart)
        except FileNotFoundError:
            raise ReadError("the Databricks CLI (databricks) is not on PATH") from None
        except OSError as error:
            raise ReadError(f"databricks could not be started: {error.strerror}") from None
        except subprocess.TimeoutExpired:
            raise ReadError(f"databricks {arguments[0]} gave no answer in {self.timeout} seconds") from None
        if done.returncode:
            lines = done.stderr.strip().splitlines()
            raise ReadError(next((x for x in lines if x.startswith("Error")), lines[-1] if lines else
                                 f"databricks {arguments[0]} failed"))
        try:
            return [json.loads(x) for x in done.stdout.splitlines()] if lines else json.loads(done.stdout)
        except ValueError:
            raise ReadError(f"databricks {arguments[0]} did not print JSON") from None

    def get(self, path, /, **query):
        return self._cli("api", "get", path + ("?" + urlencode(query) if query else ""))

    def pages(self, path, key, **query):
        """Everything of a list that comes in pages."""
        answer = self.get(path, **query)
        while True:
            yield from answer.get(key) or []
            if not answer.get("next_page_token"):
                return
            answer = self.get(path, page_token=answer["next_page_token"], **query)

    def host(self):
        return self._cli("auth", "describe").get("details", {}).get("host") or "unknown"

    def warehouse(self):
        if not self._warehouse:
            found = self.get("/api/2.0/sql/warehouses").get("warehouses") or []
            if len(found) != 1:
                names = ", ".join(f"{w.get('id')} ({w.get('name')})" for w in found) or "none"
                raise ReadError(f"name a SQL warehouse with --warehouse; found: {names}")
            self._warehouse = found[0]["id"]
        return self._warehouse

    def ready(self, warehouse=None):
        """The warehouse to use, started. The one named on the command line comes first."""
        warehouse = self._warehouse or warehouse or self.warehouse()
        if warehouse not in self.ready_ones:
            self._finished(self._send("SELECT 1", warehouse, []))
            self.ready_ones.add(warehouse)
        return warehouse

    def ask(self, statement, warehouse, parameters, catalog=None, schema=None):
        """The first rows of someone else's query, or the error. It is cancelled after 50 seconds."""
        if not statement.startswith(("SELECT ", "EXPLAIN ")):
            raise ValueError("only SELECT and EXPLAIN are allowed")
        answer = self._send(statement, warehouse, parameters, on_wait_timeout="CANCEL",
                            **({"catalog": catalog} if catalog else {}), **({"schema": schema} if schema else {}))
        if answer["status"]["state"] == "CANCELED":
            raise ReadError("a query took more than 50 seconds")
        rows = (self._finished(answer).get("result") or {}).get("data_array") or []
        # An EXPLAIN of a query that cannot run succeeds, and has the error where the plan would be.
        if statement.startswith("EXPLAIN ") and not (rows and str(rows[0][0]).startswith("== Physical Plan ==")):
            said = "\n".join(str(row[0]) for row in rows).strip()
            raise QueryError(next((x for x in said.splitlines() if x.startswith("[")), said.partition("\n")[0]
                                  or "EXPLAIN gave no plan"))
        return rows

    def _send(self, statement, warehouse, parameters, **more):
        return self._cli("api", "post", "/api/2.0/sql/statements", body={
            "warehouse_id": warehouse, "statement": statement, "wait_timeout": "50s", "parameters": parameters, **more})

    def _finished(self, answer):
        path = "/api/2.0/sql/statements/" + quote(str(answer.get("statement_id")), safe="")
        until = time.monotonic() + self.timeout
        while answer["status"]["state"] in ("PENDING", "RUNNING"):
            if time.monotonic() > until:
                raise ReadError(f"a query did not finish in {self.timeout} seconds")
            time.sleep(2)
            answer = self.get(path)
        if answer["status"]["state"] != "SUCCEEDED":
            message = (answer["status"].get("error") or {}).get("message") or answer["status"]["state"]
            raise QueryError(message.strip().splitlines()[0])
        return answer

    def select(self, statement, **values):
        """The rows of one SELECT, as dictionaries of strings and None."""
        if not statement.startswith("SELECT "):
            raise ValueError("only SELECT is allowed")
        answer = self._finished(self._send(statement, self.warehouse(), [
            {"name": k, "value": str(v), "type": "INT" if isinstance(v, int) else "STRING"} for k, v in values.items()]))
        path = "/api/2.0/sql/statements/" + quote(str(answer.get("statement_id")), safe="")
        if answer["manifest"].get("truncated"):
            raise ReadError("a query result was cut off by Databricks")
        columns = [c["name"] for c in answer["manifest"]["schema"]["columns"]]
        part = answer.get("result") or {}
        rows = list(part.get("data_array") or [])
        while part.get("next_chunk_index") is not None:
            part = self.get(f"{path}/result/chunks/{int(part['next_chunk_index'])}")
            rows += part.get("data_array") or []
        return [dict(zip(columns, row)) for row in rows]

    def _run(self, run_id):
        query = {"run_id": int(run_id), "include_history": "true"}
        answer = page = self.get("/api/2.2/jobs/runs/get", **query)
        while page.get("next_page_token"):
            page = self.get("/api/2.2/jobs/runs/get", page_token=page["next_page_token"], **query)
            for part in ("tasks", "iterations"):
                answer.setdefault(part, []).extend(page.get(part) or [])
        return answer

    def run(self, run_id):
        """One job run with every attempt of every task, and every iteration of a for-each task."""
        answer = self._run(run_id)
        for task in answer.get("tasks") or []:
            if "for_each_task" in task:
                task["iterations"] = self._run(task["run_id"]).get("iterations") or []
        return answer

    def written(self, job_ids, days):
        """What lineage says these jobs wrote to: one row for each job and target."""
        listed = ", ".join(f"'{int(job)}'" for job in job_ids)
        return self.select(
            "SELECT DISTINCT entity_metadata.job_info.job_id AS job_id, target_table_catalog, "
            "target_table_schema, target_table_name, target_path, target_type "
            "FROM system.access.table_lineage WHERE event_date >= date_sub(current_date(), :days) "
            f"AND target_type IS NOT NULL AND entity_metadata.job_info.job_id IN ({listed})", days=days)

    def changed_since(self, start, limit, newest=False):
        """Tables changed since a time in milliseconds, the earliest or the newest change first.

        Lineage can be hours behind; this is current, so it finds what a run wrote minutes ago.
        """
        rows = self.select(
            "SELECT table_catalog, table_schema, table_name FROM system.information_schema.tables "
            "WHERE last_altered >= timestamp_millis(CAST(:start AS BIGINT)) "
            "AND table_type IN ('MANAGED', 'EXTERNAL', 'MANAGED_SHALLOW_CLONE', 'EXTERNAL_SHALLOW_CLONE') "
            "AND table_catalog <> 'system' "
            f"ORDER BY last_altered {'DESC' if newest else 'ASC'} LIMIT {int(limit)}", start=str(int(start)))
        return [(r["table_catalog"], r["table_schema"], r["table_name"]) for r in rows]

    def history(self, table):
        """Every recorded version of a table, oldest first."""
        rows = self.select(
            "SELECT version, unix_millis(timestamp) AS at, operation, to_json(operationParameters) AS parameters, "
            "job.jobRunId AS job_run_id, job.runId AS task_run_id, to_json(operationMetrics) AS metrics "
            f"FROM (DESCRIBE HISTORY {identifier(*table)}) ORDER BY version")
        for row in rows:
            row["version"], row["at"] = int(row["version"]), int(row["at"])
            row["parameters"] = json.loads(row["parameters"] or "{}")
            row["metrics"] = json.loads(row["metrics"] or "{}")
        return rows

    def newest_run(self):
        """Databricks lists only the runs that the caller may view, and says nothing about the others."""
        runs = self.get("/api/2.2/jobs/runs/list", limit=1).get("runs")
        if not runs:
            raise ReadError("no job run is visible: there is none, or CAN VIEW on the jobs is missing")
        return runs[0]

    def failed_runs(self, days, limit):
        """Job runs of this workspace in which a task attempt failed, newest first."""
        newest = self.newest_run()
        # The system table covers every workspace in the region; a run's address names this one.
        workspace = newest.get("run_page_url", "").partition("?o=")[2].partition("#")[0].partition("&")[0]
        if not workspace.isdigit():
            raise ReadError("the workspace id could not be read from a run's page address")
        return self.select(
            "SELECT job_id, job_run_id, max(period_end_time) AS ended "
            "FROM system.lakeflow.job_task_run_timeline WHERE workspace_id = :workspace "
            "AND period_start_time >= current_timestamp() - make_interval(0, 0, 0, :days) "
            "AND result_state NOT IN ('SUCCEEDED', 'SKIPPED') GROUP BY job_id, job_run_id "
            f"ORDER BY ended DESC LIMIT {int(limit)}", workspace=workspace, days=days)
