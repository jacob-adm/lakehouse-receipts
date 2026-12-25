# SPDX-License-Identifier: Apache-2.0
"""Checks one job run, or many, and builds the findings."""
from concurrent.futures import ThreadPoolExecutor

from lakehouse_receipts.workspace import ReadError, identifier
from lakehouse_receipts.writes import APPEND, NOTHING, REPLACE, REVIEW, kind, number, restore_version, standing

# Rule -> (severity, what it means for repairing the task). Both are fixed.
RULES = {
    "appended-twice": ("high", None),
    "repair-appends-again": ("high", "unsafe"),
    "repeat-needs-review": ("medium", "review"),
    "repair-replaces-later-write": ("medium", "review"),
    "table-not-read": ("medium", "unknown"),
    "write-not-attributed": ("medium", "unknown"),
    "target-not-checked": ("low", "unknown"),
    "not-checked": ("low", "unknown"),
    "dependent-appends-again": ("low", None),
    "no-write-found": ("low", "unknown"),
    "write-undone": ("info", "repeatable"),
    "repeatable": ("info", "repeatable"),
}
# The first one that applies is the result, so a gap in the check always outranks "repeatable".
ORDER = ("unsafe", "review", "unknown", "repeatable")
DID_NOT_RUN = {"UPSTREAM_FAILED", "UPSTREAM_CANCELED", "EXCLUDED", "SKIPPED", "DISABLED"}
ENDED = {"TERMINATED", "INTERNAL_ERROR", "SKIPPED"}
MOST_TABLES = 200


def plain(text):
    """Text from the workspace, without characters that could change the terminal."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


def state(task):
    return task.get("state") or {}


def did_run(task):
    return (state(task).get("result_state") not in DID_NOT_RUN
            and state(task).get("life_cycle_state") != "SKIPPED")


def tables_of(rows):
    """Lineage rows split into tables, which have a history, and other targets, which do not."""
    tables, other = set(), set()
    for row in rows:
        name = (row["target_table_catalog"], row["target_table_schema"], row["target_table_name"])
        if row["target_type"] == "TABLE" and all(name):
            tables.add(name)
        else:
            other.add(f"{row['target_type']} {'.'.join(filter(None, name)) or row['target_path'] or ''}".strip())
    return tables, other


class Inspector:
    def __init__(self, workspace, days=30, workers=8):
        self.workspace, self.days, self.workers = workspace, days, workers
        self.histories = {}

    def read_histories(self, tables):
        def read(table):
            try:
                return table, self.workspace.history(table)
            except ReadError as error:
                return table, error
        with ThreadPoolExecutor(self.workers) as pool:
            self.histories.update(pool.map(read, sorted(set(tables) - set(self.histories))))

    def read(self, tables, start, newest=False):
        """Reads these tables and those changed since `start`. Returns the latter, and notes."""
        try:
            changed, notes = self.workspace.changed_since(start, MOST_TABLES + 1, newest), []
        except ReadError as error:
            changed, notes = [], [f"tables changed since the run started: {error}"]
        if len(changed) > MOST_TABLES:
            notes.append(f"more than {MOST_TABLES} tables changed since the run started; only the {MOST_TABLES} "
                         f"that changed {'last' if newest else 'first'} were checked")
        changed = set(changed[:MOST_TABLES])
        self.read_histories(set(tables) | changed)
        # Nothing ties these to a run but the time, so one that cannot be read is only noted.
        for table in sorted(changed - set(tables)):
            if isinstance(self.histories[table], ReadError):
                notes.append(f"{'.'.join(table)} changed since the run started: {self.histories[table]}")
        return {t for t in changed if not isinstance(self.histories[t], ReadError)}, notes

    def run(self, run_id, named=()):
        """The report for one run. `named` are tables the user says the run writes to."""
        run = self.workspace.run(run_id)
        if state(run).get("life_cycle_state") not in ENDED:
            raise ReadError(f"run {run_id} has not ended; check it when it has")
        if run.get("job_run_id", run["run_id"]) != run["run_id"]:
            raise ReadError(f"run {run_id} is one task of job run {run['job_run_id']}; check that run")
        if not run.get("tasks"):
            raise ReadError(f"Databricks lists no task for run {run_id}")
        linked, other, notes = set(named), set(), []
        try:
            found, other = tables_of(self.workspace.written([run["job_id"]], self.days))
            linked |= found
        except ReadError as error:
            if not named:
                raise
            notes.append(f"tables found by lineage: {error}")
        changed, more = self.read(linked, run["start_time"])
        return self.report(run, linked, changed, other, notes + more)

    def sweep(self, days, limit):
        """Reports for the runs of the last days in which a task attempt failed."""
        rows, notes = self.workspace.failed_runs(days, limit + 1), []
        if len(rows) > limit:
            notes.append(f"more than {limit} runs had a failed task; only the newest {limit} were checked")
        rows = rows[:limit]
        if not rows:
            return [], notes
        lineage = self.workspace.written({r["job_id"] for r in rows}, max(days, self.days))

        def fetch(row):
            try:
                run = self.workspace.run(row["job_run_id"])
                parent = run.get("job_run_id")
                return self.workspace.run(parent) if parent and parent != run["run_id"] else run
            except ReadError as error:
                return ReadError(f"run {row['job_run_id']}: {error}")
        with ThreadPoolExecutor(self.workers) as pool:
            runs = list(pool.map(fetch, rows))
        targets = {job: tables_of([r for r in lineage if r["job_id"] == job]) for job in {r["job_id"] for r in rows}}
        starts, changed, gap = [run["start_time"] for run in runs if not isinstance(run, ReadError)], set(), []
        if starts:
            changed, more = self.read(set().union(*(tables for tables, _ in targets.values())), min(starts), True)
            notes += more
            gap = ["the search for the tables it wrote was not complete; see the end of the report"] if more else []
        reports, seen = [], set()
        for row, run in zip(rows, runs):
            if isinstance(run, ReadError):
                notes.append(str(run))
            elif run["run_id"] in seen:
                continue
            elif state(run).get("life_cycle_state") not in ENDED:
                notes.append(f"run {row['job_run_id']} has not ended")
            else:
                seen.add(run["run_id"])
                tables, other = targets[row["job_id"]]
                reports.append(self.report(run, tables, changed, other, gap))
        return reports, notes

    def report(self, run, linked, changed, other, notes):
        """`linked` tables are known to be written by the job; `changed` ones only changed since the run."""
        run_id, findings, verdicts, attempts = str(run["run_id"]), [], {}, {}
        tables, notes = linked | changed, list(notes)
        start, end = run["start_time"], run.get("end_time") or float("inf")
        for task in run.get("tasks") or []:
            attempts.setdefault(task["task_key"], []).append(task)
        for tasks in attempts.values():
            tasks.sort(key=lambda t: t.get("attempt_number") or 0)
        task_of = {str(t["run_id"]): key for key, tasks in attempts.items() for t in tasks}
        # Iterations write under the run id of their for-each task. A repair repeats only those that
        # failed, so what a successful iteration of a failed loop wrote does not count.
        own_ids, succeeded, left_failed = {run_id}, set(), {}
        for key, tasks in attempts.items():
            for task in tasks:
                if "iterations" not in task:
                    continue
                own_ids.add(str(task["run_id"]))
                for iteration in task["iterations"]:
                    task_of[str(iteration["run_id"])] = key
                    if state(iteration).get("result_state") == "SUCCESS":
                        succeeded.add(str(iteration["run_id"]))
                stats = (task["for_each_task"].get("stats") or {}).get("task_run_stats") or {}
                left_failed[key] = number(stats.get("failed_iterations"))
        # A repair runs every task whose last attempt is not a success. One that never ran wrote nothing.
        failed = {key for key, tasks in attempts.items()
                  if state(tasks[-1]).get("result_state") != "SUCCESS" and any(map(did_run, tasks))}
        ended = {key: "failed" if did_run(attempts[key][-1]) else "was left without a new attempt" for key in failed}
        after_failed, before = set(), None
        while before != after_failed:
            before = set(after_failed)
            after_failed |= {key for key, tasks in attempts.items() if key not in failed and any(
                d.get("task_key") in failed | before for d in tasks[-1].get("depends_on") or [])}
        owner = plain(run.get("run_as_user_name") or run.get("creator_user_name") or "unknown")
        readable = 0

        def add(rule, message, task=None, table=None, **record):
            """One finding. A finding about no single task counts for every failed task."""
            severity, verdict = RULES[rule]
            if verdict:
                for key in failed if task is None else {task} & failed:
                    verdicts.setdefault(key, set()).add(verdict)
            evidence = {"path": f"jobs/{run.get('job_id')}/runs/{run_id}"}
            if str(run.get("run_page_url", "")).startswith("https://"):
                evidence = {"url": run["run_page_url"]}
            findings.append({
                "rule": f"lakehouse-receipts.{rule}", "severity": severity, "message": plain(message),
                "evidence": evidence,
                "record": {"job_id": run.get("job_id"), "job": plain(run.get("run_name") or ""),
                           "run_id": run["run_id"], "owner": owner, "task": task and plain(task),
                           "table": table and ".".join(map(plain, table)), **record}})

        for table in sorted(tables):
            history, name = self.histories[table], ".".join(table)
            if isinstance(history, ReadError):
                add("table-not-read", f"{name} could not be read: {history}", table=table)
                continue
            readable += 1
            if history and history[0]["version"] > 0 and history[0]["at"] > start:
                notes.append(f"{name}: its history starts at version {history[0]['version']}, after the run started")
            present, by_task = standing(history), {}
            for entry in history:
                task = task_of.get(str(entry["task_run_id"]))
                if (str(entry["job_run_id"]) in own_ids and kind(entry) != NOTHING
                        and not (task in failed and str(entry["task_run_id"]) in succeeded)):
                    by_task.setdefault(task, []).append(entry)
            for entry in history:
                if (table in linked and entry["job_run_id"] is None and start <= entry["at"] <= end
                        and kind(entry) != NOTHING):
                    add("write-not-attributed", f"version {entry['version']} of {name} was written during this run "
                        "and names no job, so it may be this run's", table=table, versions=[entry["version"]])
            for entry in by_task.pop(None, []):
                add("write-not-attributed", f"this run wrote version {entry['version']} of {name}, and the task that "
                    "wrote it is not in the run's task list", table=table, versions=[entry["version"]])
            for task, entries in sorted(by_task.items()):
                appended = [e for e in entries if kind(e) == APPEND]
                here = [e for e in appended if e["version"] in present]
                versions = [e["version"] for e in here]
                counts = [number(e["metrics"].get("numOutputRows")) for e in here]
                rows = None if None in counts else sum(counts)
                amount = "an unrecorded number of rows" if rows is None else f"{rows} rows"
                # Going back would also remove the attempt that succeeded, so only for a failed task.
                back = restore_version(history, set(versions)) if here and task in failed else None
                undo = None if back is None else f"RESTORE TABLE {identifier(*table)} TO VERSION AS OF {back}"
                record = {"versions": versions, "rows": rows, "undo": undo}
                writers = {e["task_run_id"] for e in here if str(e["task_run_id"]) not in succeeded}
                if task in left_failed:
                    # Each iteration that ended failed accounts for one of these. The rest were tried again.
                    if left_failed[task] is not None and len(writers) > left_failed[task]:
                        add("appended-twice", f"iterations of {task} appended to {name} in {len(writers)} failed "
                            f"attempts and {left_failed[task]} iteration(s) ended failed, so at least one was tried "
                            f"again; the loop appended {amount} in total; the same rows may be there more than "
                            "once", task, table, **record)
                elif len(writers) > 1:
                    add("appended-twice", f"{task} appended to {name} in {len(writers)} attempts of the same run, "
                        f"{amount} in total; the same rows may be there more than once", task, table, **record)
                if task not in failed:
                    if here and task in after_failed:
                        add("dependent-appends-again", f"{task} succeeded and appended {amount} to {name}; a repair "
                            "that also runs the tasks after the failed one appends them again", task, table, **record)
                    continue
                if here:
                    again = "the failed iterations" if task in left_failed else "the whole task"
                    add("repair-appends-again", f"{task} {ended[task]} after appending {amount} to {name}; a repair "
                        f"runs {again} again and can append them again", task, table, **record)
                elif appended:
                    add("write-undone", f"{task} appended to {name} and those rows were removed since", task, table,
                        versions=[e["version"] for e in appended])
                review = [e for e in entries if kind(e) == REVIEW]
                if review:
                    operations = ", ".join(sorted({e["operation"] for e in review}))
                    add("repeat-needs-review", f"{task} {ended[task]} after {operations} on {name}; whether it can "
                        "run twice depends on the statement", task, table, versions=[e["version"] for e in review],
                        operations=operations)
                replaced = [e["version"] for e in entries if kind(e) == REPLACE]
                own = {e["version"] for e in entries}
                later = [e["version"] for e in history if replaced and e["version"] > max(replaced)
                         and e["version"] not in own and kind(e) != NOTHING and e["operation"] != "RESTORE"]
                if later:
                    add("repair-replaces-later-write", f"{task} replaces the data in {name}, and something else wrote "
                        f"to it since (version {later[0]}); a repair can remove that", task, table, versions=later)
                elif not appended and not review:
                    add("repeatable", f"{task} replaces the data in {name}, so running it again does not add to it "
                        "unless it also reads that table",
                        task, table, versions=[e["version"] for e in entries])
        for note in notes:
            add("not-checked", f"not checked: {note}")
        for target in sorted(other):
            add("target-not-checked", f"this job also writes to {target}, which has no table history to check")
            notes.append(f"{target}: no table history to check")
        with_finding = {f["record"]["task"] for f in findings}
        for task in sorted(failed):
            if plain(task) not in with_finding:
                add("no-write-found", f"{task} failed, and none of the {readable} table(s) checked holds a write by "
                    "it; it may have written elsewhere", task)
        rank = {"high": 0, "medium": 1, "low": 2, "info": 3}
        findings.sort(key=lambda f: rank[f["severity"]])
        source = (run.get("git_source") or {}).get("git_snapshot") or {}
        return {"job_id": run.get("job_id"), "job": plain(run.get("run_name") or ""), "run_id": run["run_id"],
                "owner": owner, "url": run.get("run_page_url"), "commit": source.get("used_commit") or "unknown",
                "repair": {plain(t): next((v for v in ORDER if v in verdicts.get(t, ())), "unknown")
                           for t in sorted(failed)},
                "tables_checked": [".".join(map(plain, t)) for t in sorted(tables)
                                   if not isinstance(self.histories[t], ReadError)],
                "findings": findings, "not_checked": [plain(n) for n in notes]}
