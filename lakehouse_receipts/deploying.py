# SPDX-License-Identifier: Apache-2.0
"""Shows what a bundle deployment would do, and deploys only what was approved.

`plan` only reads. `deploy` reads everything again, compares it with the approved file, and then lets
the Databricks CLI apply the plan in that file.
"""
import concurrent.futures
import glob
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import zipfile
from pathlib import Path

from lakehouse_receipts.dashboards import Tester, changed
from lakehouse_receipts.inspect import plain
from lakehouse_receipts.testing import git
from lakehouse_receipts.workspace import ReadError, Workspace, content, program

FORMAT = "lakehouse-approval/1"
NOTEBOOKS = {".py": "# Databricks notebook source", ".sql": "-- Databricks notebook source",
             ".scala": "// Databricks notebook source", ".r": "# Databricks notebook source"}
VALUES = ("old", "new", "remote")
RULES = {
    "resource-deleted": "high",
    "resource-recreated": "high",
    "changed-since-plan": "high",
    "not-as-approved": "high",
    "dashboard-broken": "high",
    "dashboard-empty": "medium",
    "resource-renamed": "medium",
    "workspace-change-overwritten": "medium",
    "file-edited-in-workspace": "medium",
    "file-not-committed": "low",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fold(thing):
    return digest(json.dumps(thing, sort_keys=True).encode())


def is_notebook(path, data):
    mark = NOTEBOOKS.get(path.suffix.lower())
    return path.suffix == ".ipynb" or bool(mark and data.startswith(mark.encode()))


def essence(name, data):
    """A hash that is the same for a local file and for what the workspace gives back for it."""
    if name.endswith(".ipynb"):  # the workspace rewrites the metadata of a notebook
        try:
            book = json.loads(data)
            cells = [[c["cell_type"], "".join(c["source"])] for c in book["cells"]]
            about = (book.get("metadata") or {}).get("application/vnd.databricks.v1+notebook") or {}
            place = about.get("environmentMetadata") or {}
            return fold([[c for c in cells if c[1]], about.get("language") or "python",
                         place.get("dependencies") or [], place.get("environment_version") or "",
                         place.get("base_environment") or ""])
        except (ValueError, KeyError, TypeError, AttributeError):
            return digest(data)
    if name.endswith((".whl", ".zip", ".jar")):  # a rebuilt archive has new dates and the same content
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return fold(sorted([i.filename, digest(archive.read(i))] for i in archive.infolist()))
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
            return digest(data)
    if is_notebook(Path(name), data):
        return digest(data.replace(b"\r\n", b"\n").rstrip(b"\n"))
    return digest(data)


def libraries(thing):
    """Every wheel or jar on this machine that the settings of a resource name."""
    if isinstance(thing, str):
        remote = thing.startswith("/") and not os.path.exists(thing) or "@" in thing or re.match(r"\w\w+:", thing)
        return {thing} if thing.endswith((".whl", ".jar")) and not remote else set()
    parts = thing.values() if isinstance(thing, dict) else thing if isinstance(thing, list) else ()
    return set().union(*map(libraries, parts))


def bundle_root(project):
    """The folder with the bundle's settings, found as the Databricks CLI finds it."""
    here = Path(project).resolve()
    if os.environ.get("DATABRICKS_BUNDLE_ROOT"):
        return (here / os.environ["DATABRICKS_BUNDLE_ROOT"]).resolve()
    names = [f"{name}.{end}" for name in ("databricks", "bundle") for end in ("yml", "yaml")]
    return next((r for n in names for r in (here, *here.parents) if (r / n).exists()), here)


class Bundle(Workspace):
    def __init__(self, profile, project, target=None, variables=(), warehouse=None):
        super().__init__(profile, warehouse)
        self.project, self.target, self.notes, self.where = Path(project), target, [], "unknown"
        self.options = [x for v in variables for x in ("--var", v)]
        self.base, self.plain, self.converted = bundle_root(project), set(), {}

    def _cli(self, *arguments, **options):
        if arguments[0] != "bundle":  # sign in as the bundle does for this target
            options["cwd"] = self.project
            arguments += ("--target", self.target) if self.target else ()
        return super()._cli(*arguments, **options)

    def bundle(self, *arguments, **options):
        target = ["--target", self.target] if self.target else []
        return self._cli("bundle", *arguments, *target, *self.options, cwd=self.project, **options)

    def open(self):
        self.summary = self.bundle("summary")
        place = self.summary["workspace"]
        self.target = self.target or self.summary["bundle"]["target"]
        self.profile = self.profile or place.get("profile")
        self.folder, self.artifacts = place["file_path"], place["artifact_path"] + "/.internal"
        # The requests for files go through the profile, the deployment goes where the bundle says.
        there, here = (str(x).rstrip("/") for x in (place.get("host"), self.host()))
        if place.get("host") and there != here:
            raise ReadError(f"the target {self.target} is on another workspace than the sign-in; name its --profile")
        self.where = here
        return here

    def listing(self, folder):
        try:
            found = self.get("/api/2.0/workspace/list", path=folder).get("objects") or []
        except ReadError as error:
            if "doesn't exist" in str(error) or "RESOURCE_DOES_NOT_EXIST" in str(error):
                return []
            raise
        return [x for o in found for x in (self.listing(o["path"]) if o["object_type"] == "DIRECTORY" else [o])]

    def there(self, names, folder, plain=()):
        """The hash of each named file as the workspace holds it now; None if it holds none.

        The names in plain are not looked for as notebooks."""
        if not names:
            return {}
        objects = {o["path"][o["path"].index(folder.replace("/Workspace", "", 1)) + len(
            folder.replace("/Workspace", "", 1)) + 1:]: o for o in self.listing(folder)}

        def read(name):
            data = None
            for candidate in (name, *(() if name in plain else [os.path.splitext(name)[0]])):
                found = objects.get(candidate)
                if found and (candidate == name or found["object_type"] == "NOTEBOOK"):
                    kind = "JUPYTER" if name.endswith(".ipynb") else "SOURCE" if found["object_type"] == "NOTEBOOK" \
                        else "AUTO"
                    try:
                        data = content(self.get("/api/2.0/workspace/export", path=found["path"], format=kind))
                    except ReadError as error:
                        self.notes.append(f"{name} could not be read from the workspace: {error}")
                        return name, "unread"
                    break
            return name, None if data is None else essence(name, data)

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            return dict(pool.map(read, names))

    def uploaded(self):
        """The files that the last deployment uploaded, and whether each is a notebook."""
        try:
            answer = self.get("/api/2.0/workspace/export", path=self.summary["workspace"]["state_path"]
                              + "/deployment.json", format="AUTO")
        except ReadError as error:
            if "doesn't exist" in str(error) or "RESOURCE_DOES_NOT_EXIST" in str(error):
                return {}
            raise
        return {f["local_path"]: f.get("is_notebook") for f in json.loads(content(answer)).get("files") or []}

    def forget_uploads(self):
        """Removes the CLI's own record of what it uploaded from here, as in a fresh checkout.

        With that record it skips a file that was edited in the workspace and not here."""
        cache = self.project / (os.environ.get("DATABRICKS_BUNDLE_TMP") or self.base / ".databricks" / "bundle")
        cache = cache / self.target
        shutil.rmtree(cache / "sync-snapshots", ignore_errors=True)
        if (cache / "deployment.json").is_file():
            (cache / "deployment.json").unlink()

    def look(self):
        """Everything an approval covers: the plan, the files here, and the files they replace."""
        host = self.open()
        plan = self.bundle("plan")
        lines = self.bundle("sync", "--dry-run", "--full", lines=True)
        names = sorted({n for line in lines for n in line.get("put") or []})
        if not names:
            raise ReadError("the Databricks CLI named no file to upload")
        # With sync.paths outside the bundle's folder, names start at a folder further up.
        here = self.base
        self.root = next((r for r in (here, *here.parents) if all((r / n).is_file() for n in names)), None)
        if not self.root:
            raise ReadError("the files that the Databricks CLI would upload were not found")
        patterns = {f["source"] for a in (self.summary.get("artifacts") or {}).values() for f in a.get("files") or []}
        built = {}
        try:
            data = {n: (self.root / n).read_bytes() for n in names}
            for pattern in sorted(patterns | libraries(self.summary.get("resources"))):
                found = [f for base in (self.root, here) for f in glob.glob(os.path.join(base, pattern))]
                if not found:
                    self.notes.append(f"{pattern} was not found on this machine")
                built.update((os.path.basename(f), essence(f, Path(f).read_bytes())) for f in found)
        except OSError as error:
            raise ReadError(f"{error.filename} could not be read: {error.strerror}") from None
        sent = self.uploaded()
        gone = sorted(sent.keys() - set(names))
        # A notebook has no file type in the workspace: etl may be the deleted etl.py or the new etl.ipynb.
        books = {os.path.splitext(n)[0]: n for n, d in data.items() if is_notebook(Path(n), d)}
        self.plain = data.keys() - books.values() | {
            n for n in gone if not sent[n] or os.path.splitext(n)[0] in books}
        self.converted = {books[os.path.splitext(n)[0]]: n for n in self.plain & set(gone) if sent[n]}
        return {"format": FORMAT, "workspace": host, "target": self.target, "folder": self.folder, "plan": plan,
                "files": {n: digest(d) for n, d in data.items()}, "same": {n: essence(n, d) for n, d in data.items()},
                "built": built, "gone": gone, "there": self.there(names + gone, self.folder, self.plain)}


def resources(plan):
    """What the plan does to each resource, without the values that change by themselves."""
    found = {}
    for key, entry in sorted((plan.get("plan") or {}).items()):
        changes = {k: v for k, v in (entry.get("changes") or {}).items() if v.get("action") != "skip"}
        found[key.partition("resources.")[2] or key] = {
            "action": entry["action"], "changes": changes, "new": fold(entry.get("new_state")),
            "changes_id": bool(entry.get("changes_id"))}
    return found


def edited(entry):
    """Whether someone changed a dashboard in the workspace. Its etag tells; the hash of its content does not,
    because Databricks stores the content in another form than it was sent."""
    return ((entry.get("changes") or {}).get("etag") or {}).get("action") == "update"


def is_dashboard(name):
    """dashboards.sales is one, dashboards.sales.permissions is not."""
    return name.startswith("dashboards.") and name.count(".") == 1


def dashboards(plan):
    """The parts of each dashboard that the deployment changes."""
    found = {}
    for key, entry in (plan.get("plan") or {}).items():
        name = key.partition("resources.")[2]
        new, there = ((entry.get("new_state") or {}).get("value") or {}), entry.get("remote_state") or {}
        if is_dashboard(name) and new and there:
            found[name] = changed(there, new)
    return found


def differences(old, new):
    """What is no longer as approved, in words."""
    found = [f"the {name} is {new[name]} and was {old[name]}" for name in ("workspace", "target", "folder")
             if old[name] != new[name]]
    for field, words in (("files", "the file {}"), ("built", "the built file {}"),
                         ("there", "the file {} in the workspace")):
        for name in sorted(old[field].keys() | new[field].keys()):
            before, now = old[field].get(name, 0), new[field].get(name, 0)
            if before != now:
                how = "is new" if before in (0, None) else "is gone" if now in (0, None) else "was changed"
                found.append(f"{words.format(name)} {how}")
    found += [f"the file {name} would now {'' if name in new['gone'] else 'not '}be deleted"
              for name in sorted(set(old["gone"]) ^ set(new["gone"]))]
    before, now = resources(old["plan"]), resources(new["plan"])
    for name in sorted(before.keys() | now.keys()):
        if before.get(name) != now.get(name):
            fields = sorted(k for k in before.get(name, {}).get("changes", {}).keys()
                            | now.get(name, {}).get("changes", {}).keys()
                            if before.get(name, {}).get("changes", {}).get(k)
                            != now.get(name, {}).get("changes", {}).get(k))
            found.append(f"the plan for {name} is different" + (f": {', '.join(fields)}" if fields else ""))
    if not found and any(old["plan"].get(k) != new["plan"].get(k) for k in ("lineage", "serial")):
        found.append("another deployment was made")
    return found


def versions(project, name):
    """The hash of every committed version of a file."""
    lines = git(project, "log", "--format=", "--raw", "-m", "--full-history", "--no-abbrev", "--no-renames", "--",
                name).decode().splitlines()
    blobs = dict.fromkeys(x for line in lines for x in line.split()[2:4] if set(x) != {"0"})
    found = []
    for blob in blobs:
        data = git(project, "cat-file", "blob", blob)
        found.append(essence(name, data))
        if b"\0" not in data:  # git can write a text with Windows line endings, and it is uploaded as it is on disk
            found.append(essence(name, data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")))
    return found


class Report:
    def __init__(self, seen, notes, deployed):
        self.findings, self.seen, self.deployed, self.notes = [], seen, deployed, notes

    def add(self, rule, message, path):
        self.findings.append({"rule": f"lakehouse-receipts.{rule}", "severity": RULES[rule], "message": plain(message),
                              "evidence": {"path": plain(path)}, "record": {"target": self.seen["target"]}})

    def done(self, commit, code):
        seen = self.seen
        here = {n: "new" if seen["there"][n] is None else "same" if seen["there"][n] == h else "changed"
                for n, h in seen["same"].items()}
        here.update((n, "deleted") for n in seen["gone"] if seen["there"][n] is not None)
        rank, parts = {"high": 0, "medium": 1, "low": 2}, dashboards(seen["plan"])
        return {"target": seen["target"], "commit": commit, "code": code, "deployed": self.deployed,
                "resources": [{"name": plain(k), "action": v["action"], "changes": [
                    {"field": plain(f), **{w: plain(json.dumps(c[w]))[:200] for w in VALUES if w in c}}
                    for f, c in v["changes"].items()], **({"parts": [{**p, "part": plain(p["part"])} for p in parts[k]]}
                                                          if k in parts else {})}
                    for k, v in resources(seen["plan"]).items()],
                "files": {plain(n): how for n, how in here.items()},
                "built": {plain(n): h for n, h in seen["built"].items()},
                "findings": sorted(self.findings, key=lambda f: rank[f["severity"]]),
                "not_checked": [plain(n) for n in self.notes]}


def head(project):
    try:
        return git(project, "rev-parse", "--verify", "HEAD").decode().strip()
    except ReadError:
        return "unknown"


def keep_out(project, path):
    """A file written into the project would be deployed with it, unless git ignores it."""
    file, root = Path(path).resolve(), Path(project).resolve()
    if root in file.parents:
        try:
            git(root, "check-ignore", "-q", str(file))
        except ReadError:
            raise ReadError(f"{path} is in the project and would be uploaded with it; name a file outside, or let git "
                            "ignore it") from None


def plan(bundle, save):
    """The report of what a deployment would do. Saves what can be approved if asked to."""
    seen = bundle.look()
    report, project, commit = Report(seen, bundle.notes, False), bundle.root, head(bundle.root)
    for name, entry in resources(seen["plan"]).items():
        if entry["action"] == "delete":
            report.add("resource-deleted", f"{name} will be deleted", name)
        elif entry["action"] == "recreate":
            report.add("resource-recreated", f"{name} will be deleted and created again: "
                       + ", ".join(entry["changes"]), name)
        elif entry["changes_id"]:
            report.add("resource-renamed", f"{name} will get another name or id: " + ", ".join(
                k for k, v in entry["changes"].items() if v.get("changes_id")), name)
        raw, parts = seen["plan"]["plan"].get("resources." + name) or {}, dashboards(seen["plan"]).get(name) or []
        if edited(raw):
            listed = "; ".join(f"{p['part']} {p['how']}" for p in parts)
            report.add("workspace-change-overwritten", f"{name} was edited in the workspace and will be overwritten"
                       + (f". The deployment makes these changes to it: {listed}" if listed else ""), name)
        for field, change in entry["changes"].items():
            if "etag" in (raw.get("changes") or {}) and (field.startswith(("serialized_", "dataset_")) or edited(raw)
                                                         and field in ("etag", "published")):
                continue
            old, new, remote = (change.get(w) for w in VALUES)  # the CLI leaves out what is not set
            if entry["action"] not in ("create", "delete") and (old or remote) and old != remote != new:
                how = "removed in the workspace and will be set again" if remote is None else \
                    f"changed in the workspace to {json.dumps(remote)[:200]} and will be overwritten"
                report.add("workspace-change-overwritten", f"{name}: {field} was {how}", name)
    held = (bundle.summary.get("resources") or {}).get("dashboards") or {}
    for name, entry in resources(seen["plan"]).items():
        if is_dashboard(name) and entry["action"] != "delete":
            new = (seen["plan"]["plan"]["resources." + name].get("new_state") or {}).get("value")
            tested = Tester(bundle, name, new or held.get(name.partition(".")[2]) or {}).run()
            for rule, words in (("dashboard-broken", tested.broken), ("dashboard-empty", tested.empty)):
                for text in words:
                    report.add(rule, f"{name}: {text}", name)
            bundle.notes += tested.notes
    if commit == "unknown":
        bundle.notes.append("no git commit, so edits made in the workspace cannot be told from older versions")
    else:
        if git(project, "rev-parse", "--is-shallow-repository").strip() == b"true":
            bundle.notes.append("this checkout has only part of the git history, so an older version of a file can "
                                "look like an edit made in the workspace")
        open_ = git(project, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored=matching",
                    "--no-renames", "--", ".").decode(errors="surrogateescape").split("\0")
        base = git(project, "rev-parse", "--show-prefix").decode().strip()
        changed = [x[3:][len(base):] for x in open_ if x]
        for name, hash_ in seen["same"].items():
            if any(name == c or (c.endswith("/") and name.startswith(c)) for c in changed):
                report.add("file-not-committed", f"{name} will be uploaded and differs from the last commit", name)
            there = seen["there"][name]
            if there not in (None, "unread", hash_) and there not in versions(project, name):
                old = bundle.converted.get(name)
                if old and bundle.there([old], bundle.folder)[old] in versions(project, old):
                    continue  # the notebook as it was, before it got another file type
                report.add("file-edited-in-workspace", f"{name} in the workspace is not a version from git and will be "
                           "overwritten", name)
        for name in seen["gone"]:
            if seen["there"][name] not in (None, "unread") and seen["there"][name] not in versions(project, name):
                report.add("file-edited-in-workspace", f"{name} in the workspace is not a version from git and will be "
                           "deleted", name)
    code = fold(seen)[:16]
    if save:
        try:
            with open(os.open(save, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                json.dump(seen, file, indent=1)
        except OSError as error:
            raise ReadError(f"the plan was not saved: {error}") from None
    return report.done(commit, code if save else None)


def approved(path, code):
    try:
        with open(path, encoding="utf-8") as file:
            old = json.load(file)
        if old["format"] != FORMAT:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ReadError(f"nothing was deployed: {path} is not a saved plan ({type(error).__name__})") from None
    if fold(old)[:16] != code:
        raise ReadError(f"nothing was deployed: the code does not belong to {path}")
    return old


def apply(bundle, old):
    """Lets the Databricks CLI apply the approved plan. An interrupt is passed on, and its end is waited for."""
    with tempfile.TemporaryDirectory() as folder:
        file = os.path.join(folder, "plan.json")
        with open(os.open(file, os.O_WRONLY | os.O_CREAT, 0o600), "w") as out:
            json.dump(old["plan"], out)
        # The CLI replaces an edited dashboard only with --force. That also skips its check of the git branch,
        # which it made without --force for the plan that was just compared with the approved one.
        command = [program("databricks"), "bundle", "deploy", "--plan", file, "--auto-approve", "--target", bundle.target,
                   *(["--force"] if any(map(edited, (old["plan"].get("plan") or {}).values())) else []),
                   *bundle.options, *(["--profile", bundle.profile] if bundle.profile else [])]
        # Windows gives Ctrl-C to the CLI itself, which is on the same console, and cannot pass on a signal.
        kept = {name: signal.signal(name, lambda *_: os.name == "nt" or child.send_signal(signal.SIGINT))
                for name in (signal.SIGINT, signal.SIGTERM)}
        try:
            child = subprocess.Popen(command, cwd=bundle.project, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                                     start_new_session=True)
            said, _ = child.communicate()
        finally:
            for name, handler in kept.items():
                signal.signal(name, handler)
    errors = [x for x in said.splitlines() if x.startswith("Error")]
    return None if child.returncode == 0 else (errors or ["Error: the Databricks CLI gave no reason"])[0]


def deploy(bundle, path, code):
    """The report of one deployment. Nothing is deployed if anything differs from what was approved."""
    old = approved(path, code)
    bundle.target = old["target"]
    now = bundle.look()
    plain = bundle.plain
    commit = head(bundle.root)
    found = differences(old, now)
    if found:
        report = Report(now, bundle.notes, False)
        for words in found:
            report.add("changed-since-plan", f"{words} since the plan was saved", "databricks.yml")
        return report.done(commit, code)
    bundle.forget_uploads()
    failure = apply(bundle, old)
    try:
        after = bundle.look()
    except ReadError as error:
        raise ReadError((f"the deployment failed and may be incomplete: {failure}" if failure else
                         "the plan was deployed") + f". The result could not be checked: {error}") from None
    left = [name for name, entry in resources(after["plan"]).items() if entry["action"] != "skip"]
    if failure:
        wrong = sum(after["there"].get(n) != h for n, h in old["same"].items())
        raise ReadError(f"the deployment failed and may be incomplete: {failure}. Not as approved now: "
                        f"{len(left)} resource(s) and {wrong} file(s)")
    report = Report(now, bundle.notes, True)
    for name in left:
        report.add("not-as-approved", f"{name} is not as approved after the deployment", name)
    built = old["built"]
    if built and bundle.artifacts.startswith("/Volumes/"):
        bundle.notes.append(f"built files in {bundle.artifacts} were not compared")
        built = {}
    try:
        held = {**after["there"], **bundle.there(built, bundle.artifacts)}
        kept = [n for n, h in bundle.there(old["gone"], bundle.folder, plain).items() if h not in (None, "unread")]
    except ReadError as error:
        raise ReadError(f"the plan was deployed. The result could not be checked: {error}") from None
    for name in kept:
        report.add("not-as-approved", f"{name} is still in the workspace after the deployment", name)
    for name, hash_ in {**old["same"], **built}.items():
        if held.get(name) not in (hash_, "unread"):
            report.add("not-as-approved", f"{name} in the workspace is not the approved file", name)
    return report.done(commit, code)
