# Commands

Every command signs in through the Databricks CLI and only reads.

| Option | Meaning |
|:--|:--|
| `--profile NAME` | Databricks CLI profile. Default: the CLI's own default. |
| `--warehouse ID` | SQL warehouse for the queries. Default: `DATABRICKS_WAREHOUSE_ID`, or the only one there is. |

`repair` and `sweep` also take:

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

A receipt records what the tool saw. It is not signed.
