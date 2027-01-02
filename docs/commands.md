# Commands

Every command signs in through the Databricks CLI. `test` uploads files and starts a job, and
`deploy` deploys a bundle; the others only read.

| Option | Meaning |
|:--|:--|
| `--profile NAME` | Databricks CLI profile. Default: the CLI's own default. |
| `--warehouse ID` | SQL warehouse for the queries of `repair`, `sweep`, `access`, `impact` and `masks`. Default: `DATABRICKS_WAREHOUSE_ID`, or the only one there is. |

All but `access` also take:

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

## plan

`lakehouse-receipts plan` shows what deploying a bundle would do. It changes nothing.

| Option | Meaning |
|:--|:--|
| `--project DIR` | The folder with `databricks.yml`. Default: this one. |
| `--target NAME` | The bundle target. Default: the bundle's own default. |
| `--var NAME=VALUE` | The value of a bundle variable. Repeatable. |
| `--save FILE` | Save the plan to a new file, readable by you only, and print the code that approves it. In the project it would be uploaded, so it must be outside or ignored by git. The same goes for `--receipt`. |
| `--warehouse ID` | The SQL warehouse to test dashboards with. Default: `DATABRICKS_WAREHOUSE_ID`, or the dashboard's own. |

It shows each resource that would change, with the value in the workspace and the new one, and each
file that would be new, replaced or deleted. Exit status 1 means that something needs a look before approval:
a delete, an edit made in the workspace that would be lost, or a file that is not committed.

For each dashboard in the bundle, also one that does not change, it

1. names the datasets and charts that the deployment adds, removes or changes,
2. tests each dataset and the fields of each chart with EXPLAIN, which runs nothing, using the
   schema and the default parameter values of the dashboard,
3. asks each dataset for one row, and reports one that has none.

What it cannot test is listed as not checked, and then the exit status is not 0.

## deploy

`lakehouse-receipts deploy FILE --approve CODE` deploys a saved plan. Give the same `--project` and
`--var`; the target comes from the file.

1. Checks that the code belongs to the file.
2. Reads the bundle and the workspace again. If a file, a built wheel, a resource, a file in the
   workspace or the target differs, it names the difference, deploys nothing and exits 1.
3. Runs `databricks bundle deploy --plan` with the saved plan. That deletes without asking, so read
   the plan first. If the approved plan replaces a dashboard that was edited in the workspace, it adds
   `--force`, without which the CLI refuses.
4. Compares the files in the workspace with the approved ones and plans once more. Exit status 0
   means that all of it is as approved. If the deployment failed, the status is 2.

An interrupt is passed on to the Databricks CLI, and `deploy` waits until it has ended.

## impact

`lakehouse-receipts impact CATALOG.SCHEMA.TABLE --drop COLUMN --rename OLD=NEW` names what would stop
working if the columns were changed. It changes nothing.

| Option | Meaning |
|:--|:--|
| `--drop COLUMN` | A column to drop. Repeatable. |
| `--rename OLD=NEW` | A column to rename. Repeatable. |

1. Reads the definitions of the views and SQL functions, and the saved queries and dashboards of the
   workspace.
2. Explains each one that names the table: as it is, with a stand-in that has the same columns, and
   with a stand-in that has the planned ones. EXPLAIN runs nothing.
3. Reports what fails only the third time, with its owner if Databricks names one, and then everything
   that reads one of those views or functions. Short names in a view or function mean what they meant
   when it was made, which Databricks records. A table whose row filter or column mask is one of those
   functions is reported too.
4. Lists what it cannot test, and what reads such a view or function. A view made WITH SCHEMA EVOLUTION
   is listed here if it would have other columns.
5. Counts what it cannot check: jobs with code, materialized views, streaming tables and metric views, and the
   notebooks, jobs and pipelines that lineage saw reading the table in the last 90 days.

Exit status 0 means that nothing would break and nothing was left out. A workspace that has jobs with
notebooks therefore gives 1.

## masks

`lakehouse-receipts masks CATALOG.SCHEMA` or `masks CATALOG` tells whether a change removed a row filter or a
column mask. Run it twice:

```sh
lakehouse-receipts masks main.shop --save before.json
# make the change: run the job, dbt or the SQL
lakehouse-receipts masks main.shop --since before.json
```

| Option | Meaning |
|:--|:--|
| `--save FILE` | Save the state to a new file, readable by you only (on Windows, by whoever may read the folder). It holds names and the text of the mask and filter functions, no data. |
| `--since FILE` | Compare with that state. |

It names

1. a table without the filter or a mask it had, also if the masked column has another name now,
2. a table that is new, was a view or has new columns, if one of those columns has the name of a masked one and
   no mask, or if the table now has at least half of the columns of a filtered one and no filter,
3. a new column without a mask in a table that has masks, if it has the type of a masked column,
4. a mask or filter that is another function now, also on a copy, or whose function was changed.

Views are not judged, because a view reads its tables as the person who asks. A protected table that is gone is
mentioned, and does not change the exit status. `plan` cannot do this: a bundle deployment does not run the SQL
that replaces or copies a table.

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
| `resource-deleted` | high | The deployment deletes a resource. |
| `resource-recreated` | high | The deployment deletes a resource and creates it again. |
| `changed-since-plan` | high | Something differs from the approved plan. Nothing was deployed. |
| `not-as-approved` | high | After the deployment, a file or resource is not as approved. |
| `dashboard-broken` | high | Databricks refuses the query of a dataset or a chart. |
| `dashboard-empty` | medium | A dataset of a dashboard returns no rows. |
| `would-break` | high | A view, function, saved query or dashboard would stop working after the planned change. |
| `already-broken` | low | Something that names the table does not work today. |
| `mask-lost` | high | A column has no mask any more, or was replaced by a new column without one. |
| `filter-lost` | high | A table has no row filter any more. |
| `copy-not-protected` | high | A table now has all columns of a protected one, and lacks its filter or a mask. |
| `guard-changed` | medium | A mask or filter is another function now, or the text of its function was changed. |
| `new-column-not-masked` | medium | A table with masks has a new column of the same type without one. |
| `similar-not-protected` | medium | A table now has a column that is masked in another table, or half of the columns of a filtered one, without that protection. |
| `protected-table-gone` | info | A table with a filter or mask is gone, renamed or no longer visible. |
| `resource-renamed` | medium | A resource gets another name or id. |
| `workspace-change-overwritten` | medium | A setting was changed in the workspace, and the deployment replaces it. |
| `file-edited-in-workspace` | medium | A file in the workspace is not a version from git, and the deployment replaces it. |
| `file-not-committed` | low | A file that would be uploaded differs from the last commit. |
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

A run of `plan` or `deploy` has `target`, `commit`, `code`, `deployed`, `resources` with their changes
(and for a dashboard its changed `parts`),
`files` (each `new`, `changed`, `deleted` or `same`) and `built`.

A run of `impact` has `table`, `change` and `checked`, the number of things looked at.

A run of `masks` has `place`, `checked`, and `saved` or `compared_with`, the name of the file.

A receipt records what the tool saw. It is not signed.
