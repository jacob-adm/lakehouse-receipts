# lakehouse-receipts

[![Release](https://img.shields.io/github/v/release/jacob-adm/lakehouse-receipts?style=flat-square&color=0F6378&label=release)](https://github.com/jacob-adm/lakehouse-receipts/releases/latest) [![Python](https://img.shields.io/badge/python-%3E%3D3.9-0F6378?style=flat-square)](https://github.com/jacob-adm/lakehouse-receipts/blob/main/pyproject.toml) [![License](https://img.shields.io/badge/license-Apache--2.0-0F6378?style=flat-square)](https://github.com/jacob-adm/lakehouse-receipts#license) [![Tests](https://github.com/jacob-adm/lakehouse-receipts/actions/workflows/test.yml/badge.svg)](https://github.com/jacob-adm/lakehouse-receipts/actions/workflows/test.yml)

Checks Databricks job runs before and after repair, runs tests on Databricks, deploys only what was
approved, and leaves a receipt for each check.

When a Databricks job fails, a task may already have written its rows. Repairing the run starts
that task again from the beginning, and so does an automatic retry. If the task appends, the same
rows go in twice. Databricks
[says so](https://docs.databricks.com/aws/en/jobs/repair-job-failures), and leaves it to you to
find out which task wrote what.

It was measured on a trial workspace. A task that appended 100 rows and then failed left 200 rows
after one repair. A notebook task with no retry setting was retried by Databricks on its own and
left 20 rows instead of 10.

lakehouse-receipts answers two questions from the table history, without changing anything:

- **Is this failed run safe to repair?** For one run, before you click repair.
- **Which runs have already written twice?** For a whole workspace, with job, owner, table and rows.

It also answers a third one, before you merge: **do the tests pass where the job will run?** `test`
runs your pytest suite as one serverless job. A laptop hides some faults. In a comparison with
Databricks Connect, eight tests were written whose result depends on the place, such as a package
that was never declared or a file name in the wrong case. The laptop gave the wrong answer on seven
of them. See
[how it compares](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/other-tools.md#databricks-connect).

The fourth: **is this deployment still what was approved?** The Databricks CLI can save a bundle plan
and deploy it later. In a trial, code that was edited after the plan was saved ran under that plan.
An operator's change to the job was overwritten without a word, and a plan in which only code had
changed said that nothing would change. `plan` shows all of that, and `deploy` refuses when anything
differs. See
[the comparison](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/other-tools.md#databricks-cli).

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

## Requirements

- Python 3.9 or later. No other packages.
- The [Databricks CLI](https://docs.databricks.com/aws/en/dev-tools/cli/install), signed in. Tested with 1.33.0.
- For `repair` and `sweep`: a SQL warehouse, tables in Unity Catalog and read access to two system tables.
- For `test`: git, and serverless compute for jobs.
- For `plan` and `deploy`: a bundle that uses the direct engine, which is the only one since CLI 1.20. See [For admins](https://github.com/jacob-adm/lakehouse-receipts/blob/main/docs/admin.md).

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

## Commands

```text
lakehouse-receipts repair RUN_ID [--table CATALOG.SCHEMA.TABLE]...   is this failed run safe to repair?
lakehouse-receipts sweep [--days N] [--limit N]                      check every recent run with a failed task
lakehouse-receipts test [PATH]... [--install ARGUMENTS]...           do the tests pass on Databricks?
lakehouse-receipts plan [--target NAME] [--save FILE]                what would a bundle deployment change?
lakehouse-receipts deploy FILE --approve CODE                        deploy that plan, if nothing changed since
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
