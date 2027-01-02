# For admins

## Permissions

Run it as a service principal or a user with:

| Permission | For |
|:--|:--|
| CAN USE on one SQL warehouse | the queries |
| CAN VIEW on the jobs to check | the runs, tasks and attempts |
| USE CATALOG and USE SCHEMA on `system.access`, SELECT on `system.access.table_lineage` | the tables each job writes, and what read a table, for `impact` |
| USE SCHEMA on `system.lakeflow`, SELECT on `system.lakeflow.job_task_run_timeline` | `sweep` only |
| USE CATALOG, USE SCHEMA and SELECT on the data | the history of each table, and `impact` |
| To see every table, and the text of the mask and filter functions | `masks` |

`test` needs none of these. It needs serverless compute for jobs, a home folder in the workspace,
and a package index that the job can reach. It runs the project's code as the person or service
principal that is signed in, and leaves one one-time run in the run history.

`plan` needs to read the bundle's folder and its resources, and for dashboards CAN USE on the warehouse
and SELECT on the data. `deploy` needs what
`databricks bundle deploy` needs, and nothing more.

To use them in CI: run `plan --save` in one job and keep the file as an artifact, let a person read the
output and approve, then run `deploy` in a second job on the same commit. Fetch the whole git history
in the first one, or an older version of a file can look like an edit made in the workspace.

`repair` and `sweep` read table history, not rows. Databricks has no narrower grant for that than read access to
the table, so give it to a principal you trust with the data.

`lakehouse-receipts access` tests the first four. It was tested as a workspace admin; the list
above for other principals comes from the Databricks documentation and has not been tried.

## A weekly sweep

```sh
lakehouse-receipts sweep --days 7 --receipt "sweep-$(date +%F).json"
```

Exit status 1 means there is something to look at, and 2 that the sweep did not run. The receipt
lists every run with its owner, so it can be split by team.

A sweep makes one API call for each run, and one query for each table. It starts the warehouse if
it is stopped, and that costs money.

## What to do with the result

| Result | Next step |
|:--|:--|
| `appended-twice` | Ask the owner whether the task reads new input each time. If not, remove one of the versions named. |
| UNSAFE | Remove the rows with the printed command before the repair, or change the append to a MERGE. |
| REVIEW | Check that the MERGE key is unique and that the source does not change between attempts. |
| UNKNOWN | Name the tables with `--table`, or read the task's code. |

Read a `RESTORE` command before running it, and check that nothing has written since. Streams that
read the table may need care after a RESTORE.

Serverless jobs can be retried by Databricks without a retry setting. `disable_auto_optimization`
on the task is the documented way to turn that off.
