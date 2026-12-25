# SPDX-License-Identifier: Apache-2.0
"""Runs inside the Databricks job, not on your machine. `lakehouse-receipts test` uploads this file.

It copies the project to local disk, because pytest cannot import tests from a workspace folder in
its default mode, and runs pytest in this process, because Spark does not work in a child process.
"""
import contextlib
import hashlib
import importlib
import importlib.metadata
import io
import json
import os
import platform
import re
import shlex
import site
import subprocess
import sys
import tempfile
import zipfile

SPARK = ("pyspark", "databricks-connect")
LONGEST = 1000
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
SIGN_IN = re.compile(r"(?<=://)[^/\s]+@")


class Stop(Exception):
    """The tests could not be run."""


def version(name):
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def path_files():
    return {(folder, name) for folder in sys.path if os.path.isdir(folder)
            for name in os.listdir(folder) if name.endswith(".pth")}


def pip(arguments, folder):
    before = path_files()
    done = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                           "--no-input", *arguments], cwd=folder, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True)
    print(done.stdout)
    if done.returncode:
        lines = [x for x in done.stdout.splitlines() if x.strip()]
        errors = [x for x in lines if "ERROR" in x] or lines or ["no message"]
        raise Stop(SIGN_IN.sub("***@", f"pip install {' '.join(arguments)} failed: {errors[-1].strip()[-LONGEST:]}"))
    importlib.invalidate_caches()
    for place, name in path_files() - before:  # Python reads these only when it starts; pip install -e needs them
        site.addpackage(place, name, None)


class Record:
    """A pytest plugin that keeps the outcome of every test."""

    def __init__(self, folder):
        self.folder, self.tests, self.not_loaded, self.deselected = folder, {}, [], 0
        self.collected, self.ended, self.parts_failed = [], set(), set()

    def where(self, report):
        """File, line and message of a report. The line is the failing one if it is in the test's own file."""
        path, line, _ = getattr(report, "location", None) or (report.nodeid.partition("::")[0], None, None)
        line = None if line is None else line + 1
        detail = report.longrepr
        crash = getattr(detail, "reprcrash", None)
        if isinstance(detail, tuple):
            message = str(detail[2]).partition("Skipped: ")[2] or str(detail[2])
        elif crash:
            message = crash.message
            if os.path.realpath(crash.path) == os.path.realpath(os.path.join(self.folder, path)):
                line = crash.lineno
        else:
            message = str(detail or "")
        lines = [x for x in COLOUR.sub("", message).strip().splitlines() if x.strip()]
        if not crash and not isinstance(detail, tuple):  # pytest marks the cause with an E
            lines = ([x[1:].strip() for x in lines if x.startswith("E ")] or lines)[-1:]
        return {"path": path, "line": line, "message": "\n".join(lines)[:LONGEST]}

    def pytest_collectreport(self, report):
        if report.failed:
            self.not_loaded.append({"id": report.nodeid, **self.where(report)})
        elif report.skipped:
            self.tests[report.nodeid] = {"id": report.nodeid, "outcome": "skipped", "seconds": 0, **self.where(report)}

    def pytest_deselected(self, items):
        self.deselected += len(items)

    def pytest_collection_finish(self, session):
        self.collected = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report):
        if report.when != "call" and report.passed:
            if report.nodeid in self.tests:
                self.tests[report.nodeid]["seconds"] += report.duration
            return
        expected = hasattr(report, "wasxfail")
        if report.failed:
            outcome = "failed" if report.when == "call" else "error"
        elif report.skipped:
            outcome = "xfailed" if expected else "skipped"
        else:
            outcome = "xpassed" if expected else "passed"
        key, part = report.nodeid, getattr(report, "context", None)
        if part is not None:  # a subtest, which pytest reports under the name of its test
            if report.passed:
                return
            if report.failed:
                self.parts_failed.add(key)
            key = f"{key} subtest {len(self.tests) + 1}"
        else:
            self.ended.add(key)
            if outcome == "passed" and key in self.parts_failed:
                return  # its failed subtests stand for it
            if report.when == "teardown" and self.tests.get(key, {}).get("outcome") == "failed":
                key += " teardown"  # keep the failure of the test itself
        entry = {"id": key, "outcome": outcome, "seconds": report.duration, **self.where(report)}
        if expected:
            entry["message"] = str(report.wasxfail)[:LONGEST]
        self.tests[key] = entry


def run(folder, request):
    with open(os.path.join(folder, "source.zip"), "rb") as file:
        source = file.read()
    if hashlib.sha256(source).hexdigest() != request["sha256"]:
        raise Stop("the uploaded files changed on the way to the job")
    local = os.path.realpath(tempfile.mkdtemp())
    with zipfile.ZipFile(io.BytesIO(source)) as archive:
        for item in archive.infolist():
            os.chmod(archive.extract(item, local), item.external_attr >> 16)
    spark = {name: version(name) for name in SPARK}
    for arguments in request["install"]:
        pip(shlex.split(arguments), local)
    changed = [name for name in SPARK if version(name) != spark[name]]
    if changed:
        raise Stop(f"--install changed {' and '.join(changed)}, which belongs to the serverless environment; "
                   "Spark may not work after that. Leave it out of what is installed")
    if version("pytest") is None:
        pip(["pytest"], local)
    os.chdir(local)
    sys.dont_write_bytecode = True
    sys.path[:0] = [p for p in (local, os.path.join(local, "src")) if os.path.isdir(p)]
    import pytest
    record, errors = Record(local), io.StringIO()
    with contextlib.redirect_stderr(errors):
        status = int(pytest.main(["--color=no", "--rootdir", local, *request["pytest"]],
                                 plugins=[record]))
    print(errors.getvalue())
    lines = [x for x in errors.getvalue().splitlines() if x.strip()]
    problem = next((x for x in reversed(lines) if "error" in x.lower()), lines[0] if lines else None)
    return {"status": status, "problem": problem and problem[:LONGEST], "tests": list(record.tests.values()),
            "not_loaded": record.not_loaded, "collected": len(record.collected),
            "not_run": len(set(record.collected) - record.ended), "deselected": record.deselected,
            "packages": {name: version(name) for name in ("pytest", *SPARK)}}


def main(folder):
    with open(os.path.join(folder, "request.json")) as file:
        request = json.load(file)
    result = {"id": request["id"], "sha256": request["sha256"], "python": platform.python_version(),
              "runtime": os.environ.get("DATABRICKS_RUNTIME_VERSION")}
    try:
        result.update(run(folder, request))
    except Stop as error:
        result["stopped"] = str(error)
    with open(os.path.join(folder, "result.json"), "w") as file:
        json.dump(result, file)


if __name__ == "__main__":
    main(sys.argv[1])
