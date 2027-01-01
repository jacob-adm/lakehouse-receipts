# lakehouse-receipts

[![Release](https://img.shields.io/github/v/release/jacob-adm/lakehouse-receipts?style=flat-square&color=0F6378&label=release)](https://github.com/jacob-adm/lakehouse-receipts/releases/latest) [![Python](https://img.shields.io/badge/python-%3E%3D3.9-0F6378?style=flat-square)](https://github.com/jacob-adm/lakehouse-receipts/blob/main/pyproject.toml) [![License](https://img.shields.io/badge/license-Apache--2.0-0F6378?style=flat-square)](https://github.com/jacob-adm/lakehouse-receipts#license) [![Tests](https://github.com/jacob-adm/lakehouse-receipts/actions/workflows/test.yml/badge.svg)](https://github.com/jacob-adm/lakehouse-receipts/actions/workflows/test.yml)

Check before you change something on Databricks, and keep the proof.

| Before you | Question | Command |
|:--|:--|:--|
| repair a failed run | Would the repair write the same rows twice? | `repair` |
| merge a pull request | Do the tests pass where the job will run? | `test` |
| deploy a bundle | What changes, what would be lost, and does every chart still work? | `plan` |
| let it go live | Is it still what was approved? | `deploy` |
| rename or drop a column | Which views, functions, queries and dashboards stop working? | `impact` |
| replace or copy a table | Is hidden data still hidden afterwards? | `masks` |

`sweep` looks for damage already done: every recent run that wrote its rows twice. Each command can
leave a receipt, a JSON file that says what was checked and what was not.

Each of these was measured on a trial workspace:

- **A repair can double your data.** When a job fails, a task may already have written its rows, and
  a repair starts that task again from the beginning. So does an automatic retry. Databricks
  [says so](https://docs.databricks.com/aws/en/jobs/repair-job-failures), and leaves it to you to
  find out which task wrote what. A task that appended 100 rows and then failed left 200 rows after
  one repair. A notebook task with no retry setting was retried on its own and left 20 rows, not 10.
- **A laptop hides faults.** Of eight tests whose result depends on the place, such as a file name in
  the wrong case, Databricks Connect gave the wrong answer on seven.
  [How it compares](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/other-tools.md#databricks-connect)
- **A saved bundle plan does not hold the code.** Code that was edited after the plan was saved ran
  under that plan, and an operator's change to the job was overwritten without a word.
  [The comparison](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/other-tools.md#databricks-cli)
- **Broken dashboards deploy without an error.** The Databricks CLI published a dashboard whose query
  names a missing column, one whose chart uses a missing field, and one with an empty chart, each
  with exit status 0. `plan` names all three.
  [Dashboards](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/other-tools.md#dashboards)
- **Lineage knows only what has run.** Of nine things that used one column, Databricks lineage named
  four. `impact` tests the SQL itself. After a real rename it had named all 24 views, functions and
  queries that broke. It cannot read notebooks, and says how many jobs use them.
  [Changing a table](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/other-tools.md#changing-a-table)
- **A change can expose hidden data without a warning.** Of 12 changes to tables with a row filter and a
  column mask, 5 let a user without admin rights read what was hidden, such as replacing a table with the
  masked column renamed. Each ended without a message, and an admin sees no difference. `masks` named all 5.

It prints the same result format, `audit-result/1`, as the
[suite-gate](https://github.com/jacob-adm/suite-gate) audit tools, and suite-gate can check it.

Early version: tested on one serverless trial workspace. See
[Limitations and security](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/limitations-and-security.md).

## Example output

A nightly job with five failed tasks, recorded on Databricks (address and owner replaced):

<p align="center"><img src="https://raw.githubusercontent.com/jacob-adm/lakehouse-receipts/main/docs/screenshots/repair.svg" alt="lakehouse-receipts repair on a run with five failed tasks: two unsafe, one unknown, one to review, one repeatable, and the RESTORE command for each unsafe one"></p>

Databricks had already retried `load_events` once, so its rows are in the table twice before
anyone repairs the run.

The same recording checked with `sweep`:

<p align="center"><img src="https://raw.githubusercontent.com/jacob-adm/lakehouse-receipts/main/docs/screenshots/sweep.svg" alt="lakehouse-receipts sweep listing one run with its owner, the task results, the table that was appended to twice and a count of each result"></p>

The same run with `--audit-json` (first lines of the result):

<p align="center"><img src="https://raw.githubusercontent.com/jacob-adm/lakehouse-receipts/main/docs/screenshots/audit-json.svg" alt="lakehouse-receipts repair --audit-json output: rule, severity, message, evidence and record of the first finding"></p>

A small project tested on Databricks (address replaced). Its suite passes on a Mac, where
`prices.csv` also opens `Prices.csv`:

<p align="center"><img src="https://raw.githubusercontent.com/jacob-adm/lakehouse-receipts/main/docs/screenshots/test.svg" alt="lakehouse-receipts test: two tests passed and one failed because a file name is in the wrong case"></p>

A plan for a small bundle, after an operator changed the job and a file in the workspace:

<p align="center"><img src="https://raw.githubusercontent.com/jacob-adm/lakehouse-receipts/main/docs/screenshots/plan.svg" alt="lakehouse-receipts plan: one changed resource, one changed file, and two findings about edits in the workspace that would be overwritten"></p>

A small table before one of its columns is renamed (address replaced, long lines wrapped). A second
view and a query do not use the column, so they are not named:

<p align="center"><img src="https://raw.githubusercontent.com/jacob-adm/lakehouse-receipts/main/docs/screenshots/impact.svg" alt="lakehouse-receipts impact: one function, one view and one saved query would stop working if the column price were renamed to amount"></p>

## Requirements

- Python 3.9 or later on macOS, Linux or Windows. No other packages.
- The [Databricks CLI](https://docs.databricks.com/aws/en/dev-tools/cli/install), signed in. Tested with 1.33.0.
- For `repair`, `sweep` and `impact`: a SQL warehouse, tables in Unity Catalog and read access to two system tables.
- For `test`: git, and serverless compute for jobs.
- For `plan` and `deploy`: a bundle that uses the direct engine, which is the only one since CLI 1.20. A SQL warehouse if it has dashboards. See [For admins](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/admin.md).

## Install

Into a virtual environment, from GitHub:

```sh
python3 -m venv .venv
.venv/bin/pip install git+https://github.com/jacob-adm/lakehouse-receipts
```

From a clone:

```sh
git clone https://github.com/jacob-adm/lakehouse-receipts
cd lakehouse-receipts
python3 -m venv .venv
.venv/bin/pip install .
```

## How it works

<p align="center"><img src="https://raw.githubusercontent.com/jacob-adm/lakehouse-receipts/main/docs/diagrams/verdict.svg" alt="How the tables are found and how each failed task gets one of four results"></p>

1. **Read the run** with every task, attempt and for-each iteration from the Jobs API.
2. **Find the tables.** Lineage lists what the job wrote in the last 30 days. It can be hours
   behind, so tables changed since the run started are checked too.
3. **Read each table's history.** Versions written by a job name the task attempt.
4. **Decide by fixed rules.** No model takes part.

| Result | The failed task | Repair |
|:--|:--|:--|
| UNSAFE | appended rows that are still in the table | appends again |
| REVIEW | ran a MERGE, UPDATE, DELETE or another change, or replaced a table that was written to since | depends on the statement, or can remove the later write |
| UNKNOWN | has no write that could be found, or part of the check was not possible | not known to be safe |
| REPEATABLE | only replaced data, or its rows were removed since | does not add to what was found |

For an unsafe task it prints the `RESTORE` command that removes the rows, and only when no other
write would be lost. It never runs it.

`test` works differently. It uploads the files git tracks to a new folder in your workspace home,
runs pytest in one serverless job, reads the results and deletes the folder.

`plan` compares the bundle with the workspace: the resources, every file, and what somebody changed
there. It saves all of it to one file and prints a short code. `deploy` takes the file and the code,
compares everything again, lets the Databricks CLI apply the saved plan, and checks the result.

Keep dashboards in the bundle, and launch them with these two commands instead of editing them in
the app. `plan` then names each dataset and chart that changes, also when somebody edited the
dashboard in the app, and tests every query. To go back to an older version, check it out from git
and deploy it.

`impact` finds every view, function, saved query and dashboard that names the table, and has Databricks
explain each one with a stand-in for the changed table. Nothing is created and no data is read. What
reads something that breaks is reported too, and what fails already is kept apart.

`masks` saves the row filters and column masks of a schema or catalog before a change, and compares them
afterwards. It names tables that lost one, copies without them, and functions that changed. It reads no data.

## Commands

```text
lakehouse-receipts repair RUN_ID [--table CATALOG.SCHEMA.TABLE]...   is this failed run safe to repair?
lakehouse-receipts sweep [--days N] [--limit N]                      check every recent run with a failed task
lakehouse-receipts test [PATH]... [--install ARGUMENTS]...           do the tests pass on Databricks?
lakehouse-receipts plan [--target NAME] [--save FILE]                what would a bundle deployment change?
lakehouse-receipts deploy FILE --approve CODE                        deploy that plan, if nothing changed since
lakehouse-receipts impact TABLE [--drop COLUMN] [--rename OLD=NEW]   what breaks when columns change?
lakehouse-receipts masks CATALOG[.SCHEMA] --save FILE | --since FILE did a change expose hidden data?
lakehouse-receipts access                                            test each permission the checks need
```

All take `--profile`. All but `access` take `--json`, `--audit-json` and `--receipt FILE`. Exit
status: 0 checked and nothing found, 1 something found or a part not checked, 2 nothing checked. See
[Commands](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/commands.md).

## Quick start

```sh
databricks auth login --host https://YOUR-WORKSPACE.cloud.databricks.com
.venv/bin/lakehouse-receipts access
.venv/bin/lakehouse-receipts sweep --days 7
```

## Documentation

- [Commands](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/commands.md): options, rules, exit status and the receipt.
- [For admins](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/admin.md): permissions, a weekly sweep and what to do with the result.
- [For coding agents](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/AGENTS.md): when to run it and how to report it.
- [Limitations and security](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/limitations-and-security.md)
- [With other tools](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/other-tools.md)
- [Contributing](https://github.com/jacob-adm/lakehouse-receipts/blob/main/CONTRIBUTING.md)
- [Reporting a vulnerability](https://github.com/jacob-adm/lakehouse-receipts/blob/main/SECURITY.md)

## License

Apache License 2.0; see [LICENSE](https://github.com/jacob-adm/lakehouse-receipts/blob/main/LICENSE).
