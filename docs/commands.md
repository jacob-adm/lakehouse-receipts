# Commands

Every command signs in through the Databricks CLI. `test` uploads files and starts a job; the others
only read.

| Option | Meaning |
|:--|:--|
| `--profile NAME` | Databricks CLI profile. Default: the CLI's own default. |
| `--warehouse ID` | SQL warehouse for the queries; not for `test`. Default: `DATABRICKS_WAREHOUSE_ID`, or the only one there is. |

`repair`, `sweep` and `test` also take:

| Option | Meaning |
|:--|:--|
| `--json` | Print the receipt instead of text. |
| `--audit-json` | Print an [`audit-result/1`](https://github.com/jacob-adm/suite-gate/blob/main/docs/format.md) object. |
| `--receipt FILE` | Also write the receipt to a new file, readable by you only. An existing file is never replaced. |

## repair

`lakehouse-receipts repair RUN_ID` checks one job run that has ended. Use the id of the job run,
not of a task run. `--table CATALOG.SCHEMA.TABLE` adds a table to check and can be repeated.

## sweep

`lakehouse-receipts sweep` checks the runs in which a task attempt failed, also when the run
succeeded in the end. `--days` sets how far back (default 7) and `--limit` how many runs at most,
newest first (default 200). The text leaves out runs with nothing above `low`; `--json` has all.

The list of failed runs comes from a system table that can be hours behind. Check a run that has
just failed with `repair`.

## test

`lakehouse-receipts test [PATH]...` runs a project's pytest tests as one serverless job. A path is a
file, a folder or a test id, as in pytest. Without one, pytest finds the tests itself.

| Option | Meaning |
|:--|:--|
| `--project DIR` | The folder to upload, in a git repository. Default: this one. |
| `--install ARGUMENTS` | Arguments for `pip install`, run in the project before the tests. Repeatable: `--install . --install='-r requirements.txt'`. |
| `-k EXPRESSION`, `-m EXPRESSION` | Choose tests by name or marker, as in pytest. |
| `--environment VERSION` | Serverless environment version. Use the one your job uses. Default: 4. |
| `--minutes N` | Time limit of the run. Default: 30. |
| `--allow-skipped` | Do not report skipped tests. |

What it does:

1. Packs the files git tracks, as they are on disk now, also with uncommitted changes. Files that
   git does not track, links and submodules are left out, and the output says how many.
2. Uploads them to a new folder in your workspace home and starts one run.
3. In the job, copies them to local disk, installs what you asked for, and pytest if it is missing.
   The project and its `src` folder can be imported.
4. Reads the results, and deletes the folder. An interrupt cancels the run first.

An install that changes `pyspark` or `databricks-connect` stops the run: they belong to the
serverless environment. If your project depends on `pyspark`, install its other dependencies only.

## access

Tests the sign-in, the warehouse and each permission, and exits 2 if one is missing. Databricks
lists only the job runs you may view, so seeing none counts as missing.

## Rules

| Rule | Severity | Meaning |
|:--|:--|:--|
| `appended-twice` | high | More than one attempt of a task appended to a table, and the rows are still there. |
| `repair-appends-again` | high | A failed task appended rows that are still there. |
| `repeat-needs-review` | medium | A failed task ran a change that may or may not be repeatable, such as MERGE. |
| `repair-replaces-later-write` | medium | A failed task replaced a table that something else has written to since. A repair can remove that write. |
| `table-not-read` | medium | The history of a table that the job writes could not be read. |
| `write-not-attributed` | medium | A version was written by this run and no task attempt matches it, or it was written during the run to a table of the job and names no job. |
| `target-not-checked` | low | The job writes to a path, view or streaming table, which is not checked. |
| `not-checked` | low | Something else was left out: a table that changed since the run and could not be read, a history that no longer reaches back to the run, more than 200 changed tables, a run that could not be read. |
| `dependent-appends-again` | low | A task after the failed one succeeded and appended. A repair that also runs dependent tasks appends again. |
| `no-write-found` | low | A failed task has no write in any table that was checked. |
| `test-failed` | high | A test failed. |
| `test-error` | high | A fixture failed before or after a test. |
| `test-not-loaded` | high | A test file could not be loaded, often because a package is missing. |
| `pytest-failed` | high | pytest reported a failure although no test failed, as a coverage plugin can. |
| `tests-not-run` | medium | Tests were found and not run, for example because another file could not be loaded. |
| `test-skipped` | low | A test was skipped. |
| `not-cleaned-up` | low | The uploaded folder could not be deleted, or a run may still be going. |
| `write-undone` | info | A failed task's rows were removed since, by RESTORE to a version or by replacing the table. |
| `repeatable` | info | A failed task only replaced data. |

`appended-twice` means two appends, not proven duplicates: a task that reads new input each time
can append twice correctly. Compare the versions it names.

When several rules apply to a failed task, the result is the first of UNSAFE, REVIEW, UNKNOWN and
REPEATABLE. A gap in the check makes REPEATABLE into UNKNOWN.

## Exit status

| Status | Meaning |
|:--|:--|
| 0 | Checked completely, and nothing above `info` was found. |
| 1 | Something was found, or a part could not be checked. |
| 2 | Nothing was checked, or the receipt could not be written. The reason is on standard error. |

## Receipt

A JSON object, format `lakehouse-receipt/1`: `tool`, `created`, `workspace`, `asked` (the command
and its options), `exit`, `runs`, `not_checked` and `errors`. Each run has its job, owner, address,
`commit` (what Databricks recorded for a job that runs from Git, else `unknown`), `repair` (the
result for each failed task), `tables_checked`, `findings` and its own `not_checked`.

A run of `test` has other fields: `commit` (`unknown` without one), `changed` (whether tracked files
differed from it), `sha256` and `files` (what was uploaded), `untracked` and `left_out` (what was
not), `environment`, `count`, `deselected`, `seconds`, and `tests` with the outcome, time and
message of each one.

A receipt records what the tool saw. It is not signed.
