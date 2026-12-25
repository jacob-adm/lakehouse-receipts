# SPDX-License-Identifier: Apache-2.0
"""The lakehouse-receipts command."""
import argparse
import datetime
import json
import os
import signal
import sys

from lakehouse_receipts import __version__
from lakehouse_receipts.inspect import Inspector, plain
from lakehouse_receipts.runner import SIGN_IN
from lakehouse_receipts.testing import Bench, test
from lakehouse_receipts.workspace import ReadError, Workspace


def positive(text):
    if not (text.isascii() and text.isdigit()) or int(text) == 0:
        raise argparse.ArgumentTypeError("must be a whole number above 0")
    return int(text)


def table_name(text):
    parts = tuple(text.lower().split("."))  # Unity Catalog keeps names in lower case
    if len(parts) != 3 or not all(parts):
        raise argparse.ArgumentTypeError("must be catalog.schema.table")
    return parts


def parser():
    top = argparse.ArgumentParser(prog="lakehouse-receipts", description="Checks Databricks job runs before and "
                                  "after repair, runs tests on Databricks, and leaves a receipt for each check.")
    top.add_argument("--version", action="version", version=f"lakehouse-receipts {__version__}")
    commands = top.add_subparsers(dest="command", required=True)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--profile", help="Databricks CLI profile")
    signed_in = argparse.ArgumentParser(add_help=False, parents=[shared])
    shared.add_argument("--warehouse", metavar="ID", help="SQL warehouse for the queries "
                        "(default: DATABRICKS_WAREHOUSE_ID, or the only one there is)")
    results = argparse.ArgumentParser(add_help=False)
    form = results.add_mutually_exclusive_group()
    form.add_argument("--json", action="store_true", help="print the receipt")
    form.add_argument("--audit-json", action="store_true", help="print an audit-result/1 object")
    results.add_argument("--receipt", metavar="FILE", help="also write the receipt to a new file")
    repair = commands.add_parser("repair", parents=[shared, results], help="is this failed run safe to repair?")
    repair.add_argument("run_id", type=positive, metavar="RUN_ID", help="the job run, not a task run")
    repair.add_argument("--table", action="append", default=[], type=table_name, metavar="CATALOG.SCHEMA.TABLE",
                        help="a table the run writes to, if lineage does not list it yet; repeatable")
    sweep = commands.add_parser("sweep", parents=[shared, results], help="check every recent run with a failed task")
    sweep.add_argument("--days", type=positive, default=7, help="how far back (default 7)")
    sweep.add_argument("--limit", type=positive, default=200, help="most runs to check, newest first (default 200)")
    tests = commands.add_parser("test", parents=[signed_in, results], help="run a project's pytest tests as a "
                                "serverless job", description="Uploads the files git tracks, runs pytest in one serverless job, "
                                "and deletes the files again.")
    tests.add_argument("paths", nargs="*", metavar="PATH", help="test files, folders or ids (default: all)")
    tests.add_argument("--project", default=".", metavar="DIR", help="folder to upload (default: this one)")
    tests.add_argument("--install", action="append", default=[], metavar="ARGUMENTS", help="arguments for pip install, "
                       "run in the project before the tests; repeatable (such as --install . or "
                       "--install='-r requirements.txt')")
    tests.add_argument("-k", dest="keyword", metavar="EXPRESSION", help="only tests whose name matches, as in pytest")
    tests.add_argument("-m", dest="marker", metavar="EXPRESSION", help="only tests with this marker, as in pytest")
    tests.add_argument("--environment", default="4", metavar="VERSION", help="serverless environment version; use the "
                       "one your job uses (default 4)")
    tests.add_argument("--minutes", type=positive, default=30, help="time limit of the run (default 30)")
    tests.add_argument("--allow-skipped", action="store_true", help="do not report skipped tests")
    commands.add_parser("access", parents=[shared], help="test each permission the checks need")
    return top


def receipt(arguments, host, reports, notes, errors):
    findings = [f for r in reports for f in r["findings"]]
    asked = {"command": arguments.command}
    for name in ("run_id", "days", "limit", "paths", "install", "keyword", "marker", "environment", "minutes",
                 "allow_skipped"):
        if hasattr(arguments, name):
            asked[name] = getattr(arguments, name)
    if asked.get("install"):
        asked["install"] = [SIGN_IN.sub("***@", text) for text in asked["install"]]
    if getattr(arguments, "table", None):
        asked["tables"] = [".".join(t) for t in arguments.table]
    return {"format": "lakehouse-receipt/1", "tool": {"name": "lakehouse-receipts", "version": __version__},
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "workspace": plain(host), "asked": asked,
            "exit": 2 if errors else int(bool(notes) or any(f["severity"] != "info" for f in findings)),
            "runs": reports, "not_checked": [plain(n) for n in notes], "errors": [plain(e) for e in errors]}


def audit(paper):
    return {"format": "audit-result/1", "tool": paper["tool"],
            "target": {"kind": "host", "name": paper["workspace"]}, "exit": paper["exit"],
            "findings": [f for r in paper["runs"] for f in r["findings"]]
            + [{"rule": "lakehouse-receipts.not-checked", "severity": "low", "message": f"not checked: {note}",
                "evidence": {"path": "jobs/runs"}, "record": {}} for note in paper["not_checked"]],
            "errors": [{"message": m} for m in paper["errors"]]}


def tests_text(paper):
    lines = []
    for run in paper["runs"]:
        place, count = run["environment"], run["count"]
        lines.append(f"tests of commit {run['commit'][:12]}{' with uncommitted changes' if run['changed'] else ''}, "
                     f"serverless environment {place['serverless']}, Python {place['python']}")
        words = [f"{count[k]} {w}" for k, w in (("passed", "passed"), ("failed", "failed"), ("error", "with an error"),
                                                ("skipped", "skipped"), ("xfailed", "failed as expected"),
                                                ("xpassed", "passed unexpectedly"), ("not_run", "not run"))
                 if count[k] or k == "passed"]
        lines.append(f"  {', '.join(words)}; {run['seconds']} seconds")
        if run["deselected"]:
            lines.append(f"  {run['deselected']} left out by -k or -m")
        for number, reason in ((run["untracked"], "not tracked by git"), (len(run["left_out"]), "a link or submodule")):
            if number:
                lines.append(f"  {number} file(s) not uploaded: {reason}")
        lines += [f"  {f['severity']:<6} {f['message']}" for f in run["findings"]]
        lines.append(f"  {plain(run['url'])}")
    return "\n".join(lines)


def text(paper):
    lines, sweep = [], paper["asked"]["command"] == "sweep"
    for run in paper["runs"]:
        if sweep and not any(f["severity"] in ("high", "medium") for f in run["findings"]):
            continue
        lines.append(f"{run['job'] or 'job'}, run {run['run_id']}, owner {run['owner']}")
        lines += [f"  repair {task}: {verdict.upper()}" for task, verdict in run["repair"].items()]
        if not run["repair"]:
            lines.append("  no failed task is left to repair")
        undo = []
        for finding in run["findings"]:
            if not sweep or finding["severity"] != "info":
                lines.append(f"  {finding['severity']:<6} {finding['message']}")
            command = finding["record"].get("undo")
            if command and command not in undo:
                undo.append(command)
        # A cleaned command would name another table, so one with control characters is not printed.
        lines += [f"  undoes the failed task's rows: {command}" if command == plain(command) else
                  "  a command that undoes rows is not shown: the table name has control characters"
                  for command in undo]
        lines += [f"  {plain(run['url'])}", ""]
    if sweep:
        twice = sum(f["rule"].endswith(".appended-twice") for r in paper["runs"] for f in r["findings"])
        verdicts = [v for r in paper["runs"] for v in r["repair"].values()]
        lines.append(f"{len(paper['runs'])} run(s) with a failed task in the last {paper['asked']['days']} day(s)")
        lines.append(f"  appended more than once: {twice} table(s)")
        lines.append("  tasks still failed: " + ", ".join(f"{verdicts.count(v)} {v}" for v in
                                                          ("unsafe", "review", "unknown", "repeatable")))
    lines += [f"not checked: {note}" for note in paper["not_checked"]]
    return "\n".join(lines).rstrip()


def access(workspace):
    checks = [
        ("sign-in", workspace.host),
        ("SQL warehouse", workspace.warehouse),
        ("job runs", workspace.newest_run),
        ("system.access.table_lineage",
         lambda: workspace.select("SELECT 1 FROM system.access.table_lineage LIMIT 1")),
        ("system.lakeflow.job_task_run_timeline, for sweep",
         lambda: workspace.select("SELECT 1 FROM system.lakeflow.job_task_run_timeline LIMIT 1"))]
    status = 0
    for name, check in checks:
        try:
            check()
            print(f"ok      {name}")
        except ReadError as error:
            status = 2
            print(f"FAILED  {name}: {plain(error)}")
    print("Not tested: reading the history of each table. repair and sweep name the tables they cannot read.")
    return status


def main(argv=None):
    arguments = parser().parse_args(argv)
    testing = arguments.command == "test"
    workspace = (Bench(arguments.profile) if testing else Workspace(arguments.profile, arguments.warehouse))
    if arguments.command == "access":
        return access(workspace)
    host, reports, notes, errors = "unknown", [], [], []
    try:
        host = workspace.host()
        inspector = Inspector(workspace)
        if testing:
            signal.signal(signal.SIGTERM, signal.default_int_handler)  # a CI system stops a job this way
            choice = [x for flag, value in (("-k", arguments.keyword), ("-m", arguments.marker)) if value
                      for x in (flag, value)]
            reports = [test(workspace, arguments.project, arguments.install, choice + arguments.paths,
                            arguments.environment, arguments.minutes, arguments.allow_skipped)]
        elif arguments.command == "repair":
            reports = [inspector.run(arguments.run_id, arguments.table)]
        else:
            reports, notes = inspector.sweep(arguments.days, arguments.limit)
    except ReadError as error:
        errors.append(str(error))
    except (LookupError, TypeError, ValueError, AttributeError) as error:
        errors.append(f"an answer from Databricks was not understood: {error!r}")
    except KeyboardInterrupt:
        if not testing:
            raise
        errors.append("interrupted")
    if testing and errors:
        errors += workspace.problems
    paper = receipt(arguments, host, reports, notes, errors)
    if arguments.receipt:
        try:
            with open(os.open(arguments.receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                json.dump(paper, file, indent=2)
                file.write("\n")
        except OSError as error:
            paper["errors"].append(f"the receipt was not written: {plain(error)}")
            paper["exit"] = 2
    if arguments.json or arguments.audit_json:
        print(json.dumps(audit(paper) if arguments.audit_json else paper, indent=2))
    elif not errors:
        print(tests_text(paper) if testing else text(paper))
    for error in paper["errors"]:
        print(f"lakehouse-receipts: {error}", file=sys.stderr)
    return paper["exit"]


def run():
    try:
        status = main()
        sys.stdout.flush()
    except KeyboardInterrupt:
        status = 130
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        status = 2
    sys.exit(status)
