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

Check first, and repair only when nothing was found:

```sh
lakehouse-receipts repair RUN_ID && databricks jobs repair-run RUN_ID --rerun-all-failed-tasks
```

Exit status 0 means that every failed task only replaces data or had its rows removed, and that
nothing was left unchecked. See
[Limitations](limitations-and-security.md) for what the tool cannot know.
