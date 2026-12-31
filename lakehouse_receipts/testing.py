# SPDX-License-Identifier: Apache-2.0
"""Runs a project's tests as one serverless job. The only part of the tool that sends more than reads.

It creates one folder in the caller's workspace home and one one-time run, and removes the folder.
"""
import base64
import hashlib
import io
import json
import os
import signal
import stat
import subprocess
import time
import uuid
import zipfile
from pathlib import Path

from lakehouse_receipts.inspect import ENDED, plain
from lakehouse_receipts.workspace import ReadError, Workspace, program

# The largest file the workspace import API takes is 10 MB, counted after base64 encoding.
MOST_BYTES = 7_500_000
SILENCE = 120  # seconds without an answer about the run
RULES = {
    "test-failed": "high",
    "test-error": "high",
    "test-not-loaded": "high",
    "pytest-failed": "high",
    "tests-not-run": "medium",
    "test-skipped": "low",
    "not-cleaned-up": "low",
}


def git(folder, *arguments):
    try:
        done = subprocess.run([program("git"), "-C", str(folder), *arguments], capture_output=True)
    except OSError:
        raise ReadError("git is not on PATH") from None
    if done.returncode:
        raise ReadError(f"{folder} is not a readable git repository: "
                        + (done.stderr.decode(errors="replace").strip().splitlines() or ["no message"])[-1])
    return done.stdout


def source(folder):
    """The files git tracks in `folder`, as they are on disk now: the archive and what to say about it."""
    folder = Path(folder)
    tracked = [line.partition(b"\t") for line in git(folder, "ls-files", "-s", "-z").split(b"\0") if line]
    modes = {os.fsdecode(name): about.split()[0] for about, _, name in tracked}
    archive, sizes, left_out = io.BytesIO(), {}, []
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name in sorted(modes, key=os.fsencode):
            try:
                mode = os.lstat(folder / name).st_mode
            except FileNotFoundError:
                continue  # deleted but not committed, so it counts as a change below
            runs = mode & 0o100
            if os.name == "nt":  # which has no such mark, and can hold a link as a small text file: git knows both
                runs = modes[name] == b"100755"
            if not stat.S_ISREG(mode) or os.name == "nt" and modes[name] == b"120000":
                # a link could lead out of the project
                left_out.append(name)
                continue
            data = (folder / name).read_bytes()
            entry = zipfile.ZipInfo(name)  # a fixed date, so that equal files give an equal hash
            entry.external_attr = (stat.S_IFREG | (0o755 if runs else 0o644)) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(entry, data)
            sizes[name] = len(data)
    if not sizes:
        raise ReadError(f"git tracks no file in {folder}")
    data = archive.getvalue()
    if len(data) > MOST_BYTES:
        largest = ", ".join(sorted(sizes, key=sizes.get, reverse=True)[:3])
        raise ReadError(f"the project is {len(data)} bytes when compressed and {MOST_BYTES} is the most that can be "
                        f"uploaded; name a smaller folder with --project. The largest files are {largest}")
    try:
        commit = git(folder, "rev-parse", "--verify", "HEAD").decode().strip()
    except ReadError:
        commit = "unknown"
    changed = bool(git(folder, "status", "--porcelain", "--untracked-files=no", "--", "."))
    untracked = git(folder, "ls-files", "-z", "--others", "--exclude-standard").count(b"\0")
    return data, {"commit": commit, "changed": changed, "files": len(sizes), "untracked": untracked,
                  "left_out": [plain(n) for n in left_out], "sha256": hashlib.sha256(data).hexdigest()}


class Bench(Workspace):
    """A workspace in which one test run is made and cleared away."""
    problems = ()

    def post(self, path, body):
        return self._cli("api", "post", path, body=body)

    def put(self, path, data):
        self.post("/api/2.0/workspace/import", {"path": path, "format": "RAW", "overwrite": False,
                                                "content": base64.b64encode(data).decode()})

    def wait(self, run_id, seconds):
        until, answered = time.monotonic() + seconds, time.monotonic()
        while True:
            try:
                run = self.get("/api/2.2/jobs/runs/get", run_id=run_id)
                answered = time.monotonic()
            except ReadError:  # the run goes on when the network does not
                if time.monotonic() - answered > SILENCE:
                    raise
                time.sleep(3)
                continue
            if (run.get("state") or {}).get("life_cycle_state") in ENDED:
                return run
            if time.monotonic() > until:
                raise ReadError(f"the run did not end in time: {run.get('run_page_url')}")
            time.sleep(3)

    def started(self, folder):
        """Whether a run that uses `folder` exists."""
        runs = self.get("/api/2.2/jobs/runs/list", run_type="SUBMIT_RUN", expand_tasks="true", limit=25)
        return folder in json.dumps(runs)

    def run_tests(self, data, request, environment, seconds):
        """Returns the run and the result file. What could not be cleared away is in `problems`."""
        me = self.get("/api/2.0/preview/scim/v2/Me")["userName"]
        folder = f"/Users/{me}/.lakehouse-receipts-{request['id']}"
        body = {"run_name": "lakehouse-receipts test", "idempotency_token": request["id"], "timeout_seconds": seconds,
                "environments": [{"environment_key": "tests", "spec": {"environment_version": environment}}],
                "tasks": [{"task_key": "tests", "environment_key": "tests", "max_retries": 0,
                           "disable_auto_optimization": True, "spark_python_task": {
                               "python_file": f"/Workspace{folder}/runner.py", "parameters": [f"/Workspace{folder}"]}}]}
        run_id, submitted, ended, self.problems = None, False, False, []
        try:
            self.post("/api/2.0/workspace/mkdirs", {"path": folder})
            self.put(f"{folder}/source.zip", data)
            self.put(f"{folder}/request.json", json.dumps(request).encode())
            self.put(f"{folder}/runner.py", Path(__file__).with_name("runner.py").read_bytes())
            submitted = True
            run_id = self.post("/api/2.2/jobs/runs/submit", body)["run_id"]
            # The run's own limit starts when it does; waiting for a machine comes before that.
            run = self.wait(run_id, seconds + 900)
            ended = True
            state = run.get("state") or {}
            if state.get("result_state") != "SUCCESS":
                raise ReadError(f"the run ended as {state.get('result_state') or state.get('life_cycle_state')} "
                                f"without a result: {state.get('state_message') or 'no message'} "
                                f"{run.get('run_page_url')}")
            try:
                found = self.get("/api/2.0/workspace/export", path=f"{folder}/result.json", format="AUTO")
            except ReadError as error:
                raise ReadError(f"the run left no result ({error}); a test may have ended the process. "
                                f"See {run.get('run_page_url')}") from None
            return run, json.loads(base64.b64decode(found["content"]))
        finally:
            for name in (signal.SIGINT, signal.SIGTERM):  # a second one must not stop the clearing away
                signal.signal(name, signal.SIG_IGN)
            self.apart = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if submitted and not ended:
                try:  # the token makes this the same run, if the first answer never arrived
                    run_id = run_id or self.post("/api/2.2/jobs/runs/submit", body)["run_id"]
                    self.post("/api/2.2/jobs/runs/cancel", {"run_id": run_id})
                except ReadError as error:
                    try:
                        going = run_id or self.started(folder)
                    except ReadError:
                        going = True
                    if going:
                        self.problems.append(f"the run may still be going: {error}")
            try:
                self.post("/api/2.0/workspace/delete", {"path": folder, "recursive": True})
            except ReadError as error:
                if "RESOURCE_DOES_NOT_EXIST" not in str(error) and "doesn't exist" not in str(error):
                    self.problems.append(f"the uploaded files are still in {folder}: {error}")


def test(workspace, project, install, pytest, environment, minutes, allow_skipped):
    """The report of one test run."""
    data, uploaded = source(project)
    request = {"id": uuid.uuid4().hex, "sha256": uploaded["sha256"], "install": install, "pytest": pytest}
    run, result = workspace.run_tests(data, request, environment, minutes * 60)
    if result.get("id") != request["id"] or result.get("sha256") != request["sha256"]:
        raise ReadError(f"the result is not from this run: {run.get('run_page_url')}")
    if result.get("stopped"):
        raise ReadError(f"no test ran: {result['stopped']} {run.get('run_page_url')}")
    return report(run, result, uploaded, environment, allow_skipped, workspace.problems)


def report(run, result, uploaded, environment, allow_skipped, problems):
    findings, url = [], run.get("run_page_url")

    def add(rule, message, test=None):
        evidence = {"url": url} if str(url).startswith("https://") else {"path": f"jobs/runs/{run['run_id']}"}
        if test:
            evidence = {"path": plain(test["path"]), **({"line": test["line"]} if test["line"] else {})}
            message = ":".join(str(x) for x in evidence.values()) + " " + message
        record = {"run_id": run["run_id"], **({"test": plain(test["id"])} if test else {})}
        findings.append({"rule": f"lakehouse-receipts.{rule}", "severity": RULES[rule], "message": plain(message),
                         "evidence": evidence, "record": record})

    def first(entry):
        return (entry["message"].splitlines() or ["no message"])[0]

    tests, status = result["tests"], result["status"]
    count = {o: sum(t["outcome"] == o for t in tests) for o in
             ("passed", "failed", "error", "skipped", "xfailed", "xpassed")}
    count["not_run"] = result["not_run"]
    where = f" See {url}"
    if status not in (0, 1, 2, 5):
        raise ReadError(f"pytest could not run the tests (status {status}): "
                        f"{result['problem'] or 'no message'}.{where}")
    if status == 5 or (not tests and not result["not_loaded"]):
        raise ReadError(f"pytest found no test to run.{where}")
    if allow_skipped and tests and count["skipped"] == len(tests) and not result["not_loaded"]:
        raise ReadError(f"every test was skipped.{where}")
    for entry in result["not_loaded"]:
        add("test-not-loaded", f"could not be loaded: {first(entry)}", entry)
    for entry in tests:
        name = entry["id"].partition("::")[2] or "the whole file"
        if entry["outcome"] in ("failed", "error"):
            words = "" if entry["outcome"] == "failed" else "failed outside the test itself: "
            add("test-" + entry["outcome"], f"{name}: {words}{first(entry)}", entry)
        elif entry["outcome"] == "skipped" and not allow_skipped:
            add("test-skipped", f"{name} was skipped: {first(entry)}", entry)
    if count["not_run"]:
        add("tests-not-run", f"{count['not_run']} of {result['collected']} tests were not run")
    if status and not any(f["severity"] in ("high", "medium") for f in findings):
        add("pytest-failed", f"pytest ended with status {status} although no test failed; a plugin may have decided so")
    for problem in problems:
        add("not-cleaned-up", problem)
    rank = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: rank[f["severity"]])
    return {"run_id": run["run_id"], "url": url, **uploaded,
            "environment": {"serverless": environment, "runtime": result["runtime"], "python": result["python"],
                            "packages": result["packages"]},
            "count": count, "deselected": result["deselected"],
            "seconds": round(sum(t["seconds"] for t in tests), 1),
            "tests": [{**t, "id": plain(t["id"]), "path": plain(t["path"]), "seconds": round(t["seconds"], 3)}
                      for t in tests], "findings": findings, "not_checked": []}
