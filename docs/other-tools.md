# With other tools

## suite-gate

`--audit-json` prints the format that [suite-gate](https://github.com/jacob-adm/suite-gate) reads,
and suite-gate can check it:

```sh
lakehouse-receipts repair RUN_ID --audit-json > result.json
suite-gate validate result.json
```

suite-gate's gate and MCP server do not run lakehouse-receipts.

## Databricks Connect

[Databricks Connect](https://docs.databricks.com/aws/en/dev-tools/databricks-connect/python/testing)
runs tests on your machine and sends only the Spark work to Databricks. It is quicker, it can be
used with a debugger, and it is the better choice while you write code. The Python around Spark
still runs on your machine, so faults in that part stay hidden.

Eight tests whose result depends on the place were run both ways, with Python 3.12 on both sides,
together with two ordinary ones. Databricks Connect was 16.4 on a Mac, the job used environment 4.

| Test | Mac with Connect | Serverless job |
|:--|:--|:--|
| Imports a package that is installed on the Mac only | passed | failed |
| Opens `DATA.csv`, and the file is `data.csv` | passed | failed |
| Reads a file in the home folder | passed | failed |
| Calls a command that is installed on the Mac | passed | failed |
| Opens a web address that the trial workspace blocks | passed | failed |
| Looks for the `/Workspace` folder | failed | passed |
| Reads `DATABRICKS_RUNTIME_VERSION` | failed | passed |
| Uses a function that is new in Python 3.12 | passed | passed |
| Ordinary test, correct | passed | passed |
| Ordinary test, with a mistake | failed | failed |

The tests were chosen because they depend on the place, so the table shows which faults a laptop
hides and not how often they occur. In environment 5 the command was found, so six of the eight
differed. A clean Linux machine in CI would also find several of them.

## Databricks CLI

### Bundles

`databricks bundle plan -o json` saves a plan, and `databricks bundle deploy --plan` applies it. The
best way to use them is to save the plan in CI, let a person approve it, and deploy it from a clean
checkout of the same commit. `deploy` uses the same two commands and adds the comparison.

Six situations were tried on a trial workspace with CLI 1.33.0 and a bundle with one job:

| After the plan was saved, or before it | Saved plan, same folder | Saved plan, clean checkout | `plan` and `deploy` |
|:--|:--|:--|:--|
| A source file is edited | the edited code ran | approved code | refused |
| A setting in the bundle is edited | approved setting | approved setting | refused |
| An operator changes the job in the workspace | not tried | overwritten, no message | refused |
| An operator had edited an uploaded file | the edit stays, no message | overwritten, no message | shown in the plan, then replaced |
| Only code changed | "0 to change" | "0 to change" | shown in the plan |
| A wheel is built again | same content | same content | same content |

If your team deploys only from CI, from a clean checkout, and nobody edits in the workspace, the
Databricks CLI is enough. A [change to the CLI](https://github.com/databricks/cli/pull/8877) that shows
changed files in the plan was open on 25 December 2026.

### Dashboards

Tried on 25 December 2026 with a dashboard of two datasets and two charts in a bundle, and CLI 1.33.0:

| Case | `validate --strict`, `plan` and `deploy` of the Databricks CLI | `plan` |
|:--|:--|:--|
| A query names a column that does not exist | no message, published | named, with the reason |
| A chart uses a field that its dataset does not return | no message, published | named, with the reason |
| A dataset returns no rows | no message, published | named |
| Somebody edited the dashboard in the app | warns, and refuses without `--force` | names the charts and datasets that differ |
| What does the new version change? | two hashes | the changed charts and datasets |
| Go back to an older version | works: check it out and deploy | the same |

[databricks-validator](https://github.com/godatadriven/databricks-validator) checks the style and
syntax of the SQL in a dashboard file without a workspace. It cannot know which columns exist.

### Changing a table

Catalog Explorer shows the lineage of a table, and its system table can be queried. Lineage is recorded
when something runs. In a trial on 25 December 2026, nine things used one column, and half of them had
never run: lineage named four of the nine. `impact` does not depend on past runs, and tells a query
that uses the column from one that reads the table without it. Lineage does see notebooks, which
`impact` only counts, so use both.

### Repairing a run

Check first, and repair only when nothing was found:

```sh
lakehouse-receipts repair RUN_ID && databricks jobs repair-run RUN_ID --rerun-all-failed-tasks
```

Exit status 0 means that every failed task only replaces data or had its rows removed, and that
nothing was left unchecked. See
[Limitations](limitations-and-security.md) for what the tool cannot know.
